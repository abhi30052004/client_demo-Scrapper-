export type ExecutionStatus = "pending" | "running" | "completed" | "failed";
export type JourneyType = "auto" | "uswitch" | "three_uk" | "custom";

export interface CaptureOptionsPayload {
  enable_long_scroll: boolean;
  enable_load_more: boolean;
  enable_pagination: boolean;
  max_scroll_steps: number;
  max_load_more_clicks: number;
  max_pagination_pages: number;
  crawl_site: boolean;
  max_crawl_pages: number;
}

export interface JourneyStepSpec {
  action:
    | "navigate"
    | "click"
    | "open_menu"
    | "select_dropdown"
    | "expand_see_more"
    | "read_variants"
    | "select_storage"
    | "select_colour"
    | "select_plan"
    | "select_addon"
    | "select_insurance"
    | "add_to_basket"
    | "verify_state"
    | "wait";
  label: string;
  selector?: string;
  value?: string;
  verify_selector?: string;
  verify_text?: string;
  optional?: boolean;
  capture_screenshot?: boolean;
}

export interface JourneyStepResult {
  step_index: number;
  step_name: string;
  action: string;
  status: "completed" | "skipped" | "failed";
  message: string | null;
  url: string | null;
  verified: boolean;
  verification_detail: string | null;
  screenshot_path: string | null;
  screenshot_url: string | null;
  discovered: Record<string, unknown>;
  selected: Record<string, unknown>;
  duration_ms: number;
}

export interface JourneyRequestPayload {
  website_url?: string;
  journey_type: JourneyType;
  brand?: string;
  device_model?: string;
  custom_device?: string;
  storage?: string;
  colour?: string;
  plan_preference?: string;
  contract_term?: string;
  upfront_payment?: string;
  include_addons?: boolean;
  include_insurance?: boolean;
  add_to_basket?: boolean;
  steps?: JourneyStepSpec[];
}

export interface JourneyPreset {
  id: string;
  name: string;
  default_url: string;
  description: string;
  brands: string[];
  devices_by_brand: Record<string, string[]>;
  supports_basket: boolean;
}

export interface JourneyPresetsResponse {
  presets: JourneyPreset[];
}

export interface ExecutionRecord {
  execution_id: string;
  domain: string | null;
  website_url: string;
  page_title: string | null;
  final_url: string | null;
  execution_timestamp: string;
  duration_seconds: number | null;
  execution_type?: "capture" | "journey";
  journey_name?: string | null;
  viewport_dimensions: number[] | null;
  full_page_dimensions: number[] | null;
  viewport_screenshot_path: string | null;
  full_page_screenshot_path: string | null;
  scroll_screenshot_paths: string[];
  page_screenshot_paths?: string[];
  journey_screenshot_paths?: string[];
  journey_steps?: JourneyStepResult[];
  selected_options?: Record<string, unknown>;
  discovered_options?: Record<string, string[]>;
  pricing_summary?: Record<string, unknown>;
  pages_captured?: number;
  load_more_clicks?: number;
  metadata_path: string | null;
  status: ExecutionStatus;
  error_details: string | null;
}

export interface JourneyResponse {
  execution: ExecutionRecord;
  journey_type: string;
  steps: JourneyStepResult[];
  selected_options: Record<string, unknown>;
  discovered_options: Record<string, string[]>;
  pricing_summary: Record<string, unknown>;
}

export interface ScreenshotItem {
  filename: string;
  kind: "viewport" | "full_page" | "scroll" | "page" | "journey";
  relative_path: string;
  url: string;
  download_url: string;
  width: number | null;
  height: number | null;
  size_bytes: number;
}

export interface ExecutionScreenshotsResponse {
  execution_id: string;
  domain: string | null;
  screenshots: ScreenshotItem[];
}

export interface WebsiteSummary {
  domain: string;
  total_captures: number;
  completed_captures: number;
  failed_captures: number;
  latest_timestamp: string;
  latest_status: string;
  executions: ExecutionRecord[];
}

export interface WebsitesResponse {
  total_websites: number;
  total_captures: number;
  websites: WebsiteSummary[];
}

export interface HealthResponse {
  status: string;
  database_connected: boolean;
  database_path: string;
  storage_dir: string;
}

export interface ClearExecutionsResponse {
  status: string;
  deleted_records: number;
  skipped_active?: number;
  message?: string;
}

export interface DeleteExecutionResponse {
  status: string;
  execution_id: string;
}

export interface SavedSite {
  id: string;
  name: string;
  url: string;
  created_at: string;
}

export type MonitorIntervalPreset = "15m" | "1h" | "1d" | "custom";

export type MonitorCheckStatus =
  | "baseline_saved"
  | "unchanged"
  | "changed"
  | "failed"
  | "blocked";

export type Tier1Decision =
  | "baseline"
  | "no_change"
  | "dom_only"
  | "visual_only"
  | "both";

export interface MonitorTargetConfigPayload {
  url: string;
  target_id?: string;
  name?: string;
  interval_preset: MonitorIntervalPreset;
  custom_interval_seconds?: number;
  viewport_width?: number;
  viewport_height?: number;
  timeout_ms?: number;
  wait_after_load_ms?: number;
  disable_animations?: boolean;
  scroll_to_load?: boolean;
  confirm_noise?: boolean;
  noise_confirm_delay_ms?: number;
  allow_private_urls?: boolean | null;
  enabled?: boolean;
  crawl_site?: boolean;
  max_pages?: number;
}

export interface MonitorTarget {
  target_id: string;
  url: string;
  domain: string;
  name: string;
  interval_preset: MonitorIntervalPreset;
  interval_seconds: number;
  viewport_width: number;
  viewport_height: number;
  timeout_ms: number;
  wait_after_load_ms: number;
  disable_animations: boolean;
  scroll_to_load: boolean;
  confirm_noise: boolean;
  noise_confirm_delay_ms: number;
  allow_private_urls: boolean | null;
  enabled: boolean;
  crawl_site: boolean;
  max_pages: number;
  latest_version: number;
  last_checked_at: string | null;
  next_run_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface MonitorTargetListResponse {
  total: number;
  targets: MonitorTarget[];
}

export interface FingerprintSet {
  dom_content_hash: string;
  dom_structure_hash: string;
  screenshot_phash: string;
}

export interface ChangedRegion {
  x: number;
  y: number;
  width: number;
  height: number;
  area: number;
  change_ratio: number;
  region_type: "image" | "canvas" | "visual" | "dom_mapped";
  ocr_text: string | null;
  ocr_status: string | null;
  confirmed: boolean;
}

export interface SemanticChange {
  change_type: string;
  severity: "high" | "medium" | "low";
  summary: string;
  element_key: string | null;
  old_value: string | null;
  new_value: string | null;
  selector_hint: string | null;
  parent_context: string | null;
  coordinates: number[] | null;
  page_url?: string | null;
  screenshot_path?: string | null;
  before_screenshot_path?: string | null;
}

export type PageCheckStatus = "baseline" | "unchanged" | "changed" | "added" | "removed" | "failed";

export interface PageCheckResult {
  page_url: string;
  page_title: string | null;
  status: PageCheckStatus;
  changed_aspects: string[];
  changes: SemanticChange[];
  screenshots: string[];
  full_page_screenshot: string | null;
  version_number: number | null;
  noise_filtered_count: number;
  error: string | null;
}

export interface MonitorPageVersionRecord {
  version_id: string;
  target_id: string;
  page_key: string;
  version_number: number;
  url: string;
  page_title: string | null;
  captured_at: string;
  check_id: string | null;
  status: PageCheckStatus;
  changed_aspects: string[];
  changes: SemanticChange[];
  screenshots: string[];
  full_page_screenshot: string | null;
  reference_screenshot?: string | null;
}

export interface MonitorPageHistoryResponse {
  target_id: string;
  total: number;
  versions: MonitorPageVersionRecord[];
}

export interface MonitorVersionRecord {
  version_id: string;
  target_id: string;
  version_number: number;
  url: string;
  final_url: string;
  page_title: string;
  captured_at: string;
  fingerprints: FingerprintSet;
  dom_snapshot_path: string;
  screenshot_path: string;
  screenshot_width: number;
  screenshot_height: number;
  change_classifications: string[];
  changed_regions: ChangedRegion[];
  change_summary: Record<string, unknown>;
  status: string;
  is_baseline: boolean;
}

export interface MonitorCheckRecord {
  check_id: string;
  target_id: string;
  checked_at: string;
  duration_seconds: number;
  status: MonitorCheckStatus;
  baseline_version_number: number | null;
  new_version_number: number | null;
  url: string;
  final_url: string | null;
  page_title: string | null;
  fingerprints: FingerprintSet | null;
  tier1_decision: Tier1Decision | null;
  ssim_score: number | null;
  visual_diff_ratio: number | null;
  change_classifications: string[];
  changed_regions: ChangedRegion[];
  semantic_changes: SemanticChange[];
  ocr_findings: Record<string, unknown>[];
  noise_filtered_count: number;
  error_details: string | null;
  mode?: "page" | "site";
  pages_crawled?: number;
  page_results?: PageCheckResult[];
}

export interface MonitorChecksResponse {
  target_id: string;
  total: number;
  checks: MonitorCheckRecord[];
}

export interface MonitorVersionsResponse {
  target_id: string;
  total: number;
  versions: MonitorVersionRecord[];
}

export interface MonitorVersionDetailResponse {
  version: MonitorVersionRecord;
  change_classifications: string[];
  changed_regions: ChangedRegion[];
  semantic_changes: SemanticChange[];
  change_summary: Record<string, unknown>;
}

export interface MonitorDeleteResponse {
  status: string;
  target_id: string;
}
