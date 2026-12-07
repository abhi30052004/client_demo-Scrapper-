"""Monitoring orchestration, Playwright capture adapter, noise confirmation, and isolated scheduler."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from PIL import Image
from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError

from app.browser import BrowserSession, dismiss_popups, navigate_to_url
from app.capture import scroll_and_wait
from app.journey_engine import JourneyBlockedError, assert_safe_page_state

from .analyzer import (
    analyze_semantic_dom_diff,
    analyze_visual_diff,
    classify_tier1,
    confirm_persistent_changes,
    compute_fingerprints,
    extract_dom_snapshot,
    screenshot_dimension_change,
    summarize_classifications,
)
from .storage import (
    ChangedRegion,
    MonitorCheckRecord,
    MonitorSettings,
    MonitorStorage,
    MonitorTarget,
    MonitorTargetConfig,
    SemanticChange,
    compute_next_run_iso,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

DISABLE_ANIMATIONS_CSS = """
*, *::before, *::after {
    animation-duration: 0s !important;
    animation-delay: 0s !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0s !important;
    transition-delay: 0s !important;
    scroll-behavior: auto !important;
}
"""

LIVE_ELEMENTS_JS = """
() => {
    const out = [];
    const nodes = document.querySelectorAll(
        'img, canvas, svg, button, a[href], [data-testid], [data-product-id], [data-sku], [class*="product" i], [class*="price" i], h1, h2, h3'
    );
    const limit = Math.min(nodes.length, 400);
    for (let i = 0; i < limit; i++) {
        const el = nodes[i];
        const rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) continue;
        const stableId =
            el.getAttribute('data-testid') ||
            el.getAttribute('data-product-id') ||
            el.getAttribute('data-sku') ||
            el.id ||
            '';
        out.push({
            tag: el.tagName.toLowerCase(),
            kind: el.tagName.toLowerCase(),
            stable_id: stableId,
            href: el.getAttribute('href') || '',
            src: el.getAttribute('src') || el.getAttribute('data-src') || '',
            alt: el.getAttribute('alt') || '',
            text: (el.innerText || el.textContent || '').trim().slice(0, 140),
            bbox: [
                Math.max(0, Math.round(rect.left + window.scrollX)),
                Math.max(0, Math.round(rect.top + window.scrollY)),
                Math.round(rect.width),
                Math.round(rect.height),
            ],
        });
    }
    return out;
}
"""


@dataclass(slots=True)
class CapturedPageState:
    """Captured DOM HTML, live element bounding boxes, screenshot PNG, and page metadata."""

    url: str
    final_url: str
    page_title: str
    html: str
    screenshot_bytes: bytes
    screenshot_width: int
    screenshot_height: int
    live_elements: list[dict[str, Any]]
    captured_at: str


CaptureCallback = Callable[
    [MonitorTarget, MonitorSettings],
    Awaitable[tuple[CapturedPageState, Callable[[], Awaitable[CapturedPageState]] | None]],
]


async def _disable_page_animations(page: Page) -> None:
    """Disable CSS transitions/animations and pause Web Animations where practical."""
    with suppress(Exception):
        await page.add_style_tag(content=DISABLE_ANIMATIONS_CSS)
    with suppress(Exception):
        await page.evaluate(
            """
            () => {
                if (typeof document.getAnimations === 'function') {
                    for (const anim of document.getAnimations()) {
                        try { anim.pause(); } catch (_) {}
                    }
                }
            }
            """
        )


async def _read_page_state(page: Page, target_url: str) -> CapturedPageState:
    """Extract DOM HTML, live element coordinates, and full-page PNG from an open page."""
    await assert_safe_page_state(page)
    page_title = await page.title()
    final_url = page.url
    html = await page.content()
    live_elements: list[dict[str, Any]] = []
    with suppress(Exception):
        live_elements = await page.evaluate(LIVE_ELEMENTS_JS)
    screenshot_bytes = await page.screenshot(full_page=True, type="png")
    with Image.open(BytesIO(screenshot_bytes)) as im:
        width, height = im.width, im.height
    return CapturedPageState(
        url=target_url,
        final_url=final_url,
        page_title=page_title,
        html=html,
        screenshot_bytes=screenshot_bytes,
        screenshot_width=width,
        screenshot_height=height,
        live_elements=live_elements,
        captured_at=utc_now_iso(),
    )


async def _capture_and_evaluate_with_playwright(
    target: MonitorTarget,
    settings: MonitorSettings,
    *,
    has_baseline: bool,
    baseline_fp: Any | None,
    baseline_dom: dict[str, Any] | None,
    baseline_png: bytes | None,
) -> dict[str, Any]:
    """Run capture + optional same-session noise confirmation inside one BrowserSession."""
    allow_private = (
        settings.allow_private_urls
        if target.allow_private_urls is None
        else target.allow_private_urls
    )
    overall_timeout_s = max(15.0, (target.timeout_ms / 1000.0) * 3.0)

    async def _run() -> dict[str, Any]:
        async with BrowserSession(
            headless=settings.default_headless,
            viewport_width=target.viewport_width,
            viewport_height=target.viewport_height,
            allow_private_urls=allow_private,
        ) as session:
            assert session.page is not None
            page = session.page

            await navigate_to_url(
                page,
                target.url,
                timeout_ms=target.timeout_ms,
                allow_private_urls=allow_private,
            )
            await assert_safe_page_state(page)
            await dismiss_popups(page)

            if target.disable_animations:
                await _disable_page_animations(page)

            if target.wait_after_load_ms > 0:
                await page.wait_for_timeout(target.wait_after_load_ms)
                await dismiss_popups(page)

            if target.scroll_to_load:
                await scroll_and_wait(page)
                if target.disable_animations:
                    await _disable_page_animations(page)

            with suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state("networkidle", timeout=4000)

            initial_state = await _read_page_state(page, target.url)
            initial_snapshot = extract_dom_snapshot(
                initial_state.html,
                url=initial_state.final_url,
                page_title=initial_state.page_title,
                live_elements=initial_state.live_elements,
            )
            initial_fp = compute_fingerprints(initial_snapshot, initial_state.screenshot_bytes)

            if not has_baseline or baseline_fp is None:
                return {
                    "state": initial_state,
                    "snapshot": initial_snapshot,
                    "fingerprints": initial_fp,
                    "confirm_state": None,
                    "confirm_snapshot": None,
                }

            tier1 = classify_tier1(
                baseline_fp,
                initial_fp,
                phash_threshold=settings.phash_threshold,
            )
            if tier1 == "no_change" or not target.confirm_noise:
                return {
                    "state": initial_state,
                    "snapshot": initial_snapshot,
                    "fingerprints": initial_fp,
                    "confirm_state": None,
                    "confirm_snapshot": None,
                }

            # Re-use the same Playwright session for noise confirmation after a brief wait.
            if target.noise_confirm_delay_ms > 0:
                await page.wait_for_timeout(target.noise_confirm_delay_ms)
            confirm_state = await _read_page_state(page, target.url)
            confirm_snapshot = extract_dom_snapshot(
                confirm_state.html,
                url=confirm_state.final_url,
                page_title=confirm_state.page_title,
                live_elements=confirm_state.live_elements,
            )
            return {
                "state": initial_state,
                "snapshot": initial_snapshot,
                "fingerprints": initial_fp,
                "confirm_state": confirm_state,
                "confirm_snapshot": confirm_snapshot,
            }

    return await asyncio.wait_for(_run(), timeout=overall_timeout_s)


def _run_playwright_in_proactor(
    target: MonitorTarget,
    settings: MonitorSettings,
    has_baseline: bool,
    baseline_fp: Any | None,
    baseline_dom: dict[str, Any] | None,
    baseline_png: bytes | None,
) -> dict[str, Any]:
    """Run Playwright inside a Windows ProactorEventLoop when caller runs on SelectorEventLoop.

    asyncio.Runner is used because asyncio.run() only accepts loop_factory on Python 3.12+.
    """
    with asyncio.Runner(loop_factory=asyncio.ProactorEventLoop) as runner:  # type: ignore[attr-defined]
        return runner.run(
            _capture_and_evaluate_with_playwright(
                target,
                settings,
                has_baseline=has_baseline,
                baseline_fp=baseline_fp,
                baseline_dom=baseline_dom,
                baseline_png=baseline_png,
            )
        )


class ChangeMonitorService:
    """Executes the full website change-detection pipeline for configured targets."""

    def __init__(
        self,
        storage: MonitorStorage | None = None,
        settings: MonitorSettings | None = None,
        *,
        capture_fn: CaptureCallback | None = None,
    ) -> None:
        self.settings = settings or (storage.settings if storage else MonitorSettings())
        self.storage = storage or MonitorStorage(self.settings)
        self.capture_fn = capture_fn
        # One scan or screenshot batch per target at a time (they share the page baselines).
        self._target_locks: dict[tuple[int, str], asyncio.Lock] = {}

    def _target_lock(self, target_id: str) -> asyncio.Lock:
        key = (id(asyncio.get_running_loop()), target_id)
        lock = self._target_locks.get(key)
        if lock is None:
            lock = self._target_locks[key] = asyncio.Lock()
        return lock

    def register_target(self, config: MonitorTargetConfig) -> MonitorTarget:
        """Create or update a monitored website target."""
        return self.storage.upsert_target(config)

    async def _acquire_capture(
        self,
        target: MonitorTarget,
        *,
        has_baseline: bool,
        baseline_fp: Any | None,
        baseline_dom: dict[str, Any] | None,
        baseline_png: bytes | None,
    ) -> dict[str, Any]:
        if self.capture_fn is not None:
            initial_state, confirm_cb = await self.capture_fn(target, self.settings)
            initial_snapshot = extract_dom_snapshot(
                initial_state.html,
                url=initial_state.final_url,
                page_title=initial_state.page_title,
                live_elements=initial_state.live_elements,
            )
            initial_fp = compute_fingerprints(initial_snapshot, initial_state.screenshot_bytes)
            confirm_state = None
            confirm_snapshot = None
            if has_baseline and baseline_fp is not None and target.confirm_noise and confirm_cb is not None:
                tier1 = classify_tier1(
                    baseline_fp,
                    initial_fp,
                    phash_threshold=self.settings.phash_threshold,
                )
                if tier1 != "no_change":
                    if target.noise_confirm_delay_ms > 0:
                        await asyncio.sleep(target.noise_confirm_delay_ms / 1000.0)
                    confirm_state = await confirm_cb()
                    confirm_snapshot = extract_dom_snapshot(
                        confirm_state.html,
                        url=confirm_state.final_url,
                        page_title=confirm_state.page_title,
                        live_elements=confirm_state.live_elements,
                    )
            return {
                "state": initial_state,
                "snapshot": initial_snapshot,
                "fingerprints": initial_fp,
                "confirm_state": confirm_state,
                "confirm_snapshot": confirm_snapshot,
            }

        running_loop = asyncio.get_running_loop()
        if sys.platform == "win32" and not isinstance(running_loop, asyncio.ProactorEventLoop):
            return await asyncio.to_thread(
                _run_playwright_in_proactor,
                target,
                self.settings,
                has_baseline,
                baseline_fp,
                baseline_dom,
                baseline_png,
            )
        return await _capture_and_evaluate_with_playwright(
            target,
            self.settings,
            has_baseline=has_baseline,
            baseline_fp=baseline_fp,
            baseline_dom=baseline_dom,
            baseline_png=baseline_png,
        )

    async def run_check(self, target_id: str) -> MonitorCheckRecord:
        """Run a full monitoring check against a target and update check/version storage."""
        target = self.storage.get_target(target_id)
        if target is None:
            raise KeyError(f"Monitor target '{target_id}' not found.")

        if target.crawl_site and self.capture_fn is None:
            return await self._run_site_check(target)

        started = time.perf_counter()
        check_id = str(uuid.uuid4())
        checked_at = utc_now_iso()
        latest_version = self.storage.get_latest_version(target_id)
        baseline_num = latest_version.version_number if latest_version else None

        try:
            baseline_dom = (
                self.storage.load_dom_snapshot(latest_version) if latest_version else None
            )
            baseline_png = (
                self.storage.load_screenshot_bytes(latest_version) if latest_version else None
            )
            captured = await self._acquire_capture(
                target,
                has_baseline=latest_version is not None,
                baseline_fp=latest_version.fingerprints if latest_version else None,
                baseline_dom=baseline_dom,
                baseline_png=baseline_png,
            )
            state: CapturedPageState = captured["state"]
            snapshot: dict[str, Any] = captured["snapshot"]
            fingerprints = captured["fingerprints"]
            confirm_state: CapturedPageState | None = captured["confirm_state"]
            confirm_snapshot: dict[str, Any] | None = captured["confirm_snapshot"]

            if latest_version is None:
                saved_v1, _ = self.storage.save_version(
                    target_id=target_id,
                    url=target.url,
                    final_url=state.final_url,
                    page_title=state.page_title,
                    captured_at=state.captured_at,
                    fingerprints=fingerprints,
                    normalized_dom_payload=snapshot,
                    screenshot_bytes=state.screenshot_bytes,
                    screenshot_width=state.screenshot_width,
                    screenshot_height=state.screenshot_height,
                    change_classifications=[],
                    changed_regions=[],
                    change_summary={"baseline": True},
                )
                record = MonitorCheckRecord(
                    check_id=check_id,
                    target_id=target_id,
                    checked_at=checked_at,
                    duration_seconds=round(time.perf_counter() - started, 3),
                    status="baseline_saved",
                    baseline_version_number=None,
                    new_version_number=saved_v1.version_number,
                    url=target.url,
                    final_url=state.final_url,
                    page_title=state.page_title,
                    fingerprints=fingerprints,
                    tier1_decision="baseline",
                )
                return self._finalize_check(target, record)

            tier1 = classify_tier1(
                latest_version.fingerprints,
                fingerprints,
                phash_threshold=self.settings.phash_threshold,
            )

            if tier1 == "no_change":
                record = MonitorCheckRecord(
                    check_id=check_id,
                    target_id=target_id,
                    checked_at=checked_at,
                    duration_seconds=round(time.perf_counter() - started, 3),
                    status="unchanged",
                    baseline_version_number=baseline_num,
                    new_version_number=None,
                    url=target.url,
                    final_url=state.final_url,
                    page_title=state.page_title,
                    fingerprints=fingerprints,
                    tier1_decision="no_change",
                )
                return self._finalize_check(target, record)

            assert baseline_dom is not None and baseline_png is not None
            semantic_changes: list[SemanticChange] = []
            changed_regions: list[ChangedRegion] = []
            ocr_findings: list[dict[str, Any]] = []
            ssim_score: float | None = None
            visual_diff_ratio: float | None = None

            if tier1 in {"dom_only", "both"}:
                semantic_changes = analyze_semantic_dom_diff(baseline_dom, snapshot)

            if tier1 in {"visual_only", "both"}:
                ssim_score, visual_diff_ratio, changed_regions, ocr_findings = analyze_visual_diff(
                    baseline_png,
                    state.screenshot_bytes,
                    settings=self.settings,
                    visual_elements=snapshot.get("visual_elements"),
                    dom_only_visual_hint=(tier1 == "visual_only"),
                )

            noise_filtered_count = 0
            if (
                target.confirm_noise
                and confirm_state is not None
                and confirm_snapshot is not None
                and (semantic_changes or changed_regions)
            ):
                changed_regions, semantic_changes, noise_filtered_count = confirm_persistent_changes(
                    baseline_png=baseline_png,
                    initial_regions=changed_regions,
                    initial_semantic_changes=semantic_changes,
                    confirm_png=confirm_state.screenshot_bytes,
                    confirm_snapshot=confirm_snapshot,
                    baseline_snapshot=baseline_dom,
                    settings=self.settings,
                )
                # Use confirmed capture artifacts when persisting confirmed changes.
                state = confirm_state
                snapshot = confirm_snapshot
                fingerprints = compute_fingerprints(snapshot, state.screenshot_bytes)

            if not semantic_changes and not changed_regions:
                record = MonitorCheckRecord(
                    check_id=check_id,
                    target_id=target_id,
                    checked_at=checked_at,
                    duration_seconds=round(time.perf_counter() - started, 3),
                    status="unchanged",
                    baseline_version_number=baseline_num,
                    new_version_number=None,
                    url=target.url,
                    final_url=state.final_url,
                    page_title=state.page_title,
                    fingerprints=fingerprints,
                    tier1_decision=tier1,
                    ssim_score=ssim_score,
                    visual_diff_ratio=visual_diff_ratio,
                    ocr_findings=ocr_findings,
                    noise_filtered_count=noise_filtered_count,
                )
                return self._finalize_check(target, record)

            classifications = summarize_classifications(
                semantic_changes,
                changed_regions,
                ocr_findings,
            )
            saved_version, created = self.storage.save_version(
                target_id=target_id,
                url=target.url,
                final_url=state.final_url,
                page_title=state.page_title,
                captured_at=state.captured_at,
                fingerprints=fingerprints,
                normalized_dom_payload=snapshot,
                screenshot_bytes=state.screenshot_bytes,
                screenshot_width=state.screenshot_width,
                screenshot_height=state.screenshot_height,
                change_classifications=classifications,
                changed_regions=changed_regions,
                change_summary={
                    "baseline_version": baseline_num,
                    "tier1_decision": tier1,
                    "ssim_score": ssim_score,
                    "visual_diff_ratio": visual_diff_ratio,
                    "semantic_change_count": len(semantic_changes),
                    "changed_region_count": len(changed_regions),
                    "ocr_findings": ocr_findings,
                    "noise_filtered_count": noise_filtered_count,
                    # Screenshots are compared at 1:1 scale; a size difference is reported, not hidden.
                    "screenshot_dimension_change": screenshot_dimension_change(
                        baseline_png, state.screenshot_bytes
                    ),
                },
            )
            record = MonitorCheckRecord(
                check_id=check_id,
                target_id=target_id,
                checked_at=checked_at,
                duration_seconds=round(time.perf_counter() - started, 3),
                status="changed" if created else "unchanged",
                baseline_version_number=baseline_num,
                new_version_number=saved_version.version_number if created else None,
                url=target.url,
                final_url=state.final_url,
                page_title=state.page_title,
                fingerprints=fingerprints,
                tier1_decision=tier1,
                ssim_score=ssim_score,
                visual_diff_ratio=visual_diff_ratio,
                change_classifications=classifications,
                changed_regions=changed_regions,
                semantic_changes=semantic_changes,
                ocr_findings=ocr_findings,
                noise_filtered_count=noise_filtered_count,
            )
            return self._finalize_check(target, record)

        except JourneyBlockedError as exc:
            logger.warning("Change monitor blocked by anti-bot gate for %s: %s", target.url, exc)
            record = MonitorCheckRecord(
                check_id=check_id,
                target_id=target_id,
                checked_at=checked_at,
                duration_seconds=round(time.perf_counter() - started, 3),
                status="blocked",
                baseline_version_number=baseline_num,
                url=target.url,
                error_details=str(exc),
            )
            return self._finalize_check(target, record)

        except TimeoutError:
            logger.warning("Change monitor timed out for %s", target.url)
            record = MonitorCheckRecord(
                check_id=check_id,
                target_id=target_id,
                checked_at=checked_at,
                duration_seconds=round(time.perf_counter() - started, 3),
                status="failed",
                baseline_version_number=baseline_num,
                url=target.url,
                error_details="TimeoutError: Monitoring capture exceeded timeout; baseline preserved.",
            )
            return self._finalize_check(target, record)

        except Exception:
            logger.exception("Change monitor failed for %s", target.url)
            record = MonitorCheckRecord(
                check_id=check_id,
                target_id=target_id,
                checked_at=checked_at,
                duration_seconds=round(time.perf_counter() - started, 3),
                status="failed",
                baseline_version_number=baseline_num,
                url=target.url,
                error_details=traceback.format_exc(),
            )
            return self._finalize_check(target, record)

    async def _run_site_check(self, target: MonitorTarget) -> MonitorCheckRecord:
        """Whole-site, structure-first check: crawl -> scrape -> compare -> locate -> screenshot -> save."""
        from .site_monitor import run_site_check

        started = time.perf_counter()
        checked_at = utc_now_iso()

        def _failure(status: str, details: str) -> MonitorCheckRecord:
            return MonitorCheckRecord(
                check_id=str(uuid.uuid4()),
                target_id=target.target_id,
                checked_at=checked_at,
                duration_seconds=round(time.perf_counter() - started, 3),
                status=status,  # type: ignore[arg-type]
                baseline_version_number=target.latest_version or None,
                url=target.url,
                error_details=details,
                mode="site",
            )

        try:
            async with self._target_lock(target.target_id):
                record = await run_site_check(target, self.settings, self.storage)
        except JourneyBlockedError as exc:
            logger.warning("Site monitor blocked by anti-bot gate for %s: %s", target.url, exc)
            record = _failure("blocked", str(exc))
        except TimeoutError:
            logger.warning("Site monitor timed out for %s", target.url)
            record = _failure(
                "failed",
                "TimeoutError: Site crawl exceeded its time budget; lower 'max pages' or check the site.",
            )
        except Exception:
            logger.exception("Site monitor failed for %s", target.url)
            record = _failure("failed", traceback.format_exc())
        return self._finalize_check(target, record)

    async def process_screenshot_backlog(
        self, target_id: str, *, limit: int | None = None
    ) -> dict[str, Any]:
        """Capture queued baseline screenshots for pages that only have a structural baseline."""
        from .site_monitor import process_screenshot_backlog

        target = self.storage.get_target(target_id)
        if target is None:
            raise KeyError(f"Monitor target '{target_id}' not found.")
        if not target.crawl_site:
            return {"skipped": "single-page targets always store a screenshot per version"}
        async with self._target_lock(target_id):
            return await process_screenshot_backlog(target, self.settings, self.storage, limit=limit)

    def _finalize_check(self, target: MonitorTarget, record: MonitorCheckRecord) -> MonitorCheckRecord:
        self.storage.record_check(record)
        interval = target.interval_seconds
        if record.scan_status == "interrupted" and target.strategy.resume_interrupted_scans:
            # Resume an interrupted large-site scan soon instead of waiting a full interval.
            interval = min(interval, self.settings.resume_delay_seconds)
        self.storage.update_target_schedule(
            target.target_id,
            checked_at=record.checked_at,
            next_run_at=compute_next_run_iso(interval),
        )
        return record


class MonitorScheduler:
    """Isolated async interval scheduler supporting 15m, 1h, 1d, and custom intervals."""

    def __init__(
        self,
        service: ChangeMonitorService,
        *,
        poll_interval_seconds: float = 30.0,
    ) -> None:
        self.service = service
        self.poll_interval_seconds = max(0.05, poll_interval_seconds)
        self._semaphore = asyncio.Semaphore(service.settings.max_concurrent_checks)
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def run_due_targets(self, now_iso: str | None = None) -> list[MonitorCheckRecord]:
        """Run checks for all enabled targets whose next_run_at is due."""
        due_targets = self.service.storage.list_due_targets(now_iso=now_iso)
        if not due_targets:
            return []

        async def _guarded_run(target_id: str) -> MonitorCheckRecord:
            async with self._semaphore:
                return await self.service.run_check(target_id)

        return list(await asyncio.gather(*(_guarded_run(t.target_id) for t in due_targets)))

    async def run_screenshot_backlogs(self) -> dict[str, dict[str, Any]]:
        """Process one background screenshot batch run for every site target with queued pages."""
        if not self.service.settings.background_screenshots_enabled:
            return {}
        stats: dict[str, dict[str, Any]] = {}
        for target in self.service.storage.list_targets(enabled_only=True):
            if not target.crawl_site or not target.strategy.background_screenshots:
                continue
            if not self.service.storage.screenshot_job_counts(target.target_id).get("pending"):
                continue
            async with self._semaphore:
                try:
                    stats[target.target_id] = await self.service.process_screenshot_backlog(target.target_id)
                except Exception:
                    logger.exception("Background screenshot batch failed for %s", target.url)
        return stats

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_due_targets()
            except Exception:
                logger.exception("Error during monitor scheduler tick.")
            try:
                await self.run_screenshot_backlogs()
            except Exception:
                logger.exception("Error during background screenshot batch.")
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.poll_interval_seconds,
                )

    def start(self) -> None:
        """Start the isolated background monitoring loop when explicitly requested."""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Stop the monitoring scheduler gracefully."""
        self._stop_event.set()
        if self._task is not None:
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
