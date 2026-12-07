import type {
  CaptureOptionsPayload,
  ClearExecutionsResponse,
  DeleteExecutionResponse,
  ExecutionRecord,
  ExecutionScreenshotsResponse,
  HealthResponse,
  JourneyPresetsResponse,
  JourneyRequestPayload,
  JourneyResponse,
  MonitorCheckRecord,
  MonitorChecksResponse,
  MonitorDeleteResponse,
  MonitorPageHistoryResponse,
  MonitorTarget,
  MonitorTargetConfigPayload,
  MonitorTargetListResponse,
  MonitorVersionDetailResponse,
  MonitorVersionRecord,
  MonitorVersionsResponse,
  WebsitesResponse,
} from "./types";

const API_BASE = import.meta.env.VITE_API_BASE ?? "";
const MONITOR_API_BASE = import.meta.env.VITE_MONITOR_API_BASE ?? API_BASE;
const MONITOR_SCREENSHOT_BASE = import.meta.env.VITE_MONITOR_SCREENSHOT_BASE ?? "";

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function requestJsonWithBase<T>(
  base: string,
  path: string,
  init?: RequestInit
): Promise<T> {
  const response = await fetch(`${base}${path}`, init);
  if (!response.ok) {
    let message = `Request failed (${response.status})`;
    try {
      const data = (await response.json()) as { detail?: unknown };
      if (typeof data.detail === "string") {
        message = data.detail;
      } else if (Array.isArray(data.detail) && data.detail[0]?.msg) {
        message = String(data.detail[0].msg);
      }
    } catch {
      // keep default status message
    }
    throw new ApiError(message, response.status);
  }
  return (await response.json()) as T;
}

function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  return requestJsonWithBase<T>(API_BASE, path, init);
}

function requestMonitorJson<T>(path: string, init?: RequestInit): Promise<T> {
  return requestJsonWithBase<T>(MONITOR_API_BASE, path, init);
}

export function fetchHealth(): Promise<HealthResponse> {
  return requestJson<HealthResponse>("/api/health");
}

export function fetchWebsites(): Promise<WebsitesResponse> {
  return requestJson<WebsitesResponse>("/api/websites");
}

export function fetchExecutions(limit = 50): Promise<ExecutionRecord[]> {
  return requestJson<ExecutionRecord[]>(`/api/executions?limit=${limit}`);
}

export function fetchExecutionScreenshots(
  executionId: string
): Promise<ExecutionScreenshotsResponse> {
  return requestJson<ExecutionScreenshotsResponse>(
    `/api/executions/${encodeURIComponent(executionId)}/screenshots`
  );
}

export async function captureWebsiteUrl(
  url: string,
  options?: CaptureOptionsPayload
): Promise<ExecutionRecord> {
  const data = await requestJson<{ executions: ExecutionRecord[] }>("/api/capture", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(options ? { url, options } : { url }),
  });
  return data.executions[0];
}

export function resolveApiUrl(path: string): string {
  return `${API_BASE}${path}`;
}

export function clearAllExecutions(): Promise<ClearExecutionsResponse> {
  return requestJson<ClearExecutionsResponse>("/api/executions", {
    method: "DELETE",
  });
}

export function deleteExecution(executionId: string): Promise<DeleteExecutionResponse> {
  return requestJson<DeleteExecutionResponse>(
    `/api/executions/${encodeURIComponent(executionId)}`,
    {
      method: "DELETE",
    }
  );
}

export function fetchJourneyPresets(): Promise<JourneyPresetsResponse> {
  return requestJson<JourneyPresetsResponse>("/api/journeys/presets");
}

export function runJourney(payload: JourneyRequestPayload): Promise<JourneyResponse> {
  return requestJson<JourneyResponse>("/api/journeys/run", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function createMonitorTarget(
  payload: MonitorTargetConfigPayload
): Promise<MonitorTarget> {
  return requestMonitorJson<MonitorTarget>("/api/monitor/targets", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function fetchMonitorTargets(
  enabledOnly = false
): Promise<MonitorTargetListResponse> {
  const qs = enabledOnly ? "?enabled_only=true" : "";
  return requestMonitorJson<MonitorTargetListResponse>(`/api/monitor/targets${qs}`);
}

export function fetchMonitorTarget(targetId: string): Promise<MonitorTarget> {
  return requestMonitorJson<MonitorTarget>(
    `/api/monitor/targets/${encodeURIComponent(targetId)}`
  );
}

export function deleteMonitorTarget(targetId: string): Promise<MonitorDeleteResponse> {
  return requestMonitorJson<MonitorDeleteResponse>(
    `/api/monitor/targets/${encodeURIComponent(targetId)}`,
    { method: "DELETE" }
  );
}

export function runMonitorCheck(targetId: string): Promise<MonitorCheckRecord> {
  return requestMonitorJson<MonitorCheckRecord>(
    `/api/monitor/targets/${encodeURIComponent(targetId)}/check`,
    { method: "POST" }
  );
}

export function fetchMonitorChecks(
  targetId: string,
  limit = 50
): Promise<MonitorChecksResponse> {
  return requestMonitorJson<MonitorChecksResponse>(
    `/api/monitor/targets/${encodeURIComponent(targetId)}/checks?limit=${limit}`
  );
}

export function fetchMonitorVersions(
  targetId: string,
  limit = 50
): Promise<MonitorVersionsResponse> {
  return requestMonitorJson<MonitorVersionsResponse>(
    `/api/monitor/targets/${encodeURIComponent(targetId)}/versions?limit=${limit}`
  );
}

export function fetchMonitorVersionDetail(
  versionId: string
): Promise<MonitorVersionDetailResponse> {
  return requestMonitorJson<MonitorVersionDetailResponse>(
    `/api/monitor/versions/${encodeURIComponent(versionId)}`
  );
}

export function resolveMonitorScreenshotUrl(version: MonitorVersionRecord): string {
  if (MONITOR_SCREENSHOT_BASE) {
    const base = MONITOR_SCREENSHOT_BASE.replace(/\/+$/, "");
    const rel = version.screenshot_path.replace(/^\/+/, "");
    return `${base}/${rel}`;
  }
  return `${MONITOR_API_BASE}/api/monitor/versions/${encodeURIComponent(
    version.version_id
  )}/screenshot`;
}

export function fetchMonitorPageHistory(
  targetId: string,
  limit = 200
): Promise<MonitorPageHistoryResponse> {
  return requestMonitorJson<MonitorPageHistoryResponse>(
    `/api/monitor/targets/${encodeURIComponent(targetId)}/history?limit=${limit}`
  );
}

/** URL of a stored change screenshot (path relative to the monitor storage directory). */
export function resolveMonitorFileUrl(path: string): string {
  const rel = path.replace(/^\/+/, "").split("/").map(encodeURIComponent).join("/");
  return `${MONITOR_API_BASE}/api/monitor/files/${rel}`;
}
