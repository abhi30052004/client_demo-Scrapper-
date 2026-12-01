"""Configuration, SSRF-safe URL validation, and API schemas."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_STORAGE_DIR = BACKEND_DIR / "storage"
DEFAULT_DATABASE_PATH = DEFAULT_STORAGE_DIR / "executions.db"

BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.internal",
        "169.254.169.254",
    }
)


def sanitize_domain(raw_url: str) -> str:
    """Extract and sanitize a filesystem-safe domain folder name from a URL."""
    parsed = urlparse(raw_url.strip())
    host = (parsed.hostname or raw_url).lower().strip(".")
    sanitized = re.sub(r"[^a-z0-9.-]+", "_", host).strip("._")
    return sanitized or "unknown-site"


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP address is private, loopback, link-local, reserved, or unspecified."""
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def validate_http_url(raw_url: str, *, allow_private: bool = False) -> str:
    """Validate that a URL is a well-formed public HTTP/HTTPS URL safe from SSRF."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("URL cannot be empty.")

    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme '{parsed.scheme}'. Only http and https are allowed.")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError(f"Invalid URL '{cleaned}': missing host.")

    hostname = parsed.hostname.lower().rstrip(".")
    if allow_private:
        return cleaned

    if hostname in BLOCKED_HOSTNAMES or hostname.endswith(".local") or hostname.endswith(".internal"):
        raise ValueError(f"Blocked host '{hostname}' is not allowed.")

    try:
        ip_literal = ipaddress.ip_address(hostname)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if _is_disallowed_ip(ip_literal):
            raise ValueError(f"Blocked IP address '{hostname}' is not allowed.")
        return cleaned

    try:
        addr_infos = socket.getaddrinfo(
            hostname,
            parsed.port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve hostname '{hostname}': {exc}") from exc

    resolved_ips = {info[4][0] for info in addr_infos if info[4]}
    if not resolved_ips:
        raise ValueError(f"Hostname '{hostname}' resolved to no addresses.")

    for raw_ip in resolved_ips:
        ip_obj = ipaddress.ip_address(raw_ip.split("%")[0])
        if _is_disallowed_ip(ip_obj):
            raise ValueError(f"Hostname '{hostname}' resolved to disallowed IP '{raw_ip}'.")

    return cleaned


class Settings(BaseModel):
    """Centralized application settings loaded from environment variables."""

    app_name: str = Field(default="Universal Website Screenshot Capture")
    storage_dir: Path = Field(
        default_factory=lambda: Path(os.getenv("SCRAPER_STORAGE_DIR", str(DEFAULT_STORAGE_DIR)))
    )
    database_path: Path = Field(
        default_factory=lambda: Path(os.getenv("SCRAPER_DATABASE_PATH", str(DEFAULT_DATABASE_PATH)))
    )
    allow_private_urls: bool = Field(
        default_factory=lambda: os.getenv("SCRAPER_ALLOW_PRIVATE_URLS", "false").lower() in {"1", "true", "yes"}
    )
    default_headless: bool = Field(
        default_factory=lambda: os.getenv("SCRAPER_HEADLESS", "true").lower() not in {"0", "false", "no"}
    )
    default_viewport_width: int = Field(default=1440, ge=320, le=3840)
    default_viewport_height: int = Field(default=900, ge=240, le=2160)
    default_timeout_ms: int = Field(default=30000, ge=1000, le=120000)
    default_scroll_step_px: int = Field(default=600, ge=100, le=2000)
    default_scroll_delay_ms: int = Field(default=300, ge=0, le=5000)
    default_wait_after_load_ms: int = Field(default=1500, ge=0, le=30000)
    default_max_scroll_steps: int = Field(default=50, ge=1, le=200)
    default_enable_long_scroll: bool = Field(default=True)
    default_enable_load_more: bool = Field(default=False)
    default_max_load_more_clicks: int = Field(default=5, ge=0, le=50)
    default_enable_pagination: bool = Field(default=False)
    default_max_pagination_pages: int = Field(default=3, ge=1, le=20)
    default_crawl_site: bool = Field(default=False)
    default_max_crawl_pages: int = Field(default=25, ge=1, le=200)
    max_concurrent_captures: int = Field(default=2, ge=1, le=10)

    def resolve_options(self, options: CaptureOptions) -> ResolvedCaptureOptions:
        """Merge user-supplied CaptureOptions with centralized Settings defaults."""
        return ResolvedCaptureOptions(
            headless=self.default_headless if options.headless is None else options.headless,
            viewport_width=self.default_viewport_width if options.viewport_width is None else options.viewport_width,
            viewport_height=self.default_viewport_height if options.viewport_height is None else options.viewport_height,
            timeout_ms=self.default_timeout_ms if options.timeout_ms is None else options.timeout_ms,
            wait_after_load_ms=self.default_wait_after_load_ms if options.wait_after_load_ms is None else options.wait_after_load_ms,
            scroll_step_px=self.default_scroll_step_px if options.scroll_step_px is None else options.scroll_step_px,
            scroll_delay_ms=self.default_scroll_delay_ms if options.scroll_delay_ms is None else options.scroll_delay_ms,
            max_scroll_steps=self.default_max_scroll_steps if options.max_scroll_steps is None else options.max_scroll_steps,
            enable_long_scroll=self.default_enable_long_scroll if options.enable_long_scroll is None else options.enable_long_scroll,
            enable_load_more=self.default_enable_load_more if options.enable_load_more is None else options.enable_load_more,
            max_load_more_clicks=self.default_max_load_more_clicks if options.max_load_more_clicks is None else options.max_load_more_clicks,
            enable_pagination=self.default_enable_pagination if options.enable_pagination is None else options.enable_pagination,
            max_pagination_pages=self.default_max_pagination_pages if options.max_pagination_pages is None else options.max_pagination_pages,
            crawl_site=self.default_crawl_site if options.crawl_site is None else options.crawl_site,
            max_crawl_pages=self.default_max_crawl_pages if options.max_crawl_pages is None else options.max_crawl_pages,
            capture_viewport=options.capture_viewport,
            capture_full_page=options.capture_full_page,
            dismiss_popups=options.dismiss_popups,
        )


class CaptureOptions(BaseModel):
    """Optional per-request overrides for browser and screenshot capture."""

    headless: bool | None = Field(default=None, description="Run Chromium in headless mode.")
    viewport_width: int | None = Field(default=None, ge=320, le=3840)
    viewport_height: int | None = Field(default=None, ge=240, le=2160)
    timeout_ms: int | None = Field(default=None, ge=1000, le=120000)
    wait_after_load_ms: int | None = Field(default=None, ge=0, le=30000)
    scroll_step_px: int | None = Field(default=None, ge=100, le=2000)
    scroll_delay_ms: int | None = Field(default=None, ge=0, le=5000)
    max_scroll_steps: int | None = Field(default=None, ge=1, le=200)
    enable_long_scroll: bool | None = Field(default=None)
    enable_load_more: bool | None = Field(default=None)
    max_load_more_clicks: int | None = Field(default=None, ge=0, le=50)
    enable_pagination: bool | None = Field(default=None)
    max_pagination_pages: int | None = Field(default=None, ge=1, le=20)
    crawl_site: bool | None = Field(
        default=None,
        description="Follow same-site links from the start URL and capture a full-page screenshot of every page found.",
    )
    max_crawl_pages: int | None = Field(default=None, ge=1, le=200)
    capture_viewport: bool = Field(default=True)
    capture_full_page: bool = Field(default=True)
    dismiss_popups: bool = Field(default=True)

    @model_validator(mode="after")
    def ensure_at_least_one_capture(self) -> CaptureOptions:
        """Ensure at least one screenshot type is enabled."""
        if not self.capture_viewport and not self.capture_full_page:
            raise ValueError("At least one of capture_viewport or capture_full_page must be True.")
        return self


class ResolvedCaptureOptions(BaseModel):
    """Fully resolved capture options with concrete values."""

    headless: bool
    viewport_width: int
    viewport_height: int
    timeout_ms: int
    wait_after_load_ms: int
    scroll_step_px: int
    scroll_delay_ms: int
    max_scroll_steps: int
    enable_long_scroll: bool
    enable_load_more: bool
    max_load_more_clicks: int
    enable_pagination: bool
    max_pagination_pages: int
    crawl_site: bool = False
    max_crawl_pages: int = 25
    capture_viewport: bool
    capture_full_page: bool
    dismiss_popups: bool


class CaptureRequest(BaseModel):
    """Request payload accepting either a single URL or a list of URLs."""

    url: str | None = Field(default=None, description="Single website URL to capture.")
    urls: list[str] | None = Field(default=None, description="Multiple website URLs to capture.")
    options: CaptureOptions = Field(default_factory=CaptureOptions)

    @field_validator("url")
    @classmethod
    def validate_single_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("URL cannot be empty.")
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
            raise ValueError(f"Invalid HTTP/HTTPS URL '{cleaned}'.")
        return cleaned

    @field_validator("urls")
    @classmethod
    def validate_url_list(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return [cls.validate_single_url(item) or "" for item in value]

    @model_validator(mode="after")
    def resolve_urls(self) -> CaptureRequest:
        """Ensure at least one valid URL is provided."""
        if not self.resolved_urls:
            raise ValueError("Provide either 'url' or a non-empty 'urls' list.")
        return self

    @property
    def resolved_urls(self) -> list[str]:
        """Return deduplicated ordered list of URLs to capture."""
        items: list[str] = []
        if self.url:
            items.append(self.url)
        if self.urls:
            items.extend(self.urls)
        seen: set[str] = set()
        ordered: list[str] = []
        for item in items:
            if item not in seen:
                seen.add(item)
                ordered.append(item)
        return ordered


DEFAULT_JOURNEY_URLS: dict[str, str] = {
    "uswitch": "https://www.uswitch.com/mobiles/",
    "three_uk": "https://www.three.co.uk/",
}


class JourneyStepSpec(BaseModel):
    """Configurable step specification for custom or parameterized journeys."""

    action: Literal[
        "navigate",
        "click",
        "open_menu",
        "select_dropdown",
        "expand_see_more",
        "read_variants",
        "select_storage",
        "select_colour",
        "select_plan",
        "select_addon",
        "select_insurance",
        "add_to_basket",
        "verify_state",
        "wait",
    ]
    label: str = Field(min_length=1, max_length=120)
    selector: str | None = None
    value: str | None = None
    verify_selector: str | None = None
    verify_text: str | None = None
    optional: bool = False
    capture_screenshot: bool = True
    timeout_ms: int = Field(default=8000, ge=500, le=60000)


class JourneyStepResult(BaseModel):
    """Execution result and verification state for a single journey step."""

    step_index: int
    step_name: str
    action: str
    status: Literal["completed", "skipped", "failed"]
    message: str | None = None
    url: str | None = None
    verified: bool = False
    verification_detail: str | None = None
    screenshot_path: str | None = None
    screenshot_url: str | None = None
    discovered: dict[str, object] = Field(default_factory=dict)
    selected: dict[str, object] = Field(default_factory=dict)
    duration_ms: int = 0


class JourneyRequest(BaseModel):
    """Request payload to execute a website interaction journey."""

    website_url: str | None = Field(default=None, description="Target website URL.")
    journey_type: Literal["auto", "uswitch", "three_uk", "custom"] = Field(default="auto")
    brand: str | None = Field(default=None)
    device_model: str | None = Field(default=None)
    custom_device: str | None = Field(default=None)
    storage: str | None = Field(default=None)
    colour: str | None = Field(default=None)
    plan_preference: str | None = Field(default=None)
    contract_term: str | None = Field(default=None)
    upfront_payment: str | None = Field(default=None)
    include_addons: bool = Field(default=False)
    include_insurance: bool = Field(default=False)
    add_to_basket: bool = Field(default=True)
    steps: list[JourneyStepSpec] = Field(default_factory=list)
    options: CaptureOptions = Field(default_factory=CaptureOptions)

    @field_validator("website_url")
    @classmethod
    def validate_website_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
            raise ValueError(f"Invalid HTTP/HTTPS URL '{cleaned}'.")
        return cleaned

    @model_validator(mode="after")
    def resolve_defaults(self) -> JourneyRequest:
        """Resolve default URL from journey preset and enforce valid configuration."""
        if not self.website_url:
            default_url = DEFAULT_JOURNEY_URLS.get(self.journey_type)
            if not default_url:
                raise ValueError("Provide 'website_url' or choose a built-in journey_type ('uswitch' or 'three_uk').")
            self.website_url = default_url
        if self.journey_type == "custom" and not self.steps:
            raise ValueError("Custom journey requires at least one step in 'steps'.")
        return self

    @property
    def target_device(self) -> str | None:
        """Return custom_device when provided, otherwise device_model."""
        if self.custom_device and self.custom_device.strip():
            return self.custom_device.strip()
        if self.device_model and self.device_model.strip():
            return self.device_model.strip()
        return None


class ExecutionRecord(BaseModel):
    """Persisted metadata for a single website capture or journey execution."""

    execution_id: str
    domain: str | None = None
    website_url: str
    page_title: str | None = None
    final_url: str | None = None
    execution_timestamp: str
    duration_seconds: float | None = None
    execution_type: Literal["capture", "journey"] = "capture"
    journey_name: str | None = None
    viewport_dimensions: list[int] | None = None
    full_page_dimensions: list[int] | None = None
    viewport_screenshot_path: str | None = None
    full_page_screenshot_path: str | None = None
    scroll_screenshot_paths: list[str] = Field(default_factory=list)
    page_screenshot_paths: list[str] = Field(default_factory=list)
    journey_screenshot_paths: list[str] = Field(default_factory=list)
    journey_steps: list[JourneyStepResult] = Field(default_factory=list)
    selected_options: dict[str, object] = Field(default_factory=dict)
    discovered_options: dict[str, list[str]] = Field(default_factory=dict)
    pricing_summary: dict[str, object] = Field(default_factory=dict)
    pages_captured: int = 1
    load_more_clicks: int = 0
    metadata_path: str | None = None
    status: Literal["pending", "running", "completed", "failed"]
    error_details: str | None = None


class CaptureResponse(BaseModel):
    """Response returned by POST /api/capture."""

    executions: list[ExecutionRecord]


class JourneyResponse(BaseModel):
    """Response returned by POST /api/journeys/run."""

    execution: ExecutionRecord
    journey_type: str
    steps: list[JourneyStepResult]
    selected_options: dict[str, object] = Field(default_factory=dict)
    discovered_options: dict[str, list[str]] = Field(default_factory=dict)
    pricing_summary: dict[str, object] = Field(default_factory=dict)


class JourneyPreset(BaseModel):
    """Metadata describing a built-in website journey preset."""

    id: str
    name: str
    default_url: str
    description: str
    brands: list[str]
    devices_by_brand: dict[str, list[str]]
    supports_basket: bool = False


class JourneyPresetsResponse(BaseModel):
    """Response returned by GET /api/journeys/presets."""

    presets: list[JourneyPreset]


class ScreenshotItem(BaseModel):
    """Metadata and safe API URLs for a single captured screenshot."""

    filename: str
    kind: Literal["viewport", "full_page", "scroll", "page", "journey"]
    relative_path: str
    url: str
    download_url: str
    width: int | None = None
    height: int | None = None
    size_bytes: int


class ExecutionScreenshotsResponse(BaseModel):
    """Response returned by GET /api/executions/{execution_id}/screenshots."""

    execution_id: str
    domain: str | None = None
    screenshots: list[ScreenshotItem]


class WebsiteSummary(BaseModel):
    """Website-wise grouped capture summary."""

    domain: str
    total_captures: int
    completed_captures: int
    failed_captures: int
    latest_timestamp: str
    latest_status: str
    executions: list[ExecutionRecord]


class WebsitesResponse(BaseModel):
    """Response returned by GET /api/websites."""

    total_websites: int
    total_captures: int
    websites: list[WebsiteSummary]


class HealthResponse(BaseModel):
    """Response returned by GET /api/health."""

    status: str
    database_connected: bool
    database_path: str
    storage_dir: str


def resolve_screenshot_path(stored_path: str, storage_dir: Path) -> Path:
    """Resolve either a portable relative path or legacy absolute path to a local Path."""
    candidate = Path(stored_path)
    if candidate.is_absolute():
        return candidate
    if stored_path.startswith("storage/"):
        return storage_dir.parent / candidate
    return storage_dir / candidate


def get_settings() -> Settings:
    """Return application settings."""
    return Settings()
