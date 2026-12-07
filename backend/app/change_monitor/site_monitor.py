"""Whole-site, structure-first change monitoring with selective screenshots.

Structural change detection is the primary monitoring method; screenshots are supporting visual
evidence, captured selectively.

First scan of a site (structural baseline)
    1. Discover pages      - start URL, sitemap.xml (+ sitemap indexes, robots.txt Sitemap: lines)
                             and same-site links; robots.txt rules and crawl-delay are honoured.
    2. Scrape structure    - DOM, text/headings, links/buttons, images (+ file hashes), background
                             images, inline SVGs, computed styles, element geometry, JSON API data.
    3. Fingerprint         - page-level hashes per aspect + stable element IDs and element-level
                             content/style/image fingerprints.
    4. Selective shots     - full page for the homepage and "important" pages only; every other
                             page is saved structure-only and queued for background batches.
    5. Promote             - only when the whole scan completes successfully are its versions
                             committed (atomically) as the baseline.

Later scans (monitoring)
    Revisit known + newly discovered pages -> scrape -> compare with the latest *committed*
    baseline -> on change: element/section crops for small changes, a full page for major ones ->
    save as new (uncommitted) versions -> promote all of them only after the scan succeeds.

Large sites
    Persistent crawl queue per scan (resumable after a crash or time-budget stop), N concurrent
    browser tabs, per-host rate limiting, retries with backoff, page and time budgets.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shutil
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse

from PIL import Image
from playwright.async_api import APIRequestContext, Page, Response, TimeoutError as PlaywrightTimeoutError

from app.browser import BrowserSession, dismiss_popups, navigate_to_url
from app.capture import (
    _capture_full_page_to_file,
    _extract_same_site_links,
    _normalize_crawl_url,
    _same_site,
    scroll_and_wait,
)
from app.journey_engine import JourneyBlockedError, assert_safe_page_state

from .analyzer import (
    CARD_HINT_RE,
    analyze_semantic_dom_diff,
    compute_dom_fingerprints,
    extract_dom_snapshot,
    normalize_text,
    normalize_url,
)
from .discovery import (
    FetchError,
    RateLimiter,
    RobotsPolicy,
    classify_priority,
    discover_sitemap_urls,
    load_robots,
    meta_robots_nofollow,
    safe_fetch,
)
from .elements import (
    ELEMENT_SCHEMA_VERSION,
    assign_element_ids,
    fingerprint_rows,
    match_elements,
)
from .storage import (
    CrawlQueueItem,
    MonitorCheckRecord,
    MonitorPageRecord,
    MonitorScanRecord,
    MonitorSettings,
    MonitorStorage,
    MonitorTarget,
    PageCheckResult,
    PageFingerprints,
    SemanticChange,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

SNAPSHOT_SCHEMA_VERSION = ELEMENT_SCHEMA_VERSION
MAX_API_BODY_BYTES = 2_000_000
MAX_IMAGE_BODY_BYTES = 8_000_000
MAX_LAYOUT_CHANGES_PER_PAGE = 15
# An element counts as resized/moved only beyond these tolerances (avoids sub-pixel/font jitter).
LAYOUT_SIZE_TOLERANCE_PX = 8
LAYOUT_SIZE_TOLERANCE_RATIO = 0.05
LAYOUT_X_TOLERANCE_PX = 16
MAX_API_ENDPOINTS_PER_PAGE = 40
MAX_STYLE_CHANGES_PER_PAGE = 25
MAX_ELEMENT_CHANGES_PER_PAGE = 20
MAX_ELEMENT_SCREENSHOTS_PER_PAGE = 8
MAX_CLIP_HEIGHT_PX = 3000
CLIP_PADDING_PX = 16
HARD_TIMEOUT_GRACE_S = 300.0

# Change types that describe the page as a whole: they cannot be pinned to one element,
# so they need a full-page screenshot.
FULL_PAGE_CHANGE_TYPES = frozenset(
    {"section_added_or_removed", "layout_or_ordering_changed", "page_added"}
)
# Change types with nothing to see on screen by themselves. A stylesheet edit is only visible
# through the element-level style changes it causes (which are screenshotted individually);
# the "many-elements" stylesheet change below is the exception and gets a full-page shot.
NON_VISUAL_CHANGE_TYPES = frozenset({"api_data_changed", "page_removed", "stylesheet_changed"})
SITE_WIDE_STYLE_KEY = "many-elements"
# Element kinds reported by the element-level diff. Text items (headings, paragraphs, list items,
# links, buttons, images, product cards, prices) are reported by the semantic DOM diff instead.
ELEMENT_DIFF_TAGS = frozenset(
    {"svg", "video", "iframe", "canvas", "input", "select", "textarea", "form", "table", "div", "span"}
)
# Aspects a background screenshot must match before it may be attached to the baseline.
# API payloads are not visible, so they do not invalidate visual evidence.
VISUAL_ASPECTS = ("content", "structure", "style", "image", "layout")

VOLATILE_JSON_KEY_RE = re.compile(
    r"(time|date|token|nonce|session|trace|request_?id|csrf|expires|signature|^ts$|_ts$|^_t$)",
    re.IGNORECASE,
)

DISABLE_ANIMATIONS_CSS = """
*, *::before, *::after {
    animation-duration: 0s !important;
    animation-delay: 0s !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0s !important;
    transition-delay: 0s !important;
    caret-color: transparent !important;
    scroll-behavior: auto !important;
}
"""

STRUCTURE_JS = r"""
() => {
    const STYLE_PROPS = [
        'color', 'background-color', 'background-image', 'font-family', 'font-size',
        'font-weight', 'font-style', 'text-decoration-line', 'text-transform', 'text-align',
        'display', 'visibility', 'opacity', 'border-top-color', 'border-top-width',
        'border-radius', 'padding', 'margin', 'position', 'float', 'flex-direction',
        'justify-content', 'align-items', 'grid-template-columns', 'gap',
    ];
    const ATTRS = ['id', 'data-testid', 'data-product-id', 'data-sku', 'name', 'aria-label',
                   'role', 'type', 'class', 'title', 'placeholder'];
    const VOLATILE_ID = /^(?::r[0-9a-z]+:|react-aria-\d+|ember\d+|ng-tns-.*|[0-9a-f]{16,}|\d{6,})$/i;
    const LANDMARKS = new Set(['HEADER', 'NAV', 'MAIN', 'FOOTER', 'ASIDE', 'FORM', 'SECTION', 'ARTICLE', 'DIALOG']);

    const fnv = (s) => {
        let h = 0x811c9dc5;
        for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
        return h.toString(16).padStart(8, '0');
    };
    const dataRef = (u) => (u && u.startsWith('data:') ? 'data:' + fnv(u) : u);

    const selectorFor = (el) => {
        const parts = [];
        let node = el;
        while (node && node.nodeType === 1 && node !== document.documentElement) {
            if (node.id && !VOLATILE_ID.test(node.id)) {
                parts.unshift('#' + CSS.escape(node.id));
                break;
            }
            let part = node.tagName.toLowerCase();
            const parent = node.parentElement;
            if (parent) {
                const same = Array.from(parent.children).filter((c) => c.tagName === node.tagName);
                if (same.length > 1) part += `:nth-of-type(${same.indexOf(node) + 1})`;
            }
            parts.unshift(part);
            if (node.tagName === 'BODY') break;
            node = parent;
        }
        return parts.join(' > ');
    };

    // Stable landmark label of an ancestor ('' when the ancestor has no stable identity).
    const labelFor = (n) => {
        const tag = n.tagName.toLowerCase();
        for (const a of ['data-testid', 'data-product-id', 'data-sku']) {
            const v = n.getAttribute(a);
            if (v) return `${tag}[${a}=${v}]`;
        }
        if (n.id && !VOLATILE_ID.test(n.id)) return `${tag}#${n.id}`;
        if (LANDMARKS.has(n.tagName)) {
            const aria = (n.getAttribute('aria-label') || '').trim();
            if (aria) return `${tag}[aria=${aria.slice(0, 40)}]`;
            if (n.tagName !== 'SECTION' && n.tagName !== 'ARTICLE') return tag;
        }
        return '';
    };
    const anchorFor = (el) => {
        const parts = [];
        let n = el.parentElement;
        while (n && n !== document.body && n !== document.documentElement && parts.length < 2) {
            const label = labelFor(n);
            if (label) parts.unshift(label);
            n = n.parentElement;
        }
        return parts.join('|');
    };
    const ownText = (el) => {
        let t = '';
        for (const c of el.childNodes) if (c.nodeType === 3) t += c.textContent;
        return t.trim().replace(/\s+/g, ' ').slice(0, 200);
    };
    const bgUrls = (cs) => {
        const out = [];
        const re = /url\(\s*(['"]?)(.*?)\1\s*\)/g;
        let m;
        while ((m = re.exec(cs.backgroundImage || ''))) {
            if (!m[2]) continue;
            if (m[2].startsWith('data:')) { out.push(dataRef(m[2])); continue; }
            try { out.push(new URL(m[2], document.baseURI).href); } catch (e) {}
        }
        return out;
    };

    const SEMANTIC =
        'h1, h2, h3, h4, h5, h6, p, li, a[href], button, img, svg, canvas, video, iframe, input, ' +
        'select, textarea, label, table, nav, header, footer, main, aside, article, section, form, ' +
        '[data-testid], [data-product-id], [data-sku], ' +
        '[class*="price" i], [class*="product" i], [class*="card" i], [class*="banner" i]';
    // Plain <div>/<span> boxes are included only when they are visible "blocks" in their own right
    // (own text, a background, or a border), so layout changes of generic containers are seen too.
    const isVisualBox = (el, cs) => {
        for (const n of el.childNodes) {
            if (n.nodeType === 3 && n.textContent.trim()) return true;
        }
        const bg = cs.backgroundColor;
        if (bg && bg !== 'rgba(0, 0, 0, 0)' && bg !== 'transparent') return true;
        if (cs.backgroundImage && cs.backgroundImage !== 'none') return true;
        return parseFloat(cs.borderTopWidth) > 0 && cs.borderTopStyle !== 'none';
    };
    const nodes = Array.from(document.querySelectorAll(`${SEMANTIC}, div, span`));
    const elements = [];
    const MAX_ELEMENTS = 1500;
    for (const el of nodes) {
        if (elements.length >= MAX_ELEMENTS) break;
        if (el.closest('svg') && el.tagName.toLowerCase() !== 'svg') continue;
        const cs = window.getComputedStyle(el);
        if ((el.tagName === 'DIV' || el.tagName === 'SPAN') && !el.matches(SEMANTIC) && !isVisualBox(el, cs)) {
            continue;
        }
        const rect = el.getBoundingClientRect();
        const styles = {};
        for (const prop of STYLE_PROPS) styles[prop] = cs.getPropertyValue(prop);
        const attrs = {};
        for (const a of ATTRS) {
            const v = el.getAttribute(a);
            if (v) attrs[a] = v.slice(0, 200);
        }
        const tag = el.tagName.toLowerCase();
        const record = {
            selector: selectorFor(el),
            tag,
            kind: tag,
            anchor: anchorFor(el),
            attrs,
            stable_id:
                el.getAttribute('data-testid') ||
                el.getAttribute('data-product-id') ||
                el.getAttribute('data-sku') ||
                (el.id && !VOLATILE_ID.test(el.id) ? el.id : ''),
            href: el.getAttribute('href') ? el.href || el.getAttribute('href') : '',
            src: dataRef(el.currentSrc || el.getAttribute('src') || el.getAttribute('data-src') || ''),
            alt: el.getAttribute('alt') || '',
            text: (el.innerText || el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 200),
            own_text: ownText(el),
            styles,
            bg_images: bgUrls(cs),
            bbox: [
                Math.max(0, Math.round(rect.left + window.scrollX)),
                Math.max(0, Math.round(rect.top + window.scrollY)),
                Math.round(rect.width),
                Math.round(rect.height),
            ],
        };
        if (tag === 'svg') record.svg_hash = fnv((el.outerHTML || '').replace(/\s+/g, ' '));
        if (tag === 'img') record.natural = [el.naturalWidth || 0, el.naturalHeight || 0];
        elements.push(record);
    }
    return {
        title: document.title || '',
        elements,
        inline_styles: Array.from(document.querySelectorAll('style')).map((s) => s.textContent || ''),
        stylesheet_links: Array.from(document.querySelectorAll('link[rel~="stylesheet"]')).map((l) => l.href),
        meta_robots: Array.from(document.querySelectorAll('meta[name="robots" i]')).map((m) => m.content || ''),
        page_height: Math.max(document.body.scrollHeight, document.documentElement.scrollHeight),
        page_width: Math.max(document.body.scrollWidth, document.documentElement.scrollWidth),
    };
}
"""


def _sha(value: Any) -> str:
    raw = value if isinstance(value, (bytes, bytearray)) else json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def page_key_for(url: str) -> str:
    """Stable, filesystem-safe key for a normalized page URL."""
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def _strip_volatile_json(value: Any) -> Any:
    """Remove timestamp/token-like keys so API hashes only change on real data changes."""
    if isinstance(value, dict):
        return {
            k: _strip_volatile_json(v)
            for k, v in value.items()
            if not VOLATILE_JSON_KEY_RE.search(str(k))
        }
    if isinstance(value, list):
        return [_strip_volatile_json(v) for v in value]
    return value


class NetworkRecorder:
    """Records stylesheet bodies, image hashes and JSON API responses loaded by one tab."""

    def __init__(self, image_cache: dict[str, str] | None = None) -> None:
        self._tasks: list[asyncio.Task[None]] = []
        self.api: dict[str, dict[str, Any]] = {}
        self.stylesheets: dict[str, str] = {}
        # Image file hashes are kept for the whole crawl (and shared by all tabs): a shared image
        # (logo, icons) is often served from the browser cache later, so its response may not fire.
        self.image_hashes: dict[str, str] = image_cache if image_cache is not None else {}

    def reset(self) -> None:
        self._tasks.clear()
        self.api = {}
        self.stylesheets = {}

    def handle(self, response: Response) -> None:
        try:
            rtype = response.request.resource_type
        except Exception:
            return
        if rtype in {"xhr", "fetch"}:
            ctype = (response.headers.get("content-type") or "").lower()
            if "json" in ctype and len(self.api) < MAX_API_ENDPOINTS_PER_PAGE:
                self._tasks.append(asyncio.ensure_future(self._read_api(response)))
        elif rtype == "stylesheet":
            self._tasks.append(asyncio.ensure_future(self._read_css(response)))
        elif rtype == "image":
            self._tasks.append(asyncio.ensure_future(self._read_image(response)))

    async def _read_image(self, response: Response) -> None:
        with suppress(Exception):
            if response.status >= 400:
                return
            body = await response.body()
            if body and len(body) <= MAX_IMAGE_BODY_BYTES:
                self.image_hashes[normalize_url(response.url) or response.url] = _sha(body)

    async def _read_api(self, response: Response) -> None:
        with suppress(Exception):
            body = await response.body()
            if len(body) > MAX_API_BODY_BYTES:
                return
            data = _strip_volatile_json(json.loads(body))
            key = f"{response.request.method} {normalize_url(response.url) or response.url}"
            serialized = json.dumps(data, sort_keys=True, ensure_ascii=False)
            self.api[key] = {
                "hash": _sha(serialized.encode("utf-8")),
                "status": response.status,
                "preview": serialized[:400],
            }

    async def _read_css(self, response: Response) -> None:
        with suppress(Exception):
            text = (await response.body()).decode("utf-8", errors="replace")
            collapsed = re.sub(r"\s+", " ", text).strip()
            self.stylesheets[normalize_url(response.url) or response.url] = _sha(collapsed.encode("utf-8"))

    async def drain(self) -> None:
        if self._tasks:
            pending = list(self._tasks)
            self._tasks.clear()
            await asyncio.gather(*pending, return_exceptions=True)


# ------------------------------------------------------------------------------------------------
# Structural scraping
# ------------------------------------------------------------------------------------------------


async def _fill_missing_image_hashes(
    urls: list[str],
    recorder: NetworkRecorder,
    request: APIRequestContext | None,
    *,
    allow_private_urls: bool,
    limit: int,
) -> None:
    """Fetch image bytes the network listener did not see (e.g. served from memory cache).

    This is what lets an image be detected as changed even when its URL is unchanged.
    Only public URLs are fetched, through the SSRF-validated fetcher.
    """
    if request is None or limit <= 0:
        return
    missing = [u for u in urls if u and not u.startswith("data:") and u not in recorder.image_hashes]
    for url in missing[:limit]:
        with suppress(FetchError):
            result = await safe_fetch(
                request, url, allow_private_urls=allow_private_urls, max_bytes=MAX_IMAGE_BODY_BYTES
            )
            if result.status < 400 and result.body:
                recorder.image_hashes[url] = _sha(result.body)


async def scrape_structure(
    page: Page,
    recorder: NetworkRecorder,
    *,
    request: APIRequestContext | None = None,
    allow_private_urls: bool = False,
    max_image_fetches: int = 0,
) -> dict[str, Any]:
    """Capture the page's structure (no screenshot): DOM, styles, images, SVGs and API data."""
    raw: dict[str, Any] = await page.evaluate(STRUCTURE_JS)
    html = await page.content()
    raw_elements: list[dict[str, Any]] = raw.get("elements") or []
    dom = extract_dom_snapshot(
        html,
        url=page.url,
        page_title=raw.get("title") or "",
        live_elements=raw_elements,
    )
    elements = assign_element_ids(raw_elements)
    images = sorted({el["src"] for el in elements.values() if el.get("tag") == "img" and el.get("src")})
    backgrounds = sorted({u for el in elements.values() for u in el.get("bg_images") or [] if u})
    await _fill_missing_image_hashes(
        images + backgrounds,
        recorder,
        request,
        allow_private_urls=allow_private_urls,
        limit=max_image_fetches,
    )
    stylesheets = dict(recorder.stylesheets)
    for href in raw.get("stylesheet_links") or []:
        stylesheets.setdefault(normalize_url(href) or href, "unread")
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "url": page.url,
        "title": raw.get("title") or "",
        "dom": dom,
        "elements": elements,
        "stylesheets": stylesheets,
        "inline_styles_hash": _sha([re.sub(r"\s+", " ", s).strip() for s in raw.get("inline_styles") or []]),
        "images": images,
        "background_images": backgrounds,
        "image_hashes": {
            src: recorder.image_hashes[src] for src in images + backgrounds if src in recorder.image_hashes
        },
        "image_meta": {
            el["src"]: el.get("natural") for el in elements.values() if el.get("tag") == "img" and el.get("src")
        },
        "svgs": {eid: el["svg_hash"] for eid, el in elements.items() if el.get("svg_hash")},
        "api": dict(recorder.api),
        "meta_robots": raw.get("meta_robots") or [],
        "page_size": [int(raw.get("page_width") or 0), int(raw.get("page_height") or 0)],
    }


def compute_page_fingerprints(snapshot: dict[str, Any]) -> PageFingerprints:
    """Hash every structural aspect independently (keyed by stable element ID, not position)."""
    content_hash, structure_hash = compute_dom_fingerprints(snapshot.get("dom") or {})
    elements: dict[str, Any] = snapshot.get("elements") or {}
    return PageFingerprints(
        content_hash=content_hash,
        structure_hash=structure_hash,
        style_hash=_sha(
            {
                "stylesheets": snapshot.get("stylesheets") or {},
                "inline": snapshot.get("inline_styles_hash"),
                "elements": {eid: el.get("styles") for eid, el in elements.items()},
            }
        ),
        image_hash=_sha(
            {
                "urls": snapshot.get("images") or [],
                "backgrounds": snapshot.get("background_images") or [],
                "content": snapshot.get("image_hashes") or {},
                "svgs": snapshot.get("svgs") or {},
                "natural": snapshot.get("image_meta") or {},
            }
        ),
        api_hash=_sha({k: v.get("hash") for k, v in (snapshot.get("api") or {}).items()}),
        layout_hash=_sha({eid: _layout_bucket(el.get("bbox")) for eid, el in elements.items()}),
    )


def _layout_bucket(bbox: Any) -> list[int] | None:
    """Coarse geometry used only to decide whether a detailed layout diff is worth running.

    Vertical position is left out on purpose: one taller element pushes everything below it
    down, which is a consequence, not a separate layout change.
    """
    if not (isinstance(bbox, list) and len(bbox) == 4):
        return None
    x, _y, w, h = bbox
    return [round(x / LAYOUT_X_TOLERANCE_PX), round(w / LAYOUT_SIZE_TOLERANCE_PX), round(h / LAYOUT_SIZE_TOLERANCE_PX)]


# ------------------------------------------------------------------------------------------------
# Compare and identify changed elements
# ------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class ElementMatch:
    pairs: list[tuple[str, str]]
    removed: list[str]
    added: list[str]


def _locate(change: SemanticChange, new_elements: dict[str, Any], old_elements: dict[str, Any]) -> None:
    """Attach a CSS selector (for screenshots only) by matching the change's box or URL."""
    if change.selector_hint:
        return
    if change.coordinates:
        coords = list(change.coordinates)
        for elements in (new_elements, old_elements):
            for el in elements.values():
                if el.get("bbox") == coords and el.get("selector"):
                    change.selector_hint = el["selector"]
                    return
    # Fall back to the element's own image/link URL (items keyed by a URL rather than a position).
    key = (change.element_key or "").strip()
    if not key or not ("/" in key or "." in key):
        return
    for elements in (new_elements, old_elements):
        for el in elements.values():
            for attr in ("src", "href"):
                value = str(el.get(attr) or "")
                if value and (value == key or (key.startswith("/") and value.endswith(key))):
                    change.selector_hint = el.get("selector")
                    change.coordinates = change.coordinates or el.get("bbox")
                    return


def _label(el: dict[str, Any], fallback: str) -> str:
    return str(el.get("text") or el.get("alt") or el.get("tag") or fallback)[:60]


def _style_changes(old: dict[str, Any], new: dict[str, Any], match: ElementMatch) -> list[SemanticChange]:
    changes: list[SemanticChange] = []
    old_sheets: dict[str, str] = old.get("stylesheets") or {}
    new_sheets: dict[str, str] = new.get("stylesheets") or {}
    for url in sorted(set(old_sheets) | set(new_sheets)):
        before, after = old_sheets.get(url), new_sheets.get(url)
        if before == after or "unread" in {before, after}:
            continue
        verb = "added" if before is None else "removed" if after is None else "modified"
        changes.append(
            SemanticChange(
                change_type="stylesheet_changed",
                severity="medium",
                summary=f"Stylesheet {verb}: {url}",
                element_key=url,
            )
        )
    if old.get("inline_styles_hash") != new.get("inline_styles_hash"):
        changes.append(
            SemanticChange(
                change_type="stylesheet_changed",
                severity="low",
                summary="Inline <style> rules changed.",
                element_key="inline-styles",
            )
        )

    old_els: dict[str, Any] = old.get("elements") or {}
    new_els: dict[str, Any] = new.get("elements") or {}
    style_diffs: list[SemanticChange] = []
    for oid, nid in match.pairs:
        before = old_els[oid].get("styles") or {}
        after = new_els[nid].get("styles") or {}
        if before == after:
            continue
        props = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
        el = new_els[nid]
        style_diffs.append(
            SemanticChange(
                change_type="style_changed",
                severity="low",
                summary=f"Style changed on <{el.get('tag')}> '{_label(el, nid)}': {', '.join(props)}",
                element_key=nid,
                selector_hint=el.get("selector"),
                old_value="; ".join(f"{p}: {before.get(p)}" for p in props)[:300],
                new_value="; ".join(f"{p}: {after.get(p)}" for p in props)[:300],
                coordinates=el.get("bbox"),
            )
        )
    if len(style_diffs) > MAX_STYLE_CHANGES_PER_PAGE:
        extra = len(style_diffs) - MAX_STYLE_CHANGES_PER_PAGE
        style_diffs = style_diffs[:MAX_STYLE_CHANGES_PER_PAGE]
        style_diffs.append(
            SemanticChange(
                change_type="stylesheet_changed",
                severity="medium",
                summary=f"Site-wide style change: {extra} more elements changed style.",
                element_key=SITE_WIDE_STYLE_KEY,
            )
        )
    return changes + style_diffs


def _find_by_url(elements: dict[str, Any], attr: str, url: str) -> tuple[str | None, list[int] | None]:
    for el in elements.values():
        if attr == "bg" and url in (el.get("bg_images") or []):
            return el.get("selector"), el.get("bbox")
        if attr == "src" and el.get("tag") == "img" and el.get("src") == url:
            return el.get("selector"), el.get("bbox")
    return None, None


def _image_changes(old: dict[str, Any], new: dict[str, Any], match: ElementMatch) -> list[SemanticChange]:
    changes: list[SemanticChange] = []
    new_els: dict[str, Any] = new.get("elements") or {}
    old_els: dict[str, Any] = old.get("elements") or {}
    old_hashes: dict[str, str] = old.get("image_hashes") or {}
    new_hashes: dict[str, str] = new.get("image_hashes") or {}

    for collection, attr, ctype, noun in (
        ("images", "src", "image_changed", "Image"),
        ("background_images", "bg", "background_image_changed", "Background image"),
    ):
        old_set, new_set = set(old.get(collection) or []), set(new.get(collection) or [])
        for src in sorted(new_set - old_set):
            selector, bbox = _find_by_url(new_els, attr, src)
            changes.append(
                SemanticChange(
                    change_type=ctype, severity="medium", summary=f"{noun} added or replaced: {src}",
                    element_key=src, new_value=src, selector_hint=selector, coordinates=bbox,
                )
            )
        for src in sorted(old_set & new_set):
            before, after = old_hashes.get(src), new_hashes.get(src)
            if before and after and before != after:
                selector, bbox = _find_by_url(new_els, attr, src)
                changes.append(
                    SemanticChange(
                        change_type=ctype, severity="medium",
                        summary=f"{noun} file replaced (same URL): {src}",
                        element_key=src, old_value=f"sha256 {before[:12]}", new_value=f"sha256 {after[:12]}",
                        selector_hint=selector, coordinates=bbox,
                    )
                )
            elif attr == "src" and not (before and after):
                # Content not retrievable: fall back to the decoded image dimensions.
                old_nat = (old.get("image_meta") or {}).get(src)
                new_nat = (new.get("image_meta") or {}).get(src)
                if old_nat and new_nat and old_nat != new_nat and all(new_nat) and all(old_nat):
                    selector, bbox = _find_by_url(new_els, attr, src)
                    changes.append(
                        SemanticChange(
                            change_type=ctype, severity="medium",
                            summary=f"Image content changed (same URL, new pixel size): {src}",
                            element_key=src, old_value=f"{old_nat[0]}x{old_nat[1]}",
                            new_value=f"{new_nat[0]}x{new_nat[1]}", selector_hint=selector, coordinates=bbox,
                        )
                    )
        for src in sorted(old_set - new_set):
            selector, bbox = _find_by_url(old_els, attr, src)
            changes.append(
                SemanticChange(
                    change_type=ctype, severity="medium", summary=f"{noun} removed: {src}",
                    element_key=src, old_value=src, selector_hint=selector, coordinates=bbox,
                )
            )

    for oid, nid in match.pairs:
        before, after = old_els[oid].get("svg_hash"), new_els[nid].get("svg_hash")
        if before and after and before != after:
            el = new_els[nid]
            changes.append(
                SemanticChange(
                    change_type="svg_changed", severity="medium",
                    summary=f"Inline SVG changed: {_label(el, nid)}",
                    element_key=nid, old_value=before, new_value=after,
                    selector_hint=el.get("selector"), coordinates=el.get("bbox"),
                )
            )
    return changes


def _api_changes(old: dict[str, Any], new: dict[str, Any]) -> list[SemanticChange]:
    changes: list[SemanticChange] = []
    old_api: dict[str, Any] = old.get("api") or {}
    new_api: dict[str, Any] = new.get("api") or {}
    for key in sorted(set(old_api) | set(new_api)):
        before, after = old_api.get(key), new_api.get(key)
        if before and after and before.get("hash") == after.get("hash"):
            continue
        if before and not after:
            # Not every API call happens on every load; a missing call is not a data change.
            continue
        changes.append(
            SemanticChange(
                change_type="api_data_changed",
                severity="medium",
                summary=f"API data {'added' if before is None else 'changed'}: {key}",
                element_key=key,
                old_value=(before or {}).get("preview"),
                new_value=(after or {}).get("preview"),
            )
        )
    return changes


def _layout_changes(old: dict[str, Any], new: dict[str, Any], match: ElementMatch) -> list[SemanticChange]:
    """Matched elements whose size or horizontal position changed while their content did not."""
    old_els: dict[str, Any] = old.get("elements") or {}
    new_els: dict[str, Any] = new.get("elements") or {}
    found: list[tuple[int, SemanticChange]] = []
    for oid, nid in match.pairs:
        before, after = old_els[oid], new_els[nid]
        b1, b2 = before.get("bbox"), after.get("bbox")
        if not (isinstance(b1, list) and isinstance(b2, list) and len(b1) == 4 and len(b2) == 4):
            continue
        # A content change already explains a size change (and is reported by the content diff).
        if before.get("text") != after.get("text") or before.get("src") != after.get("src"):
            continue
        if b1[2] <= 0 and b1[3] <= 0 and b2[2] <= 0 and b2[3] <= 0:
            continue

        def _size_changed(a: int, b: int) -> bool:
            return abs(a - b) > max(LAYOUT_SIZE_TOLERANCE_PX, LAYOUT_SIZE_TOLERANCE_RATIO * max(a, b))

        resized = _size_changed(b1[2], b2[2]) or _size_changed(b1[3], b2[3])
        moved = abs(b1[0] - b2[0]) > LAYOUT_X_TOLERANCE_PX
        if not (resized or moved):
            continue
        what = " and ".join(w for w, flag in (("resized", resized), ("moved", moved)) if flag)
        delta = abs(b1[2] - b2[2]) + abs(b1[3] - b2[3]) + abs(b1[0] - b2[0])
        found.append(
            (
                delta,
                SemanticChange(
                    change_type="layout_changed",
                    severity="medium" if resized else "low",
                    summary=f"<{after.get('tag')}> '{_label(after, nid)}' {what}",
                    element_key=nid,
                    selector_hint=after.get("selector"),
                    old_value=f"x={b1[0]} w={b1[2]} h={b1[3]}",
                    new_value=f"x={b2[0]} w={b2[2]} h={b2[3]}",
                    coordinates=b2,
                ),
            )
        )
    found.sort(key=lambda item: item[0], reverse=True)
    changes = [c for _, c in found]
    if len(changes) > MAX_LAYOUT_CHANGES_PER_PAGE:
        extra = len(changes) - MAX_LAYOUT_CHANGES_PER_PAGE
        changes = changes[:MAX_LAYOUT_CHANGES_PER_PAGE]
        changes.append(
            SemanticChange(
                change_type="layout_or_ordering_changed",
                severity="high",
                summary=f"Major layout change: {extra} more elements resized or moved.",
                element_key="major-layout",
            )
        )
    return changes


def _is_visible_box(el: dict[str, Any]) -> bool:
    bbox = el.get("bbox")
    return isinstance(bbox, list) and len(bbox) == 4 and bbox[2] > 0 and bbox[3] > 0


def _element_changes(old: dict[str, Any], new: dict[str, Any], match: ElementMatch) -> list[SemanticChange]:
    """Added/removed/modified non-text elements (SVG, media, form controls, visual boxes).

    Text items are reported by the semantic DOM diff; this covers what it cannot see.
    """
    old_els: dict[str, Any] = old.get("elements") or {}
    new_els: dict[str, Any] = new.get("elements") or {}

    def _eligible(el: dict[str, Any]) -> bool:
        if el.get("tag") not in ELEMENT_DIFF_TAGS or not _is_visible_box(el):
            return False
        # Product cards / prices are semantic items handled by the DOM diff.
        return not CARD_HINT_RE.search(str((el.get("attrs") or {}).get("class") or "")) and "price" not in str(
            (el.get("attrs") or {}).get("class") or ""
        ).lower()

    changes: list[SemanticChange] = []
    for nid in match.added:
        el = new_els[nid]
        if _eligible(el):
            changes.append(
                SemanticChange(
                    change_type="element_added", severity="medium",
                    summary=f"Element added: <{el.get('tag')}> '{_label(el, nid)}'",
                    element_key=nid, new_value=_label(el, nid), parent_context=el.get("anchor") or None,
                    selector_hint=el.get("selector"), coordinates=el.get("bbox"),
                )
            )
    for oid in match.removed:
        el = old_els[oid]
        if _eligible(el):
            changes.append(
                SemanticChange(
                    change_type="element_removed", severity="medium",
                    summary=f"Element removed: <{el.get('tag')}> '{_label(el, oid)}'",
                    element_key=oid, old_value=_label(el, oid), parent_context=el.get("anchor") or None,
                    coordinates=el.get("bbox"),
                )
            )
    for oid, nid in match.pairs:
        before, after = old_els[oid], new_els[nid]
        if after.get("tag") not in {"div", "span"} or not _eligible(after):
            continue
        old_text, new_text = normalize_text(before.get("own_text")), normalize_text(after.get("own_text"))
        if old_text != new_text:
            changes.append(
                SemanticChange(
                    change_type="text_content_changed", severity="low",
                    summary=f"Text changed in <{after.get('tag')}>: '{old_text[:60]}' -> '{new_text[:60]}'",
                    element_key=nid, old_value=old_text[:200], new_value=new_text[:200],
                    parent_context=after.get("anchor") or None,
                    selector_hint=after.get("selector"), coordinates=after.get("bbox"),
                )
            )
    if len(changes) > MAX_ELEMENT_CHANGES_PER_PAGE:
        extra = len(changes) - MAX_ELEMENT_CHANGES_PER_PAGE
        changes = changes[:MAX_ELEMENT_CHANGES_PER_PAGE]
        changes.append(
            SemanticChange(
                change_type="layout_or_ordering_changed", severity="high",
                summary=f"Major structural change: {extra} more elements added, removed or edited.",
                element_key="major-structure",
            )
        )
    return changes


def compare_snapshots(
    old: dict[str, Any], new: dict[str, Any], aspects: list[str]
) -> list[SemanticChange]:
    """Detailed diff, run only for the aspects whose hashes changed."""
    old_els: dict[str, Any] = old.get("elements") or {}
    new_els: dict[str, Any] = new.get("elements") or {}
    pairs, removed, added = match_elements(old_els, new_els)
    match = ElementMatch(pairs=pairs, removed=removed, added=added)
    changes: list[SemanticChange] = []
    if "content" in aspects or "structure" in aspects:
        changes.extend(analyze_semantic_dom_diff(old.get("dom") or {}, new.get("dom") or {}))
        changes.extend(_element_changes(old, new, match))
    if "style" in aspects:
        changes.extend(_style_changes(old, new, match))
    if "image" in aspects:
        changes.extend(_image_changes(old, new, match))
    if "api" in aspects:
        changes.extend(_api_changes(old, new))
    if "layout" in aspects:
        changes.extend(_layout_changes(old, new, match))
    for change in changes:
        _locate(change, new_els, old_els)
    return changes


def _change_signature(change: SemanticChange) -> tuple[Any, ...]:
    return (change.change_type, change.element_key or change.selector_hint, change.new_value)


# ------------------------------------------------------------------------------------------------
# Screenshots: only when needed
# ------------------------------------------------------------------------------------------------


async def capture_full_page(page: Page, path: Path, storage: MonitorStorage) -> None:
    """Full-page PNG at 1:1 scale (tiled + stitched for very tall pages; never rescaled)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with suppress(Exception):
        await page.evaluate("() => window.scrollTo(0, 0)")
    tiles_dir = path.parent / f".tiles_{path.stem}"
    tiles_dir.mkdir(exist_ok=True)
    try:
        await _capture_full_page_to_file(page, path, tiles_dir, storage.settings.storage_dir, save_tiles=False)
    finally:
        shutil.rmtree(tiles_dir, ignore_errors=True)


async def _clip_screenshot(page: Page, change: SemanticChange, path: str) -> bool:
    """Screenshot just the changed element (with a little context around it)."""
    box: dict[str, float] | None = None
    if change.selector_hint:
        with suppress(Exception):
            locator = page.locator(change.selector_hint).first
            if await locator.count() and await locator.is_visible():
                await locator.scroll_into_view_if_needed(timeout=2000)
                rect = await locator.evaluate(
                    "(el) => { const r = el.getBoundingClientRect();"
                    " return {x: r.left + window.scrollX, y: r.top + window.scrollY, width: r.width, height: r.height}; }"
                )
                if rect and rect["width"] > 0 and rect["height"] > 0:
                    box = rect
    if box is None and change.coordinates and len(change.coordinates) == 4:
        x, y, w, h = change.coordinates
        if w > 0 and h > 0:
            box = {"x": x, "y": y, "width": w, "height": h}
    if box is None:
        return False

    size = await page.evaluate(
        "() => [Math.max(document.body.scrollWidth, document.documentElement.scrollWidth),"
        " Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)]"
    )
    x = max(0.0, box["x"] - CLIP_PADDING_PX)
    y = max(0.0, box["y"] - CLIP_PADDING_PX)
    width = min(box["width"] + 2 * CLIP_PADDING_PX, max(1.0, size[0] - x))
    height = min(box["height"] + 2 * CLIP_PADDING_PX, MAX_CLIP_HEIGHT_PX, max(1.0, size[1] - y))
    try:
        await page.screenshot(
            path=path,
            full_page=True,
            clip={"x": x, "y": y, "width": width, "height": height},
        )
        return True
    except Exception as exc:
        logger.debug("Element screenshot failed for %s: %s", change.selector_hint, exc)
        return False


def _crop_before(reference: Path, bbox: list[int] | None, out_file: Path) -> bool:
    """Cut the element's old area out of the previous full-page screenshot ("before" image)."""
    if not (isinstance(bbox, list) and len(bbox) == 4) or bbox[2] <= 0 or bbox[3] <= 0:
        return False
    try:
        with Image.open(reference) as im:
            x, y, w, h = bbox
            left = max(0, x - CLIP_PADDING_PX)
            top = max(0, y - CLIP_PADDING_PX)
            right = min(im.width, x + w + CLIP_PADDING_PX)
            bottom = min(im.height, y + h + CLIP_PADDING_PX, top + MAX_CLIP_HEIGHT_PX)
            if right - left < 2 or bottom - top < 2:
                return False
            im.crop((left, top, right, bottom)).save(out_file, format="PNG")
        return True
    except Exception as exc:
        logger.debug("Before-crop failed for %s: %s", reference, exc)
        return False


def _is_major(change: SemanticChange) -> bool:
    """Changes that affect the page as a whole and therefore get a full-page screenshot."""
    if change.change_type in FULL_PAGE_CHANGE_TYPES:
        return True
    return change.change_type == "stylesheet_changed" and change.element_key == SITE_WIDE_STYLE_KEY


@dataclass(slots=True)
class ShotContext:
    """Identifies where screenshot files belong (for the monitor_screenshots table)."""

    storage: MonitorStorage
    target_id: str
    page_key: str
    version_number: int
    scan_id: str | None

    def register(self, path: Path, kind: str, reason: str) -> str:
        return self.storage.record_screenshot(
            self.target_id, self.page_key, path, kind,
            version_number=self.version_number, scan_id=self.scan_id, reason=reason,
        )


async def screenshot_changes(
    page: Page,
    changes: list[SemanticChange],
    shot: ShotContext,
    version_dir: Path,
    *,
    old_elements: dict[str, Any] | None = None,
    previous_reference: Path | None = None,
    force_full_page: bool = False,
    capture_reference: bool = True,
) -> tuple[list[str], str | None, str | None]:
    """Screenshot the changed elements (after) and crop them from the previous full page (before).

    Small changes -> element/section crops only. Major changes (layout/section/site-wide style,
    many elements, unlocatable change) -> one full-page screenshot.
    Returns (element screenshots, full-page screenshot for a major change, reference).
    The reference is the full page kept with a changed version so the next change of this page
    can show a "before" crop; it is skipped when capture_reference is False.
    """
    version_dir.mkdir(parents=True, exist_ok=True)
    old_elements = old_elements or {}
    old_by_selector = {el.get("selector"): el for el in old_elements.values() if el.get("selector")}
    shots: list[str] = []
    needs_full_page = force_full_page
    taken = 0
    visual_changes = [
        c for c in changes if c.change_type not in NON_VISUAL_CHANGE_TYPES and not _is_major(c)
    ]
    if any(_is_major(c) for c in changes):
        needs_full_page = True
    # Many separately changed elements on one page is a major change as well.
    if len({c.selector_hint or c.element_key for c in visual_changes}) > MAX_ELEMENT_SCREENSHOTS_PER_PAGE:
        needs_full_page = True
    # Several changes often point at the same element (e.g. price + colour of one <span>):
    # screenshot each element once and share the image between those changes.
    shot_by_element: dict[str, tuple[str | None, str | None]] = {}
    for change in visual_changes:
        element_id = change.selector_hint or (
            ",".join(str(v) for v in change.coordinates) if change.coordinates else ""
        )
        if element_id and element_id in shot_by_element:
            change.screenshot_path, change.before_screenshot_path = shot_by_element[element_id]
            continue
        if taken >= MAX_ELEMENT_SCREENSHOTS_PER_PAGE:
            needs_full_page = True
            continue
        index = taken + 1
        after_rel: str | None = None
        shot_file = version_dir / f"change_{index:02d}_after.png"
        # For a removed element the "after" image shows what now occupies that spot.
        if await _clip_screenshot(page, change, str(shot_file)):
            after_rel = shot.register(shot_file, "element", f"change:{change.change_type}")
        before_rel: str | None = None
        if previous_reference is not None:
            old_el = old_elements.get(change.element_key or "") or old_by_selector.get(change.selector_hint or "")
            old_bbox = (old_el or {}).get("bbox")
            if old_bbox is None and change.old_value is not None and change.new_value is None:
                old_bbox = change.coordinates  # removed element: its coordinates are the old ones
            before_file = version_dir / f"change_{index:02d}_before.png"
            if _crop_before(previous_reference, old_bbox, before_file):
                before_rel = shot.register(before_file, "before_crop", f"change:{change.change_type}")
        if after_rel is None and before_rel is None:
            needs_full_page = True
            continue
        change.screenshot_path, change.before_screenshot_path = after_rel, before_rel
        shots.extend(p for p in (before_rel, after_rel) if p)
        if element_id:
            shot_by_element[element_id] = (after_rel, before_rel)
        taken += 1

    if not needs_full_page and not capture_reference:
        return shots, None, None
    # One full-page capture serves both as the major-change screenshot and as the reference
    # for the next version's "before" crops.
    reference: str | None = None
    ref_file = version_dir / ("full_page.png" if needs_full_page else "reference_full_page.png")
    try:
        await capture_full_page(page, ref_file, shot.storage)
        reference = shot.register(
            ref_file, "full_page" if needs_full_page else "reference",
            "major-change" if needs_full_page else "reference-for-next-change",
        )
    except Exception as exc:
        logger.debug("Full-page screenshot failed for %s: %s", shot.page_key, exc)
    full_page = reference if needs_full_page else None
    return shots, full_page, reference


# ------------------------------------------------------------------------------------------------
# Scan orchestration
# ------------------------------------------------------------------------------------------------


async def _prepare_page(page: Page, target: MonitorTarget) -> None:
    await assert_safe_page_state(page)
    await dismiss_popups(page)
    if target.disable_animations:
        with suppress(Exception):
            await page.add_style_tag(content=DISABLE_ANIMATIONS_CSS)
    if target.wait_after_load_ms > 0:
        await page.wait_for_timeout(min(target.wait_after_load_ms, 2000))
        await dismiss_popups(page)
    if target.scroll_to_load:
        await scroll_and_wait(page)
    with suppress(PlaywrightTimeoutError):
        await page.wait_for_load_state("networkidle", timeout=4000)


class PageGone(Exception):
    """The page answered 404/410: it no longer exists."""


class PageNotPermitted(Exception):
    """The page answered 401/403 (or another permanent 4xx): it is not publicly accessible."""


class TransientLoadError(Exception):
    """5xx / 429 / network failure: worth retrying."""


def _allow_private(target: MonitorTarget, settings: MonitorSettings) -> bool:
    return settings.allow_private_urls if target.allow_private_urls is None else target.allow_private_urls


@dataclass
class ScanRunResult:
    """Outcome of one run (a scan may need several runs if it is interrupted and resumed)."""

    scan: MonitorScanRecord
    results: list[PageCheckResult] = field(default_factory=list)
    is_first_run: bool = False
    blocked: bool = False
    error: str | None = None
    resumed: bool = False


class SiteScanner:
    """Runs (or resumes) one whole-site scan for a target."""

    def __init__(
        self,
        target: MonitorTarget,
        settings: MonitorSettings,
        storage: MonitorStorage,
        check_id: str,
    ) -> None:
        self.target = target
        self.settings = settings
        self.storage = storage
        self.check_id = check_id
        self.strategy = target.strategy
        self.allow_private = _allow_private(target, settings)
        self.start_url = _normalize_crawl_url(target.url) or target.url
        self.base_host = (urlparse(self.start_url).hostname or "").lower()
        self.known_pages: dict[str, MonitorPageRecord] = {
            p.page_key: p for p in storage.list_pages(target.target_id)
        }
        self.is_first_run = not self.known_pages
        self.results: list[PageCheckResult] = []
        self.robots: RobotsPolicy | None = None
        self.limiter = RateLimiter(self.strategy.request_delay_ms / 1000.0)
        self.request: APIRequestContext | None = None
        self.image_cache: dict[str, str] = {}
        self.inline_budget = self.strategy.inline_backlog_screenshots_per_scan
        self.deadline = time.monotonic() + self.strategy.max_scan_minutes * 60.0
        self.stop_reason: str | None = None  # 'deadline' | 'page_limit' | 'fatal'
        self.fatal_error: str | None = None
        self.blocked = False
        self.finished_items = 0
        self.in_flight = 0
        self.scan: MonitorScanRecord | None = None
        self.resumed = False

    # ---- lifecycle ---------------------------------------------------------------------------

    def _open_scan(self) -> None:
        resumable = None
        if self.strategy.resume_interrupted_scans:
            resumable = self.storage.find_resumable_scan(
                self.target.target_id, self.strategy.max_resume_age_hours
            )
        else:
            self.storage.abandon_unfinished_scans(self.target.target_id, "Resuming is disabled.")
        if resumable is not None:
            self.scan = resumable
            self.resumed = True
            self.storage.release_in_progress(resumable.scan_id)
            self.storage.update_scan(
                resumable.scan_id, status="running", resume_count=resumable.resume_count + 1
            )
            logger.info("Resuming scan %s for %s", resumable.scan_id, self.target.url)
        else:
            self.scan = self.storage.create_scan(
                self.target.target_id, "baseline" if self.is_first_run else "monitor"
            )
        counts = self.storage.queue_counts(self.scan.scan_id)
        self.finished_items = counts.get("done", 0) + counts.get("failed", 0)

    @property
    def scan_id(self) -> str:
        assert self.scan is not None
        return self.scan.scan_id

    def _error(self, stage: str, error: str, page_url: str | None = None, attempt: int = 1) -> None:
        self.storage.record_error(
            self.target.target_id, stage=stage, error=error, scan_id=self.scan_id,
            page_url=page_url, attempt=attempt,
        )

    async def _seed(self) -> None:
        """Fill the frontier: start URL, sitemap pages, and every known page (revisit)."""
        assert self.request is not None and self.robots is not None
        if self.resumed and sum(self.storage.queue_counts(self.scan_id).values()) > 0:
            return
        items: list[dict[str, Any]] = [{"url": self.start_url, "depth": 0, "source": "seed"}]
        if self.strategy.use_sitemap:
            pages, errors = await discover_sitemap_urls(
                self.request, self.start_url, self.robots,
                allow_private_urls=self.allow_private, limit=max(self.target.max_pages * 2, 50),
            )
            for err in errors:
                self._error("sitemap", err)
            items.extend(
                {"url": url, "depth": 1, "source": "sitemap", "sitemap_priority": prio} for url, prio in pages
            )
        for known in self.known_pages.values():
            if known.status == "active":
                items.append({"url": known.url, "depth": known.depth if known.depth is not None else 1, "source": "known"})
        self.storage.enqueue_urls(self.scan_id, self.target.target_id, items)

    # ---- worker loop -------------------------------------------------------------------------

    def _should_stop(self) -> bool:
        if self.stop_reason is not None:
            return True
        if time.monotonic() >= self.deadline:
            self.stop_reason = "deadline"
            return True
        return False

    async def _worker(self, page: Page, recorder: NetworkRecorder) -> None:
        while not self._should_stop():
            if self.finished_items + self.in_flight >= self.target.max_pages:
                if self.in_flight == 0 and self.storage.queue_counts(self.scan_id).get("pending", 0):
                    self.stop_reason = self.stop_reason or "page_limit"
                if self.in_flight == 0:
                    return
                await asyncio.sleep(0.2)
                continue
            item = self.storage.claim_next_url(self.scan_id)
            if item is None:
                if self.in_flight == 0:
                    return
                await asyncio.sleep(0.2)  # other tabs may still discover links
                continue
            self.in_flight += 1
            counted = True
            try:
                # Skipped URLs (robots.txt, depth limit, off-site) do not use the page budget.
                counted = await self._handle_item(page, recorder, item)
            except Exception as exc:  # never let one page kill the worker
                logger.exception("Unexpected error processing %s", item.url)
                self._error("process", f"{type(exc).__name__}: {exc}", item.url)
                self.storage.update_queue_item(
                    self.scan_id, item.url, state="failed", last_error=str(exc)[:500],
                    page_key=page_key_for(item.url),
                )
                self.storage.increment_scan(self.scan_id, pages_failed=1)
                self.results.append(PageCheckResult(page_url=item.url, status="failed", error=str(exc)[:300]))
            finally:
                self.in_flight -= 1
                if counted:
                    self.finished_items += 1

    async def _load(self, page: Page, url: str) -> None:
        response = await navigate_to_url(
            page, url, timeout_ms=self.target.timeout_ms, allow_private_urls=self.allow_private
        )
        status = response.status if response is not None else None
        if status in {404, 410}:
            raise PageGone(f"HTTP {status}")
        if status in {401, 403}:
            raise PageNotPermitted(f"HTTP {status} - not publicly accessible; not bypassed.")
        if status is not None and (status >= 500 or status == 429):
            raise TransientLoadError(f"HTTP {status}")
        if status is not None and status >= 400:
            raise PageNotPermitted(f"HTTP {status}")

    async def _handle_item(self, page: Page, recorder: NetworkRecorder, item: CrawlQueueItem) -> bool:
        """Load, scrape and compare one URL. Returns False when the URL was skipped."""
        assert self.robots is not None
        url = item.url
        is_seed = item.source == "seed"
        if self.strategy.respect_robots_txt and not self.robots.allowed(url):
            self.storage.update_queue_item(self.scan_id, url, state="skipped", outcome="robots_disallowed")
            if is_seed:
                self._fatal(f"robots.txt does not permit crawling the start URL ({self.robots.status}).")
            return False
        if self.strategy.max_depth is not None and item.depth > self.strategy.max_depth:
            self.storage.update_queue_item(self.scan_id, url, state="skipped", outcome="depth_limit")
            return False

        attempts = self.strategy.max_retries + 1
        snapshot: dict[str, Any] | None = None
        landed = url
        last_error = ""
        for attempt in range(1, attempts + 1):
            await self.limiter.wait()
            recorder.reset()
            try:
                await self._load(page, url)
                if not _same_site(urlparse(page.url).hostname or "", self.base_host):
                    self.storage.update_queue_item(self.scan_id, url, state="skipped", outcome="offsite_redirect")
                    return False
                landed = _normalize_crawl_url(page.url) or page.url
                if landed != url:
                    if self.strategy.respect_robots_txt and not self.robots.allowed(landed):
                        self.storage.update_queue_item(self.scan_id, url, state="skipped", outcome="robots_disallowed")
                        return False
                    if attempt == 1 and not self.storage.claim_landed_url(
                        self.scan_id, self.target.target_id, landed, item.depth
                    ):
                        self.storage.update_queue_item(
                            self.scan_id, url, state="done", outcome="redirect_duplicate", landed_url=landed
                        )
                        return True
                await _prepare_page(page, self.target)
                await recorder.drain()
                snapshot = await scrape_structure(
                    page, recorder, request=self.request, allow_private_urls=self.allow_private,
                    max_image_fetches=self.strategy.max_image_fetches_per_page,
                )
                break
            except PageGone as exc:
                await self._page_gone(item, str(exc))
                return True
            except (PageNotPermitted, JourneyBlockedError) as exc:
                blocked = isinstance(exc, JourneyBlockedError)
                message = "Blocked by anti-bot gate; not bypassed." if blocked else str(exc)
                self._error("load", message, url, attempt)
                self._mark_failed(item, landed, message)
                if is_seed:
                    self.blocked = blocked
                    self._fatal(f"Start page could not be loaded: {message}")
                return True
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"[:500]
                self._error("load", last_error, url, attempt)
                if attempt < attempts and not self._should_stop():
                    await asyncio.sleep(self.strategy.retry_backoff_ms / 1000.0 * (2 ** (attempt - 1)))
                    continue
        if snapshot is None:
            self._mark_failed(item, landed, last_error or "Page could not be loaded.", attempts=attempts)
            if is_seed:
                self._fatal(f"Start page failed after {attempts} attempts: {last_error}")
            return True

        # Discover more pages (unless the page asks crawlers not to follow its links).
        if not meta_robots_nofollow(snapshot.get("meta_robots") or []):
            next_depth = item.depth + 1
            if self.strategy.max_depth is None or next_depth <= self.strategy.max_depth:
                links = await _extract_same_site_links(page, self.base_host)
                allowed = [
                    link for link in links
                    if not self.strategy.respect_robots_txt or self.robots.allowed(link)
                ]
                self.storage.enqueue_urls(
                    self.scan_id, self.target.target_id,
                    [{"url": link, "depth": next_depth, "source": "link"} for link in allowed],
                )

        try:
            result = await self._process_page(page, recorder, landed, snapshot, item)
            result.attempts = attempt
        except Exception as exc:
            logger.exception("Site monitor failed to compare %s", landed)
            self._error("compare", f"{type(exc).__name__}: {exc}", landed)
            self._mark_failed(item, landed, str(exc)[:500])
            return True
        self.results.append(result)
        if landed != url:
            self.storage.update_queue_item(self.scan_id, url, state="done", outcome="redirected", landed_url=landed)
            self.storage.update_queue_item(
                self.scan_id, landed, state="done", outcome=result.status, page_key=page_key_for(landed),
                attempts=attempt,
            )
        else:
            self.storage.update_queue_item(
                self.scan_id, url, state="done", outcome=result.status, page_key=page_key_for(landed),
                attempts=attempt,
            )
        self.storage.increment_scan(
            self.scan_id,
            pages_processed=1,
            pages_changed=1 if result.status in {"changed", "added"} else 0,
        )
        return True

    def _mark_failed(self, item: CrawlQueueItem, landed: str, error: str, attempts: int = 1) -> None:
        self.storage.update_queue_item(
            self.scan_id, item.url, state="failed", last_error=error[:500],
            page_key=page_key_for(landed), attempts=attempts,
        )
        if landed != item.url:  # the claimed redirect target must not stay 'in_progress'
            self.storage.update_queue_item(
                self.scan_id, landed, state="failed", last_error=error[:500],
                page_key=page_key_for(landed), attempts=attempts,
            )
        self.storage.increment_scan(self.scan_id, pages_failed=1)
        self.results.append(PageCheckResult(page_url=item.url, status="failed", error=error[:300], attempts=attempts))

    def _fatal(self, message: str) -> None:
        self.fatal_error = message
        self.stop_reason = "fatal"

    async def _page_gone(self, item: CrawlQueueItem, reason: str) -> None:
        key = page_key_for(item.url)
        known = self.known_pages.get(key)
        if item.source == "seed":
            self._error("load", f"Start page returned {reason}", item.url)
            self.storage.update_queue_item(self.scan_id, item.url, state="failed", last_error=reason, page_key=key)
            self.storage.increment_scan(self.scan_id, pages_failed=1)
            self._fatal(f"Start page returned {reason}.")
            return
        if known is None or known.status != "active":
            self.storage.update_queue_item(self.scan_id, item.url, state="skipped", outcome="gone", last_error=reason)
            return
        self._save_removed(known, f"Page no longer exists ({reason}): {known.url}")
        self.storage.update_queue_item(self.scan_id, item.url, state="done", outcome="removed", page_key=key)

    def _save_removed(self, known: MonitorPageRecord, summary: str) -> None:
        change = SemanticChange(
            change_type="page_removed", severity="high", summary=summary,
            element_key=known.url, old_value=known.page_title, page_url=known.url,
        )
        version = self.storage.save_page_version(
            target_id=self.target.target_id, page_key=known.page_key,
            version_number=self.storage.next_page_version_number(self.target.target_id, known.page_key),
            url=known.url, page_title=known.page_title, captured_at=utc_now_iso(), check_id=self.check_id,
            status="removed", fingerprints=None, snapshot=None, changed_aspects=["page"], changes=[change],
            screenshots=[], full_page_screenshot=None, scan_id=self.scan_id, committed=False,
        )
        self.results.append(
            PageCheckResult(
                page_url=known.url, page_title=known.page_title, status="removed",
                changed_aspects=["page"], changes=[change], version_number=version.version_number,
            )
        )

    # ---- per-page processing -----------------------------------------------------------------

    def _wants_baseline_screenshot(self, priority: str) -> bool:
        if priority == "homepage":
            return self.strategy.screenshot_homepage
        if priority == "important":
            return self.strategy.screenshot_important_pages
        return False

    async def _process_page(
        self,
        page: Page,
        recorder: NetworkRecorder,
        url: str,
        snapshot: dict[str, Any],
        item: CrawlQueueItem,
    ) -> PageCheckResult:
        target_id = self.target.target_id
        key = page_key_for(url)
        title = snapshot.get("title") or None
        fingerprints = compute_page_fingerprints(snapshot)
        now = utc_now_iso()
        known = self.known_pages.get(key)
        previous = self.storage.load_page_snapshot(target_id, key) if known else None
        priority = classify_priority(
            url, start_url=self.start_url, depth=item.depth,
            sitemap_priority=item.sitemap_priority, strategy=self.strategy,
        )

        # --- No usable committed baseline: structural baseline (+ selective screenshot) -------
        if previous is None or previous.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
            schema_upgrade = previous is not None
            status = "baseline" if (self.is_first_run or schema_upgrade or known is not None) else "added"
            version_number = self.storage.next_page_version_number(target_id, key)
            version_dir = self.storage.page_dir(target_id, key) / f"v{version_number:04d}"
            shot = ShotContext(self.storage, target_id, key, version_number, self.scan_id)
            changes: list[SemanticChange] = []
            if status == "added":
                changes = [
                    SemanticChange(
                        change_type="page_added", severity="high", summary=f"New page found: {title or url}",
                        element_key=url, new_value=title, page_url=url,
                    )
                ]
            full_page: str | None = None
            screenshot_status: str | None
            if status == "added" or (not schema_upgrade and self._wants_baseline_screenshot(priority)):
                try:
                    shot_file = version_dir / "full_page.png"
                    await capture_full_page(page, shot_file, self.storage)
                    full_page = shot.register(
                        shot_file, "full_page", "new-page" if status == "added" else f"baseline:{priority}"
                    )
                    self.storage.increment_scan(self.scan_id, screenshots_taken=1)
                except Exception as exc:
                    self._error("screenshot", f"{type(exc).__name__}: {exc}", url)
            if full_page:
                screenshot_status = "captured"
            elif schema_upgrade and known is not None and known.screenshot_status == "captured":
                screenshot_status = None  # keep the page's existing screenshot evidence
            elif self.strategy.background_screenshots:
                self.storage.enqueue_screenshot_job(target_id, key, url, priority)
                self.storage.increment_scan(self.scan_id, screenshots_deferred=1)
                screenshot_status = "pending"
            else:
                screenshot_status = "structural_only"
            aspects = ["schema_upgrade"] if schema_upgrade else ([] if status == "baseline" else ["page"])
            version = self.storage.save_page_version(
                target_id=target_id, page_key=key, version_number=version_number, url=url,
                page_title=title, captured_at=now, check_id=self.check_id, status=status,
                fingerprints=fingerprints, snapshot=snapshot, changed_aspects=aspects,
                changes=changes, screenshots=[], full_page_screenshot=full_page,
                reference_screenshot=full_page, scan_id=self.scan_id, committed=False,
                screenshot_status=screenshot_status, screenshot_priority=priority, depth=item.depth,
            )
            self.storage.save_element_fingerprints(
                target_id, key, version_number, fingerprint_rows(snapshot.get("elements") or {})
            )
            return PageCheckResult(
                page_url=url, page_title=title, status=status, changed_aspects=aspects, changes=changes,
                screenshots=[], full_page_screenshot=full_page, version_number=version.version_number,
                screenshot_status=screenshot_status or (known.screenshot_status if known else None),
                screenshot_priority=priority,
            )

        assert known is not None
        # --- Compare against the committed baseline ------------------------------------------
        old_fps = compute_page_fingerprints(previous)
        aspects = old_fps.changed_aspects(fingerprints)
        if not aspects:
            await self._fill_backlog_inline(page, known)
            return PageCheckResult(
                page_url=url, page_title=title, status="unchanged",
                screenshot_status=self._current_shot_status(key, known), screenshot_priority=priority,
            )

        changes = compare_snapshots(previous, snapshot, aspects)

        # Noise check: re-read the same page after a short wait and keep only changes that persist.
        noise_filtered = 0
        if changes and self.target.confirm_noise:
            if self.target.noise_confirm_delay_ms > 0:
                await page.wait_for_timeout(self.target.noise_confirm_delay_ms)
            with suppress(Exception):
                await recorder.drain()
                confirm = await scrape_structure(
                    page, recorder, request=self.request, allow_private_urls=self.allow_private,
                    max_image_fetches=self.strategy.max_image_fetches_per_page,
                )
                confirm["api"] = snapshot.get("api") or {}  # API calls are not repeated without a reload
                confirm_fps = compute_page_fingerprints(confirm)
                confirm_changes = compare_snapshots(previous, confirm, old_fps.changed_aspects(confirm_fps))
                persistent = {_change_signature(c) for c in confirm_changes}
                kept = [c for c in changes if _change_signature(c) in persistent or c.change_type == "api_data_changed"]
                noise_filtered = len(changes) - len(kept)
                changes = kept
                snapshot, fingerprints = confirm, confirm_fps
                aspects = old_fps.changed_aspects(fingerprints)

        if not changes:
            await self._fill_backlog_inline(page, known)
            return PageCheckResult(
                page_url=url, page_title=title, status="unchanged", noise_filtered_count=noise_filtered,
                screenshot_status=self._current_shot_status(key, known), screenshot_priority=priority,
            )

        for change in changes:
            change.page_url = url

        # Changed elements are located (selector/bbox) -> screenshot just those.
        version_number = self.storage.next_page_version_number(target_id, key)
        previous_reference = (
            self.storage.latest_reference_screenshot(target_id, key)
            if known.screenshot_status == "captured"
            else None
        )
        shot = ShotContext(self.storage, target_id, key, version_number, self.scan_id)
        shots, full_page, reference = await screenshot_changes(
            page, changes, shot, self.storage.page_dir(target_id, key) / f"v{version_number:04d}",
            old_elements=previous.get("elements") or {},
            previous_reference=previous_reference,
            capture_reference=self.strategy.capture_reference_on_change,
        )
        taken = len(shots) + (1 if reference else 0)
        if taken:
            self.storage.increment_scan(self.scan_id, screenshots_taken=taken)
        visual_change = any(c.change_type not in NON_VISUAL_CHANGE_TYPES for c in changes)
        screenshot_status: str | None
        if reference:
            screenshot_status = "captured"
        elif not visual_change:
            # e.g. API data only: the page looks the same, its existing screenshot stays valid.
            screenshot_status = None
        else:
            screenshot_status = "element_only" if shots else "structural_only"
            if self.strategy.background_screenshots:
                # The new baseline has no full-page image yet: fetch one in a background batch.
                self.storage.enqueue_screenshot_job(target_id, key, url, priority)
                if not shots:
                    screenshot_status = "pending"

        # Save change history (new version folder; earlier versions stay untouched).
        version = self.storage.save_page_version(
            target_id=target_id, page_key=key, version_number=version_number, url=url,
            page_title=title, captured_at=now, check_id=self.check_id, status="changed",
            fingerprints=fingerprints, snapshot=snapshot, changed_aspects=aspects,
            changes=changes, screenshots=shots, full_page_screenshot=full_page,
            reference_screenshot=reference, scan_id=self.scan_id, committed=False,
            screenshot_status=screenshot_status, screenshot_priority=priority, depth=item.depth,
        )
        self.storage.save_element_fingerprints(
            target_id, key, version_number, fingerprint_rows(snapshot.get("elements") or {})
        )
        return PageCheckResult(
            page_url=url, page_title=title, status="changed", changed_aspects=aspects, changes=changes,
            screenshots=shots, full_page_screenshot=full_page, version_number=version.version_number,
            noise_filtered_count=noise_filtered,
            screenshot_status=screenshot_status or known.screenshot_status,
            screenshot_priority=priority,
        )

    def _current_shot_status(self, key: str, known: MonitorPageRecord) -> str:
        page = self.storage.get_page(self.target.target_id, key)
        return page.screenshot_status if page else known.screenshot_status

    async def _fill_backlog_inline(self, page: Page, known: MonitorPageRecord) -> None:
        """Unchanged page still missing its baseline screenshot: take it now (page is loaded)."""
        if (
            self.inline_budget <= 0
            or not self.strategy.background_screenshots
            or known.screenshot_status not in {"pending", "failed", "element_only"}
            or known.baseline_version is None
        ):
            return
        self.inline_budget -= 1
        await _attach_baseline_screenshot(
            page, self.storage, self.target.target_id, known, scan_id=self.scan_id, reason="backlog:inline"
        )
        self.storage.increment_scan(self.scan_id, screenshots_taken=1)

    # ---- finish ------------------------------------------------------------------------------

    def _finalize(self) -> None:
        counts = self.storage.queue_counts(self.scan_id)
        pending = counts.get("pending", 0) + counts.get("in_progress", 0)
        done, failed = counts.get("done", 0), counts.get("failed", 0)
        discovered = sum(counts.values())
        self.storage.update_scan(self.scan_id, pages_discovered=discovered)

        if self.fatal_error is not None:
            self.storage.update_scan(
                self.scan_id, status="failed", finished_at=utc_now_iso(), error=self.fatal_error,
            )
            return
        if self.stop_reason == "deadline" and pending:
            self.storage.release_in_progress(self.scan_id)
            self.storage.update_scan(
                self.scan_id, status="interrupted",
                error=f"Time budget of {self.strategy.max_scan_minutes:g} min reached with {pending} pages "
                      "left; baseline NOT updated. The scan resumes on the next run.",
            )
            return
        attempted = done + failed
        if attempted and failed / attempted > self.strategy.max_failed_page_ratio:
            self.storage.update_scan(
                self.scan_id, status="failed", finished_at=utc_now_iso(),
                error=f"{failed}/{attempted} pages failed (limit {self.strategy.max_failed_page_ratio:.0%}); "
                      "baseline NOT updated.",
            )
            return

        crawl_complete = pending == 0
        if crawl_complete and not self.is_first_run:
            # Known pages this complete crawl never reached are no longer part of the site.
            seen = self.storage.scan_seen_page_keys(self.scan_id)
            for key, known in self.known_pages.items():
                if known.status == "active" and key not in seen:
                    self._save_removed(known, f"Page no longer reachable on the site: {known.url}")
        status = "completed_with_errors" if failed else "completed"
        note = None if crawl_complete else (
            f"Page limit ({self.target.max_pages}) reached with {pending} URLs not visited."
        )
        self.storage.update_scan(self.scan_id, crawl_complete=crawl_complete, error=note)
        self.storage.commit_scan(self.scan_id, status=status)

    def mark_interrupted(self, reason: str) -> None:
        if self.scan is None:
            return
        current = self.storage.get_scan(self.scan_id)
        if current is not None and current.status == "running":
            self.storage.release_in_progress(self.scan_id)
            self.storage.update_scan(self.scan_id, status="interrupted", error=reason)

    async def run(self) -> ScanRunResult:
        self._open_scan()
        try:
            async with BrowserSession(
                headless=self.settings.default_headless,
                viewport_width=self.target.viewport_width,
                viewport_height=self.target.viewport_height,
                allow_private_urls=self.allow_private,
            ) as session:
                assert session.page is not None and session.context is not None
                self.request = session.context.request
                self.robots = await load_robots(
                    self.request, self.start_url, user_agent=self.settings.robots_user_agent,
                    allow_private_urls=self.allow_private, enabled=self.strategy.respect_robots_txt,
                )
                if self.robots.crawl_delay_s:
                    self.limiter.min_interval_s = max(self.limiter.min_interval_s, self.robots.crawl_delay_s)
                await self._seed()
                tabs = [session.page] + [
                    await session.new_page() for _ in range(self.strategy.crawl_concurrency - 1)
                ]
                workers = []
                for tab in tabs:
                    recorder = NetworkRecorder(self.image_cache)
                    tab.on("response", recorder.handle)
                    workers.append(self._worker(tab, recorder))
                await asyncio.gather(*workers)
                self._finalize()
        except asyncio.CancelledError:
            self.mark_interrupted("Scan cancelled (time limit or shutdown); baseline NOT updated.")
            raise
        except Exception as exc:
            logger.exception("Site scan crashed for %s", self.target.url)
            self._error("scan", f"{type(exc).__name__}: {exc}")
            current = self.storage.get_scan(self.scan_id)
            if current is not None and current.status == "running":
                self.storage.update_scan(
                    self.scan_id, status="failed", finished_at=utc_now_iso(),
                    error=f"{type(exc).__name__}: {exc}"[:500],
                )
            self.fatal_error = self.fatal_error or f"{type(exc).__name__}: {exc}"
        scan = self.storage.get_scan(self.scan_id)
        assert scan is not None
        return ScanRunResult(
            scan=scan, results=self.results, is_first_run=self.is_first_run,
            blocked=self.blocked, error=self.fatal_error, resumed=self.resumed,
        )


# ------------------------------------------------------------------------------------------------
# Background screenshot batches
# ------------------------------------------------------------------------------------------------


async def _attach_baseline_screenshot(
    page: Page,
    storage: MonitorStorage,
    target_id: str,
    known: MonitorPageRecord,
    *,
    scan_id: str | None,
    reason: str,
) -> str | None:
    """Capture the full page and attach it to the page's committed baseline version."""
    assert known.baseline_version is not None
    out = storage.page_dir(target_id, known.page_key) / f"v{known.baseline_version:04d}" / "baseline_full_page.png"
    try:
        await capture_full_page(page, out, storage)
    except Exception as exc:
        storage.record_error(
            target_id, stage="screenshot", error=f"{type(exc).__name__}: {exc}", scan_id=scan_id,
            page_url=known.url,
        )
        return None
    rel = storage.record_screenshot(
        target_id, known.page_key, out, "reference",
        version_number=known.baseline_version, scan_id=scan_id, reason=reason,
    )
    storage.attach_reference_screenshot(target_id, known.page_key, rel)
    storage.finish_screenshot_job(target_id, known.page_key, "done", attempted=True)
    return rel


async def _process_screenshot_backlog(
    target: MonitorTarget,
    settings: MonitorSettings,
    storage: MonitorStorage,
    limit: int | None,
) -> dict[str, Any]:
    strategy = target.strategy
    stats: dict[str, Any] = {"claimed": 0, "captured": 0, "deferred": 0, "failed": 0, "retry": 0}
    if not strategy.background_screenshots:
        stats["skipped"] = "background screenshots disabled for this target"
        return stats
    storage.reset_stale_screenshot_jobs(target.target_id)
    budget = strategy.screenshot_max_per_run if limit is None else limit
    if budget <= 0:
        return stats
    allow_private = _allow_private(target, settings)
    start_url = _normalize_crawl_url(target.url) or target.url
    limiter = RateLimiter(strategy.request_delay_ms / 1000.0)
    image_cache: dict[str, str] = {}

    async with BrowserSession(
        headless=settings.default_headless,
        viewport_width=target.viewport_width,
        viewport_height=target.viewport_height,
        allow_private_urls=allow_private,
    ) as session:
        assert session.page is not None and session.context is not None
        request = session.context.request
        robots = await load_robots(
            request, start_url, user_agent=settings.robots_user_agent,
            allow_private_urls=allow_private, enabled=strategy.respect_robots_txt,
        )
        if robots.crawl_delay_s:
            limiter.min_interval_s = max(limiter.min_interval_s, robots.crawl_delay_s)
        tabs = [session.page] + [await session.new_page() for _ in range(strategy.crawl_concurrency - 1)]
        recorders = []
        for tab in tabs:
            recorder = NetworkRecorder(image_cache)
            tab.on("response", recorder.handle)
            recorders.append(recorder)

        async def _one(tab: Page, recorder: NetworkRecorder, job: Any) -> None:
            known = storage.get_page(target.target_id, job.page_key)
            baseline = storage.load_page_snapshot(target.target_id, job.page_key)
            if known is None or baseline is None or known.baseline_version is None:
                storage.finish_screenshot_job(target.target_id, job.page_key, "deferred",
                                              error="No committed baseline yet.", attempted=False)
                stats["deferred"] += 1
                return
            if strategy.respect_robots_txt and not robots.allowed(known.url):
                storage.finish_screenshot_job(target.target_id, job.page_key, "failed", error="robots.txt disallows")
                storage.set_page_screenshot_status(target.target_id, job.page_key, "failed")
                stats["failed"] += 1
                return
            try:
                await limiter.wait()
                recorder.reset()
                response = await navigate_to_url(
                    tab, known.url, timeout_ms=target.timeout_ms, allow_private_urls=allow_private
                )
                if response is not None and response.status >= 400:
                    raise TransientLoadError(f"HTTP {response.status}")
                await _prepare_page(tab, target)
                await recorder.drain()
                live = await scrape_structure(
                    tab, recorder, request=request, allow_private_urls=allow_private,
                    max_image_fetches=strategy.max_image_fetches_per_page,
                )
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"[:500]
                storage.record_error(target.target_id, stage="screenshot", error=message,
                                     page_url=known.url, attempt=job.attempts + 1)
                if job.attempts + 1 > strategy.max_retries:
                    storage.finish_screenshot_job(target.target_id, job.page_key, "failed", error=message)
                    storage.set_page_screenshot_status(target.target_id, job.page_key, "failed")
                    stats["failed"] += 1
                else:
                    storage.finish_screenshot_job(target.target_id, job.page_key, "pending", error=message)
                    stats["retry"] += 1
                return
            # Visual evidence must belong to the baseline it is attached to: only capture when the
            # live page still matches that baseline structurally. Otherwise leave it to the next
            # monitoring scan, which will record the change (and screenshot it).
            differing = [
                a for a in compute_page_fingerprints(baseline).changed_aspects(compute_page_fingerprints(live))
                if a in VISUAL_ASPECTS
            ]
            if differing:
                storage.finish_screenshot_job(
                    target.target_id, job.page_key, "deferred",
                    error=f"Page changed since its baseline ({', '.join(differing)}); "
                          "the next monitoring scan will record the change.",
                )
                stats["deferred"] += 1
                return
            rel = await _attach_baseline_screenshot(
                tab, storage, target.target_id, known, scan_id=None, reason="background-batch"
            )
            if rel is None:
                storage.finish_screenshot_job(target.target_id, job.page_key, "pending", error="capture failed")
                stats["retry"] += 1
            else:
                stats["captured"] += 1

        remaining = budget
        while remaining > 0:
            batch = storage.claim_screenshot_jobs(target.target_id, min(strategy.screenshot_batch_size, remaining))
            if not batch:
                break
            remaining -= len(batch)
            stats["claimed"] += len(batch)
            queue: asyncio.Queue[Any] = asyncio.Queue()
            for job in batch:
                queue.put_nowait(job)

            async def _drain(tab: Page, recorder: NetworkRecorder) -> None:
                while not queue.empty():
                    job = queue.get_nowait()
                    try:
                        await _one(tab, recorder, job)
                    except Exception as exc:  # keep the batch going
                        logger.exception("Background screenshot failed for %s", job.url)
                        storage.finish_screenshot_job(target.target_id, job.page_key, "pending", error=str(exc)[:500])
                        stats["retry"] += 1

            await asyncio.gather(*(_drain(tab, rec) for tab, rec in zip(tabs, recorders)))
    stats["coverage"] = storage.screenshot_coverage(target.target_id)
    return stats


# ------------------------------------------------------------------------------------------------
# Entry points
# ------------------------------------------------------------------------------------------------

T = TypeVar("T")


def run_in_proactor(factory: Callable[[], Awaitable[T]]) -> T:
    """Run a coroutine in a fresh Windows ProactorEventLoop (Playwright needs subprocess support).

    Uses asyncio.Runner, which accepts loop_factory on Python 3.11 (asyncio.run only does on 3.12+).
    """
    with asyncio.Runner(loop_factory=asyncio.ProactorEventLoop) as runner:  # type: ignore[attr-defined]
        return runner.run(factory())


async def _in_playwright_loop(factory: Callable[[], Awaitable[T]]) -> T:
    running_loop = asyncio.get_running_loop()
    if sys.platform == "win32" and not isinstance(running_loop, asyncio.ProactorEventLoop):  # type: ignore[attr-defined]
        return await asyncio.to_thread(run_in_proactor, factory)
    return await factory()


async def _scan_with_hard_timeout(scanner: SiteScanner) -> ScanRunResult:
    hard_timeout = scanner.strategy.max_scan_minutes * 60.0 + HARD_TIMEOUT_GRACE_S
    try:
        return await asyncio.wait_for(scanner.run(), timeout=hard_timeout)
    except (TimeoutError, asyncio.TimeoutError):
        scanner.mark_interrupted("Hard time limit reached; baseline NOT updated. The scan resumes next run.")
        scan = scanner.storage.get_scan(scanner.scan_id)
        assert scan is not None
        return ScanRunResult(scan=scan, results=scanner.results, is_first_run=scanner.is_first_run,
                             error="Hard time limit reached.", resumed=scanner.resumed)


def _summarize(
    target: MonitorTarget,
    check_id: str,
    checked_at: str,
    started: float,
    run: ScanRunResult,
    storage: MonitorStorage,
) -> MonitorCheckRecord:
    results = run.results
    scan = run.scan
    promoted = scan.baseline_promoted
    ok_pages = [r for r in results if r.status != "failed"]
    changed = [r for r in results if r.status in {"changed", "added", "removed"}]
    all_changes = [c for r in results for c in r.changes]
    classifications: list[str] = []
    for c in all_changes:
        if c.change_type not in classifications:
            classifications.append(c.change_type)

    error_details: str | None = None
    if run.blocked:
        status = "blocked"
        error_details = run.error
    elif not promoted:
        status = "failed"
        error_details = (
            f"Scan {scan.status}: {scan.error or run.error or 'not completed'} "
            f"({scan.pages_processed} pages processed, {scan.pages_failed} failed). "
            "The previous baseline was kept unchanged."
        )
    elif run.is_first_run:
        status = "baseline_saved"
    elif changed:
        status = "changed"
    else:
        status = "unchanged"

    baseline_version = target.latest_version or None
    new_version = (
        storage.bump_target_version(target.target_id)
        if promoted and status in {"baseline_saved", "changed"}
        else None
    )
    start = next((r for r in results if r.status != "failed"), results[0] if results else None)
    return MonitorCheckRecord(
        check_id=check_id,
        target_id=target.target_id,
        checked_at=checked_at,
        duration_seconds=round(time.perf_counter() - started, 3),
        status=status,  # type: ignore[arg-type]
        baseline_version_number=baseline_version,
        new_version_number=new_version,
        url=target.url,
        final_url=start.page_url if start else None,
        page_title=start.page_title if start else None,
        tier1_decision="baseline" if run.is_first_run else ("both" if changed else "no_change"),
        change_classifications=classifications,
        semantic_changes=all_changes[:300],
        noise_filtered_count=sum(r.noise_filtered_count for r in results),
        error_details=error_details,
        mode="site",
        pages_crawled=len(ok_pages),
        # Changed/failed pages first, so a large site's record keeps what matters.
        page_results=sorted(results, key=lambda r: r.status == "unchanged")[:2000],
        scan_id=scan.scan_id,
        scan_status=scan.status,
        baseline_promoted=promoted,
        pages_discovered=scan.pages_discovered,
        pages_failed=scan.pages_failed,
        screenshots_taken=scan.screenshots_taken,
        screenshots_deferred=scan.screenshots_deferred,
    )


async def run_site_check(
    target: MonitorTarget, settings: MonitorSettings, storage: MonitorStorage
) -> MonitorCheckRecord:
    """Run (or resume) one whole-site scan and return the summarized check record (not persisted)."""
    check_id = str(uuid.uuid4())
    checked_at = utc_now_iso()
    started = time.perf_counter()
    scanner = SiteScanner(target, settings, storage, check_id)
    run = await _in_playwright_loop(lambda: _scan_with_hard_timeout(scanner))
    return _summarize(target, check_id, checked_at, started, run, storage)


async def process_screenshot_backlog(
    target: MonitorTarget,
    settings: MonitorSettings,
    storage: MonitorStorage,
    *,
    limit: int | None = None,
) -> dict[str, Any]:
    """Capture queued baseline screenshots in batches (for pages saved structure-only)."""
    return await _in_playwright_loop(lambda: _process_screenshot_backlog(target, settings, storage, limit))
