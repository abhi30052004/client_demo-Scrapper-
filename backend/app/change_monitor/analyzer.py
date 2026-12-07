"""Fingerprinting, semantic DOM diffing, SSIM/OpenCV visual diffing, selective OCR, and noise confirmation."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from difflib import SequenceMatcher
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import cv2
import numpy as np
from skimage.metrics import structural_similarity

from .storage import (
    ChangedRegion,
    FingerprintSet,
    MonitorSettings,
    SemanticChange,
    Tier1Decision,
)

VOLATILE_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "gclid",
        "fbclid",
        "msclkid",
        "sessionid",
        "session_id",
        "sid",
        "token",
        "csrf",
        "csrftoken",
        "nonce",
        "_t",
        "cb",
        "cachebuster",
        "timestamp",
        "ts",
    }
)

VOLATILE_ID_RE = re.compile(
    r"^(?::r[0-9a-z]+:|react-aria-\d+|ember\d+|ng-tns-c\d+-\d+|"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|"
    r"[0-9a-f]{16,}|\d{6,})$",
    re.IGNORECASE,
)

PRICE_TOKEN_RE = re.compile(
    r"(?:£|\$|€|₹)\s?\d[\d,]*(?:\.\d{1,2})?(?:\s?(?:/\s?mo|per\s+month|p/m|one[- ]off|upfront))?|"
    r"\b\d[\d,]*(?:\.\d{1,2})?\s?(?:GBP|USD|EUR|INR)\b",
    re.IGNORECASE,
)

PROMO_HINT_RE = re.compile(
    r"\b(?:save\s+[£$€₹]?\d+|off|discount|deal|offer|promo|promotion|free\s+delivery|"
    r"unlimited|cashback|sale|limited\s+time)\b",
    re.IGNORECASE,
)

TIMESTAMP_TEXT_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
RELATIVE_TIME_RE = re.compile(
    r"\b(?:updated|refreshed|checked|synced)\s+(?:just\s+now|\d+\s+(?:sec(?:ond)?|min(?:ute)?|hour|hr)s?\s+ago)\b",
    re.IGNORECASE,
)
UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
LONG_HEX_RE = re.compile(r"\b[0-9a-f]{24,}\b", re.IGNORECASE)
SESSION_KV_RE = re.compile(
    r"\b(?:session(?:_?id)?|csrf(?:_?token)?|nonce|request_?id)\s*[:=]\s*[A-Za-z0-9._-]{6,}\b",
    re.IGNORECASE,
)

IGNORED_TAGS: frozenset[str] = frozenset({"script", "style", "noscript", "template"})
SECTION_TAGS: frozenset[str] = frozenset(
    {"header", "nav", "main", "section", "article", "aside", "footer"}
)
HEADING_TAGS: frozenset[str] = frozenset({"h1", "h2", "h3", "h4"})
CARD_HINT_RE = re.compile(
    r"(?:product|card|item|deal|plan|offer|tile|listing|sku|handset)",
    re.IGNORECASE,
)

OcrCallable = Callable[[np.ndarray], tuple[str | None, str]]
_CACHED_RAPID_OCR: Any | None = None
_RAPID_OCR_INIT_FAILED = False


def normalize_url(raw_url: str | None) -> str | None:
    """Normalize a URL by stripping volatile tracking/session parameters and fragments."""
    if not raw_url:
        return None
    cleaned = raw_url.strip()
    if not cleaned or cleaned.startswith(("javascript:", "data:", "mailto:", "tel:")):
        return None
    parsed = urlparse(cleaned)
    filtered_qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in VOLATILE_QUERY_PARAMS and not k.lower().startswith("utm_")
    ]
    normalized_path = parsed.path.rstrip("/") or "/" if parsed.netloc else parsed.path
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            normalized_path,
            "",
            urlencode(sorted(filtered_qs)),
            "",
        )
    )


def normalize_text(raw_text: str | None) -> str:
    """Normalize whitespace and volatile tokens while preserving prices, promos, and product data."""
    if not raw_text:
        return ""
    text = raw_text.replace("\xa0", " ")
    text = TIMESTAMP_TEXT_RE.sub("<TIMESTAMP>", text)
    text = RELATIVE_TIME_RE.sub("<RELATIVE_TIME>", text)
    text = UUID_RE.sub("<UUID>", text)
    text = SESSION_KV_RE.sub("<SESSION_TOKEN>", text)
    text = LONG_HEX_RE.sub("<HEX_TOKEN>", text)
    return " ".join(text.split())


def extract_prices(text: str) -> list[str]:
    """Extract normalized price tokens from text."""
    return [" ".join(match.group(0).split()) for match in PRICE_TOKEN_RE.finditer(text)]


def is_volatile_id(raw_id: str | None) -> bool:
    """Return True if an HTML id appears dynamically generated or session-specific."""
    if not raw_id:
        return True
    cleaned = raw_id.strip()
    if not cleaned:
        return True
    return bool(VOLATILE_ID_RE.match(cleaned))


class _SemanticHTMLParser(HTMLParser):
    """Lightweight stdlib HTML parser extracting normalized text, structure, sections, and items."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._svg_depth = 0
        self._stack: list[dict[str, Any]] = []
        self._context_stack: list[str] = []
        self.structure_tokens: list[str] = []
        self.text_blocks: list[str] = []
        self.sections: list[dict[str, Any]] = []
        self.items: list[dict[str, Any]] = []
        self._item_seq = 0
        self._section_seq = 0

    def _current_context(self) -> str:
        return " > ".join(self._context_stack[-3:]) if self._context_stack else "root"

    @staticmethod
    def _extract_stable_id(attrs: dict[str, str]) -> str | None:
        for attr in ("data-testid", "data-product-id", "data-sku", "data-item-id", "id", "name"):
            val = attrs.get(attr)
            if val and not is_volatile_id(val):
                return val.strip()
        return None

    @staticmethod
    def _classify_role(tag: str, attrs: dict[str, str]) -> str | None:
        explicit_role = (attrs.get("role") or "").strip().lower()
        classes = attrs.get("class") or ""
        if tag == "button" or explicit_role == "button":
            return "button"
        if tag == "a" and attrs.get("href"):
            return "link"
        if tag in HEADING_TAGS or explicit_role == "heading":
            return "heading"
        if tag == "img":
            return "image"
        if tag == "canvas":
            return "canvas"
        if CARD_HINT_RE.search(classes) or attrs.get("data-product-id") or attrs.get("data-sku"):
            return "product_card"
        if tag == "li" and CARD_HINT_RE.search(classes):
            return "product_card"
        if "price" in classes.lower() or "price" in (attrs.get("data-testid") or "").lower():
            return "price"
        if tag in {"p", "li"}:
            return "item"
        return None

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in IGNORED_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if tag == "svg":
            self._svg_depth += 1
            return
        if self._svg_depth > 0:
            return

        attrs = {k.lower(): (v or "") for k, v in attrs_list}
        role_attr = (attrs.get("role") or "").strip().lower()
        stable_id = self._extract_stable_id(attrs)
        aria_label = normalize_text(attrs.get("aria-label"))

        struct_part = tag
        if role_attr:
            struct_part += f"[role={role_attr}]"
        if stable_id:
            struct_part += f"#{stable_id}"
        self.structure_tokens.append(f"<{struct_part}>")

        item_role = self._classify_role(tag, attrs)
        pushed_context = False
        if tag in SECTION_TAGS or role_attr in {"region", "navigation", "main", "banner"}:
            ctx_label = aria_label or stable_id or role_attr or tag
            self._context_stack.append(ctx_label)
            pushed_context = True
            self._section_seq += 1
            self.sections.append(
                {
                    "section_key": stable_id or f"{tag}:{ctx_label}:{self._section_seq}",
                    "tag": tag,
                    "label": ctx_label,
                    "order_index": self._section_seq,
                }
            )
        elif item_role == "product_card" and (stable_id or aria_label):
            self._context_stack.append(stable_id or aria_label)
            pushed_context = True

        capture_item = item_role is not None
        node: dict[str, Any] = {
            "tag": tag,
            "attrs": attrs,
            "pushed_context": pushed_context,
            "capture_item": capture_item,
            "role": item_role,
            "stable_id": stable_id,
            "text_parts": [],
            "child_links": [],
            "child_images": [],
        }
        if aria_label:
            node["text_parts"].append(aria_label)
        if tag == "img":
            alt = normalize_text(attrs.get("alt"))
            if alt:
                node["text_parts"].append(alt)

        href = normalize_url(attrs.get("href"))
        src = normalize_url(attrs.get("src") or attrs.get("data-src"))
        for ancestor in reversed(self._stack):
            if href and href not in ancestor["child_links"]:
                ancestor["child_links"].append(href)
            if src and src not in ancestor["child_images"]:
                ancestor["child_images"].append(src)

        self._stack.append(node)

        if tag in {"img", "canvas"}:
            self._finalize_top_node(is_void=True)

    def handle_startendtag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs_list)
        if tag.lower() not in {"img", "canvas", *IGNORED_TAGS, "svg"}:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or self._svg_depth > 0:
            return
        cleaned = normalize_text(data)
        if not cleaned:
            return
        self.text_blocks.append(cleaned)
        for node in self._stack:
            node["text_parts"].append(cleaned)

    def _finalize_top_node(self, *, is_void: bool = False) -> None:
        if not self._stack:
            return
        node = self._stack.pop()
        tag = node["tag"]
        if not is_void:
            self.structure_tokens.append(f"</{tag}>")

        text = normalize_text(" ".join(node["text_parts"]))
        if tag in HEADING_TAGS and text and self._context_stack:
            self._context_stack[-1] = text[:60]

        if node["capture_item"]:
            attrs = node["attrs"]
            role = node["role"]
            href = normalize_url(attrs.get("href")) or (
                node["child_links"][0] if node["child_links"] else None
            )
            src = normalize_url(attrs.get("src") or attrs.get("data-src")) or (
                node["child_images"][0] if node["child_images"] else None
            )
            prices = extract_prices(text)
            if text or src or href or node["stable_id"] or role == "canvas":
                self._item_seq += 1
                self.items.append(
                    {
                        "order_index": self._item_seq,
                        "tag": tag,
                        "role": role,
                        "stable_id": node["stable_id"],
                        "product_url": href,
                        "image_url": src,
                        "normalized_text": text[:600],
                        "prices": prices,
                        "parent_context": self._current_context(),
                        "bbox": None,
                    }
                )

        if node["pushed_context"] and self._context_stack:
            self._context_stack.pop()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in IGNORED_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if tag == "svg":
            self._svg_depth = max(0, self._svg_depth - 1)
            return
        if self._svg_depth > 0:
            return
        if tag in {"img", "canvas"}:
            return
        while self._stack:
            top_tag = self._stack[-1]["tag"]
            self._finalize_top_node()
            if top_tag == tag:
                break


def extract_dom_snapshot(
    html: str,
    *,
    url: str = "",
    page_title: str = "",
    live_elements: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Parse HTML into a normalized DOM snapshot with optional live bounding-box metadata."""
    parser = _SemanticHTMLParser()
    parser.feed(html or "")
    parser.close()

    visual_elements: list[dict[str, Any]] = []
    if live_elements:
        id_bbox_map: dict[str, list[int]] = {}
        url_bbox_map: dict[str, list[int]] = {}
        text_bbox_map: dict[tuple[str, str], list[int]] = {}
        for el in live_elements:
            bbox = el.get("bbox")
            if not (isinstance(bbox, list) and len(bbox) == 4):
                continue
            tag = str(el.get("tag") or "").lower()
            el_type = str(el.get("kind") or tag)
            if el_type in {"img", "canvas", "svg", "image"}:
                visual_elements.append(
                    {
                        "kind": "canvas" if el_type == "canvas" else "image",
                        "bbox": [int(v) for v in bbox],
                        "src": normalize_url(el.get("src")),
                        "alt": normalize_text(el.get("alt")),
                    }
                )
            sid = el.get("stable_id")
            if isinstance(sid, str) and sid:
                id_bbox_map[sid] = [int(v) for v in bbox]
            href = normalize_url(el.get("href"))
            if href:
                url_bbox_map[href] = [int(v) for v in bbox]
            norm_txt = normalize_text(el.get("text"))
            if norm_txt:
                text_bbox_map[(tag, norm_txt[:120])] = [int(v) for v in bbox]

        for item in parser.items:
            if item.get("stable_id") and item["stable_id"] in id_bbox_map:
                item["bbox"] = id_bbox_map[item["stable_id"]]
            elif item.get("product_url") and item["product_url"] in url_bbox_map:
                item["bbox"] = url_bbox_map[item["product_url"]]
            elif item.get("image_url") and item["image_url"] in url_bbox_map:
                item["bbox"] = url_bbox_map[item["image_url"]]
            elif item.get("normalized_text"):
                key = (item["tag"], item["normalized_text"][:120])
                if key in text_bbox_map:
                    item["bbox"] = text_bbox_map[key]

    return {
        "url": normalize_url(url) or url,
        "page_title": normalize_text(page_title),
        "text_blocks": parser.text_blocks,
        "structure_tokens": parser.structure_tokens,
        "sections": parser.sections,
        "items": parser.items,
        "visual_elements": visual_elements,
    }


def compute_dom_fingerprints(snapshot: dict[str, Any]) -> tuple[str, str]:
    """Compute separate SHA-256 fingerprints for normalized DOM content and DOM structure."""
    content_repr = {
        "page_title": snapshot.get("page_title", ""),
        "text_blocks": snapshot.get("text_blocks", []),
        "items": [
            {
                "role": item.get("role"),
                "stable_id": item.get("stable_id"),
                "product_url": item.get("product_url"),
                "image_url": item.get("image_url"),
                "normalized_text": item.get("normalized_text"),
                "prices": item.get("prices"),
                "parent_context": item.get("parent_context"),
            }
            for item in snapshot.get("items", [])
        ],
    }
    structure_repr = {
        "structure_tokens": snapshot.get("structure_tokens", []),
        "sections": [
            {"tag": sec.get("tag"), "label": sec.get("label")}
            for sec in snapshot.get("sections", [])
        ],
    }
    content_hash = hashlib.sha256(
        repr(content_repr).encode("utf-8")
    ).hexdigest()
    structure_hash = hashlib.sha256(
        repr(structure_repr).encode("utf-8")
    ).hexdigest()
    return content_hash, structure_hash


def compute_phash(screenshot_bytes: bytes) -> str:
    """Compute a 64-bit DCT perceptual hash (pHash) hex string from PNG bytes."""
    arr = np.frombuffer(screenshot_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise ValueError("Could not decode screenshot bytes for pHash computation.")
    resized = cv2.resize(img, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    dct = cv2.dct(resized)
    low_freq = dct[:8, :8].flatten()
    ac_median = float(np.median(low_freq[1:]))
    bits = "".join("1" if val > ac_median else "0" for val in low_freq)
    return f"{int(bits, 2):016x}"


def phash_distance(hash_a: str, hash_b: str) -> int:
    """Return Hamming distance between two 16-char hex pHashes."""
    return (int(hash_a, 16) ^ int(hash_b, 16)).bit_count()


def compute_fingerprints(snapshot: dict[str, Any], screenshot_bytes: bytes) -> FingerprintSet:
    """Compute all three independent Tier 1 fingerprints."""
    content_hash, structure_hash = compute_dom_fingerprints(snapshot)
    return FingerprintSet(
        dom_content_hash=content_hash,
        dom_structure_hash=structure_hash,
        screenshot_phash=compute_phash(screenshot_bytes),
    )


def classify_tier1(
    baseline: FingerprintSet,
    current: FingerprintSet,
    *,
    phash_threshold: int = 2,
) -> Tier1Decision:
    """Apply Tier 1 filtering rules across DOM and visual fingerprints."""
    dom_changed = (
        baseline.dom_content_hash != current.dom_content_hash
        or baseline.dom_structure_hash != current.dom_structure_hash
    )
    visual_changed = (
        phash_distance(baseline.screenshot_phash, current.screenshot_phash) > phash_threshold
    )
    if not dom_changed and not visual_changed:
        return "no_change"
    if dom_changed and not visual_changed:
        return "dom_only"
    if not dom_changed and visual_changed:
        return "visual_only"
    return "both"


def _similarity(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _match_score(old_item: dict[str, Any], new_item: dict[str, Any]) -> float:
    """Score candidate semantic match using stable IDs, URLs, roles, text, context, and weak position."""
    old_sid = old_item.get("stable_id")
    new_sid = new_item.get("stable_id")
    if old_sid and new_sid and old_sid != new_sid:
        return -1.0

    old_url = old_item.get("product_url")
    new_url = new_item.get("product_url")
    if old_url and new_url and old_url != new_url:
        return -1.0

    score = 0.0
    if old_sid and old_sid == new_sid:
        score += 100.0
    if old_url and old_url == new_url:
        score += 65.0
    if old_item.get("image_url") and old_item["image_url"] == new_item.get("image_url"):
        score += 45.0

    same_role = old_item.get("role") == new_item.get("role")
    if same_role:
        score += 15.0

    ctx_sim = _similarity(
        str(old_item.get("parent_context") or ""),
        str(new_item.get("parent_context") or ""),
    )
    score += ctx_sim * 20.0

    text_sim = _similarity(
        str(old_item.get("normalized_text") or ""),
        str(new_item.get("normalized_text") or ""),
    )
    score += text_sim * 35.0

    # Position is supporting evidence only (max +5), never enough to force a match alone.
    pos_diff = abs(int(old_item.get("order_index", 0)) - int(new_item.get("order_index", 0)))
    score += max(0.0, 5.0 - float(pos_diff))

    # Avoid cross-matching unrelated roles when no ID/URL links them.
    if not same_role and not (
        old_item.get("stable_id") == new_item.get("stable_id") and old_item.get("stable_id")
    ):
        score -= 25.0
    return score


def _item_key(item: dict[str, Any]) -> str:
    return (
        item.get("stable_id")
        or item.get("product_url")
        or item.get("image_url")
        or f"{item.get('role')}:{str(item.get('normalized_text') or '')[:40]}"
    )


def analyze_semantic_dom_diff(
    baseline_snapshot: dict[str, Any],
    current_snapshot: dict[str, Any],
) -> list[SemanticChange]:
    """Detect semantic item, price, button/link, section, layout, and content changes."""
    changes: list[SemanticChange] = []

    old_sections = baseline_snapshot.get("sections", [])
    new_sections = current_snapshot.get("sections", [])
    old_sec_sigs = {(s.get("tag"), s.get("label")) for s in old_sections}
    new_sec_sigs = {(s.get("tag"), s.get("label")) for s in new_sections}
    for tag, label in sorted(new_sec_sigs - old_sec_sigs):
        changes.append(
            SemanticChange(
                change_type="section_added_or_removed",
                severity="medium",
                summary=f"Section added: {label} ({tag})",
                element_key=f"{tag}:{label}",
                new_value=label,
            )
        )
    for tag, label in sorted(old_sec_sigs - new_sec_sigs):
        changes.append(
            SemanticChange(
                change_type="section_added_or_removed",
                severity="medium",
                summary=f"Section removed: {label} ({tag})",
                element_key=f"{tag}:{label}",
                old_value=label,
            )
        )

    old_items: list[dict[str, Any]] = baseline_snapshot.get("items", [])
    new_items: list[dict[str, Any]] = current_snapshot.get("items", [])

    candidates: list[tuple[float, int, int]] = []
    for oi, old_item in enumerate(old_items):
        for ni, new_item in enumerate(new_items):
            score = _match_score(old_item, new_item)
            if score >= 45.0:
                candidates.append((score, oi, ni))
    candidates.sort(key=lambda entry: entry[0], reverse=True)

    matched_old: set[int] = set()
    matched_new: set[int] = set()
    matched_pairs: list[tuple[int, int]] = []
    for _, oi, ni in candidates:
        if oi in matched_old or ni in matched_new:
            continue
        matched_old.add(oi)
        matched_new.add(ni)
        matched_pairs.append((oi, ni))

    # Check reordering among matched pairs.
    matched_pairs_sorted = sorted(matched_pairs, key=lambda pair: pair[0])
    new_order = [pair[1] for pair in matched_pairs_sorted]
    if new_order != sorted(new_order):
        changes.append(
            SemanticChange(
                change_type="layout_or_ordering_changed",
                severity="medium",
                summary="Matched elements or sections were reordered.",
            )
        )
    elif baseline_snapshot.get("structure_tokens") != current_snapshot.get("structure_tokens"):
        changes.append(
            SemanticChange(
                change_type="layout_or_ordering_changed",
                severity="low",
                summary="DOM structural layout changed.",
            )
        )

    for oi, ni in matched_pairs_sorted:
        old_item = old_items[oi]
        new_item = new_items[ni]
        role = str(new_item.get("role") or old_item.get("role") or "item")
        key = _item_key(new_item)
        coords = new_item.get("bbox") or old_item.get("bbox")
        ctx = new_item.get("parent_context") or old_item.get("parent_context")

        old_prices = old_item.get("prices") or []
        new_prices = new_item.get("prices") or []
        if old_prices != new_prices and (old_prices or new_prices):
            changes.append(
                SemanticChange(
                    change_type="price_changed",
                    severity="high",
                    summary=f"Price changed on '{key}': {', '.join(old_prices) or 'none'} -> {', '.join(new_prices) or 'none'}",
                    element_key=key,
                    old_value=", ".join(old_prices),
                    new_value=", ".join(new_prices),
                    parent_context=ctx,
                    coordinates=coords,
                )
            )

        old_text = str(old_item.get("normalized_text") or "")
        new_text = str(new_item.get("normalized_text") or "")
        non_price_changed = PRICE_TOKEN_RE.sub("<PRICE>", old_text) != PRICE_TOKEN_RE.sub(
            "<PRICE>", new_text
        )
        if old_text != new_text and (non_price_changed or not (old_prices != new_prices)):
            if role in {"button", "link"}:
                changes.append(
                    SemanticChange(
                        change_type="button_or_link_text_changed",
                        severity="medium",
                        summary=f"{role.title()} text changed: '{old_text}' -> '{new_text}'",
                        element_key=key,
                        old_value=old_text,
                        new_value=new_text,
                        parent_context=ctx,
                        coordinates=coords,
                    )
                )
            elif role in {"product_card", "image"}:
                changes.append(
                    SemanticChange(
                        change_type="item_modified",
                        severity="medium",
                        summary=f"Item modified ({key})",
                        element_key=key,
                        old_value=old_text[:200],
                        new_value=new_text[:200],
                        parent_context=ctx,
                        coordinates=coords,
                    )
                )
            else:
                changes.append(
                    SemanticChange(
                        change_type="text_content_changed",
                        severity="low",
                        summary=f"Text changed in {role} ({key})",
                        element_key=key,
                        old_value=old_text[:200],
                        new_value=new_text[:200],
                        parent_context=ctx,
                        coordinates=coords,
                    )
                )
        elif old_item.get("image_url") != new_item.get("image_url") or old_item.get("product_url") != new_item.get("product_url"):
            changes.append(
                SemanticChange(
                    change_type="item_modified",
                    severity="medium",
                    summary=f"Item attributes modified ({key})",
                    element_key=key,
                    old_value=str(old_item.get("image_url") or old_item.get("product_url") or ""),
                    new_value=str(new_item.get("image_url") or new_item.get("product_url") or ""),
                    parent_context=ctx,
                    coordinates=coords,
                )
            )

    for oi, old_item in enumerate(old_items):
        if oi in matched_old:
            continue
        role = str(old_item.get("role") or "item")
        key = _item_key(old_item)
        ctype = "item_deleted" if role in {"product_card", "button", "link", "image", "item"} else "text_content_changed"
        changes.append(
            SemanticChange(
                change_type=ctype,
                severity="high" if role == "product_card" else "medium",
                summary=f"Removed {role}: {old_item.get('normalized_text') or key}",
                element_key=key,
                old_value=str(old_item.get("normalized_text") or "")[:200],
                parent_context=old_item.get("parent_context"),
                coordinates=old_item.get("bbox"),
            )
        )

    for ni, new_item in enumerate(new_items):
        if ni in matched_new:
            continue
        role = str(new_item.get("role") or "item")
        key = _item_key(new_item)
        ctype = "item_added" if role in {"product_card", "button", "link", "image", "item"} else "text_content_changed"
        changes.append(
            SemanticChange(
                change_type=ctype,
                severity="high" if role == "product_card" else "medium",
                summary=f"Added {role}: {new_item.get('normalized_text') or key}",
                element_key=key,
                new_value=str(new_item.get("normalized_text") or "")[:200],
                parent_context=new_item.get("parent_context"),
                coordinates=new_item.get("bbox"),
            )
        )

    if not changes and baseline_snapshot.get("text_blocks") != current_snapshot.get("text_blocks"):
        changes.append(
            SemanticChange(
                change_type="text_content_changed",
                severity="low",
                summary="Normalized page text content changed.",
            )
        )

    return changes


def _default_ocr_region(crop_bgr: np.ndarray) -> tuple[str | None, str]:
    """Run OCR on a single cropped region using RapidOCR if installed."""
    global _CACHED_RAPID_OCR, _RAPID_OCR_INIT_FAILED
    if _RAPID_OCR_INIT_FAILED:
        return None, "unavailable"
    try:
        if _CACHED_RAPID_OCR is None:
            from rapidocr_onnxruntime import RapidOCR

            _CACHED_RAPID_OCR = RapidOCR()
        result, _ = _CACHED_RAPID_OCR(crop_bgr)
        if not result:
            return None, "empty"
        lines = [str(entry[1]).strip() for entry in result if len(entry) >= 2 and str(entry[1]).strip()]
        text = " | ".join(lines)
        return (text or None), ("ok" if text else "empty")
    except Exception:
        _RAPID_OCR_INIT_FAILED = True
        return None, "unavailable"


ALIGN_PAD_VALUE = 255


def _pad_to(img: np.ndarray, height: int, width: int) -> np.ndarray:
    """Pad an image on the bottom/right to (height, width) without rescaling any pixel."""
    h, w = img.shape[:2]
    if h == height and w == width:
        return img
    channels = img.shape[2] if img.ndim == 3 else None
    shape = (height, width, channels) if channels else (height, width)
    canvas = np.full(shape, ALIGN_PAD_VALUE, dtype=img.dtype)
    canvas[:h, :w] = img
    return canvas


def _align_images(img_a: np.ndarray, img_b: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Bring two screenshots to the same canvas size by padding only - never by resizing.

    Resizing one screenshot to the other's width would rescale every pixel and hide real layout
    changes (a page that became wider would look "the same, just smaller"). Padding keeps both
    images at 1:1 scale, so any width/height difference appears as a changed region.
    """
    ha, wa = img_a.shape[:2]
    hb, wb = img_b.shape[:2]
    target_h, target_w = max(ha, hb), max(wa, wb)
    return _pad_to(img_a, target_h, target_w), _pad_to(img_b, target_h, target_w)


def screenshot_dimension_change(png_a: bytes, png_b: bytes) -> dict[str, int] | None:
    """Return the width/height of two PNGs when they differ (a layout signal in its own right)."""
    img_a = cv2.imdecode(np.frombuffer(png_a, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    img_b = cv2.imdecode(np.frombuffer(png_b, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    if img_a is None or img_b is None:
        return None
    (ha, wa), (hb, wb) = img_a.shape[:2], img_b.shape[:2]
    if (ha, wa) == (hb, wb):
        return None
    return {"old_width": int(wa), "old_height": int(ha), "new_width": int(wb), "new_height": int(hb)}


def _boxes_intersect(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and ax + aw > bx and ay < by + bh and ay + ah > by


def analyze_visual_diff(
    baseline_png: bytes,
    current_png: bytes,
    *,
    settings: MonitorSettings | None = None,
    visual_elements: list[dict[str, Any]] | None = None,
    dom_only_visual_hint: bool = False,
    ocr_fn: OcrCallable | None = None,
) -> tuple[float, float, list[ChangedRegion], list[dict[str, Any]]]:
    """Compare screenshots at matching dimensions via SSIM + OpenCV and run OCR only on changed regions."""
    cfg = settings or MonitorSettings()
    arr_a = np.frombuffer(baseline_png, dtype=np.uint8)
    arr_b = np.frombuffer(current_png, dtype=np.uint8)
    raw_a = cv2.imdecode(arr_a, cv2.IMREAD_COLOR)
    raw_b = cv2.imdecode(arr_b, cv2.IMREAD_COLOR)
    if raw_a is None or raw_b is None:
        raise ValueError("Could not decode baseline or current screenshot PNG.")

    aligned_a, aligned_b = _align_images(raw_a, raw_b)
    gray_a = cv2.cvtColor(aligned_a, cv2.COLOR_BGR2GRAY)
    gray_b = cv2.cvtColor(aligned_b, cv2.COLOR_BGR2GRAY)

    h, w = gray_a.shape
    win_size = min(7, h if h % 2 == 1 else h - 1, w if w % 2 == 1 else w - 1)
    if win_size >= 3:
        ssim_score, diff_map = structural_similarity(
            gray_a,
            gray_b,
            full=True,
            win_size=win_size,
            data_range=255,
        )
        ssim_diff = np.clip((1.0 - diff_map) * 255.0, 0, 255).astype(np.uint8)
    else:
        abs_tmp = cv2.absdiff(gray_a, gray_b)
        ssim_score = float(1.0 - np.mean(abs_tmp) / 255.0)
        ssim_diff = abs_tmp

    abs_diff = cv2.absdiff(gray_a, gray_b)
    combined_mask = ((ssim_diff > 28) | (abs_diff > 18)).astype(np.uint8) * 255
    changed_pixels = int(np.count_nonzero(combined_mask))
    total_pixels = max(1, h * w)
    visual_diff_ratio = round(changed_pixels / float(total_pixels), 6)

    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))
    dilated = cv2.dilate(combined_mask, kernel, iterations=2)
    contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    visual_boxes: list[tuple[str, tuple[int, int, int, int]]] = []
    for el in visual_elements or []:
        bbox = el.get("bbox")
        if isinstance(bbox, list) and len(bbox) == 4:
            visual_boxes.append(
                (
                    "canvas" if el.get("kind") == "canvas" else "image",
                    (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])),
                )
            )

    regions: list[ChangedRegion] = []
    for contour in contours:
        x, y, bw, bh = cv2.boundingRect(contour)
        box_area = bw * bh
        if box_area < cfg.min_region_area or bw < 6 or bh < 6:
            continue
        roi_mask = combined_mask[y : y + bh, x : x + bw]
        roi_ratio = round(float(np.count_nonzero(roi_mask)) / float(max(1, box_area)), 4)

        region_type: str = "visual"
        for kind, vbox in visual_boxes:
            if _boxes_intersect((x, y, bw, bh), vbox):
                region_type = kind
                break

        regions.append(
            ChangedRegion(
                x=int(x),
                y=int(y),
                width=int(bw),
                height=int(bh),
                area=int(box_area),
                change_ratio=roi_ratio,
                region_type=region_type,  # type: ignore[arg-type]
            )
        )

    regions.sort(key=lambda r: r.area, reverse=True)

    # Selective OCR ONLY on relevant changed image/canvas regions (or visual-only CSS/image changes).
    ocr_runner = ocr_fn or _default_ocr_region
    ocr_findings: list[dict[str, Any]] = []
    ocr_count = 0
    for region in regions:
        if ocr_count >= cfg.max_ocr_regions:
            break
        is_relevant = region.region_type in {"image", "canvas"} or (
            dom_only_visual_hint and region.region_type == "visual"
        )
        if not is_relevant:
            continue
        crop = aligned_b[
            region.y : min(aligned_b.shape[0], region.y + region.height),
            region.x : min(aligned_b.shape[1], region.x + region.width),
        ]
        if crop.size == 0:
            continue
        ocr_text, ocr_status = ocr_runner(crop)
        region.ocr_text = ocr_text
        region.ocr_status = ocr_status
        ocr_count += 1
        if ocr_text:
            ocr_findings.append(
                {
                    "region": [region.x, region.y, region.width, region.height],
                    "region_type": region.region_type,
                    "text": ocr_text,
                    "prices": extract_prices(ocr_text),
                }
            )

    return float(ssim_score), visual_diff_ratio, regions, ocr_findings


def confirm_persistent_changes(
    *,
    baseline_png: bytes,
    initial_regions: list[ChangedRegion],
    initial_semantic_changes: list[SemanticChange],
    confirm_png: bytes,
    confirm_snapshot: dict[str, Any],
    baseline_snapshot: dict[str, Any],
    settings: MonitorSettings | None = None,
) -> tuple[list[ChangedRegion], list[SemanticChange], int]:
    """Filter out transient animations/content that disappeared during short-delay confirmation."""
    cfg = settings or MonitorSettings()
    filtered_count = 0

    arr_base = np.frombuffer(baseline_png, dtype=np.uint8)
    arr_conf = np.frombuffer(confirm_png, dtype=np.uint8)
    img_base = cv2.imdecode(arr_base, cv2.IMREAD_GRAYSCALE)
    img_conf = cv2.imdecode(arr_conf, cv2.IMREAD_GRAYSCALE)

    confirmed_regions: list[ChangedRegion] = []
    if img_base is not None and img_conf is not None:
        base_bgr, conf_bgr = _align_images(
            cv2.cvtColor(img_base, cv2.COLOR_GRAY2BGR),
            cv2.cvtColor(img_conf, cv2.COLOR_GRAY2BGR),
        )
        g_base = cv2.cvtColor(base_bgr, cv2.COLOR_BGR2GRAY)
        g_conf = cv2.cvtColor(conf_bgr, cv2.COLOR_BGR2GRAY)
        for region in initial_regions:
            x2 = min(g_base.shape[1], region.x + region.width)
            y2 = min(g_base.shape[0], region.y + region.height)
            if x2 <= region.x or y2 <= region.y:
                continue
            roi_diff = cv2.absdiff(g_base[region.y : y2, region.x : x2], g_conf[region.y : y2, region.x : x2])
            persistent_ratio = float(np.count_nonzero(roi_diff > 18)) / float(max(1, roi_diff.size))
            if persistent_ratio >= 0.01:
                region.confirmed = True
                confirmed_regions.append(region)
            else:
                filtered_count += 1
    else:
        confirmed_regions = list(initial_regions)

    # Re-run semantic comparison against confirmation capture; discard changes that vanished.
    confirm_semantic = analyze_semantic_dom_diff(baseline_snapshot, confirm_snapshot)
    confirm_keys = {(c.change_type, c.element_key, c.new_value) for c in confirm_semantic}
    confirmed_semantic: list[SemanticChange] = []
    for change in initial_semantic_changes:
        sig = (change.change_type, change.element_key, change.new_value)
        # Never automatically discard genuine price/product/promotion changes unless they truly vanished.
        is_critical = change.change_type == "price_changed" or bool(
            PROMO_HINT_RE.search(change.summary)
        )
        if sig in confirm_keys:
            confirmed_semantic.append(change)
        elif is_critical and any(
            c.change_type == change.change_type and c.element_key == change.element_key
            for c in confirm_semantic
        ):
            confirmed_semantic.append(change)
        else:
            filtered_count += 1

    # Conservative fallback: if critical price/product changes appeared in confirm_semantic, keep them.
    if not confirmed_semantic and confirm_semantic:
        confirmed_semantic = confirm_semantic

    if len(confirmed_regions) == 0 and len(confirmed_semantic) == 0:
        return [], [], filtered_count
    return confirmed_regions, confirmed_semantic, max(0, filtered_count)


def summarize_classifications(
    semantic_changes: list[SemanticChange],
    changed_regions: list[ChangedRegion],
    ocr_findings: list[dict[str, Any]],
) -> list[str]:
    """Produce deduplicated ordered list of change classifications."""
    ordered: list[str] = []
    seen: set[str] = set()
    for item in semantic_changes:
        if item.change_type not in seen:
            seen.add(item.change_type)
            ordered.append(item.change_type)
    for finding in ocr_findings:
        if finding.get("prices") and "price_changed" not in seen:
            seen.add("price_changed")
            ordered.append("price_changed")
    if changed_regions and not ordered:
        ordered.append("css_or_visual_changed")
    return ordered
