"""Page scrolling, lazy-load triggering, and screenshot capture orchestration."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
import traceback
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import urldefrag, urlparse, urlunparse

from PIL import Image
from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError

from .browser import (
    BrowserSession,
    click_load_more_buttons,
    dismiss_popups,
    find_next_page_target,
    navigate_to_url,
)
from .config import (
    CaptureOptions,
    ExecutionRecord,
    ResolvedCaptureOptions,
    Settings,
    sanitize_domain,
    validate_http_url,
)
from .database import create_execution, update_execution

logger = logging.getLogger(__name__)
MAX_SINGLE_SHOT_HEIGHT_PX = 15000
MAX_CAPTURE_HEIGHT_PX = 40000


def _to_portable_path(file_path: Path, storage_dir: Path) -> str:
    """Convert a screenshot or metadata path into a portable relative POSIX path."""
    try:
        rel = file_path.relative_to(storage_dir.parent)
        return rel.as_posix()
    except ValueError:
        try:
            rel = file_path.relative_to(storage_dir)
            return rel.as_posix()
        except ValueError:
            return file_path.as_posix()


async def _capture_tiled_full_page(
    page: Page,
    output_path: Path,
    screenshots_dir: Path,
    storage_dir: Path,
    total_height: int,
) -> list[str]:
    """Capture tall pages via viewport tiles, saving scroll_NNN.png tiles and stitching full_page.png."""
    capped_height = min(total_height, MAX_CAPTURE_HEIGHT_PX)
    viewport_height: int = await page.evaluate("() => window.innerHeight")
    viewport_width: int = await page.evaluate("() => window.innerWidth")
    canvas = Image.new("RGB", (viewport_width, capped_height))
    scroll_paths: list[str] = []

    try:
        y = 0
        tile_idx = 1
        sticky_hidden = False
        while y < capped_height:
            await page.evaluate("(pos) => window.scrollTo(0, pos)", y)
            await page.wait_for_timeout(150)

            if y > 0 and not sticky_hidden:
                await page.evaluate(
                    """
                    () => {
                        for (const el of document.querySelectorAll('*')) {
                            const pos = window.getComputedStyle(el).position;
                            if (pos === 'fixed' || pos === 'sticky') {
                                el.dataset._origVis = el.style.visibility;
                                el.style.visibility = 'hidden';
                            }
                        }
                    }
                    """
                )
                sticky_hidden = True

            actual_y: int = await page.evaluate("() => Math.round(window.scrollY)")
            tile_bytes = await page.screenshot(full_page=False)
            tile_file = screenshots_dir / f"scroll_{tile_idx:03d}.png"
            tile_file.write_bytes(tile_bytes)
            scroll_paths.append(_to_portable_path(tile_file, storage_dir))
            tile_idx += 1

            with Image.open(BytesIO(tile_bytes)) as raw_tile:
                tile = raw_tile.convert("RGB")
                if tile.width != canvas.width:
                    canvas = canvas.resize((tile.width, capped_height))
                paste_y = min(actual_y, max(0, capped_height - tile.height))
                canvas.paste(tile, (0, paste_y))
                tile_height = tile.height

            if actual_y + tile_height >= capped_height:
                break
            y += viewport_height
    finally:
        with suppress(Exception):
            await page.evaluate(
                """
                () => {
                    for (const el of document.querySelectorAll('*')) {
                        if (Object.prototype.hasOwnProperty.call(el.dataset, '_origVis')) {
                            el.style.visibility = el.dataset._origVis;
                            delete el.dataset._origVis;
                        }
                    }
                    window.scrollTo(0, 0);
                }
                """
            )

    canvas.save(str(output_path), format="PNG")
    return scroll_paths


async def scroll_and_wait(
    page: Page,
    scroll_step_px: int = 600,
    scroll_delay_ms: int = 300,
    max_scroll_steps: int = 50,
) -> None:
    """Scroll through the page to trigger lazy-loaded content and stop on stability."""
    current_y = 0
    prev_height = -1
    prev_scroll_y = -1
    stable_ticks = 0

    for _ in range(max_scroll_steps):
        total_height: int = await page.evaluate(
            "() => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"
        )
        if current_y >= total_height:
            break

        current_y = min(current_y + scroll_step_px, total_height)
        await page.evaluate("(y) => window.scrollTo(0, y)", current_y)
        if scroll_delay_ms > 0:
            await page.wait_for_timeout(scroll_delay_ms)

        actual_scroll_y: int = await page.evaluate("() => Math.round(window.scrollY)")
        if total_height == prev_height and actual_scroll_y == prev_scroll_y:
            stable_ticks += 1
            if stable_ticks >= 2:
                break
        else:
            stable_ticks = 0
        prev_height = total_height
        prev_scroll_y = actual_scroll_y

    with suppress(PlaywrightTimeoutError):
        await page.wait_for_load_state("networkidle", timeout=5000)

    with suppress(Exception):
        await page.evaluate(
            """
            async () => {
                const imgs = Array.from(document.images);
                await Promise.all(
                    imgs.map((img) => {
                        if (img.complete) return Promise.resolve();
                        return new Promise((resolve) => {
                            img.addEventListener('load', resolve, { once: true });
                            img.addEventListener('error', resolve, { once: true });
                            setTimeout(resolve, 2000);
                        });
                    })
                );
            }
            """
        )

    await page.evaluate("() => window.scrollTo(0, 0)")
    await page.wait_for_timeout(300)


async def _capture_full_page_to_file(
    page: Page,
    output_path: Path,
    screenshots_dir: Path,
    storage_dir: Path,
    *,
    save_tiles: bool = True,
) -> list[str]:
    """Capture full page using single-shot or tiled stitching if taller than MAX_SINGLE_SHOT_HEIGHT_PX."""
    total_height: int = await page.evaluate(
        "() => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"
    )
    if total_height > MAX_SINGLE_SHOT_HEIGHT_PX:
        if save_tiles:
            return await _capture_tiled_full_page(
                page,
                output_path,
                screenshots_dir,
                storage_dir,
                total_height,
            )
        await _capture_tiled_full_page(
            page,
            output_path,
            screenshots_dir,
            storage_dir,
            total_height,
        )
        return []
    await page.screenshot(path=str(output_path), full_page=True)
    return []


SKIPPED_LINK_EXTENSIONS: tuple[str, ...] = (
    ".pdf", ".zip", ".rar", ".7z", ".gz", ".tar", ".exe", ".dmg", ".msi", ".apk",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".bmp", ".avif",
    ".mp4", ".webm", ".mov", ".avi", ".mp3", ".wav", ".ogg",
    ".css", ".js", ".json", ".xml", ".txt", ".csv", ".xls", ".xlsx", ".doc", ".docx", ".ppt", ".pptx",
)


def _normalize_crawl_url(raw_url: str) -> str | None:
    """Normalize a URL for crawl de-duplication; return None for non-page links.

    Plain #anchors are dropped (same page), but hash-router routes like '#/products' are kept.
    """
    parsed = urlparse(raw_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    base, fragment = urldefrag(raw_url)
    parsed = urlparse(base)
    path = parsed.path or "/"
    if path.lower().endswith(SKIPPED_LINK_EXTENSIONS):
        return None
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    normalized = urlunparse(
        (parsed.scheme.lower(), (parsed.netloc or "").lower(), path, "", parsed.query, "")
    )
    if fragment.startswith("/") or fragment.startswith("!/"):
        normalized = f"{normalized}#{fragment}"
    return normalized


def _same_site(host_a: str, host_b: str) -> bool:
    """Treat 'www.example.com' and 'example.com' as the same site."""
    return host_a.lower().removeprefix("www.") == host_b.lower().removeprefix("www.")


def _slug_for_url(url: str, max_len: int = 60) -> str:
    """Build a filesystem-safe slug from a URL's path/query/hash route for screenshot filenames."""
    parsed = urlparse(url)
    raw = f"{parsed.path} {parsed.query} {parsed.fragment}".strip()
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", raw).strip("-").lower()
    return (slug or "home")[:max_len].strip("-") or "home"


async def _extract_same_site_links(page: Page, base_host: str) -> list[str]:
    """Collect normalized same-site page links (anchor hrefs) from the current page in DOM order."""
    try:
        hrefs: list[str] = await page.evaluate(
            """
            () => Array.from(document.querySelectorAll('a[href]'))
                .filter((a) => !a.hasAttribute('download'))
                .map((a) => a.href)
            """
        )
    except Exception:
        return []
    links: list[str] = []
    seen: set[str] = set()
    for href in hrefs:
        normalized = _normalize_crawl_url(href)
        if not normalized or normalized in seen:
            continue
        if not _same_site(urlparse(normalized).hostname or "", base_host):
            continue
        seen.add(normalized)
        links.append(normalized)
    return links


async def _crawl_site_pages(
    page: Page,
    start_url: str,
    seed_links: list[str],
    options: ResolvedCaptureOptions,
    screenshots_dir: Path,
    storage_dir: Path,
    allow_private_urls: bool,
) -> tuple[list[str], int]:
    """Breadth-first crawl of same-site links, saving a full-page screenshot per discovered page.

    Returns (portable screenshot paths, load-more clicks). The start page itself is not re-captured.
    """
    base_host = (urlparse(start_url).hostname or "").lower()
    start_norm = _normalize_crawl_url(start_url) or start_url
    visited: set[str] = {start_norm}
    queue: list[str] = [link for link in seed_links if link != start_norm]
    queued: set[str] = set(queue)
    saved_paths: list[str] = []
    load_more_clicks = 0
    # The start page counts as page 1, so crawl up to max_crawl_pages - 1 additional pages.
    remaining = max(0, options.max_crawl_pages - 1)
    page_num = 1

    while queue and remaining > 0:
        target = queue.pop(0)
        if target in visited:
            continue
        visited.add(target)
        try:
            await navigate_to_url(
                page,
                target,
                timeout_ms=options.timeout_ms,
                allow_private_urls=allow_private_urls,
            )
            if not _same_site(urlparse(page.url).hostname or "", base_host):
                logger.info("Crawl skipped %s: redirected off-site to %s", target, page.url)
                continue
            landed = _normalize_crawl_url(page.url) or page.url
            if landed != target and landed in visited:
                continue
            visited.add(landed)

            if options.dismiss_popups:
                await dismiss_popups(page)
            if options.wait_after_load_ms > 0:
                await page.wait_for_timeout(min(options.wait_after_load_ms, 1500))
            if options.enable_long_scroll:
                await scroll_and_wait(
                    page,
                    scroll_step_px=options.scroll_step_px,
                    scroll_delay_ms=options.scroll_delay_ms,
                    max_scroll_steps=options.max_scroll_steps,
                )
            if options.enable_load_more and options.max_load_more_clicks > 0:
                load_more_clicks += await click_load_more_buttons(
                    page,
                    max_clicks=options.max_load_more_clicks,
                )

            page_num += 1
            shot_file = screenshots_dir / f"site_{page_num:03d}_{_slug_for_url(landed)}.png"
            await _capture_full_page_to_file(
                page,
                shot_file,
                screenshots_dir,
                storage_dir,
                save_tiles=False,
            )
            saved_paths.append(_to_portable_path(shot_file, storage_dir))
            remaining -= 1

            for link in await _extract_same_site_links(page, base_host):
                if link not in visited and link not in queued:
                    queued.add(link)
                    queue.append(link)
        except Exception as exc:  # one bad page must not abort the whole site crawl
            logger.warning("Crawl failed for %s: %s", target, exc)
            continue

    return saved_paths, load_more_clicks


async def _capture_with_browser(
    url: str,
    options: ResolvedCaptureOptions,
    screenshots_dir: Path,
    storage_dir: Path,
    allow_private_urls: bool,
) -> tuple[str, str, str | None, str | None, list[str], list[str], list[int] | None, list[int] | None, int, int]:
    """Run Playwright browser navigation, Load More, pagination, and screenshot capture."""
    async with BrowserSession(
        headless=options.headless,
        viewport_width=options.viewport_width,
        viewport_height=options.viewport_height,
        allow_private_urls=allow_private_urls,
    ) as session:
        assert session.page is not None
        page = session.page

        await navigate_to_url(
            page,
            url,
            timeout_ms=options.timeout_ms,
            allow_private_urls=allow_private_urls,
        )

        if options.dismiss_popups:
            await dismiss_popups(page)

        if options.wait_after_load_ms > 0:
            await page.wait_for_timeout(options.wait_after_load_ms)
            if options.dismiss_popups:
                await dismiss_popups(page)

        viewport_path: str | None = None
        full_page_path: str | None = None
        scroll_paths: list[str] = []
        page_paths: list[str] = []
        vp_dims: list[int] | None = None
        fp_dims: list[int] | None = None
        total_load_more_clicks = 0
        pages_captured = 1

        if options.capture_viewport:
            vp_file = screenshots_dir / "viewport.png"
            await page.screenshot(path=str(vp_file), full_page=False)
            viewport_path = _to_portable_path(vp_file, storage_dir)
            with Image.open(vp_file) as im:
                vp_dims = [im.width, im.height]

        if options.enable_long_scroll:
            await scroll_and_wait(
                page,
                scroll_step_px=options.scroll_step_px,
                scroll_delay_ms=options.scroll_delay_ms,
                max_scroll_steps=options.max_scroll_steps,
            )

        if options.enable_load_more and options.max_load_more_clicks > 0:
            clicks = await click_load_more_buttons(
                page,
                max_clicks=options.max_load_more_clicks,
            )
            total_load_more_clicks += clicks
            if clicks > 0 and options.enable_long_scroll:
                await scroll_and_wait(
                    page,
                    scroll_step_px=options.scroll_step_px,
                    scroll_delay_ms=options.scroll_delay_ms,
                    max_scroll_steps=options.max_scroll_steps,
                )

        if options.capture_full_page:
            fp_file = screenshots_dir / "full_page.png"
            scroll_paths = await _capture_full_page_to_file(
                page,
                fp_file,
                screenshots_dir,
                storage_dir,
                save_tiles=True,
            )
            full_page_path = _to_portable_path(fp_file, storage_dir)
            with Image.open(fp_file) as im:
                fp_dims = [im.width, im.height]

        page_title = await page.title()
        final_url = page.url
        crawl_seed_links: list[str] = []
        if options.crawl_site:
            crawl_seed_links = await _extract_same_site_links(
                page, (urlparse(final_url).hostname or "").lower()
            )

        if options.enable_pagination and options.max_pagination_pages > 1:
            base_host = (urlparse(final_url).hostname or "").lower()
            visited_urls: set[str] = {final_url}
            prev_content_sig: str = await page.evaluate(
                "() => `${document.title}|${document.body.innerText.slice(0, 500)}`"
            )
            for page_num in range(2, options.max_pagination_pages + 1):
                next_loc = await find_next_page_target(page, visited_urls, page_num - 1)
                if next_loc is None:
                    break
                try:
                    await next_loc.scroll_into_view_if_needed(timeout=1500)
                    await next_loc.click(timeout=5000)
                    await page.wait_for_timeout(800)
                    with suppress(PlaywrightTimeoutError):
                        await page.wait_for_load_state("networkidle", timeout=min(options.timeout_ms, 8000))
                except Exception:
                    break

                validate_http_url(page.url, allow_private=allow_private_urls)
                if (urlparse(page.url).hostname or "").lower() != base_host:
                    break

                curr_content_sig: str = await page.evaluate(
                    "() => `${document.title}|${document.body.innerText.slice(0, 500)}`"
                )
                if page.url in visited_urls and curr_content_sig == prev_content_sig:
                    break
                visited_urls.add(page.url)
                prev_content_sig = curr_content_sig

                if options.dismiss_popups:
                    await dismiss_popups(page)
                if options.enable_long_scroll:
                    await scroll_and_wait(
                        page,
                        scroll_step_px=options.scroll_step_px,
                        scroll_delay_ms=options.scroll_delay_ms,
                        max_scroll_steps=options.max_scroll_steps,
                    )
                if options.enable_load_more and options.max_load_more_clicks > 0:
                    total_load_more_clicks += await click_load_more_buttons(
                        page,
                        max_clicks=options.max_load_more_clicks,
                    )

                page_file = screenshots_dir / f"page_{page_num:03d}.png"
                await _capture_full_page_to_file(
                    page,
                    page_file,
                    screenshots_dir,
                    storage_dir,
                    save_tiles=False,
                )
                page_paths.append(_to_portable_path(page_file, storage_dir))
                pages_captured += 1

        if options.crawl_site:
            site_paths, crawl_clicks = await _crawl_site_pages(
                page,
                final_url,
                crawl_seed_links,
                options,
                screenshots_dir,
                storage_dir,
                allow_private_urls,
            )
            page_paths.extend(site_paths)
            pages_captured += len(site_paths)
            total_load_more_clicks += crawl_clicks

        return (
            page_title,
            final_url,
            viewport_path,
            full_page_path,
            scroll_paths,
            page_paths,
            vp_dims,
            fp_dims,
            pages_captured,
            total_load_more_clicks,
        )


async def _capture_with_timeout(
    url: str,
    options: ResolvedCaptureOptions,
    screenshots_dir: Path,
    storage_dir: Path,
    allow_private_urls: bool,
    overall_timeout_s: float,
) -> tuple[str, str, str | None, str | None, list[str], list[str], list[int] | None, list[int] | None, int, int]:
    """Run browser capture with an inner timeout so BrowserSession.__aexit__ always cleans up."""
    return await asyncio.wait_for(
        _capture_with_browser(
            url=url,
            options=options,
            screenshots_dir=screenshots_dir,
            storage_dir=storage_dir,
            allow_private_urls=allow_private_urls,
        ),
        timeout=overall_timeout_s,
    )


def _run_in_proactor_loop(
    url: str,
    options: ResolvedCaptureOptions,
    screenshots_dir: Path,
    storage_dir: Path,
    allow_private_urls: bool,
    overall_timeout_s: float,
) -> tuple[str, str, str | None, str | None, list[str], list[str], list[int] | None, list[int] | None, int, int]:
    """Execute Playwright capture inside a Windows ProactorEventLoop with in-loop timeout."""
    return asyncio.run(
        _capture_with_timeout(
            url=url,
            options=options,
            screenshots_dir=screenshots_dir,
            storage_dir=storage_dir,
            allow_private_urls=allow_private_urls,
            overall_timeout_s=overall_timeout_s,
        ),
        loop_factory=asyncio.ProactorEventLoop,
    )


def _write_metadata_json(execution_dir: Path, record: ExecutionRecord) -> None:
    """Persist capture metadata.json inside the execution folder."""
    metadata_file = execution_dir / "metadata.json"
    payload = {
        "execution_id": record.execution_id,
        "domain": record.domain,
        "original_url": record.website_url,
        "final_url": record.final_url,
        "page_title": record.page_title,
        "timestamp": record.execution_timestamp,
        "duration_seconds": record.duration_seconds,
        "status": record.status,
        "dimensions": {
            "viewport": record.viewport_dimensions,
            "full_page": record.full_page_dimensions,
        },
        "pages_captured": record.pages_captured,
        "load_more_clicks": record.load_more_clicks,
        "screenshot_paths": {
            "viewport": record.viewport_screenshot_path,
            "full_page": record.full_page_screenshot_path,
            "scroll": record.scroll_screenshot_paths,
            "pages": record.page_screenshot_paths,
        },
        "error_details": record.error_details,
    }
    metadata_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")


async def capture_website(
    url: str,
    options: CaptureOptions,
    settings: Settings,
) -> ExecutionRecord:
    """Navigate to a URL, capture screenshots into storage/<domain>/<id>/screenshots/, and persist metadata."""
    resolved = settings.resolve_options(options)
    execution_id = str(uuid.uuid4())
    domain = sanitize_domain(url)
    timestamp = datetime.now(timezone.utc).isoformat()
    execution_dir: Path = settings.storage_dir / domain / execution_id
    screenshots_dir: Path = execution_dir / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    record = ExecutionRecord(
        execution_id=execution_id,
        domain=domain,
        website_url=url,
        execution_timestamp=timestamp,
        metadata_path=_to_portable_path(execution_dir / "metadata.json", settings.storage_dir),
        status="running",
    )
    create_execution(settings.database_path, record)

    overall_timeout_s = max(10.0, (resolved.timeout_ms / 1000.0) * 3.0)
    if resolved.crawl_site:
        # Give every crawled page its own budget so whole-site captures are not cut off early.
        overall_timeout_s += resolved.max_crawl_pages * max(20.0, resolved.timeout_ms / 1000.0)
    started = time.perf_counter()

    try:
        running_loop = asyncio.get_running_loop()
        if sys.platform == "win32" and not isinstance(running_loop, asyncio.ProactorEventLoop):
            result = await asyncio.to_thread(
                _run_in_proactor_loop,
                url,
                resolved,
                screenshots_dir,
                settings.storage_dir,
                settings.allow_private_urls,
                overall_timeout_s,
            )
        else:
            result = await _capture_with_timeout(
                url=url,
                options=resolved,
                screenshots_dir=screenshots_dir,
                storage_dir=settings.storage_dir,
                allow_private_urls=settings.allow_private_urls,
                overall_timeout_s=overall_timeout_s,
            )

        (
            page_title,
            final_url,
            viewport_path,
            full_page_path,
            scroll_paths,
            page_paths,
            vp_dims,
            fp_dims,
            pages_captured,
            load_more_clicks,
        ) = result
        record.page_title = page_title
        record.final_url = final_url
        record.viewport_screenshot_path = viewport_path
        record.full_page_screenshot_path = full_page_path
        record.scroll_screenshot_paths = scroll_paths
        record.page_screenshot_paths = page_paths
        record.viewport_dimensions = vp_dims
        record.full_page_dimensions = fp_dims
        record.pages_captured = pages_captured
        record.load_more_clicks = load_more_clicks
        record.status = "completed"
    except TimeoutError:
        logger.warning("Capture timed out after %.1fs for %s (execution_id=%s)", overall_timeout_s, url, execution_id)
        record.status = "failed"
        record.error_details = f"TimeoutError: Capture exceeded {overall_timeout_s:.1f}s timeout and browser resources were cleaned up."
    except Exception:
        logger.exception("Capture failed for %s (execution_id=%s)", url, execution_id)
        record.status = "failed"
        record.error_details = traceback.format_exc()
    finally:
        record.duration_seconds = round(time.perf_counter() - started, 2)
        with suppress(Exception):
            _write_metadata_json(execution_dir, record)

    update_execution(settings.database_path, record)
    return record


async def capture_websites(
    urls: list[str],
    options: CaptureOptions,
    settings: Settings,
) -> list[ExecutionRecord]:
    """Capture screenshots sequentially for one or more URLs."""
    results: list[ExecutionRecord] = []
    for url in urls:
        result = await capture_website(url=url, options=options, settings=settings)
        results.append(result)
    return results
