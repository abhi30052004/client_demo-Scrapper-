"""Isolated SQLite storage, configuration, and schemas for change monitoring."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing, suppress
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

from PIL import Image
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
    "style_changed",
    "stylesheet_changed",
    "image_changed",
    "api_data_changed",
    "page_added",
    "page_removed",
    "layout_changed",
    "element_added",
    "element_removed",
    "svg_changed",
    "background_image_changed",
]
PageStatus = Literal["baseline", "unchanged", "changed", "added", "removed", "failed"]
# Lifecycle of one whole-site scan. Only "completed" / "completed_with_errors" scans are ever
# promoted to the baseline; "interrupted" scans are resumed by the next run.
ScanStatus = Literal[
    "running", "completed", "completed_with_errors", "interrupted", "failed", "abandoned"
]
# Whether a page (or one stored version of it) has visual evidence, or only a structural baseline.
ScreenshotStatus = Literal[
    "captured",       # a full-page screenshot exists for this version
    "element_only",   # only element/section crops were taken (small change)
    "pending",        # structural baseline only; queued for a background screenshot batch
    "structural_only",  # structural baseline only; no screenshot requested by the strategy
    "failed",         # background capture failed after all retries
]
ScreenshotPriority = Literal["homepage", "important", "normal"]
PRIORITY_RANK: dict[str, int] = {"homepage": 0, "important": 1, "normal": 2}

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
    # robots.txt product token checked before falling back to the "*" group.
    robots_user_agent: str = Field(
        default_factory=lambda: os.getenv("CHANGE_MONITOR_ROBOTS_UA", "WebsiteChangeMonitor")
    )
    # Run background screenshot batches from the scheduler loop.
    background_screenshots_enabled: bool = Field(
        default_factory=lambda: os.getenv("CHANGE_MONITOR_BACKGROUND_SCREENSHOTS", "true").lower()
        not in {"0", "false", "no"}
    )
    # Delay before an interrupted scan is resumed by the scheduler.
    resume_delay_seconds: int = Field(default=60, ge=5, le=86400)


class CrawlStrategy(BaseModel):
    """Per-target crawl, baseline and selective-screenshot configuration."""

    # Discovery and politeness
    use_sitemap: bool = True
    respect_robots_txt: bool = True
    request_delay_ms: int = Field(default=500, ge=0, le=60000)
    crawl_concurrency: int = Field(default=2, ge=1, le=8)
    max_retries: int = Field(default=2, ge=0, le=5)
    retry_backoff_ms: int = Field(default=1000, ge=0, le=60000)
    max_depth: int | None = Field(default=None, ge=0, le=100)
    max_scan_minutes: float = Field(default=60.0, gt=0, le=24 * 60)
    resume_interrupted_scans: bool = True
    max_resume_age_hours: float = Field(default=24.0, gt=0, le=24 * 30)
    max_failed_page_ratio: float = Field(default=0.5, ge=0.0, le=1.0)
    max_image_fetches_per_page: int = Field(default=20, ge=0, le=200)

    # Selective screenshots
    screenshot_homepage: bool = True
    screenshot_important_pages: bool = True
    important_url_patterns: list[str] = Field(default_factory=list, max_length=100)
    important_max_depth: int | None = Field(default=None, ge=0, le=20)
    sitemap_priority_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    background_screenshots: bool = True
    screenshot_batch_size: int = Field(default=10, ge=1, le=500)
    screenshot_max_per_run: int = Field(default=50, ge=0, le=100000)
    inline_backlog_screenshots_per_scan: int = Field(default=5, ge=0, le=10000)
    capture_reference_on_change: bool = True

    @field_validator("important_url_patterns")
    @classmethod
    def _clean_patterns(cls, value: list[str]) -> list[str]:
        cleaned = [p.strip() for p in value if p and p.strip()]
        for pattern in cleaned:
            if len(pattern) > 300:
                raise ValueError("Important URL patterns must be at most 300 characters.")
        return cleaned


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
    crawl_site: bool = True
    max_pages: int = Field(default=25, ge=1, le=20000)
    strategy: CrawlStrategy = Field(default_factory=CrawlStrategy)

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
    crawl_site: bool = True
    max_pages: int = 25
    strategy: CrawlStrategy = Field(default_factory=CrawlStrategy)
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
    page_url: str | None = None
    screenshot_path: str | None = None
    before_screenshot_path: str | None = None


class PageFingerprints(BaseModel):
    """Independent structural hashes for one crawled page (no screenshot involved)."""

    content_hash: str
    structure_hash: str
    style_hash: str
    image_hash: str
    api_hash: str
    layout_hash: str = ""

    def changed_aspects(self, other: PageFingerprints) -> list[str]:
        """Return which aspects differ between two fingerprint sets."""
        aspects = []
        for name in ("content", "structure", "style", "image", "api", "layout"):
            if getattr(self, f"{name}_hash") != getattr(other, f"{name}_hash"):
                aspects.append(name)
        return aspects


class PageCheckResult(BaseModel):
    """Per-page outcome of a whole-site monitoring check."""

    page_url: str
    page_title: str | None = None
    status: PageStatus
    changed_aspects: list[str] = Field(default_factory=list)
    changes: list[SemanticChange] = Field(default_factory=list)
    screenshots: list[str] = Field(default_factory=list)
    full_page_screenshot: str | None = None
    version_number: int | None = None
    noise_filtered_count: int = 0
    error: str | None = None
    screenshot_status: str | None = None
    screenshot_priority: str | None = None
    attempts: int = 1


class MonitorPageRecord(BaseModel):
    """Current known (committed baseline) state of one page of a monitored site."""

    target_id: str
    page_key: str
    url: str
    page_title: str | None = None
    status: Literal["active", "removed"] = "active"
    latest_version: int = 0
    first_seen_at: str
    last_seen_at: str
    last_changed_at: str | None = None
    fingerprints: PageFingerprints | None = None
    baseline_version: int | None = None
    screenshot_status: str = "structural_only"
    screenshot_priority: str | None = None
    latest_screenshot: str | None = None
    last_screenshot_at: str | None = None
    depth: int | None = None
    fail_count: int = 0
    last_error: str | None = None
    last_scan_id: str | None = None


class MonitorPageVersionRecord(BaseModel):
    """Saved structural snapshot of a page (baseline or after a detected change)."""

    version_id: str
    target_id: str
    page_key: str
    version_number: int
    url: str
    page_title: str | None = None
    captured_at: str
    check_id: str | None = None
    status: PageStatus
    fingerprints: PageFingerprints | None = None
    snapshot_path: str | None = None
    changed_aspects: list[str] = Field(default_factory=list)
    changes: list[SemanticChange] = Field(default_factory=list)
    screenshots: list[str] = Field(default_factory=list)
    full_page_screenshot: str | None = None
    reference_screenshot: str | None = None
    scan_id: str | None = None
    # False while the scan that produced this version has not (yet) completed successfully.
    # Uncommitted versions are kept as history but are never used as a comparison baseline.
    committed: bool = True
    screenshot_status: str | None = None
    screenshot_priority: str | None = None


class MonitorScanRecord(BaseModel):
    """One whole-site scan (first crawl or monitoring run), possibly spanning several resumes."""

    scan_id: str
    target_id: str
    scan_type: Literal["baseline", "monitor"]
    status: ScanStatus
    started_at: str
    updated_at: str
    finished_at: str | None = None
    pages_discovered: int = 0
    pages_processed: int = 0
    pages_failed: int = 0
    pages_changed: int = 0
    screenshots_taken: int = 0
    screenshots_deferred: int = 0
    crawl_complete: bool = False
    baseline_promoted: bool = False
    resume_count: int = 0
    error: str | None = None


class CrawlQueueItem(BaseModel):
    """A URL in a scan's persistent crawl frontier (what makes crawling resumable)."""

    scan_id: str
    url: str
    depth: int
    source: Literal["seed", "sitemap", "link", "known"]
    sitemap_priority: float | None = None
    state: Literal["pending", "in_progress", "done", "failed", "skipped"]
    attempts: int = 0
    last_error: str | None = None
    landed_url: str | None = None
    page_key: str | None = None
    outcome: str | None = None
    seq: int = 0


class ScreenshotRecord(BaseModel):
    """One stored screenshot file (full page, reference, element crop or before-crop)."""

    screenshot_id: str
    target_id: str
    page_key: str
    version_number: int | None = None
    scan_id: str | None = None
    kind: Literal["full_page", "reference", "element", "before_crop"]
    path: str
    sha256: str
    width: int | None = None
    height: int | None = None
    reason: str | None = None
    captured_at: str


class ScreenshotJobRecord(BaseModel):
    """Background screenshot work item for a page that only has a structural baseline."""

    target_id: str
    page_key: str
    url: str
    priority: str = "normal"
    state: Literal["pending", "running", "done", "deferred", "failed"]
    attempts: int = 0
    last_error: str | None = None
    enqueued_at: str
    updated_at: str


class MonitorErrorRecord(BaseModel):
    """A load/scrape/screenshot error, including each retry attempt."""

    error_id: str
    target_id: str
    scan_id: str | None = None
    page_url: str | None = None
    stage: str
    attempt: int = 1
    error: str
    occurred_at: str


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
    mode: Literal["page", "site"] = "page"
    pages_crawled: int = 0
    page_results: list[PageCheckResult] = Field(default_factory=list)
    scan_id: str | None = None
    scan_status: str | None = None
    baseline_promoted: bool = False
    pages_discovered: int = 0
    pages_failed: int = 0
    screenshots_taken: int = 0
    screenshots_deferred: int = 0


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

CREATE TABLE IF NOT EXISTS monitor_pages (
    target_id TEXT NOT NULL,
    page_key TEXT NOT NULL,
    url TEXT NOT NULL,
    page_title TEXT,
    status TEXT NOT NULL,
    latest_version INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_changed_at TEXT,
    fingerprints TEXT,
    PRIMARY KEY (target_id, page_key),
    FOREIGN KEY(target_id) REFERENCES monitor_targets(target_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS monitor_page_versions (
    version_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    page_key TEXT NOT NULL,
    version_number INTEGER NOT NULL,
    url TEXT NOT NULL,
    page_title TEXT,
    captured_at TEXT NOT NULL,
    check_id TEXT,
    status TEXT NOT NULL,
    fingerprints TEXT,
    snapshot_path TEXT,
    changed_aspects TEXT NOT NULL,
    changes TEXT NOT NULL,
    screenshots TEXT NOT NULL,
    full_page_screenshot TEXT,
    UNIQUE(target_id, page_key, version_number),
    FOREIGN KEY(target_id) REFERENCES monitor_targets(target_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS monitor_scans (
    scan_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    scan_type TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    pages_discovered INTEGER NOT NULL DEFAULT 0,
    pages_processed INTEGER NOT NULL DEFAULT 0,
    pages_failed INTEGER NOT NULL DEFAULT 0,
    pages_changed INTEGER NOT NULL DEFAULT 0,
    screenshots_taken INTEGER NOT NULL DEFAULT 0,
    screenshots_deferred INTEGER NOT NULL DEFAULT 0,
    crawl_complete INTEGER NOT NULL DEFAULT 0,
    baseline_promoted INTEGER NOT NULL DEFAULT 0,
    resume_count INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    FOREIGN KEY(target_id) REFERENCES monitor_targets(target_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS monitor_crawl_queue (
    scan_id TEXT NOT NULL,
    url TEXT NOT NULL,
    target_id TEXT NOT NULL,
    depth INTEGER NOT NULL,
    source TEXT NOT NULL,
    sitemap_priority REAL,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    landed_url TEXT,
    page_key TEXT,
    outcome TEXT,
    seq INTEGER NOT NULL,
    enqueued_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (scan_id, url),
    FOREIGN KEY(scan_id) REFERENCES monitor_scans(scan_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS monitor_screenshots (
    screenshot_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    page_key TEXT NOT NULL,
    version_number INTEGER,
    scan_id TEXT,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    reason TEXT,
    captured_at TEXT NOT NULL,
    FOREIGN KEY(target_id) REFERENCES monitor_targets(target_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS monitor_screenshot_jobs (
    target_id TEXT NOT NULL,
    page_key TEXT NOT NULL,
    url TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal',
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    enqueued_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (target_id, page_key),
    FOREIGN KEY(target_id) REFERENCES monitor_targets(target_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS monitor_element_fingerprints (
    target_id TEXT NOT NULL,
    page_key TEXT NOT NULL,
    version_number INTEGER NOT NULL,
    element_id TEXT NOT NULL,
    tag TEXT NOT NULL,
    selector TEXT,
    content_fp TEXT NOT NULL,
    style_fp TEXT NOT NULL,
    image_fp TEXT,
    bbox TEXT,
    PRIMARY KEY (target_id, page_key, version_number, element_id),
    FOREIGN KEY(target_id) REFERENCES monitor_targets(target_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS monitor_errors (
    error_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    scan_id TEXT,
    page_url TEXT,
    stage TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    error TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    FOREIGN KEY(target_id) REFERENCES monitor_targets(target_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_monitor_scans_target
    ON monitor_scans(target_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_monitor_queue_state
    ON monitor_crawl_queue(scan_id, state, depth, seq);
CREATE INDEX IF NOT EXISTS idx_monitor_screenshots_page
    ON monitor_screenshots(target_id, page_key, captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_monitor_jobs_state
    ON monitor_screenshot_jobs(target_id, state, priority);
CREATE INDEX IF NOT EXISTS idx_monitor_errors_target
    ON monitor_errors(target_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_monitor_page_versions
    ON monitor_page_versions(target_id, page_key, version_number DESC);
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


def _parse_strategy(raw: str | None) -> CrawlStrategy:
    data = _parse_json(raw, None)
    if not isinstance(data, dict):
        return CrawlStrategy()
    try:
        return CrawlStrategy.model_validate(data)
    except ValueError:
        return CrawlStrategy()


def _row_get(row: sqlite3.Row, key: str, default: Any = None) -> Any:
    return row[key] if key in row.keys() else default


_CHECK_SCAN_STAT_FIELDS = (
    "baseline_promoted",
    "pages_discovered",
    "pages_failed",
    "screenshots_taken",
    "screenshots_deferred",
)

# Columns of monitor_scans that update_scan() may change.
_SCAN_UPDATABLE = frozenset(
    {
        "status", "finished_at", "pages_discovered", "pages_processed", "pages_failed",
        "pages_changed", "screenshots_taken", "screenshots_deferred", "crawl_complete",
        "baseline_promoted", "resume_count", "error",
    }
)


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

    _initialized_paths: set[str] = set()

    def init_db(self) -> None:
        """Create isolated monitoring tables and enable WAL mode."""
        self.settings.storage_dir.mkdir(parents=True, exist_ok=True)
        db_key = str(self.settings.database_path.resolve())
        if db_key in MonitorStorage._initialized_paths and self.settings.database_path.exists():
            return
        MonitorStorage._initialized_paths.add(db_key)
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(CREATE_MONITOR_TABLES_SQL)
            self._migrate(conn)

    _MIGRATION_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
        "monitor_targets": (
            ("crawl_site", "INTEGER NOT NULL DEFAULT 1"),
            ("max_pages", "INTEGER NOT NULL DEFAULT 25"),
            ("strategy", "TEXT"),
        ),
        "monitor_checks": (
            ("mode", "TEXT NOT NULL DEFAULT 'page'"),
            ("pages_crawled", "INTEGER NOT NULL DEFAULT 0"),
            ("page_results", "TEXT"),
            ("scan_id", "TEXT"),
            ("scan_status", "TEXT"),
            ("scan_stats", "TEXT"),
        ),
        "monitor_page_versions": (
            ("reference_screenshot", "TEXT"),
            ("scan_id", "TEXT"),
            # Versions written before scan tracking existed were promoted immediately.
            ("committed", "INTEGER NOT NULL DEFAULT 1"),
            ("screenshot_status", "TEXT"),
            ("screenshot_priority", "TEXT"),
            ("depth", "INTEGER"),
        ),
        "monitor_pages": (
            ("baseline_version", "INTEGER"),
            ("screenshot_status", "TEXT NOT NULL DEFAULT 'structural_only'"),
            ("screenshot_priority", "TEXT"),
            ("latest_screenshot", "TEXT"),
            ("last_screenshot_at", "TEXT"),
            ("depth", "INTEGER"),
            ("fail_count", "INTEGER NOT NULL DEFAULT 0"),
            ("last_error", "TEXT"),
            ("last_scan_id", "TEXT"),
        ),
    }

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Add columns introduced after the first release to existing databases."""
        added: set[tuple[str, str]] = set()
        for table, columns in self._MIGRATION_COLUMNS.items():
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in columns:
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                    added.add((table, name))
        if ("monitor_pages", "screenshot_status") in added:
            # Back-fill pages crawled by the earlier "screenshot everything" version.
            conn.execute(
                """
                UPDATE monitor_pages
                SET screenshot_status = 'captured',
                    latest_screenshot = (
                        SELECT v.reference_screenshot FROM monitor_page_versions v
                        WHERE v.target_id = monitor_pages.target_id
                          AND v.page_key = monitor_pages.page_key
                          AND v.reference_screenshot IS NOT NULL
                        ORDER BY v.version_number DESC LIMIT 1
                    )
                WHERE EXISTS (
                    SELECT 1 FROM monitor_page_versions v
                    WHERE v.target_id = monitor_pages.target_id
                      AND v.page_key = monitor_pages.page_key
                      AND v.reference_screenshot IS NOT NULL
                )
                """
            )
        if ("monitor_pages", "baseline_version") in added:
            conn.execute(
                """
                UPDATE monitor_pages SET baseline_version = (
                    SELECT MAX(v.version_number) FROM monitor_page_versions v
                    WHERE v.target_id = monitor_pages.target_id
                      AND v.page_key = monitor_pages.page_key
                      AND v.snapshot_path IS NOT NULL
                )
                """
            )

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
            crawl_site=bool(row["crawl_site"]) if "crawl_site" in row.keys() else False,
            max_pages=int(row["max_pages"]) if "max_pages" in row.keys() else 25,
            strategy=_parse_strategy(row["strategy"] if "strategy" in row.keys() else None),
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
            mode=(row["mode"] if "mode" in row.keys() and row["mode"] else "page"),
            pages_crawled=int(row["pages_crawled"] or 0) if "pages_crawled" in row.keys() else 0,
            page_results=[
                PageCheckResult.model_validate(item)
                for item in _parse_json(
                    row["page_results"] if "page_results" in row.keys() else None, []
                )
            ],
            scan_id=_row_get(row, "scan_id"),
            scan_status=_row_get(row, "scan_status"),
            **{
                key: value
                for key, value in _parse_json(_row_get(row, "scan_stats"), {}).items()
                if key in _CHECK_SCAN_STAT_FIELDS
            },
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
                        created_at, updated_at, crawl_site, max_pages, strategy
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, ?, ?, ?)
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
                        int(config.crawl_site),
                        config.max_pages,
                        config.strategy.model_dump_json(),
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE monitor_targets
                    SET url = ?, domain = ?, name = ?, interval_preset = ?, interval_seconds = ?,
                        viewport_width = ?, viewport_height = ?, timeout_ms = ?, wait_after_load_ms = ?,
                        disable_animations = ?, scroll_to_load = ?, confirm_noise = ?,
                        noise_confirm_delay_ms = ?, allow_private_urls = ?, enabled = ?, updated_at = ?,
                        crawl_site = ?, max_pages = ?, strategy = ?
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
                        int(config.crawl_site),
                        config.max_pages,
                        config.strategy.model_dump_json(),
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
                    semantic_changes, ocr_findings, noise_filtered_count, error_details,
                    mode, pages_crawled, page_results, scan_id, scan_status, scan_stats
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    check.mode,
                    check.pages_crawled,
                    json.dumps([result.model_dump() for result in check.page_results]),
                    check.scan_id,
                    check.scan_status,
                    json.dumps({key: getattr(check, key) for key in _CHECK_SCAN_STAT_FIELDS}),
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

    # ------------------------------------------------------------------------------------------
    # Whole-site (per-page) state and change history
    # ------------------------------------------------------------------------------------------
    #
    # Baseline safety model
    # ---------------------
    # Every page version produced by a scan is written with committed = 0. Uncommitted versions
    # are history only: load_page_snapshot()/latest_reference_screenshot() never read them, so a
    # failed or interrupted scan can never become the comparison baseline. When a scan finishes
    # successfully, commit_scan() promotes all of its versions in ONE transaction and only then
    # updates monitor_pages (the "latest successful baseline" of every page).

    def _row_to_page(self, row: sqlite3.Row) -> MonitorPageRecord:
        fps_raw = _parse_json(row["fingerprints"], None)
        return MonitorPageRecord(
            target_id=row["target_id"],
            page_key=row["page_key"],
            url=row["url"],
            page_title=row["page_title"],
            status=row["status"],
            latest_version=int(row["latest_version"] or 0),
            first_seen_at=row["first_seen_at"],
            last_seen_at=row["last_seen_at"],
            last_changed_at=row["last_changed_at"],
            fingerprints=PageFingerprints.model_validate(fps_raw) if fps_raw else None,
            baseline_version=_row_get(row, "baseline_version"),
            screenshot_status=_row_get(row, "screenshot_status") or "structural_only",
            screenshot_priority=_row_get(row, "screenshot_priority"),
            latest_screenshot=_row_get(row, "latest_screenshot"),
            last_screenshot_at=_row_get(row, "last_screenshot_at"),
            depth=_row_get(row, "depth"),
            fail_count=int(_row_get(row, "fail_count") or 0),
            last_error=_row_get(row, "last_error"),
            last_scan_id=_row_get(row, "last_scan_id"),
        )

    def _row_to_page_version(self, row: sqlite3.Row) -> MonitorPageVersionRecord:
        fps_raw = _parse_json(row["fingerprints"], None)
        return MonitorPageVersionRecord(
            version_id=row["version_id"],
            target_id=row["target_id"],
            page_key=row["page_key"],
            version_number=int(row["version_number"]),
            url=row["url"],
            page_title=row["page_title"],
            captured_at=row["captured_at"],
            check_id=row["check_id"],
            status=row["status"],
            fingerprints=PageFingerprints.model_validate(fps_raw) if fps_raw else None,
            snapshot_path=row["snapshot_path"],
            changed_aspects=_parse_json(row["changed_aspects"], []),
            changes=[SemanticChange.model_validate(c) for c in _parse_json(row["changes"], [])],
            screenshots=_parse_json(row["screenshots"], []),
            full_page_screenshot=row["full_page_screenshot"],
            reference_screenshot=_row_get(row, "reference_screenshot"),
            scan_id=_row_get(row, "scan_id"),
            committed=bool(_row_get(row, "committed", 1)),
            screenshot_status=_row_get(row, "screenshot_status"),
            screenshot_priority=_row_get(row, "screenshot_priority"),
        )

    def latest_reference_screenshot(self, target_id: str, page_key: str) -> Path | None:
        """Most recent full-page screenshot belonging to the page's *committed* history."""
        self.init_db()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT reference_screenshot FROM monitor_page_versions
                WHERE target_id = ? AND page_key = ? AND committed = 1
                  AND reference_screenshot IS NOT NULL
                ORDER BY version_number DESC LIMIT 1
                """,
                (target_id, page_key),
            ).fetchone()
        if row is None:
            return None
        path = self.resolve_artifact_path(row["reference_screenshot"])
        return path if path.is_file() else None

    def attach_reference_screenshot(self, target_id: str, page_key: str, path: str) -> None:
        """Attach a full-page screenshot to the page's committed baseline version.

        Used by background batches (and opportunistically by monitoring scans) once the live page
        has been verified to still match that baseline structurally.
        """
        self.init_db()
        now = utc_now_iso()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE monitor_page_versions
                SET reference_screenshot = ?,
                    screenshot_status = 'captured',
                    full_page_screenshot = COALESCE(full_page_screenshot,
                        CASE WHEN status = 'baseline' THEN ? END)
                WHERE version_id = (
                    SELECT version_id FROM monitor_page_versions
                    WHERE target_id = ? AND page_key = ? AND committed = 1
                      AND status != 'removed' AND snapshot_path IS NOT NULL
                    ORDER BY version_number DESC LIMIT 1
                )
                """,
                (path, path, target_id, page_key),
            )
            conn.execute(
                """
                UPDATE monitor_pages
                SET screenshot_status = 'captured', latest_screenshot = ?, last_screenshot_at = ?
                WHERE target_id = ? AND page_key = ?
                """,
                (path, now, target_id, page_key),
            )

    def page_dir(self, target_id: str, page_key: str) -> Path:
        """Directory holding all stored versions for one page of a target."""
        return self.settings.storage_dir / "targets" / target_id / "pages" / page_key

    def list_pages(self, target_id: str) -> list[MonitorPageRecord]:
        """List every page with a committed baseline for a site target."""
        self.init_db()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM monitor_pages WHERE target_id = ? ORDER BY first_seen_at, url",
                (target_id,),
            ).fetchall()
        return [self._row_to_page(row) for row in rows]

    def get_page(self, target_id: str, page_key: str) -> MonitorPageRecord | None:
        """Fetch one page's committed state."""
        self.init_db()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM monitor_pages WHERE target_id = ? AND page_key = ?",
                (target_id, page_key),
            ).fetchone()
        return self._row_to_page(row) if row is not None else None

    def has_committed_baseline(self, target_id: str) -> bool:
        """True once at least one scan of the target has been promoted to the baseline."""
        self.init_db()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM monitor_pages WHERE target_id = ? LIMIT 1", (target_id,)
            ).fetchone()
        return row is not None

    def load_page_snapshot(self, target_id: str, page_key: str) -> dict[str, Any] | None:
        """Load the latest *committed* structural snapshot (the comparison baseline) of a page."""
        self.init_db()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT snapshot_path FROM monitor_page_versions
                WHERE target_id = ? AND page_key = ? AND committed = 1
                  AND snapshot_path IS NOT NULL
                ORDER BY version_number DESC LIMIT 1
                """,
                (target_id, page_key),
            ).fetchone()
        if row is None:
            return None
        path = self.resolve_artifact_path(row["snapshot_path"])
        if not path.is_file():
            return None
        try:
            data = json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def next_page_version_number(self, target_id: str, page_key: str) -> int:
        """Next free version number for a page (counts uncommitted history too, so none collide)."""
        self.init_db()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT MAX(version_number) FROM monitor_page_versions WHERE target_id = ? AND page_key = ?",
                (target_id, page_key),
            ).fetchone()
        return int(row[0] or 0) + 1

    @staticmethod
    def _apply_version_to_page(
        conn: sqlite3.Connection,
        *,
        target_id: str,
        page_key: str,
        version_number: int,
        url: str,
        page_title: str | None,
        status: str,
        captured_at: str,
        fps_json: str | None,
        has_snapshot: bool,
        screenshot_status: str | None,
        screenshot_priority: str | None,
        screenshot_path: str | None,
        depth: int | None,
        scan_id: str | None,
    ) -> None:
        """Make a (committed) version the page's current baseline state."""
        page_status = "removed" if status == "removed" else "active"
        changed_at = None if status in {"baseline", "unchanged"} else captured_at
        conn.execute(
            """
            INSERT INTO monitor_pages (
                target_id, page_key, url, page_title, status, latest_version,
                first_seen_at, last_seen_at, last_changed_at, fingerprints,
                baseline_version, screenshot_status, screenshot_priority, latest_screenshot,
                last_screenshot_at, depth, fail_count, last_error, last_scan_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 'structural_only'), ?, ?, ?, ?, 0, NULL, ?)
            ON CONFLICT(target_id, page_key) DO UPDATE SET
                url = excluded.url,
                page_title = COALESCE(excluded.page_title, monitor_pages.page_title),
                status = excluded.status,
                latest_version = excluded.latest_version,
                last_seen_at = CASE WHEN excluded.status = 'active'
                    THEN excluded.last_seen_at ELSE monitor_pages.last_seen_at END,
                last_changed_at = COALESCE(excluded.last_changed_at, monitor_pages.last_changed_at),
                fingerprints = COALESCE(excluded.fingerprints, monitor_pages.fingerprints),
                baseline_version = COALESCE(excluded.baseline_version, monitor_pages.baseline_version),
                screenshot_status = CASE WHEN ? IS NULL
                    THEN monitor_pages.screenshot_status ELSE excluded.screenshot_status END,
                screenshot_priority = COALESCE(excluded.screenshot_priority, monitor_pages.screenshot_priority),
                latest_screenshot = COALESCE(excluded.latest_screenshot, monitor_pages.latest_screenshot),
                last_screenshot_at = COALESCE(excluded.last_screenshot_at, monitor_pages.last_screenshot_at),
                depth = COALESCE(excluded.depth, monitor_pages.depth),
                fail_count = 0,
                last_error = NULL,
                last_scan_id = COALESCE(excluded.last_scan_id, monitor_pages.last_scan_id)
            """,
            (
                target_id,
                page_key,
                url,
                page_title,
                page_status,
                version_number,
                captured_at,
                captured_at,
                changed_at,
                fps_json,
                version_number if has_snapshot else None,
                screenshot_status,
                screenshot_priority,
                screenshot_path,
                captured_at if screenshot_path else None,
                depth,
                scan_id,
                screenshot_status,
            ),
        )

    def save_page_version(
        self,
        *,
        target_id: str,
        page_key: str,
        version_number: int,
        url: str,
        page_title: str | None,
        captured_at: str,
        check_id: str,
        status: str,
        fingerprints: PageFingerprints | None,
        snapshot: dict[str, Any] | None,
        changed_aspects: list[str],
        changes: list[SemanticChange],
        screenshots: list[str],
        full_page_screenshot: str | None,
        reference_screenshot: str | None = None,
        scan_id: str | None = None,
        committed: bool = True,
        screenshot_status: str | None = None,
        screenshot_priority: str | None = None,
        depth: int | None = None,
    ) -> MonitorPageVersionRecord:
        """Persist a page version (structural snapshot + detected changes).

        committed=False writes history only; the page's baseline changes when commit_scan() runs.
        committed=True (legacy callers) promotes the version immediately.
        """
        self.init_db()
        snapshot_rel: str | None = None
        if snapshot is not None:
            version_dir = self.page_dir(target_id, page_key) / f"v{version_number:04d}"
            version_dir.mkdir(parents=True, exist_ok=True)
            snap_file = version_dir / "structure.json.gz"
            snap_file.write_bytes(
                gzip.compress(
                    json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                )
            )
            snapshot_rel = self._to_portable_path(snap_file)

        version_id = str(uuid.uuid4())
        fps_json = fingerprints.model_dump_json() if fingerprints else None
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO monitor_page_versions (
                    version_id, target_id, page_key, version_number, url, page_title, captured_at,
                    check_id, status, fingerprints, snapshot_path, changed_aspects, changes,
                    screenshots, full_page_screenshot, reference_screenshot, scan_id, committed,
                    screenshot_status, screenshot_priority, depth
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version_id,
                    target_id,
                    page_key,
                    version_number,
                    url,
                    page_title,
                    captured_at,
                    check_id,
                    status,
                    fps_json,
                    snapshot_rel,
                    json.dumps(changed_aspects),
                    json.dumps([c.model_dump() for c in changes]),
                    json.dumps(screenshots),
                    full_page_screenshot,
                    reference_screenshot,
                    scan_id,
                    int(committed),
                    screenshot_status,
                    screenshot_priority,
                    depth,
                ),
            )
            if committed:
                self._apply_version_to_page(
                    conn,
                    target_id=target_id,
                    page_key=page_key,
                    version_number=version_number,
                    url=url,
                    page_title=page_title,
                    status=status,
                    captured_at=captured_at,
                    fps_json=fps_json,
                    has_snapshot=snapshot_rel is not None,
                    screenshot_status=screenshot_status,
                    screenshot_priority=screenshot_priority,
                    screenshot_path=reference_screenshot or full_page_screenshot,
                    depth=depth,
                    scan_id=scan_id,
                )
            row = conn.execute(
                "SELECT * FROM monitor_page_versions WHERE version_id = ?", (version_id,)
            ).fetchone()
        return self._row_to_page_version(row)

    def commit_scan(self, scan_id: str, *, status: str = "completed") -> int:
        """Atomically promote every version written by a successful scan to the baseline.

        Returns the number of promoted versions. Runs in a single SQLite transaction: either the
        whole scan becomes the new baseline, or (on any error) nothing changes.
        """
        self.init_db()
        now = utc_now_iso()
        with closing(self._connect()) as conn, conn:
            scan = conn.execute("SELECT * FROM monitor_scans WHERE scan_id = ?", (scan_id,)).fetchone()
            if scan is None:
                raise KeyError(f"Scan '{scan_id}' not found.")
            target_id = scan["target_id"]
            rows = conn.execute(
                """
                SELECT * FROM monitor_page_versions
                WHERE scan_id = ? AND committed = 0
                ORDER BY page_key, version_number
                """,
                (scan_id,),
            ).fetchall()
            for row in rows:
                self._apply_version_to_page(
                    conn,
                    target_id=row["target_id"],
                    page_key=row["page_key"],
                    version_number=int(row["version_number"]),
                    url=row["url"],
                    page_title=row["page_title"],
                    status=row["status"],
                    captured_at=row["captured_at"],
                    fps_json=row["fingerprints"],
                    has_snapshot=row["snapshot_path"] is not None,
                    screenshot_status=row["screenshot_status"],
                    screenshot_priority=row["screenshot_priority"],
                    screenshot_path=row["reference_screenshot"] or row["full_page_screenshot"],
                    depth=row["depth"],
                    scan_id=scan_id,
                )
            conn.execute(
                "UPDATE monitor_page_versions SET committed = 1 WHERE scan_id = ? AND committed = 0",
                (scan_id,),
            )
            # Pages revisited without change: mark them seen by this successful scan.
            conn.execute(
                """
                UPDATE monitor_pages
                SET last_seen_at = ?, status = 'active', last_scan_id = ?, fail_count = 0, last_error = NULL
                WHERE target_id = ? AND page_key IN (
                    SELECT page_key FROM monitor_crawl_queue
                    WHERE scan_id = ? AND state = 'done' AND outcome = 'unchanged' AND page_key IS NOT NULL
                )
                """,
                (now, scan_id, target_id, scan_id),
            )
            # Pages that failed to load keep their previous baseline; only the error is noted.
            conn.execute(
                """
                UPDATE monitor_pages
                SET fail_count = fail_count + 1,
                    last_error = (
                        SELECT q.last_error FROM monitor_crawl_queue q
                        WHERE q.scan_id = ? AND q.page_key = monitor_pages.page_key AND q.state = 'failed'
                        LIMIT 1
                    )
                WHERE target_id = ? AND page_key IN (
                    SELECT page_key FROM monitor_crawl_queue
                    WHERE scan_id = ? AND state = 'failed' AND page_key IS NOT NULL
                )
                """,
                (scan_id, target_id, scan_id),
            )
            # Screenshot jobs: finished when the page now has a full-page screenshot; jobs deferred
            # because the page had changed get another chance against the new baseline.
            conn.execute(
                """
                UPDATE monitor_screenshot_jobs SET state = 'done', updated_at = ?
                WHERE target_id = ? AND state != 'done' AND page_key IN (
                    SELECT page_key FROM monitor_pages
                    WHERE target_id = ? AND screenshot_status = 'captured'
                )
                """,
                (now, target_id, target_id),
            )
            conn.execute(
                """
                UPDATE monitor_screenshot_jobs SET state = 'pending', updated_at = ?
                WHERE target_id = ? AND state = 'deferred'
                """,
                (now, target_id),
            )
            conn.execute(
                """
                UPDATE monitor_scans
                SET status = ?, baseline_promoted = 1, finished_at = ?, updated_at = ?
                WHERE scan_id = ?
                """,
                (status, now, now, scan_id),
            )
        return len(rows)

    def touch_page(self, target_id: str, page_key: str, *, seen_at: str, page_title: str | None) -> None:
        """Mark an unchanged page as seen in the latest crawl."""
        self.init_db()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE monitor_pages
                SET last_seen_at = ?, status = 'active', page_title = COALESCE(?, page_title)
                WHERE target_id = ? AND page_key = ?
                """,
                (seen_at, page_title, target_id, page_key),
            )

    def list_page_versions(
        self,
        target_id: str,
        page_key: str | None = None,
        limit: int = 100,
        *,
        include_uncommitted: bool = False,
    ) -> list[MonitorPageVersionRecord]:
        """List the change history of one page (or of every page) newest first."""
        self.init_db()
        sql = "SELECT * FROM monitor_page_versions WHERE target_id = ?"
        params: list[Any] = [target_id]
        if page_key:
            sql += " AND page_key = ?"
            params.append(page_key)
        if not include_uncommitted:
            sql += " AND committed = 1"
        sql += " ORDER BY captured_at DESC, version_number DESC LIMIT ?"
        params.append(limit)
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_page_version(row) for row in rows]

    def bump_target_version(self, target_id: str) -> int:
        """Increment and return the site-level version counter of a target."""
        self.init_db()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE monitor_targets SET latest_version = latest_version + 1, updated_at = ? WHERE target_id = ?",
                (utc_now_iso(), target_id),
            )
            row = conn.execute(
                "SELECT latest_version FROM monitor_targets WHERE target_id = ?", (target_id,)
            ).fetchone()
        return int(row[0]) if row else 0

    # ------------------------------------------------------------------------------------------
    # Scans (status, timestamps, resumability)
    # ------------------------------------------------------------------------------------------

    @staticmethod
    def _row_to_scan(row: sqlite3.Row) -> MonitorScanRecord:
        return MonitorScanRecord(
            scan_id=row["scan_id"],
            target_id=row["target_id"],
            scan_type=row["scan_type"],
            status=row["status"],
            started_at=row["started_at"],
            updated_at=row["updated_at"],
            finished_at=row["finished_at"],
            pages_discovered=int(row["pages_discovered"] or 0),
            pages_processed=int(row["pages_processed"] or 0),
            pages_failed=int(row["pages_failed"] or 0),
            pages_changed=int(row["pages_changed"] or 0),
            screenshots_taken=int(row["screenshots_taken"] or 0),
            screenshots_deferred=int(row["screenshots_deferred"] or 0),
            crawl_complete=bool(row["crawl_complete"]),
            baseline_promoted=bool(row["baseline_promoted"]),
            resume_count=int(row["resume_count"] or 0),
            error=row["error"],
        )

    def create_scan(self, target_id: str, scan_type: str) -> MonitorScanRecord:
        """Start a new scan record in 'running' state."""
        self.init_db()
        scan_id = str(uuid.uuid4())
        now = utc_now_iso()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO monitor_scans (scan_id, target_id, scan_type, status, started_at, updated_at)
                VALUES (?, ?, ?, 'running', ?, ?)
                """,
                (scan_id, target_id, scan_type, now, now),
            )
        scan = self.get_scan(scan_id)
        assert scan is not None
        return scan

    def get_scan(self, scan_id: str) -> MonitorScanRecord | None:
        self.init_db()
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM monitor_scans WHERE scan_id = ?", (scan_id,)).fetchone()
        return self._row_to_scan(row) if row is not None else None

    def update_scan(self, scan_id: str, **fields: Any) -> None:
        """Update whitelisted scan columns (also refreshes the updated_at heartbeat)."""
        unknown = set(fields) - _SCAN_UPDATABLE
        if unknown:
            raise ValueError(f"Unknown scan fields: {sorted(unknown)}")
        self.init_db()
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = [int(v) if isinstance(v, bool) else v for v in fields.values()]
        sql = "UPDATE monitor_scans SET updated_at = ?" + (f", {assignments}" if assignments else "")
        with closing(self._connect()) as conn, conn:
            conn.execute(sql + " WHERE scan_id = ?", (utc_now_iso(), *values, scan_id))

    def increment_scan(self, scan_id: str, **deltas: int) -> None:
        """Atomically add to scan counters (pages_processed, screenshots_taken, ...)."""
        unknown = set(deltas) - _SCAN_UPDATABLE
        if unknown:
            raise ValueError(f"Unknown scan fields: {sorted(unknown)}")
        if not deltas:
            return
        self.init_db()
        assignments = ", ".join(f"{name} = {name} + ?" for name in deltas)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                f"UPDATE monitor_scans SET updated_at = ?, {assignments} WHERE scan_id = ?",
                (utc_now_iso(), *deltas.values(), scan_id),
            )

    def list_scans(self, target_id: str, limit: int = 50) -> list[MonitorScanRecord]:
        self.init_db()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM monitor_scans WHERE target_id = ? ORDER BY started_at DESC LIMIT ?",
                (target_id, limit),
            ).fetchall()
        return [self._row_to_scan(row) for row in rows]

    def find_resumable_scan(self, target_id: str, max_age_hours: float) -> MonitorScanRecord | None:
        """Return the newest interrupted (or crashed while 'running') scan young enough to resume.

        Older unfinished scans are marked 'abandoned'; their uncommitted versions stay as history.
        """
        self.init_db()
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        now = utc_now_iso()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE monitor_scans SET status = 'abandoned', finished_at = ?, updated_at = ?,
                    error = COALESCE(error, 'Unfinished scan was too old to resume.')
                WHERE target_id = ? AND status IN ('running', 'interrupted') AND updated_at < ?
                """,
                (now, now, target_id, cutoff),
            )
            row = conn.execute(
                """
                SELECT * FROM monitor_scans
                WHERE target_id = ? AND status IN ('running', 'interrupted')
                ORDER BY started_at DESC LIMIT 1
                """,
                (target_id,),
            ).fetchone()
        return self._row_to_scan(row) if row is not None else None

    def abandon_unfinished_scans(self, target_id: str, reason: str) -> None:
        """Close every running/interrupted scan of a target without promoting it."""
        self.init_db()
        now = utc_now_iso()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE monitor_scans SET status = 'abandoned', finished_at = ?, updated_at = ?,
                    error = COALESCE(error, ?)
                WHERE target_id = ? AND status IN ('running', 'interrupted')
                """,
                (now, now, reason, target_id),
            )

    # ------------------------------------------------------------------------------------------
    # Crawl frontier (persistent queue => resumable crawling)
    # ------------------------------------------------------------------------------------------

    @staticmethod
    def _row_to_queue_item(row: sqlite3.Row) -> CrawlQueueItem:
        return CrawlQueueItem(
            scan_id=row["scan_id"],
            url=row["url"],
            depth=int(row["depth"]),
            source=row["source"],
            sitemap_priority=row["sitemap_priority"],
            state=row["state"],
            attempts=int(row["attempts"] or 0),
            last_error=row["last_error"],
            landed_url=row["landed_url"],
            page_key=row["page_key"],
            outcome=row["outcome"],
            seq=int(row["seq"]),
        )

    def enqueue_urls(self, scan_id: str, target_id: str, items: list[dict[str, Any]]) -> int:
        """Add URLs to a scan's frontier (duplicates are ignored). Returns how many were new."""
        if not items:
            return 0
        self.init_db()
        now = utc_now_iso()
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM monitor_crawl_queue WHERE scan_id = ?", (scan_id,)
            ).fetchone()
            seq = int(row[0])
            before = conn.total_changes
            for item in items:
                seq += 1
                conn.execute(
                    """
                    INSERT OR IGNORE INTO monitor_crawl_queue (
                        scan_id, url, target_id, depth, source, sitemap_priority, state,
                        attempts, seq, enqueued_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                    """,
                    (
                        scan_id,
                        item["url"],
                        target_id,
                        int(item.get("depth", 0)),
                        item.get("source", "link"),
                        item.get("sitemap_priority"),
                        seq,
                        now,
                        now,
                    ),
                )
            return conn.total_changes - before

    def claim_next_url(self, scan_id: str) -> CrawlQueueItem | None:
        """Take the next pending URL (shallowest first, then discovery order)."""
        self.init_db()
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                """
                SELECT * FROM monitor_crawl_queue
                WHERE scan_id = ? AND state = 'pending'
                ORDER BY depth ASC, seq ASC LIMIT 1
                """,
                (scan_id,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE monitor_crawl_queue SET state = 'in_progress', updated_at = ?
                WHERE scan_id = ? AND url = ?
                """,
                (utc_now_iso(), scan_id, row["url"]),
            )
        item = self._row_to_queue_item(row)
        item.state = "in_progress"
        return item

    def claim_landed_url(self, scan_id: str, target_id: str, landed: str, depth: int) -> bool:
        """After a redirect, claim the landing URL so two redirects to it are not processed twice."""
        self.init_db()
        now = utc_now_iso()
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT state FROM monitor_crawl_queue WHERE scan_id = ? AND url = ?",
                (scan_id, landed),
            ).fetchone()
            if row is None:
                seq_row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM monitor_crawl_queue WHERE scan_id = ?",
                    (scan_id,),
                ).fetchone()
                conn.execute(
                    """
                    INSERT INTO monitor_crawl_queue (
                        scan_id, url, target_id, depth, source, state, attempts, seq,
                        enqueued_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'link', 'in_progress', 0, ?, ?, ?)
                    """,
                    (scan_id, landed, target_id, depth, int(seq_row[0]) + 1, now, now),
                )
                return True
            if row["state"] == "pending":
                conn.execute(
                    """
                    UPDATE monitor_crawl_queue SET state = 'in_progress', updated_at = ?
                    WHERE scan_id = ? AND url = ?
                    """,
                    (now, scan_id, landed),
                )
                return True
            return False

    _QUEUE_UPDATABLE = frozenset({"state", "attempts", "last_error", "landed_url", "page_key", "outcome"})

    def update_queue_item(self, scan_id: str, url: str, **fields: Any) -> None:
        unknown = set(fields) - self._QUEUE_UPDATABLE
        if unknown:
            raise ValueError(f"Unknown queue fields: {sorted(unknown)}")
        self.init_db()
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                f"UPDATE monitor_crawl_queue SET updated_at = ?, {assignments} WHERE scan_id = ? AND url = ?",
                (utc_now_iso(), *fields.values(), scan_id, url),
            )

    def release_in_progress(self, scan_id: str) -> int:
        """Return URLs left 'in_progress' by an interrupted run to the pending state."""
        self.init_db()
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                UPDATE monitor_crawl_queue SET state = 'pending', updated_at = ?
                WHERE scan_id = ? AND state = 'in_progress'
                """,
                (utc_now_iso(), scan_id),
            )
            return cur.rowcount

    def queue_counts(self, scan_id: str) -> dict[str, int]:
        self.init_db()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS n FROM monitor_crawl_queue WHERE scan_id = ? GROUP BY state",
                (scan_id,),
            ).fetchall()
        return {row["state"]: int(row["n"]) for row in rows}

    def list_queue(self, scan_id: str, state: str | None = None, limit: int = 1000) -> list[CrawlQueueItem]:
        self.init_db()
        sql = "SELECT * FROM monitor_crawl_queue WHERE scan_id = ?"
        params: list[Any] = [scan_id]
        if state:
            sql += " AND state = ?"
            params.append(state)
        sql += " ORDER BY seq LIMIT ?"
        params.append(limit)
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_queue_item(row) for row in rows]

    def scan_seen_page_keys(self, scan_id: str) -> set[str]:
        """Page keys this scan reached (successfully or not) - used for removed-page detection."""
        self.init_db()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT page_key FROM monitor_crawl_queue
                WHERE scan_id = ? AND page_key IS NOT NULL AND state IN ('done', 'failed')
                """,
                (scan_id,),
            ).fetchall()
        return {row["page_key"] for row in rows}

    # ------------------------------------------------------------------------------------------
    # Element-level fingerprints
    # ------------------------------------------------------------------------------------------

    def save_element_fingerprints(
        self, target_id: str, page_key: str, version_number: int, rows: list[dict[str, Any]]
    ) -> None:
        if not rows:
            return
        self.init_db()
        with closing(self._connect()) as conn, conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO monitor_element_fingerprints (
                    target_id, page_key, version_number, element_id, tag, selector,
                    content_fp, style_fp, image_fp, bbox
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        target_id,
                        page_key,
                        version_number,
                        row["element_id"],
                        row["tag"],
                        row.get("selector"),
                        row["content_fp"],
                        row["style_fp"],
                        row.get("image_fp"),
                        json.dumps(row.get("bbox")),
                    )
                    for row in rows
                ],
            )

    def list_element_fingerprints(
        self, target_id: str, page_key: str, version_number: int | None = None
    ) -> list[dict[str, Any]]:
        """Element fingerprints of one version (defaults to the committed baseline version)."""
        self.init_db()
        if version_number is None:
            page = self.get_page(target_id, page_key)
            if page is None or page.baseline_version is None:
                return []
            version_number = page.baseline_version
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM monitor_element_fingerprints
                WHERE target_id = ? AND page_key = ? AND version_number = ?
                ORDER BY element_id
                """,
                (target_id, page_key, version_number),
            ).fetchall()
        return [
            {
                "element_id": row["element_id"],
                "tag": row["tag"],
                "selector": row["selector"],
                "content_fp": row["content_fp"],
                "style_fp": row["style_fp"],
                "image_fp": row["image_fp"],
                "bbox": _parse_json(row["bbox"], None),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------------------------------
    # Screenshot records (+ duplicate avoidance)
    # ------------------------------------------------------------------------------------------

    @staticmethod
    def _row_to_screenshot(row: sqlite3.Row) -> ScreenshotRecord:
        return ScreenshotRecord(
            screenshot_id=row["screenshot_id"],
            target_id=row["target_id"],
            page_key=row["page_key"],
            version_number=row["version_number"],
            scan_id=row["scan_id"],
            kind=row["kind"],
            path=row["path"],
            sha256=row["sha256"],
            width=row["width"],
            height=row["height"],
            reason=row["reason"],
            captured_at=row["captured_at"],
        )

    def record_screenshot(
        self,
        target_id: str,
        page_key: str,
        file_path: Path,
        kind: str,
        *,
        version_number: int | None = None,
        scan_id: str | None = None,
        reason: str | None = None,
        dedupe: bool = True,
    ) -> str:
        """Register a screenshot file and return its portable path.

        With dedupe=True, a full-page/reference image byte-identical to the page's latest stored
        one is not kept twice: the new file is deleted and the existing path is returned.
        """
        self.init_db()
        data = file_path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        portable = self._to_portable_path(file_path)
        if dedupe and kind in {"full_page", "reference"}:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    """
                    SELECT path FROM monitor_screenshots
                    WHERE target_id = ? AND page_key = ? AND kind IN ('full_page', 'reference')
                    ORDER BY captured_at DESC LIMIT 1
                    """,
                    (target_id, page_key),
                ).fetchone()
                same = conn.execute(
                    """
                    SELECT path FROM monitor_screenshots
                    WHERE target_id = ? AND page_key = ? AND sha256 = ?
                      AND kind IN ('full_page', 'reference')
                    ORDER BY captured_at DESC LIMIT 1
                    """,
                    (target_id, page_key, digest),
                ).fetchone()
            if (
                row is not None
                and same is not None
                and row["path"] == same["path"]
                and same["path"] != portable
                and self.resolve_artifact_path(same["path"]).is_file()
            ):
                with suppress(OSError):
                    file_path.unlink()
                return str(same["path"])
        width = height = None
        with suppress(Exception):
            with Image.open(BytesIO(data)) as im:
                width, height = im.width, im.height
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO monitor_screenshots (
                    screenshot_id, target_id, page_key, version_number, scan_id, kind, path,
                    sha256, width, height, reason, captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    target_id,
                    page_key,
                    version_number,
                    scan_id,
                    kind,
                    portable,
                    digest,
                    width,
                    height,
                    reason,
                    utc_now_iso(),
                ),
            )
        return portable

    def list_screenshots(
        self, target_id: str, page_key: str | None = None, limit: int = 200
    ) -> list[ScreenshotRecord]:
        self.init_db()
        sql = "SELECT * FROM monitor_screenshots WHERE target_id = ?"
        params: list[Any] = [target_id]
        if page_key:
            sql += " AND page_key = ?"
            params.append(page_key)
        sql += " ORDER BY captured_at DESC LIMIT ?"
        params.append(limit)
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_screenshot(row) for row in rows]

    # ------------------------------------------------------------------------------------------
    # Background screenshot jobs
    # ------------------------------------------------------------------------------------------

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> ScreenshotJobRecord:
        return ScreenshotJobRecord(
            target_id=row["target_id"],
            page_key=row["page_key"],
            url=row["url"],
            priority=row["priority"],
            state=row["state"],
            attempts=int(row["attempts"] or 0),
            last_error=row["last_error"],
            enqueued_at=row["enqueued_at"],
            updated_at=row["updated_at"],
        )

    def enqueue_screenshot_job(self, target_id: str, page_key: str, url: str, priority: str) -> None:
        """Queue (or re-queue) a background full-page screenshot for a structural-only page."""
        self.init_db()
        now = utc_now_iso()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO monitor_screenshot_jobs (
                    target_id, page_key, url, priority, state, attempts, enqueued_at, updated_at
                ) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?)
                ON CONFLICT(target_id, page_key) DO UPDATE SET
                    url = excluded.url,
                    priority = excluded.priority,
                    state = CASE WHEN monitor_screenshot_jobs.state = 'running'
                        THEN 'running' ELSE 'pending' END,
                    attempts = 0,
                    last_error = NULL,
                    updated_at = excluded.updated_at
                """,
                (target_id, page_key, url, priority, now, now),
            )

    def claim_screenshot_jobs(self, target_id: str, limit: int) -> list[ScreenshotJobRecord]:
        """Claim up to `limit` pending jobs whose page has a committed, screenshot-less baseline."""
        if limit <= 0:
            return []
        self.init_db()
        now = utc_now_iso()
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """
                SELECT j.* FROM monitor_screenshot_jobs j
                JOIN monitor_pages p ON p.target_id = j.target_id AND p.page_key = j.page_key
                WHERE j.target_id = ? AND j.state = 'pending'
                  AND p.status = 'active' AND p.baseline_version IS NOT NULL
                  AND p.screenshot_status != 'captured'
                ORDER BY CASE j.priority WHEN 'homepage' THEN 0 WHEN 'important' THEN 1 ELSE 2 END,
                         j.enqueued_at, j.page_key
                LIMIT ?
                """,
                (target_id, limit),
            ).fetchall()
            for row in rows:
                conn.execute(
                    """
                    UPDATE monitor_screenshot_jobs SET state = 'running', updated_at = ?
                    WHERE target_id = ? AND page_key = ?
                    """,
                    (now, target_id, row["page_key"]),
                )
        jobs = [self._row_to_job(row) for row in rows]
        for job in jobs:
            job.state = "running"
        return jobs

    def finish_screenshot_job(
        self, target_id: str, page_key: str, state: str, *, error: str | None = None, attempted: bool = True
    ) -> None:
        self.init_db()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE monitor_screenshot_jobs
                SET state = ?, last_error = ?, attempts = attempts + ?, updated_at = ?
                WHERE target_id = ? AND page_key = ?
                """,
                (state, error, int(attempted), utc_now_iso(), target_id, page_key),
            )

    def get_screenshot_job(self, target_id: str, page_key: str) -> ScreenshotJobRecord | None:
        self.init_db()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM monitor_screenshot_jobs WHERE target_id = ? AND page_key = ?",
                (target_id, page_key),
            ).fetchone()
        return self._row_to_job(row) if row is not None else None

    def reset_stale_screenshot_jobs(self, target_id: str) -> int:
        """Jobs left 'running' by a crashed worker become pending again."""
        self.init_db()
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                UPDATE monitor_screenshot_jobs SET state = 'pending', updated_at = ?
                WHERE target_id = ? AND state = 'running'
                """,
                (utc_now_iso(), target_id),
            )
            return cur.rowcount

    def screenshot_job_counts(self, target_id: str) -> dict[str, int]:
        self.init_db()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT state, COUNT(*) AS n FROM monitor_screenshot_jobs
                WHERE target_id = ? GROUP BY state
                """,
                (target_id,),
            ).fetchall()
        return {row["state"]: int(row["n"]) for row in rows}

    def set_page_screenshot_status(self, target_id: str, page_key: str, status: str) -> None:
        self.init_db()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE monitor_pages SET screenshot_status = ? WHERE target_id = ? AND page_key = ?",
                (status, target_id, page_key),
            )

    def screenshot_coverage(self, target_id: str) -> dict[str, Any]:
        """Which pages have screenshots and which only have structural baselines."""
        self.init_db()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT screenshot_status, COUNT(*) AS n FROM monitor_pages
                WHERE target_id = ? AND status = 'active' GROUP BY screenshot_status
                """,
                (target_id,),
            ).fetchall()
            total_files = conn.execute(
                "SELECT COUNT(*) FROM monitor_screenshots WHERE target_id = ?", (target_id,)
            ).fetchone()[0]
        by_status = {row["screenshot_status"]: int(row["n"]) for row in rows}
        return {
            "pages_total": sum(by_status.values()),
            "pages_with_full_screenshot": by_status.get("captured", 0),
            "pages_structural_only": sum(
                n for status, n in by_status.items() if status != "captured"
            ),
            "by_status": by_status,
            "jobs": self.screenshot_job_counts(target_id),
            "screenshot_files": int(total_files),
        }

    # ------------------------------------------------------------------------------------------
    # Errors and retries
    # ------------------------------------------------------------------------------------------

    def record_error(
        self,
        target_id: str,
        *,
        stage: str,
        error: str,
        scan_id: str | None = None,
        page_url: str | None = None,
        attempt: int = 1,
    ) -> None:
        self.init_db()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO monitor_errors (
                    error_id, target_id, scan_id, page_url, stage, attempt, error, occurred_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (str(uuid.uuid4()), target_id, scan_id, page_url, stage, attempt, error[:2000], utc_now_iso()),
            )

    def list_errors(
        self, target_id: str, scan_id: str | None = None, limit: int = 200
    ) -> list[MonitorErrorRecord]:
        self.init_db()
        sql = "SELECT * FROM monitor_errors WHERE target_id = ?"
        params: list[Any] = [target_id]
        if scan_id:
            sql += " AND scan_id = ?"
            params.append(scan_id)
        sql += " ORDER BY occurred_at DESC LIMIT ?"
        params.append(limit)
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            MonitorErrorRecord(
                error_id=row["error_id"],
                target_id=row["target_id"],
                scan_id=row["scan_id"],
                page_url=row["page_url"],
                stage=row["stage"],
                attempt=int(row["attempt"]),
                error=row["error"],
                occurred_at=row["occurred_at"],
            )
            for row in rows
        ]
