"""Stable element identity and element-level fingerprints.

Why not key elements by CSS selector / DOM index?
    `ul > li:nth-of-type(3)` names a *position*. Insert one product at the top of a list and every
    later item "becomes" a different element, producing a cascade of false "modified" changes.

How elements are identified instead (strongest evidence first):
    1. data-testid / data-product-id / data-sku / a non-generated id attribute
    2. the element's own URL (a[href], img[src]) inside its landmark anchor
    3. name / aria-label attributes
    4. its tag + normalized own text (or stable class signature) inside its landmark anchor

    The landmark "anchor" is the nearest ancestors with a stable identity (id, data-testid,
    aria-label, header/nav/main/footer/section heading), e.g. "nav|section#pricing".
    Only when several elements share an identical key is an ordinal suffix (~2, ~3) added - and
    that ordinal only counts *identical* elements, never unrelated siblings.

Matching between two snapshots:
    exact element_id match first, then a fuzzy pass inside the same (tag, anchor) group using text
    similarity, URLs and attributes, so an element whose text was edited is reported as
    "modified" rather than "removed + added". Position is only a weak tie-breaker.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from difflib import SequenceMatcher
from typing import Any

from .analyzer import is_volatile_id, normalize_text, normalize_url

ELEMENT_SCHEMA_VERSION = 2
FUZZY_MATCH_THRESHOLD = 0.62

# Hash-like CSS-in-JS / build-generated class names are not stable identities.
GENERATED_CLASS_RE = re.compile(
    r"^(?:css|sc|jsx|emotion|styled|svelte|astro|tw)-[a-z0-9_-]{4,}$|"
    r"^[a-z]{1,3}[0-9][a-z0-9]{4,}$|"
    r"^_?[a-zA-Z0-9]{5,}_[a-zA-Z0-9]{4,}$|"
    r"[0-9a-f]{6,}",
    re.IGNORECASE,
)


def _h(value: Any, length: int = 16) -> str:
    raw = value if isinstance(value, (bytes, bytearray)) else json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:length]


def stable_classes(class_attr: str | None, limit: int = 3) -> list[str]:
    """Class names that look hand-written (kept) vs. generated hashes (dropped)."""
    out: list[str] = []
    for name in (class_attr or "").split():
        if len(name) > 40 or GENERATED_CLASS_RE.search(name):
            continue
        out.append(name)
        if len(out) >= limit:
            break
    return sorted(out)


def _base_key(el: dict[str, Any]) -> tuple[str, str]:
    """Return (strength, key) for one raw element scraped by STRUCTURE_JS."""
    tag = str(el.get("tag") or "?")
    attrs: dict[str, Any] = el.get("attrs") or {}
    anchor = str(el.get("anchor") or "")
    for attr in ("data-testid", "data-product-id", "data-sku"):
        value = attrs.get(attr)
        if value:
            return "id", f"{tag}[{attr}={value}]"
    elem_id = attrs.get("id")
    if elem_id and not is_volatile_id(elem_id):
        return "id", f"{tag}#{elem_id}"
    if tag == "a" and el.get("href"):
        href = normalize_url(el.get("href")) or el.get("href")
        return "url", f"{anchor}|a[href={href}]"
    if tag == "img" and el.get("src"):
        src = normalize_url(el.get("src")) or el.get("src")
        return "url", f"{anchor}|img[src={src}]"
    for attr in ("name", "aria-label"):
        value = attrs.get(attr)
        if value:
            return "attr", f"{anchor}|{tag}[{attr}={normalize_text(value)[:80]}]"
    text = normalize_text(el.get("own_text") if tag in {"div", "span"} else el.get("text"))
    if text:
        return "text", f"{anchor}|{tag}|t:{_h(text[:160], 12)}"
    classes = ".".join(stable_classes(attrs.get("class")))
    return "shape", f"{anchor}|{tag}.{classes}" if classes else f"{anchor}|{tag}"


def assign_element_ids(raw_elements: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Turn the raw element list into {element_id: element} with stable identities.

    Each element keeps its CSS selector (used only to *locate* it for screenshots).
    """
    counts: dict[str, int] = defaultdict(int)
    out: dict[str, dict[str, Any]] = {}
    for el in raw_elements:
        strength, key = _base_key(el)
        counts[key] += 1
        element_id = key if counts[key] == 1 else f"{key}~{counts[key]}"
        record = {
            "selector": el.get("selector"),
            "tag": el.get("tag"),
            "anchor": el.get("anchor") or "",
            "id_strength": strength,
            "text": el.get("text") or "",
            "own_text": el.get("own_text") or "",
            "href": normalize_url(el.get("href")) or el.get("href") or "",
            "src": normalize_url(el.get("src")) or el.get("src") or "",
            "alt": el.get("alt") or "",
            "attrs": el.get("attrs") or {},
            "styles": el.get("styles") or {},
            "bbox": el.get("bbox"),
            "bg_images": [normalize_url(u) or u for u in (el.get("bg_images") or [])],
            "svg_hash": el.get("svg_hash") or "",
            "natural": el.get("natural"),
        }
        record["fp"] = element_fingerprint(record)
        out[element_id] = record
    return out


def element_fingerprint(el: dict[str, Any]) -> dict[str, str]:
    """Independent content / style / image fingerprints of one element."""
    content = {
        "text": normalize_text(el.get("text")),
        "href": el.get("href"),
        "alt": normalize_text(el.get("alt")),
        "attrs": {
            k: v for k, v in (el.get("attrs") or {}).items()
            if k in {"type", "value", "placeholder", "title", "aria-label", "role", "name"}
        },
    }
    image = {
        "src": el.get("src"),
        "bg": el.get("bg_images") or [],
        "svg": el.get("svg_hash") or "",
        "natural": el.get("natural"),
    }
    return {
        "content": _h(content),
        "style": _h(el.get("styles") or {}),
        "image": _h(image) if any(image.values()) else "",
    }


def fingerprint_rows(elements: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows for the monitor_element_fingerprints table."""
    return [
        {
            "element_id": element_id,
            "tag": el.get("tag") or "?",
            "selector": el.get("selector"),
            "content_fp": (el.get("fp") or {}).get("content", ""),
            "style_fp": (el.get("fp") or {}).get("style", ""),
            "image_fp": (el.get("fp") or {}).get("image") or None,
            "bbox": el.get("bbox"),
        }
        for element_id, el in elements.items()
    ]


def _similarity(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a[:300], b[:300]).ratio()


def _fuzzy_score(old: dict[str, Any], new: dict[str, Any]) -> float:
    """0..1 likelihood that two unmatched elements (same tag + anchor) are the same element."""
    score = 0.0
    weight = 0.0
    if old.get("href") or new.get("href"):
        weight += 0.35
        score += 0.35 if old.get("href") == new.get("href") else 0.0
    if old.get("src") or new.get("src") or old.get("alt") or new.get("alt"):
        weight += 0.2
        if old.get("src") == new.get("src"):
            score += 0.2
        elif old.get("alt") and old.get("alt") == new.get("alt"):
            score += 0.18
    weight += 0.45
    score += 0.45 * _similarity(normalize_text(old.get("text")), normalize_text(new.get("text")))
    old_cls = stable_classes((old.get("attrs") or {}).get("class"))
    new_cls = stable_classes((new.get("attrs") or {}).get("class"))
    if old_cls or new_cls:
        weight += 0.1
        score += 0.1 if old_cls == new_cls else 0.0
    return score / weight if weight else 0.0


def match_elements(
    old: dict[str, dict[str, Any]], new: dict[str, dict[str, Any]]
) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """Match elements across snapshots by identity, not position.

    Returns (pairs [(old_id, new_id)], removed_old_ids, added_new_ids).
    """
    pairs: list[tuple[str, str]] = [(eid, eid) for eid in old.keys() & new.keys()]
    unmatched_old = [eid for eid in old if eid not in new]
    unmatched_new = [eid for eid in new if eid not in old]

    groups_old: dict[tuple[str, str], list[str]] = defaultdict(list)
    for eid in unmatched_old:
        groups_old[(str(old[eid].get("tag")), str(old[eid].get("anchor")))].append(eid)
    candidates: list[tuple[float, str, str]] = []
    for nid in unmatched_new:
        group = groups_old.get((str(new[nid].get("tag")), str(new[nid].get("anchor"))), [])
        for oid in group:
            score = _fuzzy_score(old[oid], new[nid])
            if score >= FUZZY_MATCH_THRESHOLD:
                candidates.append((score, oid, nid))
    candidates.sort(key=lambda c: (-c[0], c[1], c[2]))
    used_old: set[str] = set()
    used_new: set[str] = set()
    for _score, oid, nid in candidates:
        if oid in used_old or nid in used_new:
            continue
        used_old.add(oid)
        used_new.add(nid)
        pairs.append((oid, nid))

    # In-place edits (diff-style alignment): inside one (tag, anchor) group, a short run of
    # unmatched elements that sits after the *same identified neighbour* in both versions, with
    # the same length, was edited in place ("Beta" -> "Beta (updated)"). This uses the identity
    # of the neighbours, not raw DOM indexes, so insertions elsewhere do not shift it.
    exact = old.keys() & new.keys()
    old_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    new_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for eid, el in old.items():
        old_groups[(str(el.get("tag")), str(el.get("anchor")))].append(eid)
    for eid, el in new.items():
        new_groups[(str(el.get("tag")), str(el.get("anchor")))].append(eid)
    for group, old_seq in old_groups.items():
        new_seq = new_groups.get(group)
        if not new_seq:
            continue
        old_runs = _runs_after_anchor(old_seq, exact)
        new_runs = _runs_after_anchor(new_seq, exact)
        for prev, old_run in old_runs.items():
            o_run = [e for e in old_run if e not in used_old]
            n_run = [e for e in new_runs.get(prev, []) if e not in used_new]
            if o_run and len(o_run) == len(n_run) and len(o_run) <= MAX_IN_PLACE_RUN:
                for oid, nid in zip(o_run, n_run):
                    used_old.add(oid)
                    used_new.add(nid)
                    pairs.append((oid, nid))

    removed = [eid for eid in unmatched_old if eid not in used_old]
    added = [eid for eid in unmatched_new if eid not in used_new]
    return pairs, removed, added


MAX_IN_PLACE_RUN = 3


def _runs_after_anchor(seq: list[str], matched: set[str]) -> dict[str | None, list[str]]:
    """Split a document-ordered id list into runs of unmatched ids keyed by the matched id before them."""
    runs: dict[str | None, list[str]] = {}
    prev: str | None = None
    for eid in seq:
        if eid in matched:
            prev = eid
            continue
        runs.setdefault(prev, []).append(eid)
    return runs
