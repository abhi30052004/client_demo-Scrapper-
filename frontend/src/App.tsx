import { FormEvent, useCallback, useEffect, useState } from "react";
import {
  Activity,
  Camera,
  CheckCircle2,
  Clock,
  Download,
  ExternalLink,
  Eye,
  FolderGit2,
  Globe,
  History,
  Layers,
  Loader2,
  Plus,
  Route,
  SlidersHorizontal,
  Trash2,
  X,
  XCircle,
} from "lucide-react";
import {
  captureWebsiteUrl,
  clearAllExecutions,
  deleteExecution,
  fetchExecutionScreenshots,
  fetchExecutions,
  fetchHealth,
  fetchWebsites,
  resolveApiUrl,
} from "./api";
import JourneyAutomation from "./components/JourneyAutomation";
import WebsiteMonitoring from "./components/WebsiteMonitoring";
import type {
  CaptureOptionsPayload,
  ExecutionRecord,
  HealthResponse,
  SavedSite,
  ScreenshotItem,
  WebsiteSummary,
} from "./types";

const SAVED_SITES_KEY = "uwsc_saved_sites_v1";

function loadSavedSites(): SavedSite[] {
  try {
    const raw = localStorage.getItem(SAVED_SITES_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? (parsed as SavedSite[]) : [];
  } catch {
    return [];
  }
}

function formatDate(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function StatusBadge({ status }: { status: string }) {
  if (status === "completed") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 px-2.5 py-0.5 text-xs font-medium text-emerald-300 ring-1 ring-emerald-500/30">
        <CheckCircle2 className="h-3.5 w-3.5" />
        Completed
      </span>
    );
  }
  if (status === "failed") {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-rose-500/15 px-2.5 py-0.5 text-xs font-medium text-rose-300 ring-1 ring-rose-500/30">
        <XCircle className="h-3.5 w-3.5" />
        Failed
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 rounded-full bg-amber-500/15 px-2.5 py-0.5 text-xs font-medium text-amber-300 ring-1 ring-amber-500/30">
      <Loader2 className="h-3.5 w-3.5 animate-spin" />
      {status}
    </span>
  );
}

export default function App() {
  const [urlInput, setUrlInput] = useState("");
  const [isCapturing, setIsCapturing] = useState(false);
  const [captureFeedback, setCaptureFeedback] = useState<{
    type: "success" | "error";
    message: string;
  } | null>(null);

  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [executions, setExecutions] = useState<ExecutionRecord[]>([]);
  const [websites, setWebsites] = useState<WebsiteSummary[]>([]);
  const [totalCaptures, setTotalCaptures] = useState(0);
  const [totalWebsites, setTotalWebsites] = useState(0);
  const [activeTab, setActiveTab] = useState<"capture" | "journey" | "monitoring">("capture");
  const [viewMode, setViewMode] = useState<"history" | "websites">("history");

  const [selectedExecution, setSelectedExecution] = useState<ExecutionRecord | null>(null);
  const [screenshots, setScreenshots] = useState<ScreenshotItem[]>([]);
  const [loadingShots, setLoadingShots] = useState(false);
  const [previewShot, setPreviewShot] = useState<ScreenshotItem | null>(null);
  const [confirmClear, setConfirmClear] = useState(false);
  const [isClearing, setIsClearing] = useState(false);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [showSettings, setShowSettings] = useState(false);
  const [savedSites, setSavedSites] = useState<SavedSite[]>(() => loadSavedSites());
  const [showAddSite, setShowAddSite] = useState(false);
  const [newSiteName, setNewSiteName] = useState("");
  const [newSiteUrl, setNewSiteUrl] = useState("");
  const [captureOptions, setCaptureOptions] = useState<CaptureOptionsPayload>({
    enable_long_scroll: true,
    enable_load_more: false,
    enable_pagination: false,
    max_scroll_steps: 50,
    max_load_more_clicks: 5,
    max_pagination_pages: 3,
    crawl_site: true,
    max_crawl_pages: 25,
  });

  const loadData = useCallback(async () => {
    try {
      const [h, execs, sites] = await Promise.all([
        fetchHealth().catch(() => null),
        fetchExecutions(100),
        fetchWebsites(),
      ]);
      setHealth(h);
      setExecutions(execs);
      setWebsites(sites.websites);
      setTotalCaptures(sites.total_captures);
      setTotalWebsites(sites.total_websites);
    } catch {
      // handled gracefully via empty state / health badge
    }
  }, []);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  const openCaptureDetails = async (record: ExecutionRecord) => {
    setSelectedExecution(record);
    if (record.execution_type === "journey") {
      setActiveTab("journey");
    }
    setScreenshots([]);
    setLoadingShots(true);
    try {
      const res = await fetchExecutionScreenshots(record.execution_id);
      setScreenshots(res.screenshots);
    } catch {
      setScreenshots([]);
    } finally {
      setLoadingShots(false);
    }
  };

  const runCapture = async (targetUrl: string) => {
    const trimmed = targetUrl.trim();
    if (!trimmed) return;

    setUrlInput(trimmed);
    setIsCapturing(true);
    setCaptureFeedback(null);
    try {
      const result = await captureWebsiteUrl(trimmed, captureOptions);
      await loadData();
      if (result.status === "completed") {
        setCaptureFeedback({
          type: "success",
          message: `Captured ${result.page_title || result.website_url} (${result.execution_id})`,
        });
        await openCaptureDetails(result);
      } else {
        setCaptureFeedback({
          type: "error",
          message: `Capture failed for ${result.website_url}. Open details for error output.`,
        });
        await openCaptureDetails(result);
      }
    } catch (err) {
      setCaptureFeedback({
        type: "error",
        message: err instanceof Error ? err.message : "Failed to start capture.",
      });
    } finally {
      setIsCapturing(false);
    }
  };

  const handleCaptureSubmit = async (e: FormEvent) => {
    e.preventDefault();
    await runCapture(urlInput);
  };

  const persistSavedSites = (next: SavedSite[]) => {
    setSavedSites(next);
    try {
      localStorage.setItem(SAVED_SITES_KEY, JSON.stringify(next));
    } catch {
      // ignore storage quota errors
    }
  };

  const handleOpenAddSite = () => {
    setNewSiteUrl(urlInput.trim());
    setNewSiteName("");
    setShowAddSite((prev) => !prev);
  };

  const handleSaveSite = (e: FormEvent) => {
    e.preventDefault();
    const name = newSiteName.trim();
    const url = newSiteUrl.trim();
    if (!name || !url) return;
    const item: SavedSite = {
      id: crypto.randomUUID ? crypto.randomUUID() : String(Date.now()),
      name,
      url,
      created_at: new Date().toISOString(),
    };
    persistSavedSites([item, ...savedSites]);
    setNewSiteName("");
    setNewSiteUrl("");
    setShowAddSite(false);
  };

  const handleRemoveSavedSite = (id: string) => {
    persistSavedSites(savedSites.filter((s) => s.id !== id));
  };

  const handleClearAll = async () => {
    setIsClearing(true);
    try {
      const res = await clearAllExecutions();
      setSelectedExecution(null);
      setScreenshots([]);
      setPreviewShot(null);
      setConfirmClear(false);
      await loadData();
      if (res.status === "partial" && res.message) {
        setCaptureFeedback({ type: "success", message: res.message });
      } else {
        setCaptureFeedback(null);
      }
    } catch (err) {
      setCaptureFeedback({
        type: "error",
        message: err instanceof Error ? err.message : "Failed to clear captures.",
      });
    } finally {
      setIsClearing(false);
    }
  };

  const handleDeleteOne = async (executionId: string) => {
    setDeletingId(executionId);
    try {
      await deleteExecution(executionId);
      if (selectedExecution?.execution_id === executionId) {
        setSelectedExecution(null);
        setScreenshots([]);
        setPreviewShot(null);
      }
      setConfirmDeleteId(null);
      await loadData();
    } catch (err) {
      setCaptureFeedback({
        type: "error",
        message: err instanceof Error ? err.message : "Failed to delete capture.",
      });
    } finally {
      setDeletingId(null);
    }
  };

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="border-b border-slate-800/80 bg-slate-900/60 backdrop-blur">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4 px-4 py-4 sm:px-6">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-indigo-500/20 text-indigo-400 ring-1 ring-indigo-500/40">
              <Camera className="h-5 w-5" />
            </div>
            <div>
              <h1 className="text-lg font-semibold tracking-tight text-white sm:text-xl">
                Universal Website Screenshot Capture
              </h1>
              <p className="text-xs text-slate-400">
                Playwright Chromium capture, lazy-load scroll &amp; tiled stitching
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2 text-xs">
            <span
              className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium ring-1 ${health?.database_connected
                  ? "bg-emerald-500/10 text-emerald-300 ring-emerald-500/30"
                  : "bg-rose-500/10 text-rose-300 ring-rose-500/30"
                }`}
            >
              <span
                className={`h-2 w-2 rounded-full ${health?.database_connected ? "bg-emerald-400" : "bg-rose-400"
                  }`}
              />
              {health?.database_connected ? "Healthy" : "Backend Unavailable"}
            </span>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-7xl space-y-8 px-4 py-8 sm:px-6">
        {/* Mode Switcher Tabs & Global Metrics */}
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div
            role="tablist"
            aria-label="Workspace mode"
            className="inline-flex rounded-xl border border-slate-800 bg-slate-900/90 p-1 shadow-lg"
          >
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === "capture"}
              onClick={() => setActiveTab("capture")}
              className={`inline-flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-medium transition ${
                activeTab === "capture"
                  ? "bg-indigo-600 text-white shadow"
                  : "text-slate-400 hover:text-white"
              }`}
            >
              <Camera className="h-4 w-4" />
              Screenshot Capture
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === "journey"}
              onClick={() => setActiveTab("journey")}
              className={`inline-flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-medium transition ${
                activeTab === "journey"
                  ? "bg-emerald-600 text-white shadow"
                  : "text-slate-400 hover:text-white"
              }`}
            >
              <Route className="h-4 w-4" />
              Journey Automation
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === "monitoring"}
              onClick={() => setActiveTab("monitoring")}
              className={`inline-flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-medium transition ${
                activeTab === "monitoring"
                  ? "bg-amber-600 text-white shadow"
                  : "text-slate-400 hover:text-white"
              }`}
            >
              <Activity className="h-4 w-4" />
              Website Monitoring
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <div className="inline-flex items-center gap-2 rounded-xl border border-slate-800 bg-slate-900/80 px-3.5 py-2 text-xs">
              <Layers className="h-4 w-4 text-indigo-400" />
              <span className="text-slate-400">Captures:</span>
              <span className="font-semibold text-white">{totalCaptures}</span>
            </div>
            <div className="inline-flex items-center gap-2 rounded-xl border border-slate-800 bg-slate-900/80 px-3.5 py-2 text-xs">
              <Globe className="h-4 w-4 text-emerald-400" />
              <span className="text-slate-400">Websites:</span>
              <span className="font-semibold text-white">{totalWebsites}</span>
            </div>
          </div>
        </div>

        {/* Dashboard: URL Input & Summary Metrics */}
        <section
          className={`rounded-2xl border border-slate-800 bg-slate-900/70 p-6 shadow-xl ${
            activeTab === "capture" ? "block" : "hidden"
          }`}
        >
          <div className="flex flex-wrap items-center justify-between gap-4">
            <div>
              <h2 className="text-base font-semibold text-white">Capture Any Public Website</h2>
              <p className="mt-1 text-sm text-slate-400">
                Paste a public HTTP or HTTPS URL to capture viewport, full-page, and scroll tiles.
              </p>
            </div>
          </div>

          <form onSubmit={handleCaptureSubmit} className="mt-5 flex flex-col gap-3 sm:flex-row">
            <input
              type="url"
              required
              value={urlInput}
              onChange={(e) => setUrlInput(e.target.value)}
              placeholder="https://example.com/"
              disabled={isCapturing}
              className="min-w-0 flex-1 rounded-xl border border-slate-700 bg-slate-950 px-4 py-3 text-sm text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-500/30 disabled:opacity-60"
            />
            <button
              type="button"
              onClick={handleOpenAddSite}
              disabled={isCapturing}
              className="inline-flex shrink-0 items-center justify-center gap-2 rounded-xl border border-slate-700 bg-slate-950 px-4 py-3 text-sm font-medium text-slate-200 transition hover:border-indigo-500 hover:text-white disabled:opacity-60"
              title="Save URL with name for quick access"
            >
              <Plus className="h-4 w-4" />
              Add URL
            </button>
            <button
              type="button"
              onClick={() => setShowSettings((prev) => !prev)}
              className="inline-flex shrink-0 items-center justify-center gap-2 rounded-xl border border-slate-700 bg-slate-950 px-4 py-3 text-sm font-medium text-slate-300 transition hover:border-slate-500 hover:text-white"
            >
              <SlidersHorizontal className="h-4 w-4" />
              Settings
            </button>
            <button
              type="submit"
              disabled={isCapturing}
              className="inline-flex shrink-0 items-center justify-center gap-2 whitespace-nowrap rounded-xl bg-indigo-600 px-6 py-3 text-sm font-semibold text-white transition hover:bg-indigo-500 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {isCapturing ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" />
                  Capturing...
                </>
              ) : (
                <>
                  <Camera className="h-4 w-4" />
                  Capture Screenshots
                </>
              )}
            </button>
          </form>

          {showAddSite && (
            <form
              onSubmit={handleSaveSite}
              className="mt-4 flex flex-col gap-3 rounded-xl border border-slate-800 bg-slate-950/70 p-4 sm:flex-row sm:items-center"
            >
              <input
                type="text"
                required
                value={newSiteName}
                onChange={(e) => setNewSiteName(e.target.value)}
                placeholder="Site name (e.g. Three UK Phones)"
                className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none sm:w-56"
              />
              <input
                type="url"
                required
                value={newSiteUrl}
                onChange={(e) => setNewSiteUrl(e.target.value)}
                placeholder="https://example.com/"
                className="min-w-0 flex-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm text-white placeholder-slate-500 focus:border-indigo-500 focus:outline-none"
              />
              <div className="flex items-center gap-2">
                <button
                  type="submit"
                  className="rounded-lg bg-emerald-600 px-4 py-2 text-xs font-semibold text-white hover:bg-emerald-500"
                >
                  Save
                </button>
                <button
                  type="button"
                  onClick={() => setShowAddSite(false)}
                  className="rounded-lg border border-slate-700 px-3 py-2 text-xs text-slate-300 hover:text-white"
                >
                  Cancel
                </button>
              </div>
            </form>
          )}

          {savedSites.length > 0 && (
            <div className="mt-4 space-y-2 rounded-xl border border-slate-800/80 bg-slate-950/50 p-4">
              <p className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                Saved URLs ({savedSites.length})
              </p>
              <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                {savedSites.map((site) => (
                  <div
                    key={site.id}
                    className="flex items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-900/80 px-3 py-2"
                  >
                    <div className="min-w-0">
                      <p className="truncate text-sm font-medium text-white">{site.name}</p>
                      <p className="truncate text-xs text-slate-400" title={site.url}>
                        {site.url}
                      </p>
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      <button
                        type="button"
                        disabled={isCapturing}
                        onClick={() => void runCapture(site.url)}
                        className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1.5 text-xs font-semibold text-white hover:bg-indigo-500 disabled:opacity-60"
                        title={`Capture ${site.name}`}
                      >
                        <Camera className="h-3.5 w-3.5" />
                        Capture
                      </button>
                      <button
                        type="button"
                        onClick={() => handleRemoveSavedSite(site.id)}
                        className="rounded-lg border border-slate-700 p-1.5 text-slate-400 hover:border-rose-500/40 hover:text-rose-300"
                        title="Remove saved URL"
                      >
                        <X className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {showSettings && (
            <div className="mt-4 grid gap-4 rounded-xl border border-slate-800 bg-slate-950/70 p-4 text-sm sm:grid-cols-2 lg:grid-cols-4">
              <div className="space-y-2">
                <label className="flex items-center gap-2 text-slate-200">
                  <input
                    type="checkbox"
                    checked={captureOptions.enable_long_scroll}
                    onChange={(e) =>
                      setCaptureOptions((prev) => ({
                        ...prev,
                        enable_long_scroll: e.target.checked,
                      }))
                    }
                    className="h-4 w-4 rounded border-slate-600 bg-slate-900 text-indigo-600"
                  />
                  Enable Long Scrolling
                </label>
                <label className="block text-xs text-slate-400">
                  Max Scroll Steps
                  <input
                    type="number"
                    min={1}
                    max={200}
                    value={captureOptions.max_scroll_steps}
                    onChange={(e) =>
                      setCaptureOptions((prev) => ({
                        ...prev,
                        max_scroll_steps: Math.max(1, Math.min(200, Number(e.target.value) || 1)),
                      }))
                    }
                    className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-white"
                  />
                </label>
              </div>

              <div className="space-y-2">
                <label className="flex items-center gap-2 text-slate-200">
                  <input
                    type="checkbox"
                    checked={captureOptions.enable_load_more}
                    onChange={(e) =>
                      setCaptureOptions((prev) => ({
                        ...prev,
                        enable_load_more: e.target.checked,
                      }))
                    }
                    className="h-4 w-4 rounded border-slate-600 bg-slate-900 text-indigo-600"
                  />
                  Enable Load More
                </label>
                <label className="block text-xs text-slate-400">
                  Max Load More Clicks
                  <input
                    type="number"
                    min={0}
                    max={50}
                    value={captureOptions.max_load_more_clicks}
                    onChange={(e) =>
                      setCaptureOptions((prev) => ({
                        ...prev,
                        max_load_more_clicks: Math.max(0, Math.min(50, Number(e.target.value) || 0)),
                      }))
                    }
                    className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-white"
                  />
                </label>
              </div>

              <div className="space-y-2">
                <label className="flex items-center gap-2 text-slate-200">
                  <input
                    type="checkbox"
                    checked={captureOptions.enable_pagination}
                    onChange={(e) =>
                      setCaptureOptions((prev) => ({
                        ...prev,
                        enable_pagination: e.target.checked,
                      }))
                    }
                    className="h-4 w-4 rounded border-slate-600 bg-slate-900 text-indigo-600"
                  />
                  Enable Pagination
                </label>
                <label className="block text-xs text-slate-400">
                  Max Pagination Pages
                  <input
                    type="number"
                    min={1}
                    max={20}
                    value={captureOptions.max_pagination_pages}
                    onChange={(e) =>
                      setCaptureOptions((prev) => ({
                        ...prev,
                        max_pagination_pages: Math.max(1, Math.min(20, Number(e.target.value) || 1)),
                      }))
                    }
                    className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-white"
                  />
                </label>
              </div>

              <div className="space-y-2">
                <label className="flex items-center gap-2 text-slate-200">
                  <input
                    type="checkbox"
                    checked={captureOptions.crawl_site}
                    onChange={(e) =>
                      setCaptureOptions((prev) => ({
                        ...prev,
                        crawl_site: e.target.checked,
                      }))
                    }
                    className="h-4 w-4 rounded border-slate-600 bg-slate-900 text-indigo-600"
                  />
                  Capture Entire Site
                </label>
                <label className="block text-xs text-slate-400">
                  Max Site Pages
                  <input
                    type="number"
                    min={1}
                    max={200}
                    value={captureOptions.max_crawl_pages}
                    disabled={!captureOptions.crawl_site}
                    onChange={(e) =>
                      setCaptureOptions((prev) => ({
                        ...prev,
                        max_crawl_pages: Math.max(1, Math.min(200, Number(e.target.value) || 1)),
                      }))
                    }
                    className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-900 px-2.5 py-1.5 text-xs text-white disabled:opacity-50"
                  />
                </label>
              </div>
            </div>
          )}

          {isCapturing && (
            <div className="mt-4 flex items-center gap-3 rounded-xl border border-indigo-500/30 bg-indigo-500/10 px-4 py-3 text-sm text-indigo-200">
              <Loader2 className="h-4 w-4 animate-spin text-indigo-400" />
              <span>
                Launching Chromium, dismissing cookie overlays, scrolling for lazy-loaded content,
                and saving screenshots...
              </span>
            </div>
          )}

          {captureFeedback && !isCapturing && (
            <div
              className={`mt-4 flex items-center gap-2 rounded-xl border px-4 py-3 text-sm ${captureFeedback.type === "success"
                  ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-200"
                  : "border-rose-500/30 bg-rose-500/10 text-rose-200"
                }`}
            >
              {captureFeedback.type === "success" ? (
                <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-400" />
              ) : (
                <XCircle className="h-4 w-4 shrink-0 text-rose-400" />
              )}
              <span className="truncate">{captureFeedback.message}</span>
            </div>
          )}
        </section>

        {/* Journey Automation */}
        <div className={activeTab === "journey" ? "block" : "hidden"}>
          <JourneyAutomation
            onJourneyComplete={async () => {
              await loadData();
            }}
            inspectedExecution={selectedExecution}
          />
        </div>

        {/* Website Monitoring */}
        {activeTab === "monitoring" && <WebsiteMonitoring />}

        {/* Capture Details Drawer / Panel */}
        {activeTab !== "monitoring" && selectedExecution && (
          <section className="rounded-2xl border border-slate-800 bg-slate-900/80 p-6 shadow-2xl">
            <div className="flex flex-wrap items-start justify-between gap-4 border-b border-slate-800 pb-4">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="text-lg font-semibold text-white">
                    {selectedExecution.page_title || selectedExecution.domain || "Capture Details"}
                  </h2>
                  <StatusBadge status={selectedExecution.status} />
                </div>
                <p className="text-xs text-slate-400">
                  Execution ID: <span className="font-mono text-slate-300">{selectedExecution.execution_id}</span>
                </p>
              </div>
              <button
                type="button"
                onClick={() => setSelectedExecution(null)}
                className="rounded-lg border border-slate-700 p-1.5 text-slate-400 hover:bg-slate-800 hover:text-white"
                aria-label="Close capture details"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <dl className="mt-4 grid gap-4 text-sm sm:grid-cols-2 lg:grid-cols-4">
              <div className="rounded-xl bg-slate-950/70 p-3 ring-1 ring-slate-800">
                <dt className="text-xs text-slate-400">Original URL</dt>
                <dd className="mt-1 truncate font-medium text-slate-200" title={selectedExecution.website_url}>
                  {selectedExecution.website_url}
                </dd>
              </div>
              <div className="rounded-xl bg-slate-950/70 p-3 ring-1 ring-slate-800">
                <dt className="text-xs text-slate-400">Final URL</dt>
                <dd className="mt-1 truncate font-medium text-slate-200" title={selectedExecution.final_url || ""}>
                  {selectedExecution.final_url || "—"}
                </dd>
              </div>
              <div className="rounded-xl bg-slate-950/70 p-3 ring-1 ring-slate-800">
                <dt className="text-xs text-slate-400">Captured At &amp; Duration</dt>
                <dd className="mt-1 font-medium text-slate-200">
                  {formatDate(selectedExecution.execution_timestamp)}
                  {selectedExecution.duration_seconds != null && (
                    <span className="ml-2 text-xs text-indigo-300">
                      ({selectedExecution.duration_seconds}s)
                    </span>
                  )}
                </dd>
              </div>
              <div className="rounded-xl bg-slate-950/70 p-3 ring-1 ring-slate-800">
                <dt className="text-xs text-slate-400">Dimensions</dt>
                <dd className="mt-1 text-xs font-medium text-slate-200">
                  VP:{" "}
                  {selectedExecution.viewport_dimensions
                    ? `${selectedExecution.viewport_dimensions[0]}×${selectedExecution.viewport_dimensions[1]}`
                    : "—"}{" "}
                  | Full:{" "}
                  {selectedExecution.full_page_dimensions
                    ? `${selectedExecution.full_page_dimensions[0]}×${selectedExecution.full_page_dimensions[1]}`
                    : "—"}
                </dd>
              </div>
            </dl>

            {selectedExecution.error_details && (
              <div className="mt-4 rounded-xl border border-rose-500/30 bg-rose-950/40 p-4">
                <p className="text-xs font-semibold uppercase tracking-wider text-rose-300">
                  Error Details
                </p>
                <pre className="mt-2 max-h-48 overflow-auto whitespace-pre-wrap font-mono text-xs text-rose-200">
                  {selectedExecution.error_details}
                </pre>
              </div>
            )}

            <div className="mt-6">
              <h3 className="text-sm font-semibold text-white">Captured Screenshots</h3>
              {loadingShots ? (
                <div className="mt-4 flex items-center gap-2 text-sm text-slate-400">
                  <Loader2 className="h-4 w-4 animate-spin" />
                  Loading screenshots...
                </div>
              ) : screenshots.length === 0 ? (
                <p className="mt-3 text-sm text-slate-400">
                  No screenshot files available for this execution.
                </p>
              ) : (
                <div className="mt-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
                  {screenshots.map((shot) => (
                    <div
                      key={shot.filename}
                      className="flex flex-col overflow-hidden rounded-xl border border-slate-800 bg-slate-950"
                    >
                      <div className="relative h-56 overflow-hidden bg-slate-900">
                        <img
                          src={resolveApiUrl(shot.url)}
                          alt={shot.filename}
                          className="h-full w-full object-cover object-top"
                        />
                        <span className="absolute left-2 top-2 rounded-md bg-slate-950/80 px-2 py-0.5 text-xs font-medium text-slate-200 ring-1 ring-slate-700">
                          {shot.filename.startsWith("site_") ? "site page" : shot.kind}
                        </span>
                      </div>
                      <div className="flex items-center justify-between gap-2 p-3">
                        <div className="min-w-0">
                          <p className="truncate text-sm font-medium text-white">{shot.filename}</p>
                          <p className="text-xs text-slate-400">
                            {shot.width && shot.height ? `${shot.width}×${shot.height}` : "PNG"} ·{" "}
                            {formatBytes(shot.size_bytes)}
                          </p>
                        </div>
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            onClick={() => setPreviewShot(shot)}
                            className="rounded-lg border border-slate-700 p-2 text-slate-300 hover:bg-slate-800 hover:text-white"
                            title="Preview screenshot"
                          >
                            <Eye className="h-4 w-4" />
                          </button>
                          <a
                            href={resolveApiUrl(shot.download_url)}
                            download={shot.filename}
                            className="rounded-lg bg-indigo-600 p-2 text-white hover:bg-indigo-500"
                            title="Download screenshot"
                          >
                            <Download className="h-4 w-4" />
                          </a>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </section>
        )}

        {/* Capture History & Website-wise Organization */}
        {activeTab !== "monitoring" && (
        <section className="rounded-2xl border border-slate-800 bg-slate-900/70 p-6">
          <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-800 pb-4">
            <div>
              <h2 className="text-base font-semibold text-white">
                {viewMode === "history" ? "Capture History" : "Website-wise Organization"}
              </h2>
              <p className="text-xs text-slate-400">
                {viewMode === "history"
                  ? "Recent captures across all websites"
                  : "Captures grouped by sanitized website domain"}
              </p>
            </div>

            <div className="flex flex-wrap items-center gap-3">
              <div className="inline-flex rounded-xl border border-slate-800 bg-slate-950 p-1">
                <button
                  type="button"
                  onClick={() => setViewMode("history")}
                  className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${viewMode === "history"
                      ? "bg-indigo-600 text-white"
                      : "text-slate-400 hover:text-white"
                    }`}
                >
                  <History className="h-3.5 w-3.5" />
                  Capture History
                </button>
                <button
                  type="button"
                  onClick={() => setViewMode("websites")}
                  className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${viewMode === "websites"
                      ? "bg-indigo-600 text-white"
                      : "text-slate-400 hover:text-white"
                    }`}
                >
                  <FolderGit2 className="h-3.5 w-3.5" />
                  By Website ({totalWebsites})
                </button>
              </div>

              {totalCaptures > 0 &&
                (confirmClear ? (
                  <div className="inline-flex items-center gap-2 rounded-xl border border-rose-500/40 bg-rose-950/40 px-2.5 py-1">
                    <button
                      type="button"
                      disabled={isClearing}
                      onClick={() => void handleClearAll()}
                      className="rounded-lg bg-rose-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-rose-500 disabled:opacity-60"
                    >
                      {isClearing ? "Clearing..." : "Confirm Clear"}
                    </button>
                    <button
                      type="button"
                      disabled={isClearing}
                      onClick={() => setConfirmClear(false)}
                      className="rounded-lg px-2 py-1 text-xs text-slate-300 hover:text-white"
                    >
                      Cancel
                    </button>
                  </div>
                ) : (
                  <button
                    type="button"
                    onClick={() => setConfirmClear(true)}
                    className="inline-flex items-center gap-1.5 rounded-xl border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs font-medium text-rose-300 transition hover:bg-rose-500/20"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    Clear All
                  </button>
                ))}
            </div>
          </div>

          {viewMode === "history" ? (
            executions.length === 0 ? (
              <p className="py-8 text-center text-sm text-slate-400">
                No captures recorded yet. Paste a URL above to get started.
              </p>
            ) : (
              <div className="mt-4 overflow-x-auto">
                <table className="w-full text-left text-sm">
                  <thead>
                    <tr className="border-b border-slate-800 text-xs uppercase tracking-wider text-slate-400">
                      <th className="pb-3 pr-4">Website Domain</th>
                      <th className="pb-3 pr-4">Original URL</th>
                      <th className="pb-3 pr-4">Captured</th>
                      <th className="pb-3 pr-4">Execution ID</th>
                      <th className="pb-3 pr-4">Status</th>
                      <th className="pb-3 text-right">Action</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/70">
                    {executions.map((rec) => (
                      <tr key={rec.execution_id} className="hover:bg-slate-800/30">
                        <td className="py-3 pr-4 font-medium text-white">
                          <div className="flex items-center gap-2">
                            <span>{rec.domain || "—"}</span>
                            {rec.execution_type === "journey" && (
                              <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-emerald-300 ring-1 ring-emerald-500/30">
                                {rec.journey_name || "journey"}
                              </span>
                            )}
                          </div>
                        </td>
                        <td className="max-w-xs truncate py-3 pr-4 text-slate-300" title={rec.website_url}>
                          {rec.website_url}
                        </td>
                        <td className="whitespace-nowrap py-3 pr-4 text-xs text-slate-400">
                          <span className="inline-flex items-center gap-1">
                            <Clock className="h-3.5 w-3.5" />
                            {formatDate(rec.execution_timestamp)}
                          </span>
                        </td>
                        <td className="py-3 pr-4 font-mono text-xs text-slate-400">
                          {rec.execution_id.slice(0, 8)}…
                        </td>
                        <td className="py-3 pr-4">
                          <StatusBadge status={rec.status} />
                        </td>
                        <td className="py-3 text-right">
                          <div className="inline-flex items-center justify-end gap-2">
                            <button
                              type="button"
                              onClick={() => void openCaptureDetails(rec)}
                              className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs font-medium text-slate-200 hover:border-indigo-500 hover:text-white"
                            >
                              Open Capture Details
                              <ExternalLink className="h-3.5 w-3.5" />
                            </button>
                            {rec.status !== "running" &&
                              rec.status !== "pending" &&
                              (confirmDeleteId === rec.execution_id ? (
                                <span className="inline-flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-950/40 px-2 py-1">
                                  <button
                                    type="button"
                                    disabled={deletingId === rec.execution_id}
                                    onClick={() => void handleDeleteOne(rec.execution_id)}
                                    className="rounded bg-rose-600 px-2 py-0.5 text-xs font-semibold text-white hover:bg-rose-500 disabled:opacity-60"
                                  >
                                    {deletingId === rec.execution_id ? "..." : "Confirm"}
                                  </button>
                                  <button
                                    type="button"
                                    onClick={() => setConfirmDeleteId(null)}
                                    className="px-1.5 py-0.5 text-xs text-slate-300 hover:text-white"
                                  >
                                    Cancel
                                  </button>
                                </span>
                              ) : (
                                <button
                                  type="button"
                                  onClick={() => setConfirmDeleteId(rec.execution_id)}
                                  className="inline-flex items-center gap-1 rounded-lg border border-rose-500/30 bg-rose-500/10 px-2.5 py-1.5 text-xs font-medium text-rose-300 hover:bg-rose-500/20"
                                  title="Delete capture"
                                >
                                  <Trash2 className="h-3.5 w-3.5" />
                                  Delete
                                </button>
                              ))}
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )
          ) : websites.length === 0 ? (
            <p className="py-8 text-center text-sm text-slate-400">No websites captured yet.</p>
          ) : (
            <div className="mt-4 grid gap-4 md:grid-cols-2">
              {websites.map((site) => (
                <div
                  key={site.domain}
                  className="rounded-xl border border-slate-800 bg-slate-950/70 p-4"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <Globe className="h-4 w-4 text-indigo-400" />
                      <h3 className="font-semibold text-white">{site.domain}</h3>
                    </div>
                    <span className="rounded-full bg-slate-800 px-2.5 py-0.5 text-xs text-slate-300">
                      {site.total_captures} capture{site.total_captures === 1 ? "" : "s"}
                    </span>
                  </div>
                  <p className="mt-1 text-xs text-slate-400">
                    Completed: {site.completed_captures} · Failed: {site.failed_captures} · Latest:{" "}
                    {formatDate(site.latest_timestamp)}
                  </p>
                  <ul className="mt-3 space-y-2">
                    {site.executions.slice(0, 5).map((rec) => (
                      <li
                        key={rec.execution_id}
                        className="flex items-center justify-between gap-2 rounded-lg bg-slate-900 px-3 py-2 text-xs"
                      >
                        <div className="min-w-0">
                          <p className="truncate font-medium text-slate-200">{rec.website_url}</p>
                          <p className="font-mono text-[11px] text-slate-400">
                            {rec.execution_id} · {formatDate(rec.execution_timestamp)}
                          </p>
                        </div>
                        <div className="flex shrink-0 items-center gap-2">
                          <StatusBadge status={rec.status} />
                          <button
                            type="button"
                            onClick={() => void openCaptureDetails(rec)}
                            className="rounded-md border border-slate-700 px-2 py-1 text-slate-200 hover:border-indigo-500 hover:text-white"
                          >
                            Details
                          </button>
                          {rec.status !== "running" &&
                            rec.status !== "pending" &&
                            (confirmDeleteId === rec.execution_id ? (
                              <span className="inline-flex items-center gap-1">
                                <button
                                  type="button"
                                  disabled={deletingId === rec.execution_id}
                                  onClick={() => void handleDeleteOne(rec.execution_id)}
                                  className="rounded bg-rose-600 px-2 py-1 text-white hover:bg-rose-500 disabled:opacity-60"
                                >
                                  Confirm
                                </button>
                                <button
                                  type="button"
                                  onClick={() => setConfirmDeleteId(null)}
                                  className="px-1 text-slate-400 hover:text-white"
                                >
                                  Cancel
                                </button>
                              </span>
                            ) : (
                              <button
                                type="button"
                                onClick={() => setConfirmDeleteId(rec.execution_id)}
                                className="rounded-md border border-rose-500/30 bg-rose-500/10 p-1 text-rose-300 hover:bg-rose-500/20"
                                title="Delete capture"
                              >
                                <Trash2 className="h-3.5 w-3.5" />
                              </button>
                            ))}
                        </div>
                      </li>
                    ))}
                  </ul>
                </div>
              ))}
            </div>
          )}
        </section>
        )}
      </main>

      {/* Full Screenshot Lightbox Preview */}
      {previewShot && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/90 p-4 backdrop-blur-sm"
          onClick={() => setPreviewShot(null)}
        >
          <div
            className="flex max-h-[92vh] w-full max-w-6xl flex-col overflow-hidden rounded-2xl border border-slate-700 bg-slate-900"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-slate-800 px-4 py-3">
              <div className="flex items-center gap-3">
                <span className="font-medium text-white">{previewShot.filename}</span>
                <span className="text-xs text-slate-400">
                  {previewShot.width && previewShot.height
                    ? `${previewShot.width}×${previewShot.height}`
                    : ""}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <a
                  href={resolveApiUrl(previewShot.download_url)}
                  download={previewShot.filename}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500"
                >
                  <Download className="h-3.5 w-3.5" />
                  Download
                </a>
                <button
                  type="button"
                  onClick={() => setPreviewShot(null)}
                  className="rounded-lg border border-slate-700 p-1.5 text-slate-400 hover:text-white"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>
            <div className="overflow-auto p-4">
              <img
                src={resolveApiUrl(previewShot.url)}
                alt={previewShot.filename}
                className="mx-auto max-w-full rounded-lg border border-slate-800"
              />
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
