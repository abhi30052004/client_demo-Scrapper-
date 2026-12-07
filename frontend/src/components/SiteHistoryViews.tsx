import { useEffect, useMemo, useState } from "react";
import type { MonitorPageVersionRecord } from "../types";
import { ChangeItem, STATUS_TONE, Shot, pathOf } from "./SiteCheckView";

interface PageGroup {
  url: string;
  title: string | null;
  versions: MonitorPageVersionRecord[]; // oldest first
}

function groupByPage(history: MonitorPageVersionRecord[]): PageGroup[] {
  const map = new Map<string, PageGroup>();
  for (const v of history) {
    const group = map.get(v.page_key) ?? { url: v.url, title: v.page_title, versions: [] };
    group.versions.push(v);
    if (v.page_title) group.title = v.page_title;
    map.set(v.page_key, group);
  }
  const groups = Array.from(map.values());
  for (const g of groups) g.versions.sort((a, b) => a.version_number - b.version_number);
  // Pages with the most recent activity first.
  groups.sort((a, b) =>
    (b.versions[b.versions.length - 1]?.captured_at ?? "").localeCompare(
      a.versions[a.versions.length - 1]?.captured_at ?? ""
    )
  );
  return groups;
}

function pageImage(v: MonitorPageVersionRecord): string | null {
  return v.full_page_screenshot || v.reference_screenshot || null;
}

function VersionLabel({ v }: { v: MonitorPageVersionRecord }) {
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5">
      <span className="font-medium text-white">v{v.version_number}</span>
      <span className={`rounded-full px-2 py-0.5 text-[11px] ring-1 ${STATUS_TONE[v.status]}`}>{v.status}</span>
      <span className="text-[11px] text-slate-500">{new Date(v.captured_at).toLocaleString()}</span>
    </span>
  );
}

function EmptyHistory() {
  return (
    <p className="py-8 text-center text-sm text-slate-400">
      No saved versions yet. Click <strong>Run Check</strong> to scan the site.
    </p>
  );
}

/** Versions tab for whole-site monitors: every page with its full version history. */
export function SiteVersionsView({ history }: { history: MonitorPageVersionRecord[] }) {
  const groups = useMemo(() => groupByPage(history), [history]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const selected =
    history.find((v) => v.version_id === selectedId) ??
    groups[0]?.versions[groups[0].versions.length - 1] ??
    null;

  if (history.length === 0) return <EmptyHistory />;

  return (
    <div className="grid gap-6 lg:grid-cols-12">
      <div className="space-y-3 lg:col-span-5">
        {groups.map((g) => (
          <div key={g.url} className="rounded-xl border border-slate-800 bg-slate-950/40 p-3">
            <div className="truncate font-mono text-xs text-slate-200" title={g.url}>
              {pathOf(g.url)}
            </div>
            {g.title && <div className="truncate text-[11px] text-slate-500">{g.title}</div>}
            <div className="mt-2 space-y-1">
              {[...g.versions].reverse().map((v) => (
                <button
                  key={v.version_id}
                  type="button"
                  onClick={() => setSelectedId(v.version_id)}
                  className={`flex w-full flex-wrap items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-left text-xs transition ${
                    selected?.version_id === v.version_id
                      ? "bg-indigo-600/20 ring-1 ring-indigo-500/50"
                      : "hover:bg-slate-800/60"
                  }`}
                >
                  <VersionLabel v={v} />
                  <span className="text-[11px] text-slate-400">
                    {v.changes.length > 0 ? `${v.changes.length} change${v.changes.length === 1 ? "" : "s"}` : "—"}
                  </span>
                </button>
              ))}
            </div>
          </div>
        ))}
      </div>

      <div className="space-y-3 lg:col-span-7">
        {selected && (
          <>
            <div className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs">
              <VersionLabel v={selected} />
              <a
                href={selected.url}
                target="_blank"
                rel="noreferrer"
                className="mt-1 block truncate text-[11px] text-indigo-300 hover:text-indigo-200"
              >
                {selected.url}
              </a>
              {selected.changed_aspects.length > 0 && (
                <div className="mt-1 text-[11px] text-slate-400">
                  Changed: {selected.changed_aspects.join(", ")}
                </div>
              )}
            </div>
            {selected.changes.length > 0 && (
              <ul className="space-y-2">
                {selected.changes.map((chg, idx) => (
                  <ChangeItem key={`${chg.change_type}-${idx}`} change={chg} />
                ))}
              </ul>
            )}
            {pageImage(selected) ? (
              <div className="space-y-1">
                <div className="text-[11px] font-medium text-slate-400">
                  {selected.status === "baseline" ? "Full page (first scan)" : "Full page at this version"}
                </div>
                <Shot path={pageImage(selected) as string} label={`v${selected.version_number} full page`} />
              </div>
            ) : (
              <p className="text-xs text-slate-500">No screenshot for this version.</p>
            )}
          </>
        )}
      </div>
    </div>
  );
}

/** Before/After tab for whole-site monitors: pick a page and two of its versions. */
export function SiteCompareView({ history }: { history: MonitorPageVersionRecord[] }) {
  const groups = useMemo(() => groupByPage(history), [history]);
  const [pageUrl, setPageUrl] = useState<string>("");
  const group = groups.find((g) => g.url === pageUrl) ?? groups[0] ?? null;
  const withImages = useMemo(() => (group ? group.versions.filter((v) => pageImage(v)) : []), [group]);
  const [beforeId, setBeforeId] = useState("");
  const [afterId, setAfterId] = useState("");

  // Default to the two most recent versions of the chosen page.
  useEffect(() => {
    const n = withImages.length;
    setAfterId(n ? withImages[n - 1].version_id : "");
    setBeforeId(n > 1 ? withImages[n - 2].version_id : n ? withImages[0].version_id : "");
  }, [withImages]);

  if (history.length === 0 || !group) return <EmptyHistory />;

  const before = withImages.find((v) => v.version_id === beforeId) ?? null;
  const after = withImages.find((v) => v.version_id === afterId) ?? null;
  const select = (value: string, onChange: (v: string) => void) => (
    <select
      value={value}
      onChange={(e) => onChange(e.target.value)}
      className="rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-xs text-white"
    >
      {withImages.map((v) => (
        <option key={v.version_id} value={v.version_id}>
          v{v.version_number} · {v.status} · {new Date(v.captured_at).toLocaleString()}
        </option>
      ))}
    </select>
  );

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end gap-3 text-xs">
        <label className="space-y-1">
          <div className="text-slate-400">Page</div>
          <select
            value={group.url}
            onChange={(e) => setPageUrl(e.target.value)}
            className="max-w-[320px] rounded-lg border border-slate-700 bg-slate-950 px-2 py-1.5 text-xs text-white"
          >
            {groups.map((g) => (
              <option key={g.url} value={g.url}>
                {pathOf(g.url)} ({g.versions.length} version{g.versions.length === 1 ? "" : "s"})
              </option>
            ))}
          </select>
        </label>
        {withImages.length > 0 && (
          <>
            <label className="space-y-1">
              <div className="text-rose-300">Before</div>
              {select(beforeId, setBeforeId)}
            </label>
            <label className="space-y-1">
              <div className="text-emerald-300">After</div>
              {select(afterId, setAfterId)}
            </label>
          </>
        )}
      </div>

      {withImages.length === 0 ? (
        <p className="text-xs text-slate-400">This page has no screenshots yet.</p>
      ) : (
        <>
          {withImages.length === 1 && (
            <p className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs text-slate-300">
              Only the first scan exists for this page. Run another check after the site changes to get a
              before/after comparison.
            </p>
          )}
          <div className="grid gap-4 lg:grid-cols-2">
            {[
              { label: "Before", tone: "text-rose-300", v: before },
              { label: "After", tone: "text-emerald-300", v: after },
            ].map(({ label, tone, v }) => (
              <div key={label} className="space-y-1">
                <div className={`text-[11px] font-medium ${tone}`}>
                  {label}
                  {v ? ` · v${v.version_number}` : ""}
                </div>
                {v && pageImage(v) ? (
                  <Shot path={pageImage(v) as string} label={`${label}: v${v.version_number}`} />
                ) : (
                  <p className="text-xs text-slate-500">No screenshot.</p>
                )}
              </div>
            ))}
          </div>

          {after && after.changes.length > 0 && after.version_id !== before?.version_id && (
            <div className="space-y-2">
              <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                Changes in v{after.version_number} ({after.changes.length})
              </h4>
              <ul className="space-y-2">
                {after.changes.map((chg, idx) => (
                  <ChangeItem key={`${chg.change_type}-${idx}`} change={chg} />
                ))}
              </ul>
            </div>
          )}
        </>
      )}
    </div>
  );
}
