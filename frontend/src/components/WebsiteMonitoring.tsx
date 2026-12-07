import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Clock,
  Columns2,
  Eye,
  GitCompare,
  Layers,
  Loader2,
  PauseCircle,
  Play,
  PlayCircle,
  Plus,
  RefreshCw,
  ShieldAlert,
  SlidersHorizontal,
  Trash2,
  XCircle,
} from "lucide-react";
import {
  ApiError,
  createMonitorTarget,
  deleteMonitorTarget,
  fetchMonitorChecks,
  fetchMonitorTargets,
  fetchMonitorVersionDetail,
  fetchMonitorPageHistory,
  fetchMonitorVersions,
  resolveMonitorScreenshotUrl,
  runMonitorCheck,
} from "../api";
import type {
  ChangedRegion,
  MonitorCheckRecord,
  MonitorCheckStatus,
  MonitorIntervalPreset,
  MonitorTarget,
  MonitorVersionDetailResponse,
  MonitorVersionRecord,
} from "../types";
import SiteCheckView from "./SiteCheckView";
import { SiteCompareView, SiteVersionsView } from "./SiteHistoryViews";
import type { MonitorPageVersionRecord } from "../types";

const INTERVAL_OPTIONS: { value: MonitorIntervalPreset; label: string }[] = [
  { value: "15m", label: "15 minutes" },
  { value: "1h", label: "1 hour" },
  { value: "1d", label: "1 day" },
  { value: "custom", label: "Custom" },
];

function formatDate(iso: string | null | undefined): string {
  if (!iso) return "Never";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function formatInterval(target: MonitorTarget): string {
  if (target.interval_preset === "15m") return "Every 15m";
  if (target.interval_preset === "1h") return "Every 1h";
  if (target.interval_preset === "1d") return "Every 1d";
  if (target.interval_seconds < 60) return `Every ${target.interval_seconds}s`;
  if (target.interval_seconds % 60 === 0) {
    return `Every ${target.interval_seconds / 60}m`;
  }
  return `Every ${target.interval_seconds}s`;
}

function CheckStatusBadge({ status }: { status?: MonitorCheckStatus | null }) {
  if (!status) {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-slate-800 px-2.5 py-0.5 text-xs font-medium text-slate-300 ring-1 ring-slate-700">
        <Clock className="h-3 w-3" />
        Pending check
      </span>
    );
  }
  if (status === "changed") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-amber-500/15 px-2.5 py-0.5 text-xs font-medium text-amber-300 ring-1 ring-amber-500/30">
        <Activity className="h-3 w-3" />
        Changed
      </span>
    );
  }
  if (status === "baseline_saved" || status === "unchanged") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 px-2.5 py-0.5 text-xs font-medium text-emerald-300 ring-1 ring-emerald-500/30">
        <CheckCircle2 className="h-3 w-3" />
        {status === "baseline_saved" ? "Baseline saved" : "Unchanged"}
      </span>
    );
  }
  if (status === "blocked") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-orange-500/15 px-2.5 py-0.5 text-xs font-medium text-orange-300 ring-1 ring-orange-500/30">
        <ShieldAlert className="h-3 w-3" />
        Blocked
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 rounded-full bg-rose-500/15 px-2.5 py-0.5 text-xs font-medium text-rose-300 ring-1 ring-rose-500/30">
      <XCircle className="h-3 w-3" />
      Failed
    </span>
  );
}

function ClassificationBadge({ label }: { label: string }) {
  const isPrice = label === "price_changed";
  const isRemoval = label === "item_deleted";
  const tone = isPrice
    ? "bg-amber-500/15 text-amber-200 ring-amber-500/40"
    : isRemoval
      ? "bg-rose-500/15 text-rose-200 ring-rose-500/40"
      : "bg-indigo-500/15 text-indigo-200 ring-indigo-500/40";
  return (
    <span className={`inline-flex rounded-md px-2 py-0.5 text-xs font-medium ring-1 ${tone}`}>
      {label.replace(/_/g, " ")}
    </span>
  );
}

function ScreenshotFrame({
  version,
  label,
  regions,
  showBoxes,
}: {
  version: MonitorVersionRecord;
  label: string;
  regions: ChangedRegion[];
  showBoxes: boolean;
}) {
  const [imgFailed, setImgFailed] = useState(false);
  const src = resolveMonitorScreenshotUrl(version);

  useEffect(() => {
    setImgFailed(false);
  }, [version.version_id]);

  const width = Math.max(1, version.screenshot_width || 1440);
  const height = Math.max(1, version.screenshot_height || 900);

  return (
    <div className="space-y-2 rounded-xl border border-slate-800 bg-slate-950/70 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <span className="font-semibold text-white">
          {label}: v{version.version_number}
          {version.is_baseline ? " (Baseline)" : ""}
        </span>
        <span className="text-slate-400">
          {version.screenshot_width}×{version.screenshot_height} · {formatDate(version.captured_at)}
        </span>
      </div>

      <div className="relative overflow-hidden rounded-lg border border-slate-800 bg-slate-900">
        {!imgFailed ? (
          <img
            src={src}
            alt={`${label} v${version.version_number}`}
            onError={() => setImgFailed(true)}
            className="block w-full object-contain"
          />
        ) : (
          <div
            className="relative flex w-full flex-col items-center justify-center gap-2 p-6 text-center"
            style={{ aspectRatio: `${width} / ${Math.min(height, width * 1.2)}` }}
          >
            <Eye className="h-6 w-6 text-slate-500" />
            <p className="text-xs font-medium text-slate-300">
              Screenshot image preview unavailable via HTTP
            </p>
            <p className="max-w-md text-[11px] text-slate-400">
              Stored artifact: <span className="font-mono text-slate-300">{version.screenshot_path}</span>
              . Mount a screenshot serving endpoint or configure{" "}
              <code className="text-slate-300">VITE_MONITOR_SCREENSHOT_BASE</code> to render PNGs inline.
            </p>
          </div>
        )}

        {showBoxes && regions.length > 0 && (
          <svg
            viewBox={`0 0 ${width} ${height}`}
            preserveAspectRatio="none"
            className="pointer-events-none absolute inset-0 h-full w-full"
          >
            {regions.map((reg, idx) => (
              <rect
                key={`${reg.x}-${reg.y}-${idx}`}
                x={reg.x}
                y={reg.y}
                width={reg.width}
                height={reg.height}
                fill="rgba(245, 158, 11, 0.14)"
                stroke="#f59e0b"
                strokeWidth={Math.max(2, Math.round(width / 360))}
              />
            ))}
          </svg>
        )}
      </div>
    </div>
  );
}

export default function WebsiteMonitoring() {
  const [targets, setTargets] = useState<MonitorTarget[]>([]);
  const [latestCheckByTarget, setLatestCheckByTarget] = useState<
    Record<string, MonitorCheckRecord | null>
  >({});
  const [loadingTargets, setLoadingTargets] = useState(true);
  const [connectionError, setConnectionError] = useState<{
    isUnmounted: boolean;
    message: string;
  } | null>(null);

  // Create target form state
  const [urlInput, setUrlInput] = useState("");
  const [nameInput, setNameInput] = useState("");
  const [intervalPreset, setIntervalPreset] = useState<MonitorIntervalPreset>("1h");
  const [customSeconds, setCustomSeconds] = useState(300);
  const [crawlSite, setCrawlSite] = useState(true);
  const [maxPages, setMaxPages] = useState(25);
  const [isCreating, setIsCreating] = useState(false);
  const [formFeedback, setFormFeedback] = useState<{
    type: "success" | "error";
    message: string;
  } | null>(null);

  // Per-target action states
  const [runningCheckId, setRunningCheckId] = useState<string | null>(null);
  const [togglingId, setTogglingId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);

  // Selected target inspection state
  const [selectedTargetId, setSelectedTargetId] = useState<string | null>(null);
  const [checks, setChecks] = useState<MonitorCheckRecord[]>([]);
  const [versions, setVersions] = useState<MonitorVersionRecord[]>([]);
  const [pageHistory, setPageHistory] = useState<MonitorPageVersionRecord[]>([]);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailTab, setDetailTab] = useState<"changes" | "versions" | "compare" | "checks">(
    "changes"
  );

  // Version detail & before/after comparison
  const [selectedVersionDetail, setSelectedVersionDetail] =
    useState<MonitorVersionDetailResponse | null>(null);
  const [loadingVersionDetail, setLoadingVersionDetail] = useState(false);
  const [beforeVersionId, setBeforeVersionId] = useState<string>("");
  const [afterVersionId, setAfterVersionId] = useState<string>("");
  const [compareMode, setCompareMode] = useState<"side_by_side" | "slider">("side_by_side");
  const [sliderPosition, setSliderPosition] = useState(50);
  const [showRegionBoxes, setShowRegionBoxes] = useState(true);
  const [sliderBeforeFailed, setSliderBeforeFailed] = useState(false);
  const [sliderAfterFailed, setSliderAfterFailed] = useState(false);

  const selectedTarget = useMemo(
    () => targets.find((t) => t.target_id === selectedTargetId) ?? null,
    [targets, selectedTargetId]
  );

  const loadTargets = useCallback(async () => {
    setLoadingTargets(true);
    setConnectionError(null);
    try {
      const res = await fetchMonitorTargets();
      setTargets(res.targets);

      // Fetch most recent check per target so status is visible in the overview list.
      const latestEntries = await Promise.all(
        res.targets.map(async (target) => {
          try {
            const checkRes = await fetchMonitorChecks(target.target_id, 1);
            return [target.target_id, checkRes.checks[0] ?? null] as const;
          } catch {
            return [target.target_id, null] as const;
          }
        })
      );
      setLatestCheckByTarget(Object.fromEntries(latestEntries));

      setSelectedTargetId((prev) => {
        if (prev && res.targets.some((t) => t.target_id === prev)) return prev;
        return res.targets[0]?.target_id ?? null;
      });
    } catch (err) {
      const isUnmounted = err instanceof ApiError && err.status === 404;
      setConnectionError({
        isUnmounted,
        message: isUnmounted
          ? "Monitoring API endpoints returned 404. The change_monitor router is not mounted on the active backend yet."
          : err instanceof Error
            ? err.message
            : "Unable to reach the monitoring API.",
      });
      setTargets([]);
    } finally {
      setLoadingTargets(false);
    }
  }, []);

  const loadTargetDetails = useCallback(async (targetId: string) => {
    setLoadingDetail(true);
    setDetailError(null);
    setSelectedVersionDetail(null);
    try {
      const [checksRes, versionsRes, historyRes] = await Promise.all([
        fetchMonitorChecks(targetId, 50),
        fetchMonitorVersions(targetId, 50),
        fetchMonitorPageHistory(targetId, 500).catch(() => ({ versions: [] as MonitorPageVersionRecord[] })),
      ]);
      setChecks(checksRes.checks);
      setVersions(versionsRes.versions);
      setPageHistory(historyRes.versions);
      if (checksRes.checks[0]) {
        setLatestCheckByTarget((prev) => ({
          ...prev,
          [targetId]: checksRes.checks[0],
        }));
      }

      if (versionsRes.versions.length > 0) {
        const newest = versionsRes.versions[0];
        const previous = versionsRes.versions[1] ?? newest;
        setAfterVersionId(newest.version_id);
        setBeforeVersionId(previous.version_id);

        setLoadingVersionDetail(true);
        try {
          const detail = await fetchMonitorVersionDetail(newest.version_id);
          setSelectedVersionDetail(detail);
        } catch {
          setSelectedVersionDetail(null);
        } finally {
          setLoadingVersionDetail(false);
        }
      } else {
        setBeforeVersionId("");
        setAfterVersionId("");
      }
    } catch (err) {
      setDetailError(
        err instanceof Error ? err.message : "Failed to load monitoring history."
      );
      setChecks([]);
      setVersions([]);
    } finally {
      setLoadingDetail(false);
    }
  }, []);

  useEffect(() => {
    void loadTargets();
  }, [loadTargets]);

  useEffect(() => {
    if (selectedTargetId) {
      void loadTargetDetails(selectedTargetId);
    } else {
      setChecks([]);
      setVersions([]);
      setSelectedVersionDetail(null);
    }
  }, [selectedTargetId, loadTargetDetails]);

  const handleCreateTarget = async (e: FormEvent) => {
    e.preventDefault();
    const trimmedUrl = urlInput.trim();
    if (!trimmedUrl) {
      setFormFeedback({ type: "error", message: "Please enter a website URL." });
      return;
    }

    setIsCreating(true);
    setFormFeedback(null);
    try {
      const created = await createMonitorTarget({
        url: trimmedUrl,
        name: nameInput.trim() || undefined,
        interval_preset: intervalPreset,
        custom_interval_seconds:
          intervalPreset === "custom" ? Math.max(1, Number(customSeconds) || 60) : undefined,
        crawl_site: crawlSite,
        max_pages: maxPages,
      });
      setUrlInput("");
      setNameInput("");
      setFormFeedback({
        type: "success",
        message: `Added monitor target '${created.name}' (${formatInterval(created)}).`,
      });
      await loadTargets();
      setSelectedTargetId(created.target_id);
    } catch (err) {
      setFormFeedback({
        type: "error",
        message: err instanceof Error ? err.message : "Failed to create monitoring target.",
      });
    } finally {
      setIsCreating(false);
    }
  };

  const handleRunCheck = async (targetId: string) => {
    setRunningCheckId(targetId);
    setFormFeedback(null);
    try {
      const result = await runMonitorCheck(targetId);
      setLatestCheckByTarget((prev) => ({ ...prev, [targetId]: result }));
      await loadTargets();
      setSelectedTargetId(targetId);
      await loadTargetDetails(targetId);
      setFormFeedback({
        type: result.status === "failed" || result.status === "blocked" ? "error" : "success",
        message: `Check completed with status '${result.status}'${
          result.new_version_number ? ` (saved v${result.new_version_number})` : ""
        }.`,
      });
    } catch (err) {
      setFormFeedback({
        type: "error",
        message: err instanceof Error ? err.message : "Failed to run monitoring check.",
      });
    } finally {
      setRunningCheckId(null);
    }
  };

  const handleToggleEnabled = async (target: MonitorTarget) => {
    setTogglingId(target.target_id);
    setFormFeedback(null);
    try {
      await createMonitorTarget({
        target_id: target.target_id,
        url: target.url,
        name: target.name,
        interval_preset: target.interval_preset,
        custom_interval_seconds:
          target.interval_preset === "custom" ? target.interval_seconds : undefined,
        viewport_width: target.viewport_width,
        viewport_height: target.viewport_height,
        timeout_ms: target.timeout_ms,
        wait_after_load_ms: target.wait_after_load_ms,
        disable_animations: target.disable_animations,
        scroll_to_load: target.scroll_to_load,
        confirm_noise: target.confirm_noise,
        noise_confirm_delay_ms: target.noise_confirm_delay_ms,
        allow_private_urls: target.allow_private_urls,
        crawl_site: target.crawl_site,
        max_pages: target.max_pages,
        enabled: !target.enabled,
      });
      await loadTargets();
    } catch (err) {
      setFormFeedback({
        type: "error",
        message: err instanceof Error ? err.message : "Failed to update target status.",
      });
    } finally {
      setTogglingId(null);
    }
  };

  const handleDeleteTarget = async (targetId: string) => {
    setDeletingId(targetId);
    setFormFeedback(null);
    try {
      await deleteMonitorTarget(targetId);
      setConfirmDeleteId(null);
      if (selectedTargetId === targetId) {
        setSelectedTargetId(null);
      }
      await loadTargets();
    } catch (err) {
      setFormFeedback({
        type: "error",
        message: err instanceof Error ? err.message : "Failed to delete monitoring target.",
      });
    } finally {
      setDeletingId(null);
    }
  };

  const handleInspectVersion = async (versionId: string) => {
    setLoadingVersionDetail(true);
    try {
      const detail = await fetchMonitorVersionDetail(versionId);
      setSelectedVersionDetail(detail);
    } catch (err) {
      setDetailError(
        err instanceof Error ? err.message : "Failed to load version details."
      );
    } finally {
      setLoadingVersionDetail(false);
    }
  };

  const latestCheck = checks[0] ?? null;
  const beforeVersion = useMemo(
    () => versions.find((v) => v.version_id === beforeVersionId) ?? null,
    [versions, beforeVersionId]
  );
  const afterVersion = useMemo(
    () => versions.find((v) => v.version_id === afterVersionId) ?? null,
    [versions, afterVersionId]
  );

  useEffect(() => {
    setSliderBeforeFailed(false);
    setSliderAfterFailed(false);
  }, [beforeVersionId, afterVersionId]);

  const activeRegions =
    afterVersion?.changed_regions.length
      ? afterVersion.changed_regions
      : latestCheck?.changed_regions ?? [];

  return (
    <div className="space-y-6">
      {/* API Connection Status Notice (when router not mounted or unreachable) */}
      {connectionError && (
        <div className="flex flex-wrap items-start justify-between gap-4 rounded-2xl border border-amber-500/40 bg-amber-950/30 p-5 text-amber-100">
          <div className="flex items-start gap-3">
            <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-amber-400" />
            <div className="space-y-1 text-sm">
              <p className="font-semibold text-amber-200">
                {connectionError.isUnmounted
                  ? "Monitoring API Router Not Mounted"
                  : "Monitoring API Connection Error"}
              </p>
              <p className="text-xs text-amber-200/80">{connectionError.message}</p>
              <p className="text-xs text-amber-300/80">
                Mount <code className="rounded bg-slate-900/80 px-1.5 py-0.5">app.change_monitor.api.router</code>{" "}
                in FastAPI or point{" "}
                <code className="rounded bg-slate-900/80 px-1.5 py-0.5">VITE_MONITOR_API_BASE</code>{" "}
                to a running monitor service, then refresh.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={() => void loadTargets()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-amber-400/40 bg-amber-500/15 px-3 py-1.5 text-xs font-medium text-amber-100 hover:bg-amber-500/25"
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Retry Connection
          </button>
        </div>
      )}

      {/* Create Monitored Website Form */}
      <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-6 shadow-xl">
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div>
            <h2 className="text-base font-semibold text-white">
              Website Change Detection &amp; Monitoring
            </h2>
            <p className="text-xs text-slate-400">
              Crawl every page, compare structure (content, CSS, layout, images, API data) on a
              schedule, and screenshot only what changed
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadTargets()}
            disabled={loadingTargets}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-950/60 px-3 py-1.5 text-xs font-medium text-slate-300 hover:border-slate-500 hover:text-white disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loadingTargets ? "animate-spin" : ""}`} />
            Refresh
          </button>
        </div>

        <form onSubmit={handleCreateTarget} className="mt-4 grid gap-3 md:grid-cols-12">
          <div className="md:col-span-5">
            <label className="mb-1 block text-xs font-medium text-slate-300">
              Website URL
            </label>
            <input
              type="url"
              required
              value={urlInput}
              onChange={(e) => setUrlInput(e.target.value)}
              placeholder="https://example.com/pricing"
              className="w-full rounded-xl border border-slate-700 bg-slate-950/90 px-3.5 py-2.5 text-sm text-white placeholder-slate-500 outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500/30"
            />
          </div>

          <div className="md:col-span-3">
            <label className="mb-1 block text-xs font-medium text-slate-300">
              Website Name
            </label>
            <input
              type="text"
              value={nameInput}
              onChange={(e) => setNameInput(e.target.value)}
              placeholder="Competitor Pricing"
              className="w-full rounded-xl border border-slate-700 bg-slate-950/90 px-3.5 py-2.5 text-sm text-white placeholder-slate-500 outline-none focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500/30"
            />
          </div>

          <div className={intervalPreset === "custom" ? "md:col-span-2" : "md:col-span-2"}>
            <label className="mb-1 block text-xs font-medium text-slate-300">
              Interval
            </label>
            <select
              value={intervalPreset}
              onChange={(e) => setIntervalPreset(e.target.value as MonitorIntervalPreset)}
              className="w-full rounded-xl border border-slate-700 bg-slate-950/90 px-3 py-2.5 text-sm text-white outline-none focus:border-indigo-500"
            >
              {INTERVAL_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          {intervalPreset === "custom" && (
            <div className="md:col-span-2">
              <label className="mb-1 block text-xs font-medium text-slate-300">
                Custom (sec)
              </label>
              <input
                type="number"
                min={1}
                value={customSeconds}
                onChange={(e) => setCustomSeconds(Math.max(1, Number(e.target.value) || 1))}
                className="w-full rounded-xl border border-slate-700 bg-slate-950/90 px-3 py-2.5 text-sm text-white outline-none focus:border-indigo-500"
              />
            </div>
          )}

          <div className={`flex items-end ${intervalPreset === "custom" ? "md:col-span-12" : "md:col-span-2"}`}>
            <button
              type="submit"
              disabled={isCreating}
              className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-indigo-600 px-4 py-2.5 text-sm font-semibold text-white transition hover:bg-indigo-500 disabled:opacity-60"
            >
              {isCreating ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <Plus className="h-4 w-4" />
              )}
              Add Monitor
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-4 md:col-span-12">
            <label className="flex items-center gap-2 text-xs text-slate-200">
              <input
                type="checkbox"
                checked={crawlSite}
                onChange={(e) => setCrawlSite(e.target.checked)}
                className="h-4 w-4 rounded border-slate-600 bg-slate-900 text-indigo-600"
              />
              Monitor entire site (crawl every page, compare structure, screenshot only what changed)
            </label>
            <label className="flex items-center gap-2 text-xs text-slate-400">
              Max pages
              <input
                type="number"
                min={1}
                max={200}
                value={maxPages}
                disabled={!crawlSite}
                onChange={(e) => setMaxPages(Math.max(1, Math.min(200, Number(e.target.value) || 1)))}
                className="w-20 rounded-lg border border-slate-700 bg-slate-950/90 px-2 py-1 text-xs text-white disabled:opacity-50"
              />
            </label>
          </div>
        </form>

        {formFeedback && (
          <div
            className={`mt-4 flex items-center gap-2 rounded-xl border px-4 py-2.5 text-xs ${
              formFeedback.type === "success"
                ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-200"
                : "border-rose-500/30 bg-rose-500/10 text-rose-200"
            }`}
          >
            {formFeedback.type === "success" ? (
              <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-400" />
            ) : (
              <XCircle className="h-4 w-4 shrink-0 text-rose-400" />
            )}
            <span>{formFeedback.message}</span>
          </div>
        )}
      </section>

      {/* Monitored Websites Table / List */}
      <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-6">
        <div className="flex items-center justify-between border-b border-slate-800 pb-4">
          <div>
            <h3 className="text-base font-semibold text-white">
              Monitored Websites ({targets.length})
            </h3>
            <p className="text-xs text-slate-400">
              Select a target to inspect detected changes, versions, and visual comparisons
            </p>
          </div>
        </div>

        {loadingTargets ? (
          <div className="flex items-center justify-center gap-2 py-12 text-sm text-slate-400">
            <Loader2 className="h-4 w-4 animate-spin text-indigo-400" />
            Loading monitored websites...
          </div>
        ) : targets.length === 0 ? (
          <div className="py-12 text-center text-sm text-slate-400">
            {connectionError
              ? "No monitoring targets loaded because the monitoring API is currently unreachable."
              : "No websites are currently monitored. Add a URL above to capture a baseline version."}
          </div>
        ) : (
          <div className="mt-4 space-y-3">
            {targets.map((target) => {
              const latest = latestCheckByTarget[target.target_id] ?? null;
              const isSelected = target.target_id === selectedTargetId;
              const isChecking = runningCheckId === target.target_id;
              const isToggling = togglingId === target.target_id;
              const isDeleting = deletingId === target.target_id;

              return (
                <div
                  key={target.target_id}
                  onClick={() => setSelectedTargetId(target.target_id)}
                  className={`cursor-pointer rounded-xl border p-4 transition ${
                    isSelected
                      ? "border-indigo-500/60 bg-slate-950/90 shadow-lg"
                      : "border-slate-800 bg-slate-950/40 hover:border-slate-700"
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-4">
                    <div className="min-w-0 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-semibold text-white">{target.name}</span>
                        <span
                          className={`rounded-full px-2 py-0.5 text-[11px] font-medium ring-1 ${
                            target.enabled
                              ? "bg-emerald-500/10 text-emerald-300 ring-emerald-500/30"
                              : "bg-slate-800 text-slate-400 ring-slate-700"
                          }`}
                        >
                          {target.enabled ? "Enabled" : "Disabled"}
                        </span>
                        <CheckStatusBadge status={latest?.status} />
                        <span className="rounded bg-slate-800 px-2 py-0.5 text-[11px] text-slate-300">
                          {target.latest_version > 0 ? `v${target.latest_version}` : "No baseline"}
                        </span>
                        <span className="rounded bg-slate-800/80 px-2 py-0.5 text-[11px] text-slate-400">
                          {formatInterval(target)}
                        </span>
                        <span className="rounded bg-slate-800/80 px-2 py-0.5 text-[11px] text-slate-400">
                          {target.crawl_site ? `Whole site · up to ${target.max_pages} pages` : "Single page"}
                        </span>
                      </div>
                      <p className="truncate text-xs text-slate-400">{target.url}</p>
                      <p className="text-[11px] text-slate-500">
                        Last check: {formatDate(target.last_checked_at)}
                        {target.next_run_at ? ` · Next due: ${formatDate(target.next_run_at)}` : ""}
                      </p>
                    </div>

                    <div
                      className="flex flex-wrap items-center gap-2"
                      onClick={(e) => e.stopPropagation()}
                    >
                      <button
                        type="button"
                        disabled={isChecking}
                        onClick={() => void handleRunCheck(target.target_id)}
                        className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500 disabled:opacity-60"
                      >
                        {isChecking ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Play className="h-3.5 w-3.5" />
                        )}
                        Run Check
                      </button>

                      <button
                        type="button"
                        disabled={isToggling}
                        onClick={() => void handleToggleEnabled(target)}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-200 hover:border-slate-500 hover:text-white disabled:opacity-60"
                      >
                        {target.enabled ? (
                          <>
                            <PauseCircle className="h-3.5 w-3.5 text-amber-400" />
                            Disable
                          </>
                        ) : (
                          <>
                            <PlayCircle className="h-3.5 w-3.5 text-emerald-400" />
                            Enable
                          </>
                        )}
                      </button>

                      {confirmDeleteId === target.target_id ? (
                        <span className="inline-flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-950/40 px-2 py-1 text-xs">
                          <button
                            type="button"
                            disabled={isDeleting}
                            onClick={() => void handleDeleteTarget(target.target_id)}
                            className="rounded bg-rose-600 px-2 py-0.5 font-medium text-white hover:bg-rose-500 disabled:opacity-60"
                          >
                            {isDeleting ? "Deleting..." : "Confirm"}
                          </button>
                          <button
                            type="button"
                            onClick={() => setConfirmDeleteId(null)}
                            className="px-1.5 text-slate-300 hover:text-white"
                          >
                            Cancel
                          </button>
                        </span>
                      ) : (
                        <button
                          type="button"
                          onClick={() => setConfirmDeleteId(target.target_id)}
                          className="inline-flex items-center gap-1 rounded-lg border border-rose-500/30 bg-rose-500/10 px-2.5 py-1.5 text-xs font-medium text-rose-300 hover:bg-rose-500/20"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                          Delete
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* Selected Target Details: Changes, Versions, Screenshot Comparison, Check Log */}
      {selectedTarget && (
        <section className="rounded-2xl border border-slate-800 bg-slate-900/80 p-6 shadow-2xl">
          <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-800 pb-4">
            <div>
              <h3 className="text-base font-semibold text-white">
                {selectedTarget.name} — Inspection &amp; History
              </h3>
              <p className="text-xs text-slate-400">{selectedTarget.url}</p>
            </div>

            <div className="inline-flex flex-wrap rounded-xl border border-slate-800 bg-slate-950 p-1">
              {(
                [
                  { id: "changes", label: "Detected Changes" },
                  {
                    id: "versions",
                    label: `Versions (${selectedTarget.crawl_site ? pageHistory.length : versions.length})`,
                  },
                  { id: "compare", label: "Before / After" },
                  { id: "checks", label: `Checks (${checks.length})` },
                ] as const
              ).map((tab) => (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setDetailTab(tab.id)}
                  className={`rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                    detailTab === tab.id
                      ? "bg-indigo-600 text-white"
                      : "text-slate-400 hover:text-white"
                  }`}
                >
                  {tab.label}
                </button>
              ))}
            </div>
          </div>

          {detailError && (
            <div className="mt-4 rounded-xl border border-rose-500/30 bg-rose-500/10 p-3 text-xs text-rose-200">
              {detailError}
            </div>
          )}

          {loadingDetail ? (
            <div className="flex items-center justify-center gap-2 py-10 text-sm text-slate-400">
              <Loader2 className="h-4 w-4 animate-spin text-indigo-400" />
              Loading target history...
            </div>
          ) : (
            <div className="mt-5">
              {/* Detected Changes View */}
              {detailTab === "changes" && (
                <div className="space-y-4">
                  {!latestCheck ? (
                    <p className="py-8 text-center text-sm text-slate-400">
                      No checks recorded yet. Click <strong>Run Check</strong> to capture the
                      initial baseline.
                    </p>
                  ) : latestCheck.mode === "site" ? (
                    <SiteCheckView check={latestCheck} />
                  ) : (
                    <>
                      <div className="grid gap-3 sm:grid-cols-4">
                        <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                          <div className="text-[11px] text-slate-400">Latest Status</div>
                          <div className="mt-1">
                            <CheckStatusBadge status={latestCheck.status} />
                          </div>
                        </div>
                        <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                          <div className="text-[11px] text-slate-400">Tier 1 Decision</div>
                          <div className="mt-1 text-sm font-medium text-white">
                            {latestCheck.tier1_decision || "—"}
                          </div>
                        </div>
                        <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                          <div className="text-[11px] text-slate-400">Visual Similarity (SSIM)</div>
                          <div className="mt-1 text-sm font-medium text-white">
                            {latestCheck.ssim_score != null
                              ? `${(latestCheck.ssim_score * 100).toFixed(2)}%`
                              : "—"}
                          </div>
                        </div>
                        <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                          <div className="text-[11px] text-slate-400">Noise Filtered</div>
                          <div className="mt-1 text-sm font-medium text-white">
                            {latestCheck.noise_filtered_count}
                          </div>
                        </div>
                      </div>

                      {latestCheck.error_details && (
                        <div className="rounded-xl border border-rose-500/30 bg-rose-950/40 p-3 text-xs text-rose-200">
                          <span className="font-semibold">Error details: </span>
                          {latestCheck.error_details}
                        </div>
                      )}

                      <div className="space-y-2">
                        <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                          Change Classifications
                        </h4>
                        {latestCheck.change_classifications.length === 0 ? (
                          <p className="text-xs text-slate-400">
                            No change classifications recorded on the latest check.
                          </p>
                        ) : (
                          <div className="flex flex-wrap gap-2">
                            {latestCheck.change_classifications.map((cls) => (
                              <ClassificationBadge key={cls} label={cls} />
                            ))}
                          </div>
                        )}
                      </div>

                      <div className="space-y-2">
                        <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                          Semantic DOM Changes ({latestCheck.semantic_changes.length})
                        </h4>
                        {latestCheck.semantic_changes.length === 0 ? (
                          <p className="text-xs text-slate-400">No semantic DOM changes detected.</p>
                        ) : (
                          <ul className="space-y-2">
                            {latestCheck.semantic_changes.map((chg, idx) => (
                              <li
                                key={`${chg.change_type}-${idx}`}
                                className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs"
                              >
                                <div className="flex flex-wrap items-center gap-2">
                                  <ClassificationBadge label={chg.change_type} />
                                  <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[11px] uppercase text-slate-300">
                                    {chg.severity}
                                  </span>
                                  {chg.parent_context && (
                                    <span className="text-[11px] text-slate-400">
                                      Context: {chg.parent_context}
                                    </span>
                                  )}
                                </div>
                                <p className="mt-1.5 text-slate-200">{chg.summary}</p>
                                {(chg.old_value || chg.new_value) && (
                                  <div className="mt-1.5 flex flex-wrap gap-3 text-[11px]">
                                    {chg.old_value && (
                                      <span className="text-rose-300">Old: {chg.old_value}</span>
                                    )}
                                    {chg.new_value && (
                                      <span className="text-emerald-300">New: {chg.new_value}</span>
                                    )}
                                  </div>
                                )}
                              </li>
                            ))}
                          </ul>
                        )}
                      </div>

                      <div className="space-y-2">
                        <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                          Changed Regions ({latestCheck.changed_regions.length})
                        </h4>
                        {latestCheck.changed_regions.length === 0 ? (
                          <p className="text-xs text-slate-400">No visual changed regions recorded.</p>
                        ) : (
                          <div className="grid gap-2 sm:grid-cols-2">
                            {latestCheck.changed_regions.map((reg, idx) => (
                              <div
                                key={`${reg.x}-${reg.y}-${idx}`}
                                className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs"
                              >
                                <div className="flex items-center justify-between">
                                  <span className="font-mono text-amber-300">
                                    [{reg.x}, {reg.y}, {reg.width}×{reg.height}]
                                  </span>
                                  <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[11px] text-slate-300">
                                    {reg.region_type}
                                  </span>
                                </div>
                                <div className="mt-1 text-[11px] text-slate-400">
                                  Area: {reg.area} px² · Diff ratio: {(reg.change_ratio * 100).toFixed(1)}%
                                </div>
                                {reg.ocr_text && (
                                  <div className="mt-1 text-[11px] text-emerald-300">
                                    OCR: {reg.ocr_text}
                                  </div>
                                )}
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    </>
                  )}
                </div>
              )}

              {/* Version History View */}
              {detailTab === "versions" && selectedTarget.crawl_site && (
                <SiteVersionsView history={pageHistory} />
              )}
              {detailTab === "versions" && !selectedTarget.crawl_site && (
                <div className="grid gap-6 lg:grid-cols-12">
                  <div className="space-y-2 lg:col-span-5">
                    {versions.length === 0 ? (
                      <p className="py-8 text-center text-sm text-slate-400">
                        No saved website versions yet.
                      </p>
                    ) : (
                      versions.map((ver) => {
                        const active = selectedVersionDetail?.version.version_id === ver.version_id;
                        return (
                          <button
                            key={ver.version_id}
                            type="button"
                            onClick={() => void handleInspectVersion(ver.version_id)}
                            className={`w-full rounded-xl border p-3 text-left transition ${
                              active
                                ? "border-indigo-500/60 bg-slate-950"
                                : "border-slate-800 bg-slate-950/50 hover:border-slate-700"
                            }`}
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="inline-flex items-center gap-1.5 text-sm font-semibold text-white">
                                <Layers className="h-3.5 w-3.5 text-indigo-400" />
                                Version {ver.version_number}
                                {ver.is_baseline && (
                                  <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] text-emerald-300">
                                    Baseline
                                  </span>
                                )}
                              </span>
                              <span className="text-[11px] text-slate-400">
                                {ver.screenshot_width}×{ver.screenshot_height}
                              </span>
                            </div>
                            <p className="mt-1 truncate text-xs text-slate-300">
                              {ver.page_title || ver.final_url}
                            </p>
                            <p className="mt-0.5 text-[11px] text-slate-500">
                              {formatDate(ver.captured_at)}
                            </p>
                            {ver.change_classifications.length > 0 && (
                              <div className="mt-2 flex flex-wrap gap-1">
                                {ver.change_classifications.map((cls) => (
                                  <ClassificationBadge key={cls} label={cls} />
                                ))}
                              </div>
                            )}
                          </button>
                        );
                      })
                    )}
                  </div>

                  <div className="lg:col-span-7">
                    {loadingVersionDetail ? (
                      <div className="flex items-center gap-2 py-8 text-xs text-slate-400">
                        <Loader2 className="h-4 w-4 animate-spin text-indigo-400" />
                        Loading version details...
                      </div>
                    ) : !selectedVersionDetail ? (
                      <div className="rounded-xl border border-slate-800 bg-slate-950/50 p-6 text-center text-xs text-slate-400">
                        Select a version to inspect fingerprints, change summary, and changed regions.
                      </div>
                    ) : (
                      <div className="space-y-4 rounded-xl border border-slate-800 bg-slate-950/70 p-4 text-xs">
                        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-3">
                          <span className="text-sm font-semibold text-white">
                            Version {selectedVersionDetail.version.version_number} Details
                          </span>
                          <span className="font-mono text-[11px] text-slate-400">
                            {selectedVersionDetail.version.version_id}
                          </span>
                        </div>

                        <div className="space-y-1 font-mono text-[11px] text-slate-300">
                          <div>
                            DOM Content Hash:{" "}
                            <span className="text-slate-400">
                              {selectedVersionDetail.version.fingerprints.dom_content_hash}
                            </span>
                          </div>
                          <div>
                            DOM Structure Hash:{" "}
                            <span className="text-slate-400">
                              {selectedVersionDetail.version.fingerprints.dom_structure_hash}
                            </span>
                          </div>
                          <div>
                            Screenshot pHash:{" "}
                            <span className="text-slate-400">
                              {selectedVersionDetail.version.fingerprints.screenshot_phash}
                            </span>
                          </div>
                        </div>

                        {selectedVersionDetail.change_classifications.length > 0 && (
                          <div className="flex flex-wrap gap-1.5">
                            {selectedVersionDetail.change_classifications.map((cls) => (
                              <ClassificationBadge key={cls} label={cls} />
                            ))}
                          </div>
                        )}

                        {selectedVersionDetail.semantic_changes.length > 0 && (
                          <div className="space-y-1.5">
                            <div className="font-semibold text-slate-300">Semantic Changes</div>
                            {selectedVersionDetail.semantic_changes.map((chg, idx) => (
                              <div
                                key={`${chg.change_type}-${idx}`}
                                className="rounded-lg border border-slate-800 bg-slate-900/70 p-2"
                              >
                                <span className="font-medium text-indigo-300">
                                  {chg.change_type}:
                                </span>{" "}
                                <span className="text-slate-200">{chg.summary}</span>
                              </div>
                            ))}
                          </div>
                        )}

                        <div className="space-y-1">
                          <div className="font-semibold text-slate-300">Change Summary</div>
                          <pre className="overflow-auto rounded-lg border border-slate-800 bg-slate-900/80 p-3 text-[11px] text-slate-300">
                            {JSON.stringify(selectedVersionDetail.change_summary, null, 2)}
                          </pre>
                        </div>
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* Before / After Screenshot Comparison */}
              {detailTab === "compare" && selectedTarget.crawl_site && (
                <SiteCompareView history={pageHistory} />
              )}
              {detailTab === "compare" && !selectedTarget.crawl_site && (
                <div className="space-y-4">
                  {versions.length === 0 ? (
                    <p className="py-8 text-center text-sm text-slate-400">
                      Capture at least one version to view screenshots and before/after comparisons.
                    </p>
                  ) : (
                    <>
                      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-800 bg-slate-950/60 p-3">
                        <div className="flex flex-wrap items-center gap-3 text-xs">
                          <label className="flex items-center gap-2 text-slate-300">
                            Before:
                            <select
                              value={beforeVersionId}
                              onChange={(e) => setBeforeVersionId(e.target.value)}
                              className="rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1 text-xs text-white"
                            >
                              {versions.map((ver) => (
                                <option key={ver.version_id} value={ver.version_id}>
                                  v{ver.version_number} {ver.is_baseline ? "(Baseline)" : ""}
                                </option>
                              ))}
                            </select>
                          </label>
                          <label className="flex items-center gap-2 text-slate-300">
                            After:
                            <select
                              value={afterVersionId}
                              onChange={(e) => setAfterVersionId(e.target.value)}
                              className="rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1 text-xs text-white"
                            >
                              {versions.map((ver) => (
                                <option key={ver.version_id} value={ver.version_id}>
                                  v{ver.version_number} {ver.is_baseline ? "(Baseline)" : ""}
                                </option>
                              ))}
                            </select>
                          </label>
                        </div>

                        <div className="flex flex-wrap items-center gap-2 text-xs">
                          <label className="inline-flex items-center gap-1.5 text-slate-300">
                            <input
                              type="checkbox"
                              checked={showRegionBoxes}
                              onChange={(e) => setShowRegionBoxes(e.target.checked)}
                              className="h-3.5 w-3.5 rounded border-slate-600 bg-slate-900 text-indigo-600"
                            />
                            Show changed regions ({activeRegions.length})
                          </label>
                          <div className="inline-flex rounded-lg border border-slate-800 bg-slate-900 p-0.5">
                            <button
                              type="button"
                              onClick={() => setCompareMode("side_by_side")}
                              className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 ${
                                compareMode === "side_by_side"
                                  ? "bg-indigo-600 text-white"
                                  : "text-slate-400 hover:text-white"
                              }`}
                            >
                              <Columns2 className="h-3.5 w-3.5" />
                              Side by Side
                            </button>
                            <button
                              type="button"
                              onClick={() => setCompareMode("slider")}
                              className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 ${
                                compareMode === "slider"
                                  ? "bg-indigo-600 text-white"
                                  : "text-slate-400 hover:text-white"
                              }`}
                            >
                              <SlidersHorizontal className="h-3.5 w-3.5" />
                              Slider
                            </button>
                          </div>
                        </div>
                      </div>

                      {beforeVersion && afterVersion && compareMode === "side_by_side" && (
                        <div className="grid gap-4 lg:grid-cols-2">
                          <ScreenshotFrame
                            version={beforeVersion}
                            label="Before"
                            regions={activeRegions}
                            showBoxes={showRegionBoxes}
                          />
                          <ScreenshotFrame
                            version={afterVersion}
                            label="After"
                            regions={activeRegions}
                            showBoxes={showRegionBoxes}
                          />
                        </div>
                      )}

                      {beforeVersion && afterVersion && compareMode === "slider" && (
                        <div className="space-y-3 rounded-xl border border-slate-800 bg-slate-950/70 p-4">
                          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-300">
                            <span className="inline-flex items-center gap-1.5">
                              <GitCompare className="h-4 w-4 text-indigo-400" />
                              Overlay Split: {sliderPosition}% (Before v{beforeVersion.version_number} /
                              After v{afterVersion.version_number})
                            </span>
                            <input
                              type="range"
                              min={0}
                              max={100}
                              value={sliderPosition}
                              onChange={(e) => setSliderPosition(Number(e.target.value))}
                              className="w-48 accent-indigo-500"
                            />
                          </div>

                          {sliderBeforeFailed || sliderAfterFailed ? (
                            <div className="rounded-lg border border-slate-800 bg-slate-900 p-6 text-center text-xs text-slate-400">
                              Inline slider preview unavailable until screenshot PNG routes are
                              served (<span className="font-mono">{afterVersion.screenshot_path}</span>).
                            </div>
                          ) : (
                            <div className="relative overflow-hidden rounded-lg border border-slate-800 bg-slate-900">
                              <img
                                src={resolveMonitorScreenshotUrl(afterVersion)}
                                alt={`After v${afterVersion.version_number}`}
                                onError={() => setSliderAfterFailed(true)}
                                className="block w-full object-contain"
                              />
                              <div
                                className="absolute inset-0 overflow-hidden"
                                style={{ clipPath: `inset(0 ${100 - sliderPosition}% 0 0)` }}
                              >
                                <img
                                  src={resolveMonitorScreenshotUrl(beforeVersion)}
                                  alt={`Before v${beforeVersion.version_number}`}
                                  onError={() => setSliderBeforeFailed(true)}
                                  className="block w-full object-contain"
                                />
                              </div>
                            </div>
                          )}
                        </div>
                      )}
                    </>
                  )}
                </div>
              )}

              {/* Check History Table */}
              {detailTab === "checks" && (
                <div className="space-y-2">
                  {checks.length === 0 ? (
                    <p className="py-8 text-center text-sm text-slate-400">
                      No monitoring checks executed yet.
                    </p>
                  ) : (
                    checks.map((chk) => (
                      <div
                        key={chk.check_id}
                        className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs"
                      >
                        <div className="space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <CheckStatusBadge status={chk.status} />
                            <span className="text-slate-300">
                              Tier 1: {chk.tier1_decision || "—"}
                            </span>
                            {chk.new_version_number && (
                              <span className="rounded bg-indigo-500/15 px-1.5 py-0.5 text-indigo-300">
                                Saved v{chk.new_version_number}
                              </span>
                            )}
                            {chk.change_classifications.map((cls) => (
                              <ClassificationBadge key={cls} label={cls} />
                            ))}
                          </div>
                          <div className="text-[11px] text-slate-500">
                            {formatDate(chk.checked_at)} · {chk.duration_seconds}s
                            {chk.ssim_score != null
                              ? ` · SSIM ${(chk.ssim_score * 100).toFixed(2)}%`
                              : ""}
                            {chk.noise_filtered_count > 0
                              ? ` · Noise filtered: ${chk.noise_filtered_count}`
                              : ""}
                          </div>
                          {chk.error_details && (
                            <div className="text-[11px] text-rose-300">{chk.error_details}</div>
                          )}
                        </div>
                      </div>
                    ))
                  )}
                </div>
              )}
            </div>
          )}
        </section>
      )}
    </div>
  );
}
