export type ExecutionStatus = "pending" | "running" | "completed" | "failed";

export interface CaptureOptionsPayload {
  enable_long_scroll: boolean;
  enable_load_more: boolean;
  enable_pagination: boolean;
  max_scroll_steps: number;
  max_load_more_clicks: number;
  max_pagination_pages: number;
}

export interface ExecutionRecord {
  execution_id: string;
  domain: string | null;
  website_url: string;
  page_title: string | null;
  final_url: string | null;
  execution_timestamp: string;
  duration_seconds: number | null;
  viewport_dimensions: number[] | null;
  full_page_dimensions: number[] | null;
  viewport_screenshot_path: string | null;
  full_page_screenshot_path: string | null;
  scroll_screenshot_paths: string[];
  page_screenshot_paths?: string[];
  pages_captured?: number;
  load_more_clicks?: number;
  metadata_path: string | null;
  status: ExecutionStatus;
  error_details: string | null;
}

export interface ScreenshotItem {
  filename: string;
  kind: "viewport" | "full_page" | "scroll" | "page";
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
