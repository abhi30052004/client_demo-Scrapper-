"""Isolated SQLite storage, configuration, and schemas for change monitoring."""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.config import sanitize_domain, validate_http_url

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
DEFAULT_MONITOR_STORAGE_DIR = BACKEND_DIR / "storage" / "change_monitor"
DEFAULT_MONITOR_DB_PATH = DEFAULT_MONITOR_STORAGE_DIR / "monitor.db"

IntervalPreset = Literal["15m", "1h", "1d", "custom"]
CheckStatus = Literal["baseline_saved", "unchanged", "changed", "failed", "blocked"]
Tier1Decision = Literal["baseline", "no_change", "dom_only", "visual_only", "both"]
ChangeType = Literal[
    "item_added",
    "item_deleted",
    "item_modified",
    "price_changed",
    "button_or_link_text_changed",
    "section_added_or_removed",
    "layout_or_ordering_changed",
    "text_content_changed",
    "css_or_visual_changed",
]

INTERVAL_SECONDS_MAP: dict[str, int] = {
    "15m": 15 * 60,
    "1h": 60 * 60,
    "1d": 24 * 60 * 60,
}


def resolve_interval_seconds(
    interval_preset: IntervalPreset,
    custom_interval_seconds: int | None = None,
) -> int:
    """Resolve a monitoring interval preset or custom duration into seconds."""
    if interval_preset in INTERVAL_SECONDS_MAP:
        return INTERVAL_SECONDS_MAP[interval_preset]
    if custom_interval_seconds is None or custom_interval_seconds < 1:
        raise ValueError("Custom interval requires custom_interval_seconds >= 1.")
    return custom_interval_seconds


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def compute_next_run_iso(interval_seconds: int, from_dt: datetime | None = None) -> str:
    """Return the next scheduled UTC timestamp given an interval in seconds."""
    base = from_dt or datetime.now(timezone.utc)
    return (base + timedelta(seconds=interval_seconds)).isoformat()


class MonitorSettings(BaseModel):
    """Local configuration for the isolated change monitoring package."""

    storage_dir: Path = Field(
        default_factory=lambda: Path(
            os.getenv("CHANGE_MONITOR_STORAGE_DIR", str(DEFAULT_MONITOR_STORAGE_DIR))
        )
    )
    database_path: Path = Field(
        default_factory=lambda: Path(
            os.getenv("CHANGE_MONITOR_DB_PATH", str(DEFAULT_MONITOR_DB_PATH))
        )
    )
    allow_private_urls: bool = Field(
        default_factory=lambda: os.getenv(
            "CHANGE_MONITOR_ALLOW_PRIVATE_URLS",
            os.getenv("SCRAPER_ALLOW_PRIVATE_URLS", "false"),
        ).lower()
        in {"1", "true", "yes"}
    )
    default_headless: bool = Field(
        default_factory=lambda: os.getenv("SCRAPER_HEADLESS", "true").lower()
        not in {"0", "false", "no"}
    )
    default_viewport_width: int = Field(default=1440, ge=320, le=3840)
    default_viewport_height: int = Field(default=900, ge=240, le=2160)
    default_timeout_ms: int = Field(default=30000, ge=1000, le=120000)
    default_wait_after_load_ms: int = Field(default=1500, ge=0, le=30000)
    max_concurrent_checks: int = Field(default=2, ge=1, le=10)
    phash_threshold: int = Field(default=2, ge=0, le=64)
    ssim_threshold: float = Field(default=0.992, ge=0.0, le=1.0)
    min_region_area: int = Field(default=120, ge=1)
    max_ocr_regions: int = Field(default=8, ge=0, le=50)
    noise_confirm_delay_ms: int = Field(default=1200, ge=0, le=15000)


class MonitorTargetConfig(BaseModel):
    """Configuration payload to register or update a monitored website target."""

    url: str
    target_id: str | None = None
    name: str | None = None
    interval_preset: IntervalPreset = "1h"
    custom_interval_seconds: int | None = Field(default=None, ge=1)
    viewport_width: int = Field(default=1440, ge=320, le=3840)
    viewport_height: int = Field(default=900, ge=240, le=2160)
    timeout_ms: int = Field(default=30000, ge=1000, le=120000)
    wait_after_load_ms: int = Field(default=1500, ge=0, le=30000)
    disable_animations: bool = True
    scroll_to_load: bool = True
    confirm_noise: bool = True
    noise_confirm_delay_ms: int = Field(default=1200, ge=0, le=15000)
    allow_private_urls: bool | None = None
    enabled: bool = True

    @field_validator("url")
    @classmethod
    def _clean_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Target URL cannot be empty.")
        return cleaned

    @model_validator(mode="after")
    def _validate_interval(self) -> MonitorTargetConfig:
        resolve_interval_seconds(self.interval_preset, self.custom_interval_seconds)
        return self


class MonitorTarget(BaseModel):
    """Persisted monitored website configuration and schedule state."""

    target_id: str
    url: str
    domain: str
    name: str
    interval_preset: IntervalPreset
    interval_seconds: int
    viewport_width: int
    viewport_height: int
    timeout_ms: int
    wait_after_load_ms: int
    disable_animations: bool
    scroll_to_load: bool
    confirm_noise: bool
    noise_confirm_delay_ms: int
    allow_private_urls: bool | None = None
    enabled: bool = True
    latest_version: int = 0
    last_checked_at: str | None = None
    next_run_at: str | None = None
    created_at: str
    updated_at: str


class FingerprintSet(BaseModel):
    """Separate DOM content, DOM structure, and screenshot perceptual fingerprints."""

    dom_content_hash: str
    dom_structure_hash: str
    screenshot_phash: str


class ChangedRegion(BaseModel):
    """Bounding box and metadata for a visually changed screenshot region."""

    x: int
    y: int
    width: int
    height: int
    area: int
    change_ratio: float = 0.0
    region_type: Literal["image", "canvas", "visual", "dom_mapped"] = "visual"
    ocr_text: str | None = None
    ocr_status: str | None = None
    confirmed: bool = True


class SemanticChange(BaseModel):
    """Structured semantic DOM change classification."""

    change_type: ChangeType
    severity: Literal["high", "medium", "low"] = "medium"
    summary: str
    element_key: str | None = None
    old_value: str | None = None
    new_value: str | None = None
    selector_hint: str | None = None
    parent_context: str | None = None
    coordinates: list[int] | None = None


class MonitorVersionRecord(BaseModel):
    """Immutable baseline or changed website version stored in SQLite + artifacts."""

    version_id: str
    target_id: str
    version_number: int
    url: str
    final_url: str
    page_title: str
    captured_at: str
    fingerprints: FingerprintSet
    dom_snapshot_path: str
    screenshot_path: str
    screenshot_width: int
    screenshot_height: int
    change_classifications: list[str] = Field(default_factory=list)
    changed_regions: list[ChangedRegion] = Field(default_factory=list)
    change_summary: dict[str, Any] = Field(default_factory=dict)
    status: str = "completed"
    is_baseline: bool = False


class MonitorCheckRecord(BaseModel):
    """Execution record for a single monitoring check (unchanged, changed, or failed)."""

    check_id: str
    target_id: str
    checked_at: str
    duration_seconds: float
    status: CheckStatus
    baseline_version_number: int | None = None
    new_version_number: int | None = None
    url: str
    final_url: str | None = None
    page_title: str | None = None
    fingerprints: FingerprintSet | None = None
    tier1_decision: Tier1Decision | None = None
    ssim_score: float | None = None
    visual_diff_ratio: float | None = None
    change_classifications: list[str] = Field(default_factory=list)
    changed_regions: list[ChangedRegion] = Field(default_factory=list)
    semantic_changes: list[SemanticChange] = Field(default_factory=list)
    ocr_findings: list[dict[str, Any]] = Field(default_factory=list)
    noise_filtered_count: int = 0
    error_details: str | None = None


CREATE_MONITOR_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS monitor_targets (
    target_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    domain TEXT NOT NULL,
    name TEXT NOT NULL,
    interval_preset TEXT NOT NULL,
    interval_seconds INTEGER NOT NULL,
    viewport_width INTEGER NOT NULL,
    viewport_height INTEGER NOT NULL,
    timeout_ms INTEGER NOT NULL,
    wait_after_load_ms INTEGER NOT NULL,
    disable_animations INTEGER NOT NULL,
    scroll_to_load INTEGER NOT NULL,
    confirm_noise INTEGER NOT NULL,
    noise_confirm_delay_ms INTEGER NOT NULL,
    allow_private_urls INTEGER,
    enabled INTEGER NOT NULL,
    latest_version INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT,
    next_run_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS monitor_versions (
    version_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    version_number INTEGER NOT NULL,
    url TEXT NOT NULL,
    final_url TEXT NOT NULL,
    page_title TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    dom_content_hash TEXT NOT NULL,
    dom_structure_hash TEXT NOT NULL,
    screenshot_phash TEXT NOT NULL,
    dom_snapshot_path TEXT NOT NULL,
    screenshot_path TEXT NOT NULL,
    screenshot_width INTEGER NOT NULL,
    screenshot_height INTEGER NOT NULL,
    change_classifications TEXT NOT NULL,
    changed_regions TEXT NOT NULL,
    change_summary TEXT NOT NULL,
    status TEXT NOT NULL,
    is_baseline INTEGER NOT NULL,
    UNIQUE(target_id, version_number),
    FOREIGN KEY(target_id) REFERENCES monitor_targets(target_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS monitor_checks (
    check_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    duration_seconds REAL NOT NULL,
    status TEXT NOT NULL,
    baseline_version_number INTEGER,
    new_version_number INTEGER,
    url TEXT NOT NULL,
    final_url TEXT,
    page_title TEXT,
    dom_content_hash TEXT,
    dom_structure_hash TEXT,
    screenshot_phash TEXT,
    tier1_decision TEXT,
    ssim_score REAL,
    visual_diff_ratio REAL,
    change_classifications TEXT NOT NULL,
    changed_regions TEXT NOT NULL,
    semantic_changes TEXT NOT NULL,
    ocr_findings TEXT NOT NULL,
    noise_filtered_count INTEGER NOT NULL DEFAULT 0,
    error_details TEXT,
    FOREIGN KEY(target_id) REFERENCES monitor_targets(target_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_monitor_versions_target
    ON monitor_versions(target_id, version_number DESC);
CREATE INDEX IF NOT EXISTS idx_monitor_checks_target
    ON monitor_checks(target_id, checked_at DESC);
"""


def _parse_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


class MonitorStorage:
    """Isolated SQLite + gzipped DOM + PNG artifact manager for website change monitoring."""

    def __init__(self, settings: MonitorSettings | None = None) -> None:
        self.settings = settings or MonitorSettings()

    def _connect(self) -> sqlite3.Connection:
        self.settings.database_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.settings.database_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def init_db(self) -> None:
        """Create isolated monitoring tables and enable WAL mode."""
        self.settings.storage_dir.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(CREATE_MONITOR_TABLES_SQL)

    def _to_portable_path(self, path: Path) -> str:
        try:
            return path.relative_to(self.settings.storage_dir).as_posix()
        except ValueError:
            return path.as_posix()

    def resolve_artifact_path(self, stored_path: str) -> Path:
        """Resolve a stored artifact path safely inside storage_dir."""
        candidate = Path(stored_path)
        if candidate.is_absolute():
            return candidate
        return (self.settings.storage_dir / candidate).resolve()

    def _row_to_target(self, row: sqlite3.Row) -> MonitorTarget:
        allow_priv = row["allow_private_urls"]
        return MonitorTarget(
            target_id=row["target_id"],
            url=row["url"],
            domain=row["domain"],
            name=row["name"],
            interval_preset=row["interval_preset"],
            interval_seconds=int(row["interval_seconds"]),
            viewport_width=int(row["viewport_width"]),
            viewport_height=int(row["viewport_height"]),
            timeout_ms=int(row["timeout_ms"]),
            wait_after_load_ms=int(row["wait_after_load_ms"]),
            disable_animations=bool(row["disable_animations"]),
            scroll_to_load=bool(row["scroll_to_load"]),
            confirm_noise=bool(row["confirm_noise"]),
            noise_confirm_delay_ms=int(row["noise_confirm_delay_ms"]),
            allow_private_urls=None if allow_priv is None else bool(allow_priv),
            enabled=bool(row["enabled"]),
            latest_version=int(row["latest_version"]),
            last_checked_at=row["last_checked_at"],
            next_run_at=row["next_run_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _row_to_version(self, row: sqlite3.Row) -> MonitorVersionRecord:
        regions_raw = _parse_json(row["changed_regions"], [])
        return MonitorVersionRecord(
            version_id=row["version_id"],
            target_id=row["target_id"],
            version_number=int(row["version_number"]),
            url=row["url"],
            final_url=row["final_url"],
            page_title=row["page_title"],
            captured_at=row["captured_at"],
            fingerprints=FingerprintSet(
                dom_content_hash=row["dom_content_hash"],
                dom_structure_hash=row["dom_structure_hash"],
                screenshot_phash=row["screenshot_phash"],
            ),
            dom_snapshot_path=row["dom_snapshot_path"],
            screenshot_path=row["screenshot_path"],
            screenshot_width=int(row["screenshot_width"]),
            screenshot_height=int(row["screenshot_height"]),
            change_classifications=_parse_json(row["change_classifications"], []),
            changed_regions=[ChangedRegion.model_validate(item) for item in regions_raw],
            change_summary=_parse_json(row["change_summary"], {}),
            status=row["status"],
            is_baseline=bool(row["is_baseline"]),
        )

    def _row_to_check(self, row: sqlite3.Row) -> MonitorCheckRecord:
        fps: FingerprintSet | None = None
        if row["dom_content_hash"] and row["dom_structure_hash"] and row["screenshot_phash"]:
            fps = FingerprintSet(
                dom_content_hash=row["dom_content_hash"],
                dom_structure_hash=row["dom_structure_hash"],
                screenshot_phash=row["screenshot_phash"],
            )
        regions_raw = _parse_json(row["changed_regions"], [])
        semantic_raw = _parse_json(row["semantic_changes"], [])
        return MonitorCheckRecord(
            check_id=row["check_id"],
            target_id=row["target_id"],
            checked_at=row["checked_at"],
            duration_seconds=float(row["duration_seconds"]),
            status=row["status"],
            baseline_version_number=row["baseline_version_number"],
            new_version_number=row["new_version_number"],
            url=row["url"],
            final_url=row["final_url"],
            page_title=row["page_title"],
            fingerprints=fps,
            tier1_decision=row["tier1_decision"],
            ssim_score=row["ssim_score"],
            visual_diff_ratio=row["visual_diff_ratio"],
            change_classifications=_parse_json(row["change_classifications"], []),
            changed_regions=[ChangedRegion.model_validate(item) for item in regions_raw],
            semantic_changes=[SemanticChange.model_validate(item) for item in semantic_raw],
            ocr_findings=_parse_json(row["ocr_findings"], []),
            noise_filtered_count=int(row["noise_filtered_count"] or 0),
            error_details=row["error_details"],
        )

    def upsert_target(self, config: MonitorTargetConfig) -> MonitorTarget:
        """Register or update a monitored website target."""
        self.init_db()
        allow_private = (
            self.settings.allow_private_urls
            if config.allow_private_urls is None
            else config.allow_private_urls
        )
        validated_url = validate_http_url(config.url, allow_private=allow_private)
        domain = sanitize_domain(validated_url)
        interval_seconds = resolve_interval_seconds(
            config.interval_preset,
            config.custom_interval_seconds,
        )
        now = utc_now_iso()
        target_id = config.target_id or str(uuid.uuid4())
        name = (config.name or domain).strip() or domain
        allow_priv_db = None if config.allow_private_urls is None else int(config.allow_private_urls)

        existing = self.get_target(target_id)
        with closing(self._connect()) as conn, conn:
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO monitor_targets (
                        target_id, url, domain, name, interval_preset, interval_seconds,
                        viewport_width, viewport_height, timeout_ms, wait_after_load_ms,
                        disable_animations, scroll_to_load, confirm_noise, noise_confirm_delay_ms,
                        allow_private_urls, enabled, latest_version, last_checked_at, next_run_at,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?)
                    """,
                    (
                        target_id,
                        validated_url,
                        domain,
                        name,
                        config.interval_preset,
                        interval_seconds,
                        config.viewport_width,
                        config.viewport_height,
                        config.timeout_ms,
                        config.wait_after_load_ms,
                        int(config.disable_animations),
                        int(config.scroll_to_load),
                        int(config.confirm_noise),
                        config.noise_confirm_delay_ms,
                        allow_priv_db,
                        int(config.enabled),
                        now,
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE monitor_targets
                    SET url = ?, domain = ?, name = ?, interval_preset = ?, interval_seconds = ?,
                        viewport_width = ?, viewport_height = ?, timeout_ms = ?, wait_after_load_ms = ?,
                        disable_animations = ?, scroll_to_load = ?, confirm_noise = ?,
                        noise_confirm_delay_ms = ?, allow_private_urls = ?, enabled = ?, updated_at = ?
                    WHERE target_id = ?
                    """,
                    (
                        validated_url,
                        domain,
                        name,
                        config.interval_preset,
                        interval_seconds,
                        config.viewport_width,
                        config.viewport_height,
                        config.timeout_ms,
                        config.wait_after_load_ms,
                        int(config.disable_animations),
                        int(config.scroll_to_load),
                        int(config.confirm_noise),
                        config.noise_confirm_delay_ms,
                        allow_priv_db,
                        int(config.enabled),
                        now,
                        target_id,
                    ),
                )

        stored = self.get_target(target_id)
        assert stored is not None
        return stored

    def get_target(self, target_id: str) -> MonitorTarget | None:
        """Fetch a single monitored target by ID."""
        self.init_db()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM monitor_targets WHERE target_id = ?",
                (target_id,),
            ).fetchone()
        return self._row_to_target(row) if row is not None else None

    def list_targets(self, *, enabled_only: bool = False) -> list[MonitorTarget]:
        """List registered monitoring targets."""
        self.init_db()
        sql = "SELECT * FROM monitor_targets"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY created_at DESC"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql).fetchall()
        return [self._row_to_target(row) for row in rows]

    def list_due_targets(self, now_iso: str | None = None) -> list[MonitorTarget]:
        """List enabled targets whose next_run_at is unset or due at or before now_iso."""
        self.init_db()
        cutoff = now_iso or utc_now_iso()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM monitor_targets
                WHERE enabled = 1 AND (next_run_at IS NULL OR next_run_at <= ?)
                ORDER BY COALESCE(next_run_at, created_at) ASC
                """,
                (cutoff,),
            ).fetchall()
        return [self._row_to_target(row) for row in rows]

    def update_target_schedule(
        self,
        target_id: str,
        *,
        checked_at: str,
        next_run_at: str,
    ) -> None:
        """Update last_checked_at and next_run_at after a check finishes."""
        self.init_db()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE monitor_targets
                SET last_checked_at = ?, next_run_at = ?, updated_at = ?
                WHERE target_id = ?
                """,
                (checked_at, next_run_at, utc_now_iso(), target_id),
            )

    def get_latest_version(self, target_id: str) -> MonitorVersionRecord | None:
        """Return the latest successful stored version for a target."""
        self.init_db()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT * FROM monitor_versions
                WHERE target_id = ?
                ORDER BY version_number DESC
                LIMIT 1
                """,
                (target_id,),
            ).fetchone()
        return self._row_to_version(row) if row is not None else None

    def get_version(self, target_id: str, version_number: int) -> MonitorVersionRecord | None:
        """Fetch a specific version number for a target."""
        self.init_db()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT * FROM monitor_versions
                WHERE target_id = ? AND version_number = ?
                """,
                (target_id, version_number),
            ).fetchone()
        return self._row_to_version(row) if row is not None else None

    def list_versions(self, target_id: str, limit: int = 50) -> list[MonitorVersionRecord]:
        """List versions for a target ordered newest first."""
        self.init_db()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM monitor_versions
                WHERE target_id = ?
                ORDER BY version_number DESC
                LIMIT ?
                """,
                (target_id, limit),
            ).fetchall()
        return [self._row_to_version(row) for row in rows]

    def save_version(
        self,
        *,
        target_id: str,
        url: str,
        final_url: str,
        page_title: str,
        captured_at: str,
        fingerprints: FingerprintSet,
        normalized_dom_payload: dict[str, Any],
        screenshot_bytes: bytes,
        screenshot_width: int,
        screenshot_height: int,
        change_classifications: list[str] | None = None,
        changed_regions: list[ChangedRegion] | None = None,
        change_summary: dict[str, Any] | None = None,
        force: bool = False,
    ) -> tuple[MonitorVersionRecord, bool]:
        """Save a new website version (baseline or meaningful change) without duplicating identical versions."""
        self.init_db()
        latest = self.get_latest_version(target_id)
        if (
            not force
            and latest is not None
            and latest.fingerprints.dom_content_hash == fingerprints.dom_content_hash
            and latest.fingerprints.dom_structure_hash == fingerprints.dom_structure_hash
            and latest.fingerprints.screenshot_phash == fingerprints.screenshot_phash
            and not (change_classifications or [])
            and not (changed_regions or [])
        ):
            return latest, False

        next_version = 1 if latest is None else latest.version_number + 1
        version_id = str(uuid.uuid4())
        is_baseline = latest is None

        version_dir = (
            self.settings.storage_dir
            / "targets"
            / target_id
            / "versions"
            / f"v{next_version:04d}"
        )
        version_dir.mkdir(parents=True, exist_ok=True)

        dom_file = version_dir / "dom_snapshot.json.gz"
        compressed_dom = gzip.compress(
            json.dumps(normalized_dom_payload, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
        )
        dom_file.write_bytes(compressed_dom)

        screenshot_file = version_dir / "screenshot.png"
        screenshot_file.write_bytes(screenshot_bytes)

        dom_rel = self._to_portable_path(dom_file)
        shot_rel = self._to_portable_path(screenshot_file)
        classifications = change_classifications or []
        regions = changed_regions or []
        summary = change_summary or {}

        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO monitor_versions (
                    version_id, target_id, version_number, url, final_url, page_title,
                    captured_at, dom_content_hash, dom_structure_hash, screenshot_phash,
                    dom_snapshot_path, screenshot_path, screenshot_width, screenshot_height,
                    change_classifications, changed_regions, change_summary, status, is_baseline
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed', ?)
                """,
                (
                    version_id,
                    target_id,
                    next_version,
                    url,
                    final_url,
                    page_title,
                    captured_at,
                    fingerprints.dom_content_hash,
                    fingerprints.dom_structure_hash,
                    fingerprints.screenshot_phash,
                    dom_rel,
                    shot_rel,
                    screenshot_width,
                    screenshot_height,
                    json.dumps(classifications),
                    json.dumps([region.model_dump() for region in regions]),
                    json.dumps(summary),
                    int(is_baseline),
                ),
            )
            conn.execute(
                """
                UPDATE monitor_targets
                SET latest_version = ?, updated_at = ?
                WHERE target_id = ?
                """,
                (next_version, utc_now_iso(), target_id),
            )

        saved = self.get_version(target_id, next_version)
        assert saved is not None
        return saved, True

    def load_dom_snapshot(self, version: MonitorVersionRecord) -> dict[str, Any]:
        """Decompress and parse the stored normalized DOM snapshot for a version."""
        path = self.resolve_artifact_path(version.dom_snapshot_path)
        raw = gzip.decompress(path.read_bytes()).decode("utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}

    def load_screenshot_bytes(self, version: MonitorVersionRecord) -> bytes:
        """Read the PNG screenshot bytes for a stored version."""
        path = self.resolve_artifact_path(version.screenshot_path)
        return path.read_bytes()

    def record_check(self, check: MonitorCheckRecord) -> MonitorCheckRecord:
        """Persist a check metadata record without modifying website version history."""
        self.init_db()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO monitor_checks (
                    check_id, target_id, checked_at, duration_seconds, status,
                    baseline_version_number, new_version_number, url, final_url, page_title,
                    dom_content_hash, dom_structure_hash, screenshot_phash, tier1_decision,
                    ssim_score, visual_diff_ratio, change_classifications, changed_regions,
                    semantic_changes, ocr_findings, noise_filtered_count, error_details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    check.check_id,
                    check.target_id,
                    check.checked_at,
                    check.duration_seconds,
                    check.status,
                    check.baseline_version_number,
                    check.new_version_number,
                    check.url,
                    check.final_url,
                    check.page_title,
                    check.fingerprints.dom_content_hash if check.fingerprints else None,
                    check.fingerprints.dom_structure_hash if check.fingerprints else None,
                    check.fingerprints.screenshot_phash if check.fingerprints else None,
                    check.tier1_decision,
                    check.ssim_score,
                    check.visual_diff_ratio,
                    json.dumps(check.change_classifications),
                    json.dumps([region.model_dump() for region in check.changed_regions]),
                    json.dumps([change.model_dump() for change in check.semantic_changes]),
                    json.dumps(check.ocr_findings),
                    check.noise_filtered_count,
                    check.error_details,
                ),
            )
        return check

    def list_checks(self, target_id: str, limit: int = 50) -> list[MonitorCheckRecord]:
        """List check execution metadata for a target ordered newest first."""
        self.init_db()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM monitor_checks
                WHERE target_id = ?
                ORDER BY checked_at DESC
                LIMIT ?
                """,
                (target_id, limit),
            ).fetchall()
        return [self._row_to_check(row) for row in rows]
