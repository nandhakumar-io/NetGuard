import { useCallback, useEffect, useRef, useState } from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { api } from "../lib/api";
import { useFocusTrap } from "../hooks/useFocusTrap";
import { GnmiInterfacePollingStatus, InterfaceTraffic } from "../lib/types";

const RANGES = [
  { label: "1h", hours: 1 },
  { label: "6h", hours: 6 },
  { label: "24h", hours: 24 },
  { label: "7d", hours: 168 },
] as const;

const REFRESH_MS = 30_000;
// Short windows are watched live (gNMI devices stream sub-minute samples).
const LIVE_REFRESH_MS = 10_000;
const POLLING_STATUS_REFRESH_MS = 15_000;
const STALE_AFTER_MS = 10 * 60 * 1000;
const IN_COLOR = "#0891b2";
const OUT_COLOR = "#7c3aed";

export function formatBitrate(bps: number | null | undefined): string {
  if (bps === null || bps === undefined) return "—";
  if (bps >= 1e9) return `${(bps / 1e9).toFixed(2)} Gbps`;
  if (bps >= 1e6) return `${(bps / 1e6).toFixed(2)} Mbps`;
  if (bps >= 1e3) return `${(bps / 1e3).toFixed(1)} Kbps`;
  return `${Math.round(bps)} bps`;
}

function formatBytes(n: number | null | undefined): string {
  if (n === null || n === undefined) return "—";
  if (n >= 1e12) return `${(n / 1e12).toFixed(2)} TB`;
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)} GB`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)} MB`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)} KB`;
  return `${n} B`;
}

function formatPct(p: number | null | undefined): string {
  return p === null || p === undefined ? "—" : `${p.toFixed(p < 10 ? 2 : 1)}%`;
}

function utilColor(p: number | null | undefined): string {
  if (p === null || p === undefined) return "bg-slate-300 dark:bg-slate-600";
  if (p >= 80) return "bg-riskcrit";
  if (p >= 50) return "bg-riskmed";
  return "bg-risklow";
}

function UtilBar({ label, pct, bps, color }: { label: string; pct: number | null | undefined; bps: number | null | undefined; color: string }) {
  return (
    <div>
      <div className="flex items-baseline justify-between mb-1">
        <span className="text-[11px] font-bold uppercase tracking-wide" style={{ color }}>
          {label}
        </span>
        <span className="text-sm font-bold text-navy dark:text-white">
          {formatBitrate(bps)} <span className="text-xs font-semibold text-slate-400">· {formatPct(pct)}</span>
        </span>
      </div>
      <div className="h-2.5 w-full rounded-full bg-slate-100 dark:bg-slate-700 overflow-hidden">
        <div
          className={`h-full rounded-full transition-all ${utilColor(pct)}`}
          style={{ width: `${Math.max(0, Math.min(100, pct ?? 0))}%` }}
        />
      </div>
    </div>
  );
}

function Stat({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="bg-slate-50 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-lg px-3 py-2">
      <p className="text-[10px] font-bold uppercase text-slate-400 tracking-wide">{label}</p>
      <p className="text-sm font-bold text-navy dark:text-white mt-0.5">{value}</p>
      {sub && <p className="text-[10px] text-slate-400 mt-0.5">{sub}</p>}
    </div>
  );
}

interface Props {
  deviceId: string;
  hostname: string;
  ifDescr: string;
  onClose: () => void;
}

/**
 * Per-interface traffic detail: current Rx/Tx rate and utilization, a
 * rate/utilization time series, and avg / peak / 95th-percentile / bytes
 * transferred for the chosen window. Opened by clicking an interface in
 * the device Interfaces tab or the topology interface list.
 */
export default function InterfaceTrafficPanel({ deviceId, hostname, ifDescr, onClose }: Props) {
  const [hours, setHours] = useState<number>(24);
  const [data, setData] = useState<InterfaceTraffic | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [view, setView] = useState<"rate" | "util">("rate");
  const [pollingStatus, setPollingStatus] = useState<GnmiInterfacePollingStatus | null>(null);
  const [pollingStatusLoading, setPollingStatusLoading] = useState(true);
  const [pollingBusy, setPollingBusy] = useState(false);
  const [pollingError, setPollingError] = useState<string | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);
  const requestSeq = useRef(0);
  const pollingStatusSeq = useRef(0);

  useFocusTrap(containerRef, true, onClose);

  const load = useCallback(
    (silent = false) => {
      // Guard against an older, slower response overwriting a newer one
      // (range switched or interface changed mid-flight).
      const seq = ++requestSeq.current;
      if (!silent) setLoading(true);
      api
        .get<InterfaceTraffic>(`/devices/${deviceId}/interfaces/traffic`, {
          params: { if_descr: ifDescr, hours, limit: 300 },
        })
        .then((res) => {
          if (seq !== requestSeq.current) return;
          setData(res.data);
          setError(null);
        })
        .catch((err: any) => {
          if (seq !== requestSeq.current) return;
          setError(err?.response?.data?.detail || "Failed to load interface traffic.");
        })
        .finally(() => {
          if (seq === requestSeq.current) setLoading(false);
        });
    },
    [deviceId, ifDescr, hours]
  );

  const loadPollingStatus = useCallback(() => {
    const seq = ++pollingStatusSeq.current;
    api
      .get<GnmiInterfacePollingStatus>(`/gnmi/devices/${deviceId}/interface-polling`, {
        params: { if_descr: ifDescr },
      })
      .then((res) => {
        if (seq !== pollingStatusSeq.current) return;
        setPollingStatus(res.data);
        setPollingError(null);
      })
      .catch((err: any) => {
        if (seq !== pollingStatusSeq.current) return;
        setPollingError(err?.response?.data?.detail || "Failed to load gNMI polling status.");
      })
      .finally(() => {
        if (seq === pollingStatusSeq.current) setPollingStatusLoading(false);
      });
  }, [deviceId, ifDescr]);

  const startPolling = useCallback(() => {
    pollingStatusSeq.current += 1;
    setPollingBusy(true);
    setPollingError(null);
    api
      .post<GnmiInterfacePollingStatus>(`/gnmi/devices/${deviceId}/interface-polling`, {
        if_descr: ifDescr,
      })
      .then((res) => {
        pollingStatusSeq.current += 1;
        setPollingStatus(res.data);
        load(true);
      })
      .catch((err: any) => {
        setPollingError(err?.response?.data?.detail || "Failed to start temporary gNMI polling.");
      })
      .finally(() => setPollingBusy(false));
  }, [deviceId, ifDescr, load]);

  const stopPolling = useCallback(() => {
    pollingStatusSeq.current += 1;
    setPollingBusy(true);
    setPollingError(null);
    api
      .delete<GnmiInterfacePollingStatus>(`/gnmi/devices/${deviceId}/interface-polling`, {
        params: { if_descr: ifDescr },
      })
      .then((res) => {
        pollingStatusSeq.current += 1;
        setPollingStatus(res.data);
      })
      .catch((err: any) => {
        setPollingError(err?.response?.data?.detail || "Failed to stop temporary gNMI polling.");
      })
      .finally(() => setPollingBusy(false));
  }, [deviceId, ifDescr]);

  useEffect(() => {
    setData(null);
    load();
  }, [load]);

  useEffect(() => {
    setPollingStatusLoading(true);
    loadPollingStatus();
    const timer = window.setInterval(loadPollingStatus, POLLING_STATUS_REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [loadPollingStatus]);

  useEffect(() => {
    if (!autoRefresh) return;
    const timer = window.setInterval(() => load(true), hours <= 1 ? LIVE_REFRESH_MS : REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [autoRefresh, load, hours]);

  const cur = data?.current ?? null;
  const stats = data?.stats;
  const lastPolled = cur?.polled_at ? new Date(cur.polled_at) : null;
  const stale = lastPolled ? Date.now() - lastPolled.getTime() > STALE_AFTER_MS : false;
  const speed = data?.speed_bps ?? cur?.speed_bps ?? null;
  const hasDirectional = cur?.in_bps != null || cur?.out_bps != null;

  const chartData = (data?.points ?? []).map((p) => ({
    t: new Date(p.ts).getTime(),
    in: view === "rate" ? p.in_bps : p.in_utilization_pct,
    out: view === "rate" ? p.out_bps : p.out_utilization_pct,
  }));

  const tickFormat = (t: number) => {
    const d = new Date(t);
    return hours > 24
      ? d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
      : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        ref={containerRef}
        role="dialog"
        aria-modal="true"
        aria-label={`Traffic for ${ifDescr}`}
        className="bg-white dark:bg-slate-900 rounded-xl shadow-2xl w-full max-w-4xl max-h-[92vh] overflow-y-auto border border-slate-200 dark:border-slate-700"
      >
        <div className="flex items-start justify-between gap-4 px-5 py-4 border-b border-slate-200 dark:border-slate-700 sticky top-0 bg-white dark:bg-slate-900 z-10">
          <div className="min-w-0">
            <h3 className="text-base font-bold text-navy dark:text-white truncate">
              {ifDescr} <span className="text-slate-400 font-semibold">· {hostname}</span>
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              Link speed {speed ? formatBitrate(speed) : "unknown"}
              {lastPolled && (
                <>
                  {" · "}last sample {lastPolled.toLocaleString()}
                  {stale && (
                    <span className="ml-2 px-1.5 py-0.5 rounded-full text-[10px] font-bold uppercase bg-amber-50 text-amber-700 border border-amber-200">
                      Stale
                    </span>
                  )}
                </>
              )}
            </p>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <label className="flex items-center gap-1.5 text-[11px] text-slate-500 dark:text-slate-400 cursor-pointer select-none">
              <input type="checkbox" checked={autoRefresh} onChange={(e) => setAutoRefresh(e.target.checked)} />
              Auto-refresh
            </label>
            <button
              onClick={() => load()}
              disabled={loading}
              className="text-[10px] font-bold uppercase text-slate-500 dark:text-slate-400 hover:text-brandblue border border-slate-300 dark:border-slate-600 rounded-md px-2 py-1 disabled:opacity-50"
            >
              {loading ? "Loading…" : "Refresh"}
            </button>
            <button
              onClick={onClose}
              aria-label="Close"
              className="text-slate-400 hover:text-slate-700 dark:hover:text-white text-xl leading-none px-1"
            >
              ×
            </button>
          </div>
        </div>

        <div className="p-5 flex flex-col gap-5">
          {error && <p className="text-xs text-riskcrit">{error}</p>}

          <section className="rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-4 py-3">
            <div className="flex items-start justify-between gap-4 flex-wrap">
              <div>
                <h4 className="text-xs font-bold text-navy dark:text-white">
                  Temporary gNMI bandwidth sampling
                </h4>
                <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-1">
                  Samples this interface’s bandwidth and utilization every 30 seconds for 10 minutes.
                  Other interfaces and telemetry remain on their normal schedule.
                </p>
                {pollingStatusLoading && (
                  <p className="text-[11px] text-slate-400 mt-1">Checking gNMI status…</p>
                )}
                {!pollingStatusLoading && pollingStatus && !pollingStatus.supports_gnmi && (
                  <p className="text-[11px] text-amber-700 dark:text-amber-300 mt-1">
                    gNMI is not enabled for this device.
                  </p>
                )}
                {!pollingStatusLoading && pollingStatus?.supports_gnmi && !pollingStatus.subscribed && (
                  <p className="text-[11px] text-amber-700 dark:text-amber-300 mt-1">
                    No active gNMI stream is available for this device.
                  </p>
                )}
                {pollingStatus?.active && (
                  <p className="text-[11px] text-emerald-700 dark:text-emerald-300 mt-1">
                    {pollingStatus.subscribed
                      ? `Temporary sampling override is set until ${pollingStatus.expires_at ? new Date(pollingStatus.expires_at).toLocaleTimeString() : "expiry"}.`
                      : "Temporary sampling is configured but the gNMI stream is not currently connected."}
                  </p>
                )}
              </div>
              <div className="shrink-0">
                {!pollingStatusLoading && pollingStatus?.active ? (
                  <button
                    onClick={stopPolling}
                    disabled={pollingBusy}
                    className="rounded-md border border-slate-300 dark:border-slate-600 px-3 py-1.5 text-[11px] font-bold text-slate-600 dark:text-slate-200 hover:bg-white dark:hover:bg-slate-700 disabled:opacity-50"
                  >
                    {pollingBusy ? "Stopping…" : "Stop sampling"}
                  </button>
                ) : (
                  <button
                    onClick={startPolling}
                    disabled={
                      pollingBusy ||
                      pollingStatusLoading ||
                      !pollingStatus?.supports_gnmi ||
                      !pollingStatus.subscribed
                    }
                    className="rounded-md bg-brandblue px-3 py-1.5 text-[11px] font-bold text-white hover:opacity-90 disabled:opacity-50"
                  >
                    {pollingBusy ? "Starting…" : "Sample for 10 minutes"}
                  </button>
                )}
              </div>
            </div>
            {pollingError && <p className="text-[11px] text-riskcrit mt-2">{pollingError}</p>}
          </section>

          {!data && loading && <p className="text-xs text-slate-400">Loading traffic…</p>}

          {data && (
            <>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 bg-slate-50 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-lg p-4">
                <UtilBar label="Inbound (Rx)" pct={cur?.in_utilization_pct} bps={cur?.in_bps} color={IN_COLOR} />
                <UtilBar label="Outbound (Tx)" pct={cur?.out_utilization_pct} bps={cur?.out_bps} color={OUT_COLOR} />
                {!hasDirectional && (
                  <p className="sm:col-span-2 text-[11px] text-slate-400">
                    {cur
                      ? "Rx/Tx rates need two consecutive polls with per-direction counters — they will appear after the next poll."
                      : "No samples recorded for this interface yet — it is either down, not SNMP-polled, or hasn't completed a poll."}
                  </p>
                )}
              </div>

              <div className="flex items-center justify-between flex-wrap gap-2">
                <div className="inline-flex rounded-md border border-slate-300 dark:border-slate-600 overflow-hidden">
                  {RANGES.map((r) => (
                    <button
                      key={r.hours}
                      onClick={() => setHours(r.hours)}
                      className={`px-3 py-1 text-xs font-bold ${
                        hours === r.hours
                          ? "bg-brandblue text-white"
                          : "bg-white dark:bg-slate-800 text-slate-500 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-700"
                      }`}
                    >
                      {r.label}
                    </button>
                  ))}
                </div>
                <div className="inline-flex rounded-md border border-slate-300 dark:border-slate-600 overflow-hidden">
                  {(["rate", "util"] as const).map((v) => (
                    <button
                      key={v}
                      onClick={() => setView(v)}
                      className={`px-3 py-1 text-xs font-bold ${
                        view === v
                          ? "bg-brandblue text-white"
                          : "bg-white dark:bg-slate-800 text-slate-500 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-700"
                      }`}
                    >
                      {v === "rate" ? "Bandwidth" : "Utilization %"}
                    </button>
                  ))}
                </div>
              </div>

              {chartData.length < 2 ? (
                <p className="text-xs text-slate-400 italic py-10 text-center border border-dashed border-slate-200 dark:border-slate-700 rounded-lg">
                  Not enough per-direction samples in this window to draw a chart yet.
                </p>
              ) : (
                <div className="h-64 w-full">
                  <ResponsiveContainer width="100%" height="100%">
                    <AreaChart data={chartData} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
                      <defs>
                        <linearGradient id="ifInGrad" x1="0" y1="0" x2="0" y2="1">
                          <stop offset="5%" stopColor={IN_COLOR} stopOpacity={0.35} />
                          <stop offset="95%" stopColor={IN_COLOR} stopOpacity={0} />
                        </linearGradient>
                        <linearGradient id="ifOutGrad" x1="0" y1="0" x2="0" y2="1">
                          <stop offset="5%" stopColor={OUT_COLOR} stopOpacity={0.35} />
                          <stop offset="95%" stopColor={OUT_COLOR} stopOpacity={0} />
                        </linearGradient>
                      </defs>
                      <CartesianGrid strokeDasharray="3 3" stroke="#94a3b8" strokeOpacity={0.25} />
                      <XAxis
                        dataKey="t"
                        type="number"
                        scale="time"
                        domain={["dataMin", "dataMax"]}
                        tickFormatter={tickFormat}
                        tick={{ fontSize: 11 }}
                      />
                      <YAxis
                        tickFormatter={(v: number) => (view === "rate" ? formatBitrate(v) : `${v}%`)}
                        tick={{ fontSize: 11 }}
                        width={76}
                        domain={view === "util" ? [0, (max: number) => Math.max(5, Math.ceil(max * 1.2))] : [0, "auto"]}
                      />
                      <Tooltip
                        labelFormatter={(t: number) => new Date(t).toLocaleString()}
                        formatter={(v: unknown) =>
                          typeof v !== "number" ? "—" : view === "rate" ? formatBitrate(v) : formatPct(v)
                        }
                      />
                      <Legend />
                      <Area
                        type="monotone"
                        dataKey="in"
                        name="Inbound"
                        stroke={IN_COLOR}
                        fill="url(#ifInGrad)"
                        strokeWidth={2}
                        connectNulls
                        isAnimationActive={false}
                      />
                      <Area
                        type="monotone"
                        dataKey="out"
                        name="Outbound"
                        stroke={OUT_COLOR}
                        fill="url(#ifOutGrad)"
                        strokeWidth={2}
                        connectNulls
                        isAnimationActive={false}
                      />
                    </AreaChart>
                  </ResponsiveContainer>
                </div>
              )}

              {stats && (
                <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                  <Stat label="Avg In / Out" value={`${formatBitrate(stats.avg_in_bps)} / ${formatBitrate(stats.avg_out_bps)}`} />
                  <Stat label="Peak In / Out" value={`${formatBitrate(stats.peak_in_bps)} / ${formatBitrate(stats.peak_out_bps)}`} />
                  <Stat label="95th pct In / Out" value={`${formatBitrate(stats.p95_in_bps)} / ${formatBitrate(stats.p95_out_bps)}`} />
                  <Stat
                    label="Utilization"
                    value={`avg ${formatPct(stats.avg_utilization_pct)}`}
                    sub={`peak ${formatPct(stats.peak_utilization_pct)}`}
                  />
                  <Stat label="Transferred In" value={formatBytes(stats.total_in_bytes)} />
                  <Stat label="Transferred Out" value={formatBytes(stats.total_out_bytes)} />
                  <Stat label="Errors (window)" value={stats.total_errors === null ? "—" : String(stats.total_errors)} />
                  <Stat label="Discards (window)" value={stats.total_discards == null ? "—" : String(stats.total_discards)} />
                  <Stat label="Samples" value={String(stats.samples)} sub={`~${Math.round(data.step_seconds / 60)} min resolution`} />
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}