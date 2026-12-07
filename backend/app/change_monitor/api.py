"""Isolated FastAPI APIRouter and programmatic scheduler controls for change monitoring."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from contextlib import closing
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .monitor import ChangeMonitorService, MonitorScheduler
from .storage import (
    ChangedRegion,
    CrawlQueueItem,
    MonitorCheckRecord,
    MonitorErrorRecord,
    MonitorScanRecord,
    ScreenshotRecord,
    MonitorPageRecord,
    MonitorPageVersionRecord,
    MonitorSettings,
    MonitorStorage,
    MonitorTarget,
    MonitorTargetConfig,
    MonitorVersionRecord,
    SemanticChange,
)

logger = logging.getLogger(__name__)
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


class MonitorTargetListResponse(BaseModel):
    """Response payload for GET /api/monitor/targets."""

    total: int
    targets: list[MonitorTarget]


class MonitorChecksResponse(BaseModel):
    """Response payload for GET /api/monitor/targets/{target_id}/checks."""

    target_id: str
    total: int
    checks: list[MonitorCheckRecord]


class MonitorVersionsResponse(BaseModel):
    """Response payload for GET /api/monitor/targets/{target_id}/versions."""

    target_id: str
    total: int
    versions: list[MonitorVersionRecord]


class MonitorVersionDetailResponse(BaseModel):
    """Response payload for GET /api/monitor/versions/{version_id}."""

    version: MonitorVersionRecord
    change_classifications: list[str] = Field(default_factory=list)
    changed_regions: list[ChangedRegion] = Field(default_factory=list)
    semantic_changes: list[SemanticChange] = Field(default_factory=list)
    change_summary: dict[str, Any] = Field(default_factory=dict)


class MonitorPagesResponse(BaseModel):
    """Response payload for GET /api/monitor/targets/{target_id}/pages."""

    target_id: str
    total: int
    pages: list[MonitorPageRecord]


class MonitorPageHistoryResponse(BaseModel):
    """Response payload for GET /api/monitor/targets/{target_id}/history."""

    target_id: str
    total: int
    versions: list[MonitorPageVersionRecord]


class MonitorDeleteResponse(BaseModel):
    """Response payload for DELETE /api/monitor/targets/{target_id}."""

    status: str
    target_id: str


class MonitorScansResponse(BaseModel):
    target_id: str
    total: int
    scans: list[MonitorScanRecord]


class MonitorQueueResponse(BaseModel):
    scan: MonitorScanRecord
    counts: dict[str, int]
    items: list[CrawlQueueItem]


class PageScreenshotState(BaseModel):
    page_key: str
    url: str
    status: str
    screenshot_status: str
    screenshot_priority: str | None = None
    latest_screenshot: str | None = None
    last_screenshot_at: str | None = None
    baseline_version: int | None = None


class MonitorScreenshotStatusResponse(BaseModel):
    target_id: str
    coverage: dict[str, Any]
    pages: list[PageScreenshotState]


class MonitorScreenshotListResponse(BaseModel):
    target_id: str
    total: int
    screenshots: list[ScreenshotRecord]


class MonitorErrorsResponse(BaseModel):
    target_id: str
    total: int
    errors: list[MonitorErrorRecord]


class _MonitorRuntime:
    """Isolated runtime state for change-monitor API calls and optional scheduler control."""

    def __init__(
        self,
        service: ChangeMonitorService | None = None,
        scheduler: MonitorScheduler | None = None,
        settings: MonitorSettings | None = None,
    ) -> None:
        self.settings = settings or (service.settings if service else MonitorSettings())
        self.storage = service.storage if service else MonitorStorage(self.settings)
        self.service = service or ChangeMonitorService(
            storage=self.storage,
            settings=self.settings,
        )
        self.scheduler = scheduler or MonitorScheduler(self.service)
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None

    def get_semaphore(self) -> asyncio.Semaphore:
        """Return a check-concurrency semaphore bound to the active event loop."""
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is not loop:
            self._semaphore = asyncio.Semaphore(self.settings.max_concurrent_checks)
            self._semaphore_loop = loop
        return self._semaphore


_default_runtime = _MonitorRuntime()


def start_monitor_scheduler(
    scheduler: MonitorScheduler | None = None,
) -> MonitorScheduler:
    """Programmatically start the isolated MonitorScheduler (never called automatically)."""
    target_scheduler = scheduler or _default_runtime.scheduler
    target_scheduler.start()
    return target_scheduler


async def stop_monitor_scheduler(
    scheduler: MonitorScheduler | None = None,
) -> None:
    """Programmatically stop the isolated MonitorScheduler."""
    target_scheduler = scheduler or _default_runtime.scheduler
    await target_scheduler.stop()


def get_monitor_scheduler_status(
    scheduler: MonitorScheduler | None = None,
) -> dict[str, Any]:
    """Return running state and poll interval for the isolated MonitorScheduler."""
    target_scheduler = scheduler or _default_runtime.scheduler
    task = target_scheduler._task
    running = task is not None and not task.done()
    return {
        "running": running,
        "poll_interval_seconds": target_scheduler.poll_interval_seconds,
    }


def _validate_safe_id(value: str, label: str) -> str:
    if not _SAFE_ID_RE.match(value):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {label}.",
        )
    return value


def _delete_target_from_storage(storage: MonitorStorage, target_id: str) -> bool:
    """Delete a target row (cascading versions/checks) and its artifact directory."""
    storage.init_db()
    with closing(storage._connect()) as conn, conn:
        cur = conn.execute(
            "DELETE FROM monitor_targets WHERE target_id = ?",
            (target_id,),
        )
        deleted = cur.rowcount > 0

    if not deleted:
        return False

    targets_root = (storage.settings.storage_dir / "targets").resolve()
    target_dir = (targets_root / target_id).resolve()
    if (
        target_dir != targets_root
        and target_dir.is_relative_to(targets_root)
        and target_dir.is_dir()
    ):
        try:
            shutil.rmtree(target_dir)
        except OSError:
            logger.exception("Failed to delete artifact directory for target %s", target_id)
    return True


def _get_version_by_id(
    storage: MonitorStorage,
    version_id: str,
) -> tuple[MonitorVersionRecord | None, list[SemanticChange]]:
    """Fetch a stored version by version_id and any linked semantic changes from monitor_checks."""
    storage.init_db()
    with closing(storage._connect()) as conn:
        row = conn.execute(
            "SELECT * FROM monitor_versions WHERE version_id = ?",
            (version_id,),
        ).fetchone()
        if row is None:
            return None, []
        version = storage._row_to_version(row)
        check_row = conn.execute(
            """
            SELECT * FROM monitor_checks
            WHERE target_id = ? AND new_version_number = ?
            ORDER BY checked_at DESC
            LIMIT 1
            """,
            (version.target_id, version.version_number),
        ).fetchone()
        semantic_changes = (
            storage._row_to_check(check_row).semantic_changes
            if check_row is not None
            else []
        )
    return version, semantic_changes


def create_monitor_router(
    *,
    service: ChangeMonitorService | None = None,
    scheduler: MonitorScheduler | None = None,
    settings: MonitorSettings | None = None,
) -> APIRouter:
    """Build an isolated FastAPI APIRouter wired to ChangeMonitorService and MonitorStorage."""
    runtime = (
        _default_runtime
        if service is None and scheduler is None and settings is None
        else _MonitorRuntime(service=service, scheduler=scheduler, settings=settings)
    )
    api_router = APIRouter(tags=["change-monitor"])

    @api_router.post(
        "/api/monitor/targets",
        response_model=MonitorTarget,
        status_code=status.HTTP_201_CREATED,
    )
    async def create_monitor_target(payload: MonitorTargetConfig) -> MonitorTarget:
        """Create or update a monitored website target with SSRF-safe URL validation."""
        if payload.target_id is not None:
            _validate_safe_id(payload.target_id, "target_id")
        try:
            return runtime.service.register_target(payload)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=str(exc),
            ) from exc

    @api_router.get("/api/monitor/targets", response_model=MonitorTargetListResponse)
    async def list_monitor_targets(
        enabled_only: bool = Query(default=False),
    ) -> MonitorTargetListResponse:
        """List registered website monitoring targets."""
        targets = runtime.storage.list_targets(enabled_only=enabled_only)
        return MonitorTargetListResponse(total=len(targets), targets=targets)

    @api_router.get("/api/monitor/targets/{target_id}", response_model=MonitorTarget)
    async def get_monitor_target(target_id: str) -> MonitorTarget:
        """Fetch details for a single monitoring target."""
        _validate_safe_id(target_id, "target_id")
        target = runtime.storage.get_target(target_id)
        if target is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Monitor target '{target_id}' not found.",
            )
        return target

    @api_router.delete(
        "/api/monitor/targets/{target_id}",
        response_model=MonitorDeleteResponse,
    )
    async def delete_monitor_target(target_id: str) -> MonitorDeleteResponse:
        """Delete a monitoring target, its check/version records, and stored artifacts."""
        _validate_safe_id(target_id, "target_id")
        if not _delete_target_from_storage(runtime.storage, target_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Monitor target '{target_id}' not found.",
            )
        return MonitorDeleteResponse(status="deleted", target_id=target_id)

    @api_router.post(
        "/api/monitor/targets/{target_id}/check",
        response_model=MonitorCheckRecord,
    )
    async def run_manual_monitor_check(target_id: str) -> MonitorCheckRecord:
        """Execute an on-demand monitoring check for the specified target."""
        _validate_safe_id(target_id, "target_id")
        if runtime.storage.get_target(target_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Monitor target '{target_id}' not found.",
            )
        async with runtime.get_semaphore():
            try:
                return await runtime.service.run_check(target_id)
            except KeyError as exc:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=str(exc),
                ) from exc

    @api_router.get(
        "/api/monitor/targets/{target_id}/checks",
        response_model=MonitorChecksResponse,
    )
    async def list_monitor_checks(
        target_id: str,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> MonitorChecksResponse:
        """List monitoring check history for a target."""
        _validate_safe_id(target_id, "target_id")
        if runtime.storage.get_target(target_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Monitor target '{target_id}' not found.",
            )
        checks = runtime.storage.list_checks(target_id, limit=limit)
        return MonitorChecksResponse(target_id=target_id, total=len(checks), checks=checks)

    @api_router.get(
        "/api/monitor/targets/{target_id}/versions",
        response_model=MonitorVersionsResponse,
    )
    async def list_monitor_versions(
        target_id: str,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> MonitorVersionsResponse:
        """List saved baseline and changed website versions for a target."""
        _validate_safe_id(target_id, "target_id")
        if runtime.storage.get_target(target_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Monitor target '{target_id}' not found.",
            )
        versions = runtime.storage.list_versions(target_id, limit=limit)
        return MonitorVersionsResponse(
            target_id=target_id,
            total=len(versions),
            versions=versions,
        )

    @api_router.get(
        "/api/monitor/versions/{version_id}",
        response_model=MonitorVersionDetailResponse,
    )
    async def get_monitor_version_detail(version_id: str) -> MonitorVersionDetailResponse:
        """Retrieve a specific website version along with its detected changes."""
        _validate_safe_id(version_id, "version_id")
        version, semantic_changes = _get_version_by_id(runtime.storage, version_id)
        if version is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Monitor version '{version_id}' not found.",
            )
        return MonitorVersionDetailResponse(
            version=version,
            change_classifications=version.change_classifications,
            changed_regions=version.changed_regions,
            semantic_changes=semantic_changes,
            change_summary=version.change_summary,
        )

    @api_router.get(
        "/api/monitor/targets/{target_id}/pages",
        response_model=MonitorPagesResponse,
    )
    async def list_monitor_pages(target_id: str) -> MonitorPagesResponse:
        """List every page discovered by whole-site monitoring for a target."""
        _validate_safe_id(target_id, "target_id")
        if runtime.storage.get_target(target_id) is None:
            raise HTTPException(status_code=404, detail=f"Monitor target '{target_id}' not found.")
        pages = runtime.storage.list_pages(target_id)
        return MonitorPagesResponse(target_id=target_id, total=len(pages), pages=pages)

    @api_router.get(
        "/api/monitor/targets/{target_id}/history",
        response_model=MonitorPageHistoryResponse,
    )
    async def list_monitor_page_history(
        target_id: str,
        page_key: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        include_uncommitted: bool = Query(default=False),
    ) -> MonitorPageHistoryResponse:
        """Per-page change history (baselines, changes, added/removed pages), newest first.

        By default only versions of successfully completed scans are listed; pass
        include_uncommitted=true to also see versions recorded by failed/interrupted scans.
        """
        _validate_safe_id(target_id, "target_id")
        if page_key is not None:
            _validate_safe_id(page_key, "page_key")
        _require_target(target_id)
        versions = runtime.storage.list_page_versions(
            target_id, page_key, limit=limit, include_uncommitted=include_uncommitted
        )
        return MonitorPageHistoryResponse(target_id=target_id, total=len(versions), versions=versions)

    def _require_target(target_id: str) -> None:
        _validate_safe_id(target_id, "target_id")
        if runtime.storage.get_target(target_id) is None:
            raise HTTPException(status_code=404, detail=f"Monitor target '{target_id}' not found.")

    @api_router.get("/api/monitor/targets/{target_id}/scans", response_model=MonitorScansResponse)
    async def list_monitor_scans(
        target_id: str, limit: int = Query(default=50, ge=1, le=500)
    ) -> MonitorScansResponse:
        """Scan status and timestamps (running / completed / interrupted / failed ...)."""
        _require_target(target_id)
        scans = runtime.storage.list_scans(target_id, limit=limit)
        return MonitorScansResponse(target_id=target_id, total=len(scans), scans=scans)

    @api_router.get("/api/monitor/scans/{scan_id}/queue", response_model=MonitorQueueResponse)
    async def get_monitor_scan_queue(
        scan_id: str,
        state: str | None = Query(default=None, pattern="^(pending|in_progress|done|failed|skipped)$"),
        limit: int = Query(default=500, ge=1, le=5000),
    ) -> MonitorQueueResponse:
        """The persistent crawl frontier of a scan (what a resumed scan continues from)."""
        _validate_safe_id(scan_id, "scan_id")
        scan = runtime.storage.get_scan(scan_id)
        if scan is None:
            raise HTTPException(status_code=404, detail=f"Scan '{scan_id}' not found.")
        return MonitorQueueResponse(
            scan=scan,
            counts=runtime.storage.queue_counts(scan_id),
            items=runtime.storage.list_queue(scan_id, state=state, limit=limit),
        )

    @api_router.get(
        "/api/monitor/targets/{target_id}/screenshots/status",
        response_model=MonitorScreenshotStatusResponse,
    )
    async def get_monitor_screenshot_status(target_id: str) -> MonitorScreenshotStatusResponse:
        """Which pages have screenshots and which only have structural baselines."""
        _require_target(target_id)
        pages = runtime.storage.list_pages(target_id)
        return MonitorScreenshotStatusResponse(
            target_id=target_id,
            coverage=runtime.storage.screenshot_coverage(target_id),
            pages=[
                PageScreenshotState(
                    page_key=p.page_key,
                    url=p.url,
                    status=p.status,
                    screenshot_status=p.screenshot_status,
                    screenshot_priority=p.screenshot_priority,
                    latest_screenshot=p.latest_screenshot,
                    last_screenshot_at=p.last_screenshot_at,
                    baseline_version=p.baseline_version,
                )
                for p in pages
            ],
        )

    @api_router.get(
        "/api/monitor/targets/{target_id}/screenshots",
        response_model=MonitorScreenshotListResponse,
    )
    async def list_monitor_screenshots(
        target_id: str,
        page_key: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=2000),
    ) -> MonitorScreenshotListResponse:
        """Every stored screenshot file (kind, reason, hash, size), newest first."""
        _require_target(target_id)
        if page_key is not None:
            _validate_safe_id(page_key, "page_key")
        shots = runtime.storage.list_screenshots(target_id, page_key, limit=limit)
        return MonitorScreenshotListResponse(target_id=target_id, total=len(shots), screenshots=shots)

    @api_router.post("/api/monitor/targets/{target_id}/screenshots/process")
    async def process_monitor_screenshot_backlog(
        target_id: str, limit: int | None = Query(default=None, ge=1, le=100000)
    ) -> dict[str, Any]:
        """Run one background screenshot batch run now (otherwise the scheduler does it)."""
        _require_target(target_id)
        async with runtime.get_semaphore():
            return await runtime.service.process_screenshot_backlog(target_id, limit=limit)

    @api_router.get("/api/monitor/targets/{target_id}/errors", response_model=MonitorErrorsResponse)
    async def list_monitor_errors(
        target_id: str,
        scan_id: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=2000),
    ) -> MonitorErrorsResponse:
        """Load / scrape / screenshot errors, one row per attempt (retries included)."""
        _require_target(target_id)
        if scan_id is not None:
            _validate_safe_id(scan_id, "scan_id")
        errors = runtime.storage.list_errors(target_id, scan_id=scan_id, limit=limit)
        return MonitorErrorsResponse(target_id=target_id, total=len(errors), errors=errors)

    @api_router.get("/api/monitor/targets/{target_id}/pages/{page_key}/elements")
    async def list_monitor_page_elements(
        target_id: str, page_key: str, version: int | None = Query(default=None, ge=1)
    ) -> dict[str, Any]:
        """Element-level fingerprints of a page version (default: its committed baseline)."""
        _require_target(target_id)
        _validate_safe_id(page_key, "page_key")
        rows = runtime.storage.list_element_fingerprints(target_id, page_key, version)
        return {"target_id": target_id, "page_key": page_key, "total": len(rows), "elements": rows}

    @api_router.get("/api/monitor/files/{file_path:path}")
    async def serve_monitor_file(file_path: str) -> FileResponse:
        """Serve a stored change screenshot (PNG), confined to the monitor targets directory."""
        targets_root = (runtime.storage.settings.storage_dir / "targets").resolve()
        resolved = runtime.storage.resolve_artifact_path(file_path).resolve()
        if (
            not resolved.is_relative_to(targets_root)
            or resolved.suffix.lower() != ".png"
            or not resolved.is_file()
        ):
            raise HTTPException(status_code=404, detail="File not found.")
        return FileResponse(path=resolved, media_type="image/png")

    return api_router


router = create_monitor_router()
