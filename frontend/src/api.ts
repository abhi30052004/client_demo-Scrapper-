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
  WebsitesResponse,
} from "./types";

const API_BASE = import.meta.env.VITE_API_BASE ?? "";

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, init);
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
    throw new Error(message);
  }
  return (await response.json()) as T;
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
