export type ExecutionStatus = "pending" | "running" | "completed" | "failed";
export type JourneyType = "auto" | "uswitch" | "three_uk" | "custom";

export interface CaptureOptionsPayload {
  enable_long_scroll: boolean;
  enable_load_more: boolean;
  enable_pagination: boolean;
  max_scroll_steps: number;
  max_load_more_clicks: number;
  max_pagination_pages: number;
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
