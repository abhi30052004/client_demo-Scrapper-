"""Polite page discovery: robots.txt, sitemap.xml, rate limiting, SSRF-safe fetching, priorities.

Everything here only touches publicly reachable URLs, with the same browser context (cookies,
user agent) the crawler uses. No credentials are added and nothing bypasses access controls:
401/403 responses are treated as "not permitted", and robots.txt rules are honoured.
"""

from __future__ import annotations

import asyncio
import fnmatch
import gzip
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

from playwright.async_api import APIRequestContext

from app.capture import _normalize_crawl_url, _same_site
from app.config import validate_http_url

from .storage import CrawlStrategy

logger = logging.getLogger(__name__)

MAX_ROBOTS_BYTES = 512_000
MAX_SITEMAP_BYTES = 20_000_000
MAX_SITEMAP_FILES = 50
MAX_SITEMAP_DEPTH = 3
MAX_REDIRECTS = 5


class FetchError(Exception):
    """A URL could not be fetched (network error, blocked by the SSRF guard, too large...)."""


@dataclass(slots=True)
class FetchResult:
    url: str
    status: int
    body: bytes
    headers: dict[str, str]


async def safe_fetch(
    request: APIRequestContext,
    url: str,
    *,
    allow_private_urls: bool,
    max_bytes: int,
    timeout_ms: int = 15000,
) -> FetchResult:
    """GET a public URL, validating every redirect hop against the SSRF rules before following it."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        try:
            await asyncio.to_thread(validate_http_url, current, allow_private=allow_private_urls)
        except ValueError as exc:
            raise FetchError(f"URL not permitted: {exc}") from exc
        try:
            response = await request.get(current, max_redirects=0, timeout=timeout_ms, fail_on_status_code=False)
        except Exception as exc:  # network / TLS / timeout
            raise FetchError(f"{type(exc).__name__}: {exc}") from exc
        try:
            headers = {k.lower(): v for k, v in response.headers.items()}
            if response.status in {301, 302, 303, 307, 308} and headers.get("location"):
                current = urljoin(current, headers["location"])
                continue
            length = headers.get("content-length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise FetchError(f"Response too large ({length} bytes).")
            body = await response.body()
            if len(body) > max_bytes:
                raise FetchError(f"Response too large ({len(body)} bytes).")
            return FetchResult(url=current, status=response.status, body=body, headers=headers)
        finally:
            await response.dispose()
    raise FetchError("Too many redirects.")


class RateLimiter:
    """Minimum spacing between requests to one host, shared by all crawl workers."""

    def __init__(self, min_interval_s: float) -> None:
        self.min_interval_s = max(0.0, min_interval_s)
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def wait(self) -> None:
        if self.min_interval_s <= 0:
            return
        async with self._lock:
            delay = self._last + self.min_interval_s - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last = time.monotonic()


@dataclass
class RobotsPolicy:
    """Parsed robots.txt for one site (allow-all when robots.txt is absent or disabled)."""

    user_agent: str
    parser: RobotFileParser | None = None
    disallow_all: bool = False
    crawl_delay_s: float | None = None
    sitemaps: list[str] = field(default_factory=list)
    status: str = "not_checked"

    def allowed(self, url: str) -> bool:
        if self.disallow_all:
            return False
        if self.parser is None:
            return True
        return self.parser.can_fetch(self.user_agent, url)


async def load_robots(
    request: APIRequestContext,
    start_url: str,
    *,
    user_agent: str,
    allow_private_urls: bool,
    enabled: bool,
) -> RobotsPolicy:
    """Fetch and parse /robots.txt following the usual conventions.

    404/410 and other 4xx => everything allowed; 401/403 => nothing allowed (access restricted);
    5xx or unreachable => nothing allowed for this run (conservative; the scan fails safely).
    """
    policy = RobotsPolicy(user_agent=user_agent)
    if not enabled:
        policy.status = "disabled"
        return policy
    parsed = urlparse(start_url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    try:
        result = await safe_fetch(
            request, robots_url, allow_private_urls=allow_private_urls, max_bytes=MAX_ROBOTS_BYTES
        )
    except FetchError as exc:
        policy.disallow_all = True
        policy.status = f"unreachable: {exc}"
        return policy
    if result.status in {401, 403}:
        policy.disallow_all = True
        policy.status = f"http {result.status} (access restricted)"
        return policy
    if result.status >= 500:
        policy.disallow_all = True
        policy.status = f"http {result.status} (server error)"
        return policy
    if result.status >= 400:
        policy.status = f"http {result.status} (no robots.txt; all allowed)"
        return policy
    text = result.body.decode("utf-8", errors="replace")
    parser = RobotFileParser()
    parser.parse(text.splitlines())
    policy.parser = parser
    delay = parser.crawl_delay(user_agent)
    if delay is not None:
        policy.crawl_delay_s = float(delay)
    policy.sitemaps = [
        urljoin(robots_url, line.split(":", 1)[1].strip())
        for line in text.splitlines()
        if line.lower().startswith("sitemap:") and ":" in line
    ]
    policy.status = "ok"
    return policy


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_sitemap(body: bytes) -> tuple[list[tuple[str, float | None]], list[str]]:
    """Parse a sitemap or sitemap index. Returns ([(page_url, priority)], [child_sitemap_url])."""
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
        if len(body) > MAX_SITEMAP_BYTES:
            raise FetchError("Decompressed sitemap too large.")
    pages: list[tuple[str, float | None]] = []
    children: list[str] = []
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        # Tolerate slightly malformed sitemaps: pull <loc> values out with a regex.
        for loc in re.findall(rb"<loc>\s*([^<\s]+)\s*</loc>", body, flags=re.IGNORECASE):
            pages.append((loc.decode("utf-8", errors="replace"), None))
        return pages, children
    kind = _local(root.tag)
    for entry in root:
        name = _local(entry.tag)
        loc = priority = None
        for child in entry:
            cname = _local(child.tag)
            if cname == "loc" and child.text:
                loc = child.text.strip()
            elif cname == "priority" and child.text:
                try:
                    priority = float(child.text.strip())
                except ValueError:
                    priority = None
        if not loc:
            continue
        if kind == "sitemapindex" or name == "sitemap":
            children.append(loc)
        else:
            pages.append((loc, priority))
    return pages, children


async def discover_sitemap_urls(
    request: APIRequestContext,
    start_url: str,
    robots: RobotsPolicy,
    *,
    allow_private_urls: bool,
    limit: int,
) -> tuple[list[tuple[str, float | None]], list[str]]:
    """Collect same-site page URLs from robots.txt Sitemap: entries and /sitemap.xml.

    Returns (pages, errors). Pages are normalized for the crawler and filtered by robots.txt.
    """
    parsed = urlparse(start_url)
    base_host = (parsed.hostname or "").lower()
    candidates = list(robots.sitemaps) or [f"{parsed.scheme}://{parsed.netloc}/sitemap.xml"]
    queue: list[tuple[str, int]] = [(url, 0) for url in candidates]
    seen_maps: set[str] = set()
    pages: dict[str, float | None] = {}
    errors: list[str] = []
    while queue and len(seen_maps) < MAX_SITEMAP_FILES and len(pages) < limit:
        sitemap_url, depth = queue.pop(0)
        if sitemap_url in seen_maps or depth > MAX_SITEMAP_DEPTH:
            continue
        seen_maps.add(sitemap_url)
        if not _same_site(urlparse(sitemap_url).hostname or "", base_host):
            continue
        if not robots.allowed(sitemap_url):
            continue
        try:
            result = await safe_fetch(
                request, sitemap_url, allow_private_urls=allow_private_urls, max_bytes=MAX_SITEMAP_BYTES
            )
        except FetchError as exc:
            errors.append(f"{sitemap_url}: {exc}")
            continue
        if result.status >= 400:
            if result.status not in {404, 410}:
                errors.append(f"{sitemap_url}: HTTP {result.status}")
            continue
        try:
            found, children = parse_sitemap(result.body)
        except (FetchError, OSError, ValueError) as exc:
            errors.append(f"{sitemap_url}: {exc}")
            continue
        queue.extend((child, depth + 1) for child in children)
        for raw, priority in found:
            normalized = _normalize_crawl_url(raw)
            if not normalized or normalized in pages:
                continue
            if not _same_site(urlparse(normalized).hostname or "", base_host):
                continue
            if not robots.allowed(normalized):
                continue
            pages[normalized] = priority
            if len(pages) >= limit:
                break
    return list(pages.items()), errors


def is_homepage(url: str, start_url: str) -> bool:
    """The monitored start URL, or the site root."""
    norm = _normalize_crawl_url(url) or url
    start = _normalize_crawl_url(start_url) or start_url
    return norm == start or (urlparse(norm).path in {"", "/"} and not urlparse(norm).query)


def classify_priority(
    url: str,
    *,
    start_url: str,
    depth: int,
    sitemap_priority: float | None,
    strategy: CrawlStrategy,
) -> str:
    """Screenshot priority of a page: 'homepage', 'important' or 'normal'.

    Important = matches an important_url_patterns glob (against the path, or the full URL when the
    pattern contains '://'), or is within important_max_depth clicks of the start page, or has a
    sitemap <priority> at/above sitemap_priority_threshold.
    """
    if is_homepage(url, start_url):
        return "homepage"
    parsed = urlparse(url)
    path = parsed.path or "/"
    if parsed.query:
        path_q = f"{path}?{parsed.query}"
    else:
        path_q = path
    for pattern in strategy.important_url_patterns:
        subject = url if "://" in pattern else path_q
        if fnmatch.fnmatchcase(subject, pattern) or fnmatch.fnmatchcase(path, pattern):
            return "important"
    if strategy.important_max_depth is not None and depth <= strategy.important_max_depth:
        return "important"
    if (
        strategy.sitemap_priority_threshold is not None
        and sitemap_priority is not None
        and sitemap_priority >= strategy.sitemap_priority_threshold
    ):
        return "important"
    return "normal"


def meta_robots_nofollow(meta_values: list[str]) -> bool:
    """True when the page's <meta name="robots"> asks crawlers not to follow its links."""
    tokens: set[str] = set()
    for value in meta_values:
        tokens.update(t.strip().lower() for t in value.split(","))
    return "nofollow" in tokens or "none" in tokens


def describe_policy(robots: RobotsPolicy) -> dict[str, Any]:
    return {
        "status": robots.status,
        "crawl_delay_s": robots.crawl_delay_s,
        "sitemaps": robots.sitemaps,
        "disallow_all": robots.disallow_all,
    }
