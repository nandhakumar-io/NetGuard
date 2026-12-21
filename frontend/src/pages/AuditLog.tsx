import { useEffect, useState } from "react";
import { api } from "../lib/api";
import { AuditLogEntry, AuditLogSearchPage } from "../lib/types";

type Filters = {
  search: string;
  actor: string;
  action: string;
  result: string;
  device: string;
  start_at: string;
  end_at: string;
};

const EMPTY_FILTERS: Filters = {
  search: "",
  actor: "",
  action: "",
  result: "",
  device: "",
  start_at: "",
  end_at: "",
};

function toCsv(rows: AuditLogEntry[]): string {
  const header = ["Timestamp (ISO)", "Sequence", "User", "Action", "Device", "Result", "Details"];
  const escape = (v: string) => `"${v.replace(/"/g, '""')}"`;
  const lines = rows.map((row) =>
    [
      new Date(row.time).toISOString(),
      row.seq == null ? "" : String(row.seq),
      row.user,
      row.action,
      row.device || "",
      row.result,
      row.detail || "",
    ]
      .map(escape)
      .join(",")
  );
  return [header.join(","), ...lines].join("\n");
}

function formatError(error: unknown): string {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  return typeof detail === "string" ? detail : "Could not load audit events. Please try again.";
}

export default function AuditLog() {
  const [logs, setLogs] = useState<AuditLogEntry[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [filters, setFilters] = useState<Filters>(EMPTY_FILTERS);
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(50);
  const [refreshKey, setRefreshKey] = useState(0);
  const [selectedLog, setSelectedLog] = useState<AuditLogEntry | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    const timer = window.setTimeout(() => {
      const params: Record<string, string | number> = { limit: pageSize, offset: page * pageSize };
      for (const key of ["search", "actor", "action", "result", "device"] as const) {
        const value = filters[key].trim();
        if (value) params[key] = value;
      }
      if (filters.start_at) params.start_at = new Date(filters.start_at).toISOString();
      if (filters.end_at) params.end_at = new Date(filters.end_at).toISOString();

      api
        .get<AuditLogSearchPage>("/audit-logs/search", { params })
        .then((response) => {
          if (cancelled) return;
          setLogs(response.data.items);
          setTotal(response.data.total);
        })
        .catch((loadError: unknown) => {
          if (!cancelled) setError(formatError(loadError));
        })
        .finally(() => {
          if (!cancelled) setLoading(false);
        });
    }, 200);

    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [filters, page, pageSize, refreshKey]);

  const updateFilter = (key: keyof Filters, value: string) => {
    setFilters((current) => ({ ...current, [key]: value }));
    setPage(0);
  };

  const resultBadge = (result: string) => {
    const normalized = result.toLowerCase();
    if (normalized.includes("fail") || normalized.includes("reject")) return "bg-red-100 text-red-700";
    if (normalized.includes("success") || normalized.includes("approved") || normalized.includes("enabled")) {
      return "bg-green-100 text-green-700";
    }
    return "bg-slate-100 text-slate-600";
  };

  const exportCsv = () => {
    const blob = new Blob([toCsv(logs)], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `netguard-audit-log-${new Date().toISOString().slice(0, 10)}.csv`;
    anchor.click();
    URL.revokeObjectURL(url);
  };

  const firstResult = total === 0 ? 0 : page * pageSize + 1;
  const lastResult = Math.min((page + 1) * pageSize, total);

  return (
    <div>
      <div className="flex items-start justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-2xl font-bold text-navy">Audit Trail</h1>
          <p className="text-sm text-slate-500 mt-1">
            Search and inspect platform events, with exact timestamps and recorded event details.
          </p>
        </div>
        <div className="flex gap-2">
          <button
            onClick={() => setRefreshKey((key) => key + 1)}
            className="bg-white border border-slate-300 text-navy rounded-lg px-3 py-2 text-sm font-semibold hover:bg-slate-50"
          >
            ↻ Refresh
          </button>
          <button
            onClick={exportCsv}
            disabled={!logs.length || loading}
            className="bg-white border border-slate-300 text-navy rounded-lg px-4 py-2 text-sm font-semibold hover:bg-slate-50 disabled:opacity-50"
          >
            Export page CSV
          </button>
        </div>
      </div>

      <div className="mt-5 mb-4 rounded-xl border border-slate-200 bg-white p-4">
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          <label className="text-xs font-semibold text-slate-500">
            Search all fields
            <input
              className="mt-1 block w-full border border-slate-300 rounded-lg px-3 py-2 text-sm font-normal text-slate-800"
              placeholder="User, action, device, details…"
              value={filters.search}
              onChange={(event) => updateFilter("search", event.target.value)}
            />
          </label>
          <label className="text-xs font-semibold text-slate-500">
            Actor
            <input
              className="mt-1 block w-full border border-slate-300 rounded-lg px-3 py-2 text-sm font-normal text-slate-800"
              placeholder="User or system"
              value={filters.actor}
              onChange={(event) => updateFilter("actor", event.target.value)}
            />
          </label>
          <label className="text-xs font-semibold text-slate-500">
            Action
            <input
              className="mt-1 block w-full border border-slate-300 rounded-lg px-3 py-2 text-sm font-normal text-slate-800"
              placeholder="Event type"
              value={filters.action}
              onChange={(event) => updateFilter("action", event.target.value)}
            />
          </label>
          <label className="text-xs font-semibold text-slate-500">
            Result
            <input
              className="mt-1 block w-full border border-slate-300 rounded-lg px-3 py-2 text-sm font-normal text-slate-800"
              placeholder="Success, failed…"
              value={filters.result}
              onChange={(event) => updateFilter("result", event.target.value)}
            />
          </label>
          <label className="text-xs font-semibold text-slate-500">
            Device
            <input
              className="mt-1 block w-full border border-slate-300 rounded-lg px-3 py-2 text-sm font-normal text-slate-800"
              placeholder="Hostname"
              value={filters.device}
              onChange={(event) => updateFilter("device", event.target.value)}
            />
          </label>
          <label className="text-xs font-semibold text-slate-500">
            From
            <input
              type="datetime-local"
              className="mt-1 block w-full border border-slate-300 rounded-lg px-3 py-2 text-sm font-normal text-slate-800"
              value={filters.start_at}
              onChange={(event) => updateFilter("start_at", event.target.value)}
            />
          </label>
          <label className="text-xs font-semibold text-slate-500">
            To
            <input
              type="datetime-local"
              className="mt-1 block w-full border border-slate-300 rounded-lg px-3 py-2 text-sm font-normal text-slate-800"
              value={filters.end_at}
              onChange={(event) => updateFilter("end_at", event.target.value)}
            />
          </label>
          <div className="flex items-end">
            <button
              onClick={() => {
                setFilters(EMPTY_FILTERS);
                setPage(0);
              }}
              className="text-sm font-semibold text-brandblue hover:text-navy px-2 py-2"
            >
              Clear filters
            </button>
          </div>
        </div>
      </div>

      <div className="bg-white border border-slate-200 rounded-xl overflow-x-auto">
        <table className="w-full text-sm min-w-[850px]">
          <thead className="bg-navy text-white">
            <tr>
              <th className="text-left px-4 py-3 font-semibold">Timestamp</th>
              <th className="text-left px-4 py-3 font-semibold">Actor</th>
              <th className="text-left px-4 py-3 font-semibold">Action</th>
              <th className="text-left px-4 py-3 font-semibold">Device</th>
              <th className="text-left px-4 py-3 font-semibold">Result</th>
              <th className="text-left px-4 py-3 font-semibold">Details</th>
            </tr>
          </thead>
          <tbody>
            {loading && (
              <tr><td colSpan={6} className="text-center text-slate-400 py-8">Loading audit events…</td></tr>
            )}
            {!loading && error && (
              <tr><td colSpan={6} className="text-center text-red-600 py-8">{error}</td></tr>
            )}
            {!loading && !error && logs.length === 0 && (
              <tr>
                <td colSpan={6} className="text-center text-slate-400 py-8">
                  {total === 0 ? "No audit events match these filters." : "No events on this page."}
                </td>
              </tr>
            )}
            {!loading && !error && logs.map((log, index) => (
              <tr key={log.id} className={index % 2 ? "bg-slate-50" : "bg-white"}>
                <td className="px-4 py-3 text-slate-600 whitespace-nowrap">
                  <time dateTime={log.time} title={new Date(log.time).toISOString()}>
                    {new Date(log.time).toLocaleString()}
                  </time>
                </td>
                <td className="px-4 py-3 font-medium text-navy">{log.user}</td>
                <td className="px-4 py-3 text-slate-600">{log.action}</td>
                <td className="px-4 py-3 text-slate-600">{log.device || "—"}</td>
                <td className="px-4 py-3">
                  <span className={`px-2 py-1 rounded-full text-xs font-medium ${resultBadge(log.result)}`}>
                    {log.result}
                  </span>
                </td>
                <td className="px-4 py-3">
                  <button
                    onClick={() => setSelectedLog(log)}
                    className="text-brandblue font-semibold hover:underline"
                  >
                    View event
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="mt-3 flex flex-wrap items-center justify-between gap-3 text-xs text-slate-500">
        <span>
          {loading ? "Updating results…" : `Showing ${firstResult}–${lastResult} of ${total} events`}
        </span>
        <div className="flex items-center gap-2">
          <label>
            Rows
            <select
              className="ml-1 border border-slate-300 rounded-md px-2 py-1 bg-white"
              value={pageSize}
              onChange={(event) => {
                setPageSize(Number(event.target.value));
                setPage(0);
              }}
            >
              {[25, 50, 100].map((size) => <option key={size} value={size}>{size}</option>)}
            </select>
          </label>
          <button
            onClick={() => setPage((current) => Math.max(0, current - 1))}
            disabled={page === 0 || loading}
            className="border border-slate-300 rounded-md px-3 py-1.5 disabled:opacity-40"
          >
            Previous
          </button>
          <span>Page {page + 1} of {Math.max(1, Math.ceil(total / pageSize))}</span>
          <button
            onClick={() => setPage((current) => current + 1)}
            disabled={loading || (page + 1) * pageSize >= total}
            className="border border-slate-300 rounded-md px-3 py-1.5 disabled:opacity-40"
          >
            Next
          </button>
        </div>
      </div>

      {selectedLog && (
        <div className="fixed inset-0 z-50 bg-slate-950/60 flex items-center justify-center p-4" role="presentation">
          <section
            role="dialog"
            aria-modal="true"
            aria-labelledby="audit-event-title"
            className="w-full max-w-2xl rounded-2xl bg-white shadow-2xl"
          >
            <div className="flex items-start justify-between gap-4 border-b border-slate-200 px-6 py-4">
              <div>
                <h2 id="audit-event-title" className="text-lg font-bold text-navy">Audit event</h2>
                <p className="text-xs text-slate-500 mt-1">Sequence {selectedLog.seq ?? "not assigned"}</p>
              </div>
              <button onClick={() => setSelectedLog(null)} className="text-slate-400 hover:text-navy" aria-label="Close event details">
                ✕
              </button>
            </div>
            <dl className="grid grid-cols-1 sm:grid-cols-2 gap-4 px-6 py-5 text-sm">
              <div><dt className="text-xs font-semibold uppercase text-slate-400">Timestamp (local)</dt><dd className="mt-1 text-navy">{new Date(selectedLog.time).toLocaleString()}</dd></div>
              <div><dt className="text-xs font-semibold uppercase text-slate-400">Timestamp (UTC)</dt><dd className="mt-1 text-navy break-all">{new Date(selectedLog.time).toISOString()}</dd></div>
              <div><dt className="text-xs font-semibold uppercase text-slate-400">Actor</dt><dd className="mt-1 text-navy">{selectedLog.user}</dd></div>
              <div><dt className="text-xs font-semibold uppercase text-slate-400">Action</dt><dd className="mt-1 text-navy">{selectedLog.action}</dd></div>
              <div><dt className="text-xs font-semibold uppercase text-slate-400">Device</dt><dd className="mt-1 text-navy">{selectedLog.device || "—"}</dd></div>
              <div><dt className="text-xs font-semibold uppercase text-slate-400">Result</dt><dd className="mt-1 text-navy">{selectedLog.result}</dd></div>
              <div className="sm:col-span-2">
                <dt className="text-xs font-semibold uppercase text-slate-400">Recorded details</dt>
                <dd className="mt-1 whitespace-pre-wrap break-words rounded-lg bg-slate-50 p-3 text-slate-700">
                  {selectedLog.detail || "No additional details were recorded."}
                </dd>
              </div>
            </dl>
            <div className="flex justify-end border-t border-slate-200 px-6 py-3">
              <button onClick={() => setSelectedLog(null)} className="rounded-lg bg-navy px-4 py-2 text-sm font-semibold text-white">
                Close
              </button>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
