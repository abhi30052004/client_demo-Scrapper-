import { useEffect, useMemo, useState } from "react";
import { ChevronDown, ChevronRight, ExternalLink, ImageOff } from "lucide-react";
import { fetchMonitorPageHistory, resolveMonitorFileUrl } from "../api";
import type {
  MonitorCheckRecord,
  MonitorPageVersionRecord,
  PageCheckResult,
  PageCheckStatus,
  SemanticChange,
} from "../types";

const PIPELINE_STEPS = [
  { title: "Crawl all website pages", detail: "Same-site links, breadth-first" },
  { title: "Structural scraping", detail: "HTML · DOM · CSS · Images · API data" },
  { title: "Compare with previous version", detail: "Hashes · DOM structure · Content · Styles" },
  { title: "Identify the changed element", detail: "CSS selector + position" },
  { title: "Screenshots", detail: "First scan: full page · Later: changed element (before/after), full page if major" },
  { title: "Save change history", detail: "Every version kept, never overwritten" },
];

export const STATUS_TONE: Record<PageCheckStatus, string> = {
  baseline: "bg-slate-700/60 text-slate-200 ring-slate-600",
  unchanged: "bg-emerald-500/10 text-emerald-300 ring-emerald-500/30",
  changed: "bg-amber-500/15 text-amber-200 ring-amber-500/40",
  added: "bg-sky-500/15 text-sky-200 ring-sky-500/40",
  removed: "bg-rose-500/15 text-rose-200 ring-rose-500/40",
  failed: "bg-rose-500/15 text-rose-300 ring-rose-500/40",
};

const STATUS_ORDER: PageCheckStatus[] = ["changed", "added", "removed", "failed", "baseline", "unchanged"];

export function pathOf(url: string): string {
  try {
    const u = new URL(url);
    return `${u.pathname}${u.search}${u.hash}` || "/";
  } catch {
    return url;
  }
}

export function Shot({ path, label }: { path: string; label: string }) {
  const [failed, setFailed] = useState(false);
  const src = resolveMonitorFileUrl(path);
  if (failed) {
    return (
      <div className="flex h-24 items-center justify-center gap-1.5 rounded-lg border border-slate-800 bg-slate-950 text-[11px] text-slate-500">
        <ImageOff className="h-3.5 w-3.5" /> Screenshot unavailable
      </div>
    );
  }
  return (
    <a href={src} target="_blank" rel="noreferrer" className="block" title={label}>
      <img
        src={src}
        alt={label}
        onError={() => setFailed(true)}
        className="max-h-64 w-auto max-w-full rounded-lg border border-slate-700 bg-white object-contain object-left-top"
      />
    </a>
  );
}

export function ChangeItem({ change }: { change: SemanticChange }) {
  return (
    <li className="rounded-lg border border-slate-800 bg-slate-950/60 p-3 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span className="rounded-md bg-indigo-500/15 px-2 py-0.5 font-medium text-indigo-200 ring-1 ring-indigo-500/40">
          {change.change_type.replace(/_/g, " ")}
        </span>
        <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[11px] uppercase text-slate-300">
          {change.severity}
        </span>
      </div>
      <p className="mt-1.5 break-words text-slate-200">{change.summary}</p>
      {change.selector_hint && (
        <p className="mt-1 break-all font-mono text-[11px] text-slate-400">
          Element: <span className="text-amber-300">{change.selector_hint}</span>
        </p>
      )}
      {(change.old_value || change.new_value) && (
        <div className="mt-1.5 space-y-0.5 break-words text-[11px]">
          {change.old_value && <div className="text-rose-300">Old: {change.old_value}</div>}
          {change.new_value && <div className="text-emerald-300">New: {change.new_value}</div>}
        </div>
      )}
      {(change.before_screenshot_path || change.screenshot_path) && (
        <div className="mt-2 grid gap-2 sm:grid-cols-2">
          {change.before_screenshot_path && (
            <div className="space-y-1">
              <div className="text-[11px] font-medium text-rose-300">Before</div>
              <Shot path={change.before_screenshot_path} label={`Before: ${change.summary}`} />
            </div>
          )}
          {change.screenshot_path && (
            <div className="space-y-1">
              <div className="text-[11px] font-medium text-emerald-300">After</div>
              <Shot path={change.screenshot_path} label={`After: ${change.summary}`} />
            </div>
          )}
        </div>
      )}
    </li>
  );
}

function PageRow({ result, defaultOpen }: { result: PageCheckResult; defaultOpen: boolean }) {
  const [open, setOpen] = useState(defaultOpen);
  const expandable = result.changes.length > 0 || !!result.full_page_screenshot || !!result.error;
  return (
    <div className="rounded-xl border border-slate-800 bg-slate-950/40">
      <button
        type="button"
        disabled={!expandable}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full flex-wrap items-center gap-2 px-3 py-2.5 text-left text-xs disabled:cursor-default"
      >
        {expandable ? (
          open ? (
            <ChevronDown className="h-3.5 w-3.5 text-slate-400" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 text-slate-400" />
          )
        ) : (
          <span className="w-3.5" />
        )}
        <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium ring-1 ${STATUS_TONE[result.status]}`}>
          {result.status}
        </span>
        <span className="min-w-0 flex-1 truncate font-mono text-slate-200">{pathOf(result.page_url)}</span>
        {result.page_title && <span className="hidden truncate text-slate-500 md:inline">{result.page_title}</span>}
        {result.changed_aspects.length > 0 && (
          <span className="text-[11px] text-slate-400">{result.changed_aspects.join(" · ")}</span>
        )}
        {result.changes.length > 0 && (
          <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[11px] text-slate-300">
            {result.changes.length} change{result.changes.length === 1 ? "" : "s"}
          </span>
        )}
        {result.screenshots.length + (result.full_page_screenshot ? 1 : 0) > 0 && (
          <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[11px] text-slate-300">
            {result.screenshots.length + (result.full_page_screenshot ? 1 : 0)} screenshot
            {result.screenshots.length + (result.full_page_screenshot ? 1 : 0) === 1 ? "" : "s"}
          </span>
        )}
      </button>
      {open && expandable && (
        <div className="space-y-3 border-t border-slate-800 p-3">
          <a
            href={result.page_url}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 text-[11px] text-indigo-300 hover:text-indigo-200"
          >
            {result.page_url} <ExternalLink className="h-3 w-3" />
          </a>
          {result.error && (
            <p className="rounded-lg border border-rose-500/30 bg-rose-950/40 p-2 text-[11px] text-rose-200">
              {result.error}
            </p>
          )}
          {result.changes.length > 0 && (
            <ul className="space-y-2">
              {result.changes.map((chg, idx) => (
                <ChangeItem key={`${chg.change_type}-${idx}`} change={chg} />
              ))}
            </ul>
          )}
          {result.full_page_screenshot && (
            <div className="space-y-1">
              <div className="text-[11px] font-medium text-slate-400">
                {result.status === "baseline"
                  ? "Full page (first scan)"
                  : result.status === "added"
                    ? "Full page (new page)"
                    : "Full page (major change)"}
              </div>
              <Shot path={result.full_page_screenshot} label="Full page" />
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export default function SiteCheckView({ check }: { check: MonitorCheckRecord }) {
  const results = useMemo(
    () =>
      [...(check.page_results ?? [])].sort(
        (a, b) => STATUS_ORDER.indexOf(a.status) - STATUS_ORDER.indexOf(b.status)
      ),
    [check.page_results]
  );
  const counts = useMemo(() => {
    const c: Record<string, number> = {};
    for (const r of results) c[r.status] = (c[r.status] ?? 0) + 1;
    return c;
  }, [results]);
  const shotCount = results.reduce(
    (n, r) => n + r.screenshots.length + (r.full_page_screenshot ? 1 : 0),
    0
  );
  const [history, setHistory] = useState<MonitorPageVersionRecord[]>([]);
  const [historyError, setHistoryError] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    fetchMonitorPageHistory(check.target_id)
      .then((res) => {
        if (!cancelled) setHistory(res.versions);
      })
      .catch((err) => {
        if (!cancelled) setHistoryError(err instanceof Error ? err.message : "Failed to load history.");
      });
    return () => {
      cancelled = true;
    };
  }, [check.target_id, check.check_id]);

  return (
    <div className="space-y-4">
      <ol className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
        {PIPELINE_STEPS.map((step, idx) => (
          <li key={step.title} className="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
            <div className="text-[11px] text-slate-500">Step {idx + 1}</div>
            <div className="text-xs font-semibold text-white">{step.title}</div>
            <div className="text-[11px] text-slate-400">{step.detail}</div>
          </li>
        ))}
      </ol>

      <div className="grid gap-3 sm:grid-cols-3 lg:grid-cols-6">
        {[
          { label: "Pages crawled", value: check.pages_crawled ?? 0 },
          { label: "Changed", value: counts.changed ?? 0 },
          { label: "New pages", value: counts.added ?? 0 },
          { label: "Removed pages", value: counts.removed ?? 0 },
          { label: "Failed", value: counts.failed ?? 0 },
          { label: "Screenshots taken", value: shotCount },
        ].map((stat) => (
          <div key={stat.label} className="rounded-xl border border-slate-800 bg-slate-950/60 p-3">
            <div className="text-[11px] text-slate-400">{stat.label}</div>
            <div className="mt-1 text-lg font-semibold text-white">{stat.value}</div>
          </div>
        ))}
      </div>

      {check.error_details && (
        <div className="rounded-xl border border-rose-500/30 bg-rose-950/40 p-3 text-xs text-rose-200">
          <span className="font-semibold">Error details: </span>
          <span className="whitespace-pre-wrap">{check.error_details}</span>
        </div>
      )}

      {check.status === "baseline_saved" && (
        <p className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs text-slate-300">
          First scan saved for {check.pages_crawled ?? 0} pages: structure plus a full-page screenshot of
          each page. Later checks compare against it and only take screenshots when something changes.
        </p>
      )}

      <div className="space-y-2">
        <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
          Pages ({results.length})
        </h4>
        {results.length === 0 ? (
          <p className="text-xs text-slate-400">No pages were crawled on this check.</p>
        ) : (
          results.map((r) => (
            <PageRow
              key={`${r.status}-${r.page_url}`}
              result={r}
              defaultOpen={r.status === "changed" || r.status === "added"}
            />
          ))
        )}
      </div>

      <div className="space-y-2">
        <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
          Change history ({history.length} saved versions)
        </h4>
        {historyError ? (
          <p className="text-xs text-rose-300">{historyError}</p>
        ) : history.length === 0 ? (
          <p className="text-xs text-slate-400">No saved versions yet.</p>
        ) : (
          <div className="overflow-x-auto rounded-xl border border-slate-800">
            <table className="w-full min-w-[560px] text-left text-xs">
              <thead className="bg-slate-950/80 text-[11px] text-slate-400">
                <tr>
                  <th className="px-3 py-2 font-medium">Saved</th>
                  <th className="px-3 py-2 font-medium">Page</th>
                  <th className="px-3 py-2 font-medium">Version</th>
                  <th className="px-3 py-2 font-medium">Status</th>
                  <th className="px-3 py-2 font-medium">What changed</th>
                  <th className="px-3 py-2 font-medium">Full page</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800">
                {history.map((v) => (
                  <tr key={v.version_id} className="text-slate-300">
                    <td className="whitespace-nowrap px-3 py-2 text-slate-400">
                      {new Date(v.captured_at).toLocaleString()}
                    </td>
                    <td className="max-w-[240px] truncate px-3 py-2 font-mono" title={v.url}>
                      {pathOf(v.url)}
                    </td>
                    <td className="px-3 py-2">v{v.version_number}</td>
                    <td className="px-3 py-2">
                      <span className={`rounded-full px-2 py-0.5 text-[11px] ring-1 ${STATUS_TONE[v.status]}`}>
                        {v.status}
                      </span>
                    </td>
                    <td className="px-3 py-2 text-slate-400">
                      {v.changes.length > 0
                        ? `${v.changes.length} change${v.changes.length === 1 ? "" : "s"} · ${v.changed_aspects.join(", ")}`
                        : "—"}
                    </td>
                    <td className="px-3 py-2">
                      {v.full_page_screenshot || v.reference_screenshot ? (
                        <a
                          href={resolveMonitorFileUrl((v.full_page_screenshot || v.reference_screenshot) as string)}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex items-center gap-1 text-indigo-300 hover:text-indigo-200"
                        >
                          Open <ExternalLink className="h-3 w-3" />
                        </a>
                      ) : (
                        "—"
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
