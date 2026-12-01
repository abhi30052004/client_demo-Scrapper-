"""Standalone FastAPI server for the isolated Website Change Monitoring System."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import closing, asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from .api import (
    _get_version_by_id,
    _validate_safe_id,
    create_monitor_router,
    router as default_monitor_router,
)
from .monitor import ChangeMonitorService, MonitorScheduler
from .storage import MonitorSettings, MonitorStorage

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8001
ALLOWED_CORS_ORIGINS: list[str] = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:4173",
    "http://127.0.0.1:4173",
]


def _resolve_safe_version_screenshot(
    storage: MonitorStorage,
    version_id: str,
) -> tuple[Path, int]:
    """Resolve and strictly confine a stored version screenshot PNG inside storage_dir/targets."""
    _validate_safe_id(version_id, "version_id")
    version, _ = _get_version_by_id(storage, version_id)
    if version is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Monitor version '{version_id}' not found.",
        )

    storage_root = storage.settings.storage_dir.resolve()
    targets_root = (storage_root / "targets").resolve()
    resolved = storage.resolve_artifact_path(version.screenshot_path).resolve()

    if (
        resolved == targets_root
        or not resolved.is_relative_to(targets_root)
        or resolved.suffix.lower() != ".png"
        or resolved.name != "screenshot.png"
        or not resolved.is_file()
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Screenshot for version '{version_id}' not found.",
        )
    return resolved, version.version_number


def create_monitor_app(
    *,
    service: ChangeMonitorService | None = None,
    scheduler: MonitorScheduler | None = None,
    settings: MonitorSettings | None = None,
) -> FastAPI:
    """Create the standalone FastAPI application for website change monitoring."""
    resolved_settings = settings or (service.settings if service else MonitorSettings())
    resolved_storage = service.storage if service else MonitorStorage(resolved_settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        resolved_storage.init_db()
        yield

    monitor_app = FastAPI(
        title="Website Change Detection & Monitoring API",
        version="0.1.0",
        lifespan=lifespan,
    )

    monitor_app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_CORS_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    if service is None and scheduler is None and settings is None:
        monitor_app.include_router(default_monitor_router)
    else:
        monitor_app.include_router(
            create_monitor_router(
                service=service,
                scheduler=scheduler,
                settings=resolved_settings,
            )
        )

    @monitor_app.get("/api/monitor/health", tags=["change-monitor"])
    async def monitor_health() -> dict[str, object]:
        """Verify standalone monitor SQLite database connectivity."""
        resolved_storage.init_db()
        with closing(resolved_storage._connect()) as conn:
            row = conn.execute("SELECT 1").fetchone()
        db_ok = row is not None and row[0] == 1
        return {
            "status": "ok" if db_ok else "degraded",
            "database_connected": db_ok,
            "database_path": resolved_storage.settings.database_path.name,
            "storage_dir": resolved_storage.settings.storage_dir.name,
        }

    @monitor_app.get(
        "/api/monitor/versions/{version_id}/screenshot",
        tags=["change-monitor"],
    )
    async def serve_monitor_version_screenshot(
        version_id: str,
        download: bool = Query(default=False),
    ) -> FileResponse:
        """Safely serve a stored PNG screenshot belonging to a monitoring version."""
        screenshot_path, version_number = _resolve_safe_version_screenshot(
            resolved_storage,
            version_id,
        )
        headers = (
            {
                "Content-Disposition": (
                    f'attachment; filename="v{version_number}_{version_id}.png"'
                )
            }
            if download
            else None
        )
        return FileResponse(
            path=screenshot_path,
            media_type="image/png",
            headers=headers,
        )

    return monitor_app


app = create_monitor_app()


if __name__ == "__main__":
    uvicorn.run(
        "app.change_monitor.server:app",
        host=DEFAULT_HOST,
        port=DEFAULT_PORT,
        reload=False,
    )
