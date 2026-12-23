import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../lib/api";
import { Alert, AlertSeverity, DashboardSummary, OnCallSchedule, SyslogSummary, TopologyResponse } from "../lib/types";

// Fullscreen, kiosk-style rollup for a wall monitor in the NOC -- the
// desktop counterpart to pages/MobileNOC.tsx (also routed outside
// <Layout>, see App.tsx). Sized to read cleanly from across a room.
const ROTATE_MS = 12_000;
const POLL_MS = 20_000;
const CLOCK_MS = 1_000;
const STALE_AFTER_MS = POLL_MS * 3;
const DAILY_RELOAD_HOUR = 4;

type Panel = "alerts" | "topology" | "fleet" | "ops";
const PANELS: { id: Panel; label: string }[] = [
  { id: "alerts", label: "Active Alerts" },
  { id: "topology", label: "Device Status" },
  { id: "fleet", label: "Fleet & Uplinks" },
  { id: "ops", label: "Ops Activity" },
];

interface Incident {
  id: string;
  title: string;
  severity: string;
  status: string;
  alert_ids: string[];
  detected_at: string | null;
  created_at: string;
  tenant_name?: string | null;
}

const SEVERITY_DOT: Record<AlertSeverity, string> = {
  critical: "bg-red-500",
  warning: "bg-amber-400",
  info: "bg-sky-400",
};

const SEVERITY_ROW: Record<AlertSeverity, string> = {
  critical: "border-red-200 border-l-red-500 bg-red-50/90 dark:border-red-500/30 dark:border-l-red-500 dark:bg-red-950/30",
  warning: "border-amber-200 border-l-amber-400 bg-amber-50/80 dark:border-amber-400/25 dark:border-l-amber-400 dark:bg-amber-950/20",
  info: "border-sky-200 border-l-sky-400 bg-sky-50/80 dark:border-sky-400/25 dark:border-l-sky-400 dark:bg-sky-950/15",
};

const SEVERITY_BADGE: Record<AlertSeverity, string> = {
  critical: "bg-red-100 text-red-700 border-red-300 dark:bg-red-500/20 dark:text-red-300 dark:border-red-500/40",
  warning: "bg-amber-100 text-amber-800 border-amber-300 dark:bg-amber-500/20 dark:text-amber-300 dark:border-amber-500/40",
  info: "bg-sky-100 text-sky-700 border-sky-300 dark:bg-sky-500/20 dark:text-sky-300 dark:border-sky-500/40",
};

const HEALTH_DOT: Record<string, string> = {
  green: "bg-emerald-500",
  yellow: "bg-amber-400",
  red: "bg-red-500",
  gray: "bg-slate-400",
};

const STATUS_DOT: Record<string, string> = {
  online: "bg-emerald-500",
  degraded: "bg-amber-400",
  offline: "bg-red-500",
  unknown: "bg-slate-400",
};

const INCIDENT_SEVERITY_BADGE: Record<string, string> = {
  critical: "bg-red-50 text-red-700 border-red-300 dark:bg-red-500/20 dark:text-red-300 dark:border-red-500/40",
  major: "bg-amber-50 text-amber-700 border-amber-300 dark:bg-amber-500/20 dark:text-amber-300 dark:border-amber-500/40",
  minor: "bg-slate-100 text-slate-600 border-slate-300 dark:bg-slate-500/20 dark:text-slate-300 dark:border-slate-500/40",
};

const OPEN_INCIDENT_STATUSES = new Set(["open", "mitigated", "postmortem_due"]);

function timeAgo(iso: string | null): string {
  if (!iso) return "—";
  const s = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h`;
  return `${Math.floor(h / 24)}d`;
}

function formatBps(bps: number | null | undefined): string {
  if (bps === null || bps === undefined) return "—";
  if (bps >= 1_000_000_000) return `${(bps / 1_000_000_000).toFixed(1)}Gbps`;
  if (bps >= 1_000_000) return `${(bps / 1_000_000).toFixed(1)}Mbps`;
  if (bps >= 1_000) return `${(bps / 1_000).toFixed(0)}Kbps`;
  return `${bps}bps`;
}

function healthTone(score: number | undefined): string {
  if (score === undefined) return "text-navy dark:text-white";
  if (score >= 90) return "text-emerald-600 dark:text-emerald-400";
  if (score >= 70) return "text-amber-600 dark:text-amber-400";
  return "text-red-600 dark:text-red-400";
}

function StatTile({
  label,
  value,
  tone,
  accent,
  isText = false,
}: {
  label: string;
  value: string | number;
  tone?: string;
  accent?: "critical" | "warning" | "ok";
  isText?: boolean;
}) {
  const accentBar =
    accent === "critical"
      ? "bg-red-500"
      : accent === "warning"
      ? "bg-amber-400"
      : accent === "ok"
      ? "bg-emerald-500"
      : "bg-slate-200 dark:bg-slate-700";

  const surfaceTint =
    accent === "critical"
      ? "bg-red-50/40 border-red-200 dark:bg-red-950/20 dark:border-red-500/30"
      : accent === "warning"
      ? "bg-amber-50/30 border-amber-200/80 dark:bg-amber-950/15 dark:border-amber-500/25"
      : "bg-white dark:bg-slate-900/60 border-slate-200 dark:border-slate-800";

  const valStr = String(value);
  const compactText = isText || valStr.length > 7;

  return (
    <div
      title={`${label}: ${valStr}`}
      className={`relative min-w-0 rounded-xl border shadow-sm overflow-hidden transition-colors ${surfaceTint}`}
    >
      <span className={`absolute inset-x-0 top-0 h-1 ${accentBar}`} />
      <div className="px-3 py-2.5 pt-3 flex flex-col justify-between h-full">
        <div
          className={`font-black leading-tight truncate ${
            compactText ? "text-base sm:text-lg tracking-tight" : "text-2xl tabular-nums"
          } ${tone || "text-navy dark:text-white"}`}
        >
          {valStr}
        </div>
        <div className="text-[10px] uppercase tracking-wider text-slate-500 dark:text-slate-400 font-bold mt-1 truncate">
          {label}
        </div>
      </div>
    </div>
  );
}

function Sparkline({
  data,
  width = 68,
  height = 22,
  color = "#2563eb",
  fill = true,
}: {
  data: number[];
  width?: number;
  height?: number;
  color?: string;
  fill?: boolean;
}) {
  const clean = (data || []).filter((v) => typeof v === "number" && !Number.isNaN(v));
  if (clean.length < 2) {
    return <div style={{ width, height }} className="shrink-0" />;
  }
  const min = Math.min(...clean);
  const max = Math.max(...clean);
  const span = max - min || 1;
  const stepX = width / (clean.length - 1);
  const points = clean.map((v, i) => {
    const x = i * stepX;
    const y = height - ((v - min) / span) * (height - 3) - 1.5;
    return [x, y];
  });
  const linePath = points.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const areaPath = `${linePath} L${width},${height} L0,${height} Z`;
  const last = points[points.length - 1];
  return (
    <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} className="shrink-0 overflow-visible">
      {fill && <path d={areaPath} fill={color} opacity={0.12} />}
      <path d={linePath} fill="none" stroke={color} strokeWidth={1.5} strokeLinecap="round" strokeLinejoin="round" />
      <circle cx={last[0]} cy={last[1]} r={1.8} fill={color} />
    </svg>
  );
}

function RadialGauge({
  value,
  label,
  suffix = "%",
  size = 100,
  thresholds = { warn: 90, bad: 70 },
  invert = false,
}: {
  value: number | null | undefined;
  label: string;
  suffix?: string;
  size?: number;
  thresholds?: { warn: number; bad: number };
  invert?: boolean;
}) {
  const stroke = Math.max(7, size * 0.095);
  const r = (size - stroke) / 2;
  const cx = size / 2;
  const cy = size / 2;
  const startAngle = -225;
  const sweep = 270;
  const pct = value === null || value === undefined ? 0 : Math.max(0, Math.min(100, value));
  const valueAngle = startAngle + (pct / 100) * sweep;

  const polar = (angleDeg: number) => {
    const rad = (angleDeg * Math.PI) / 180;
    return [cx + r * Math.cos(rad), cy + r * Math.sin(rad)];
  };
  const arcPath = (a0: number, a1: number) => {
    const [x0, y0] = polar(a0);
    const [x1, y1] = polar(a1);
    const largeArc = a1 - a0 > 180 ? 1 : 0;
    return `M${x0.toFixed(2)},${y0.toFixed(2)} A${r},${r} 0 ${largeArc} 1 ${x1.toFixed(2)},${y1.toFixed(2)}`;
  };

  const ok = value !== null && value !== undefined && (invert ? value <= thresholds.bad : value >= thresholds.warn);
  const warn = value !== null && value !== undefined && !ok && (invert ? value <= thresholds.warn : value >= thresholds.bad);
  const color = value === null || value === undefined ? "#94a3b8" : ok ? "#10b981" : warn ? "#f59e0b" : "#ef4444";

  return (
    <div className="flex flex-col items-center justify-center shrink-0">
      <svg width={size} height={size * 0.86} viewBox={`0 0 ${size} ${size * 0.92}`}>
        <path
          d={arcPath(startAngle, startAngle + sweep)}
          fill="none"
          stroke="currentColor"
          className="text-slate-200 dark:text-slate-800"
          strokeWidth={stroke}
          strokeLinecap="round"
        />
        {pct > 0 && (
          <path d={arcPath(startAngle, valueAngle)} fill="none" stroke={color} strokeWidth={stroke} strokeLinecap="round" />
        )}
        <text x={cx} y={cy + 2} textAnchor="middle" className="fill-navy dark:fill-white tabular-nums" style={{ fontSize: size * 0.24, fontWeight: 900 }}>
          {value === null || value === undefined ? "—" : Math.round(value)}
        </text>
        <text x={cx} y={cy + size * 0.17} textAnchor="middle" className="fill-slate-400 dark:fill-slate-500" style={{ fontSize: size * 0.12, fontWeight: 700 }}>
          {value !== null && value !== undefined ? suffix : ""}
        </text>
      </svg>
      <div className="text-[10px] uppercase tracking-wider text-slate-500 dark:text-slate-400 font-bold text-center whitespace-nowrap">
        {label}
      </div>
    </div>
  );
}

function FleetMixCard({ breakdown }: { breakdown: DashboardSummary["fleet_health_breakdown"] }) {
  const items: { label: string; count: number; color: string; dot: string }[] = [
    { label: "Healthy", count: breakdown.healthy, color: "#10b981", dot: "bg-emerald-500" },
    { label: "Degraded", count: breakdown.degraded, color: "#f59e0b", dot: "bg-amber-400" },
    { label: "Offline", count: breakdown.offline, color: "#ef4444", dot: "bg-red-500" },
    { label: "Unknown", count: breakdown.unknown, color: "#94a3b8", dot: "bg-slate-400" },
  ];
  const total = items.reduce((acc, i) => acc + i.count, 0);

  return (
    <div className="flex-1 min-w-[220px] max-w-sm rounded-xl bg-white dark:bg-slate-900/60 border border-slate-200 dark:border-slate-800 px-4 py-2.5 shadow-sm flex flex-col justify-center gap-2">
      <div className="flex items-center justify-between">
        <span className="text-[10px] uppercase tracking-wider text-slate-500 dark:text-slate-400 font-bold">Fleet Mix</span>
        <span className="text-xs font-bold text-slate-600 dark:text-slate-300 tabular-nums">{total} total</span>
      </div>
      <div className="h-3 w-full rounded-full bg-slate-100 dark:bg-slate-800 overflow-hidden flex">
        {total === 0 ? (
          <div className="w-full h-full bg-slate-200 dark:bg-slate-700" />
        ) : (
          items.map(
            (item) =>
              item.count > 0 && (
                <div
                  key={item.label}
                  title={`${item.label}: ${item.count}`}
                  style={{ width: `${(item.count / total) * 100}%`, backgroundColor: item.color }}
                  className="h-full transition-all duration-500"
                />
              )
          )
        )}
      </div>
      <div className="grid grid-cols-2 gap-x-3 gap-y-1">
        {items.map((item) => (
          <div key={item.label} className="flex items-center justify-between text-[11px]">
            <span className="flex items-center gap-1.5 text-slate-500 dark:text-slate-400 font-medium">
              <span className={`w-2 h-2 rounded-full ${item.dot}`} />
              {item.label}
            </span>
            <span className="font-black tabular-nums text-navy dark:text-white">{item.count}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

function TrendChart({
  history,
  height = 108,
}: {
  history: { timestamp: string | null; avg_cpu: number | null; avg_memory: number | null; avg_bandwidth: number | null }[];
  height?: number;
}) {
  const width = 100;
  const series: { key: "avg_cpu" | "avg_memory" | "avg_bandwidth"; label: string; color: string }[] = [
    { key: "avg_cpu", label: "Avg CPU", color: "#2563eb" },
    { key: "avg_memory", label: "Avg Memory", color: "#8b5cf6" },
    { key: "avg_bandwidth", label: "Avg Bandwidth", color: "#0ea5e9" },
  ];

  const points = (history || []).filter((h) => h.timestamp);
  if (points.length < 2) {
    return (
      <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/60 flex items-center justify-center text-slate-400 dark:text-slate-600 text-sm font-bold" style={{ height }}>
        Not enough history yet.
      </div>
    );
  }
  const stepX = width / (points.length - 1);

  const buildPath = (key: "avg_cpu" | "avg_memory" | "avg_bandwidth") => {
    const coords = points.map((p, i) => {
      const v = p[key] ?? 0;
      const y = height - (Math.max(0, Math.min(100, v)) / 100) * (height - 6) - 3;
      return [i * stepX, y];
    });
    return coords.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(2)},${y.toFixed(2)}`).join(" ");
  };

  const first = points[0]?.timestamp;
  const last = points[points.length - 1]?.timestamp;
  const fmtTime = (iso: string | null | undefined) => (iso ? new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }) : "");

  return (
    <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/60 px-4 pt-3 pb-2 shadow-sm">
      <div className="flex items-center justify-between mb-1">
        <div className="flex items-center gap-4">
          {series.map((s) => (
            <span key={s.key} className="flex items-center gap-1.5 text-[11px] font-bold text-slate-500 dark:text-slate-400">
              <span className="w-2 h-2 rounded-full" style={{ backgroundColor: s.color }} />
              {s.label}
            </span>
          ))}
        </div>
        <span className="text-[10px] text-slate-400 dark:text-slate-600 tabular-nums">{fmtTime(first)} – {fmtTime(last)}</span>
      </div>
      <svg width="100%" height={height} viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none">
        {[25, 50, 75].map((gy) => (
          <line key={gy} x1={0} x2={width} y1={height - (gy / 100) * (height - 6) - 3} y2={height - (gy / 100) * (height - 6) - 3} stroke="currentColor" className="text-slate-200 dark:text-slate-800" strokeWidth={0.5} />
        ))}
        {series.map((s) => (
          <path key={s.key} d={buildPath(s.key)} fill="none" stroke={s.color} strokeWidth={1.2} vectorEffect="non-scaling-stroke" strokeLinecap="round" strokeLinejoin="round" />
        ))}
      </svg>
    </div>
  );
}

export default function WallBoard() {
  const [summary, setSummary] = useState<DashboardSummary | null>(null);
  const [alerts, setAlerts] = useState<Alert[]>([]);
  const [incidents, setIncidents] = useState<Incident[]>([]);
  const [topology, setTopology] = useState<TopologyResponse | null>(null);
  const [syslogSummary, setSyslogSummary] = useState<SyslogSummary | null>(null);
  const [devicesById, setDevicesById] = useState<Record<string, string>>({});
  const [now, setNow] = useState(new Date());
  const [activePanel, setActivePanel] = useState<Panel>("alerts");
  const [paused, setPaused] = useState(false);
  const [connError, setConnError] = useState(false);
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const [onCallNames, setOnCallNames] = useState<string[] | null>(null);
  const [isFullscreen, setIsFullscreen] = useState(false);

  const loadAll = useCallback(() => {
    setRefreshing(true);
    Promise.all([
      api.get<DashboardSummary>("/dashboard/summary"),
      api.get<Alert[]>("/alerts", { params: { status: "active", limit: 100 } }),
      api.get<Incident[]>("/incidents"),
      api.get<TopologyResponse>("/topology"),
      api.get<SyslogSummary>("/syslog/summary", { params: { hours: 1 } }).catch(() => null),
    ])
      .then(([s, a, i, t, sl]) => {
        setSummary(s.data);
        setAlerts(a.data);
        setIncidents(i.data);
        setTopology(t.data);
        if (sl) setSyslogSummary(sl.data);
        const map: Record<string, string> = {};
        for (const n of t.data.nodes) map[n.id] = n.hostname;
        setDevicesById(map);
        setConnError(false);
        setLastUpdated(new Date());
      })
      .catch(() => setConnError(true))
      .finally(() => setRefreshing(false));
  }, []);

  useEffect(() => {
    loadAll();
    const t = setInterval(loadAll, POLL_MS);
    return () => clearInterval(t);
  }, [loadAll]);

  useEffect(() => {
    let mounted = true;
    const loadOnCall = () => {
      api
        .get<OnCallSchedule[]>("/on-call-schedules")
        .then((res) => {
          const enabled = res.data.filter((s) => s.enabled);
          return Promise.all(
            enabled.map((s) =>
              api
                .get<{ schedule_id: string; current_contact: string | null; is_secondary: boolean }>(
                  `/on-call-schedules/${s.id}/current`
                )
                .then((r) => r.data.current_contact)
                .catch(() => null)
            )
          );
        })
        .then((contacts) => {
          if (!mounted) return;
          setOnCallNames(contacts.filter((c): c is string => !!c));
        })
        .catch(() => {
          if (mounted) setOnCallNames(null);
        });
    };
    loadOnCall();
    const t = setInterval(loadOnCall, 5 * 60 * 1000);
    return () => {
      mounted = false;
      clearInterval(t);
    };
  }, []);

  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), CLOCK_MS);
    return () => clearInterval(t);
  }, []);

  useEffect(() => {
    let wakeLock: WakeLockSentinel | null = null;
    const acquire = async () => {
      try {
        if ("wakeLock" in navigator) {
          wakeLock = await (navigator as Navigator & { wakeLock: { request: (t: "screen") => Promise<WakeLockSentinel> } }).wakeLock.request("screen");
        }
      } catch {
        // best effort
      }
    };
    acquire();
    const onVisible = () => {
      if (document.visibilityState === "visible") acquire();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      document.removeEventListener("visibilitychange", onVisible);
      wakeLock?.release().catch(() => {});
    };
  }, []);

  useEffect(() => {
    if (now.getHours() === DAILY_RELOAD_HOUR && now.getMinutes() === 0 && now.getSeconds() === 0) {
      window.location.reload();
    }
  }, [now]);

  const dataStale = lastUpdated !== null && now.getTime() - lastUpdated.getTime() > STALE_AFTER_MS;

  useEffect(() => {
    if (paused) return;
    const t = setInterval(() => {
      setActivePanel((p) => {
        const idx = PANELS.findIndex((x) => x.id === p);
        return PANELS[(idx + 1) % PANELS.length].id;
      });
    }, ROTATE_MS);
    return () => clearInterval(t);
  }, [paused, activePanel]);

  useEffect(() => {
    const onFsChange = () => setIsFullscreen(!!document.fullscreenElement);
    document.addEventListener("fullscreenchange", onFsChange);
    return () => document.removeEventListener("fullscreenchange", onFsChange);
  }, []);

  const toggleFullscreen = useCallback(() => {
    if (document.fullscreenElement) {
      document.exitFullscreen();
    } else {
      containerRef.current?.requestFullscreen().catch(() => {});
    }
  }, []);

  // Keyboard controls for NOC operators
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement) return;
      if (e.code === "Space") {
        e.preventDefault();
        setPaused((p) => !p);
      } else if (e.code === "ArrowRight") {
        setActivePanel((p) => PANELS[(PANELS.findIndex((x) => x.id === p) + 1) % PANELS.length].id);
      } else if (e.code === "ArrowLeft") {
        setActivePanel((p) => PANELS[(PANELS.findIndex((x) => x.id === p) - 1 + PANELS.length) % PANELS.length].id);
      } else if (e.key === "f" || e.key === "F") {
        toggleFullscreen();
      } else if (e.key === "r" || e.key === "R") {
        loadAll();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [loadAll, toggleFullscreen]);

  const sortedAlerts = useMemo(() => {
    const rank: Record<AlertSeverity, number> = { critical: 0, warning: 1, info: 2 };
    return [...alerts].sort((a, b) => rank[a.severity] - rank[b.severity]).slice(0, 14);
  }, [alerts]);

  const openIncidents = useMemo(
    () => incidents.filter((i) => OPEN_INCIDENT_STATUSES.has(i.status)).sort((a, b) => b.created_at.localeCompare(a.created_at)),
    [incidents]
  );

  const criticalCount = alerts.filter((a) => a.severity === "critical").length;
  const warningCount = alerts.filter((a) => a.severity === "warning").length;
  const infoCount = alerts.filter((a) => a.severity === "info").length;
  const syslogErrorCount = syslogSummary
    ? (syslogSummary.by_severity["error"] || 0) +
      (syslogSummary.by_severity["critical"] || 0) +
      (syslogSummary.by_severity["emergency"] || 0) +
      (syslogSummary.by_severity["alert"] || 0)
    : 0;

  return (
    <div
      ref={containerRef}
      className="fixed inset-0 bg-slate-100 dark:bg-slate-950 text-navy dark:text-white flex flex-col overflow-hidden font-sans bg-[radial-gradient(ellipse_at_top,_rgba(37,99,235,0.06),_transparent_60%)] dark:bg-[radial-gradient(ellipse_at_top,_rgba(37,99,235,0.12),_transparent_60%)]"
    >
      {/* --- Top bar --- */}
      <header className="flex items-center justify-between px-5 py-3 border-b border-slate-200 dark:border-slate-800 shrink-0 bg-white/80 dark:bg-slate-900/60 backdrop-blur-md">
        <div className="flex items-center gap-3 min-w-0">
          <div className="w-9 h-9 rounded-xl bg-brandblue flex items-center justify-center shrink-0 shadow-sm shadow-blue-600/30">
            <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" className="text-white">
              <path d="M12 2l8 4v6c0 5-3.4 8.4-8 10-4.6-1.6-8-5-8-10V6l8-4z" />
            </svg>
          </div>
          <div className="flex items-baseline gap-2.5 min-w-0">
            <span className="font-extrabold text-lg tracking-tight">NetGuard</span>
            <span className="text-slate-400 dark:text-slate-500 text-sm font-medium hidden sm:inline">NOC Wall Board</span>
          </div>
          <span className="hidden md:flex items-center gap-1.5 text-[11px] font-bold px-2.5 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-300 dark:bg-emerald-500/10 dark:text-emerald-400 dark:border-emerald-500/30">
            <span className="relative flex h-1.5 w-1.5">
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-500 opacity-75" />
              <span className="relative inline-flex rounded-full h-1.5 w-1.5 bg-emerald-500" />
            </span>
            LIVE
          </span>
          {lastUpdated && !connError && !dataStale && (
            <span className="hidden xl:inline text-[11px] text-slate-400 dark:text-slate-500 tabular-nums">
              Updated {timeAgo(lastUpdated.toISOString())} ago
            </span>
          )}
          {connError && (
            <span className="text-[11px] font-bold px-2.5 py-0.5 rounded-full bg-red-50 text-red-700 border border-red-300 dark:bg-red-500/20 dark:text-red-300 dark:border-red-500/40">
              Connection issue — showing last known state
            </span>
          )}
          {!connError && dataStale && (
            <span className="text-[11px] font-bold px-2.5 py-0.5 rounded-full bg-amber-50 text-amber-700 border border-amber-300 dark:bg-amber-500/20 dark:text-amber-300 dark:border-amber-500/40">
              Data stale — {timeAgo(lastUpdated ? lastUpdated.toISOString() : null)} ago
            </span>
          )}
        </div>

        <div className="flex items-center gap-4 shrink-0">
          <div className="hidden lg:flex items-center gap-2 px-3 py-1.5 rounded-lg bg-slate-50 dark:bg-slate-800/70 border border-slate-200 dark:border-slate-700">
            <span className="text-[10px] uppercase tracking-wider text-slate-500 dark:text-slate-400 font-bold">Fleet Health</span>
            <span className={`text-sm font-black tabular-nums ${healthTone(summary?.global_health_score)}`}>
              {summary ? `${summary.global_health_score}/100` : "—"}
            </span>
          </div>
          <div className="text-right leading-tight">
            <div className="text-xl font-black tabular-nums tracking-tight">
              {now.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" })}
            </div>
            <div className="text-[11px] text-slate-500 dark:text-slate-400">
              {now.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" })}
            </div>
          </div>
          <div className="flex items-center gap-1 pl-2 border-l border-slate-200 dark:border-slate-800">
            <button
              onClick={loadAll}
              title="Refresh now (R)"
              className="w-9 h-9 rounded-lg flex items-center justify-center text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-navy dark:hover:text-white transition-colors"
            >
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" className={refreshing ? "animate-spin" : ""}>
                <path d="M21 12a9 9 0 11-2.64-6.36" />
                <path d="M21 3v6h-6" />
              </svg>
            </button>
            <button
              onClick={() => setPaused((p) => !p)}
              title={paused ? "Resume auto-rotation (Space)" : "Pause auto-rotation (Space)"}
              className="w-9 h-9 rounded-lg flex items-center justify-center text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-navy dark:hover:text-white transition-colors"
            >
              {paused ? (
                <svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z" /></svg>
              ) : (
                <svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="5" width="4" height="14" /><rect x="14" y="5" width="4" height="14" /></svg>
              )}
            </button>
            <button
              onClick={toggleFullscreen}
              title={isFullscreen ? "Exit fullscreen (F)" : "Enter fullscreen (F)"}
              className="w-9 h-9 rounded-lg flex items-center justify-center text-slate-500 dark:text-slate-400 hover:bg-slate-100 dark:hover:bg-slate-800 hover:text-navy dark:hover:text-white transition-colors"
            >
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M8 3H5a2 2 0 00-2 2v3M16 3h3a2 2 0 012 2v3M8 21H5a2 2 0 01-2-2v-3M16 21h3a2 2 0 002-2v-3" />
              </svg>
            </button>
          </div>
        </div>
      </header>

      {/* --- Hero Gauge Row + Fleet Mix --- */}
      <div className="px-5 py-3 border-b border-slate-200 dark:border-slate-800 shrink-0 bg-white/50 dark:bg-slate-900/30">
        <div className="max-w-[1600px] mx-auto flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-center justify-around flex-1 gap-4 min-w-[360px]">
            <RadialGauge value={summary?.global_health_score} label="Fleet Health" size={96} thresholds={{ warn: 90, bad: 70 }} />
            <div className="h-12 w-px bg-slate-200 dark:bg-slate-800 hidden sm:block" />
            <RadialGauge value={summary?.fleet_health_weighted_pct} label="Availability" size={96} thresholds={{ warn: 99, bad: 95 }} />
            <div className="h-12 w-px bg-slate-200 dark:bg-slate-800 hidden sm:block" />
            <RadialGauge
              value={summary?.uplink_availability?.uptime_pct ?? undefined}
              label={summary?.uplink_availability ? `Uplink (${summary.uplink_availability.window_days}d)` : "Uplink Uptime"}
              size={96}
              thresholds={{ warn: 99.5, bad: 98 }}
            />
            <div className="h-12 w-px bg-slate-200 dark:bg-slate-800 hidden sm:block" />
            <RadialGauge value={summary?.deployment_success_rate} label="Deploy Rate" size={96} thresholds={{ warn: 95, bad: 80 }} />
          </div>
          {summary?.fleet_health_breakdown && <FleetMixCard breakdown={summary.fleet_health_breakdown} />}
        </div>
      </div>

      {/* --- Balanced 2×7 KPI Grid --- */}
      <div className="px-5 py-3 border-b border-slate-200 dark:border-slate-800 shrink-0">
        <div className="max-w-[1600px] mx-auto grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-2.5">
          <StatTile
            label="On-Call"
            value={onCallNames === null ? "—" : onCallNames.length === 0 ? "Unstaffed" : onCallNames.join(", ")}
            tone={onCallNames && onCallNames.length === 0 ? "text-red-600 dark:text-red-400" : "text-navy dark:text-white"}
            accent={onCallNames && onCallNames.length === 0 ? "critical" : onCallNames ? "ok" : undefined}
            isText
          />
          <StatTile label="Devices Online" value={summary ? `${summary.devices_online}/${summary.devices_total}` : "—"} accent="ok" />
          <StatTile label="Fleet Health" value={summary ? `${summary.global_health_score}` : "—"} tone={healthTone(summary?.global_health_score)} />
          <StatTile
            label="Availability"
            value={summary?.fleet_health_weighted_pct !== undefined ? `${summary.fleet_health_weighted_pct.toFixed(1)}%` : "—"}
            tone={healthTone(summary?.fleet_health_weighted_pct)}
            accent={summary?.fleet_health_weighted_pct !== undefined && summary.fleet_health_weighted_pct < 90 ? "critical" : summary?.fleet_health_weighted_pct !== undefined && summary.fleet_health_weighted_pct < 99 ? "warning" : "ok"}
          />
          <StatTile label="Critical Alerts" value={criticalCount} tone={criticalCount > 0 ? "text-red-600 dark:text-red-400" : "text-navy dark:text-white"} accent={criticalCount > 0 ? "critical" : "ok"} />
          <StatTile label="Warning Alerts" value={warningCount} tone={warningCount > 0 ? "text-amber-600 dark:text-amber-400" : "text-navy dark:text-white"} accent={warningCount > 0 ? "warning" : "ok"} />
          <StatTile label="Open Incidents" value={openIncidents.length} tone={openIncidents.length > 0 ? "text-red-600 dark:text-red-400" : "text-navy dark:text-white"} accent={openIncidents.length > 0 ? "critical" : "ok"} />

          <StatTile
            label="Uplinks Up"
            value={summary?.uplink_availability ? `${summary.uplink_availability.uplinks_up}/${summary.uplink_availability.uplinks_total}` : "—"}
            tone={
              summary?.uplink_availability && summary.uplink_availability.uplinks_up < summary.uplink_availability.uplinks_total
                ? "text-amber-600 dark:text-amber-400"
                : "text-navy dark:text-white"
            }
            accent={summary?.uplink_availability && summary.uplink_availability.uplinks_up < summary.uplink_availability.uplinks_total ? "warning" : "ok"}
          />
          <StatTile label="Ports Down" value={summary?.down_ports?.length ?? "—"} tone={(summary?.down_ports?.length ?? 0) > 0 ? "text-amber-600 dark:text-amber-400" : "text-navy dark:text-white"} accent={(summary?.down_ports?.length ?? 0) > 0 ? "warning" : "ok"} />
          <StatTile label="Active Deploys" value={summary?.active_deployments ?? "—"} />
          <StatTile label="Failed Deploys" value={summary?.failed_deployments ?? "—"} tone={(summary?.failed_deployments ?? 0) > 0 ? "text-red-600 dark:text-red-400" : "text-navy dark:text-white"} accent={(summary?.failed_deployments ?? 0) > 0 ? "critical" : "ok"} />
          <StatTile label="Open Drifts" value={summary?.open_drifts ?? "—"} />
          <StatTile label="Pending Changes" value={summary?.pending_change_requests ?? "—"} />
          <StatTile label="Syslog Errors (1h)" value={syslogSummary ? syslogErrorCount : "—"} tone={syslogErrorCount > 0 ? "text-amber-600 dark:text-amber-400" : "text-navy dark:text-white"} accent={syslogErrorCount > 0 ? "warning" : "ok"} />
        </div>
      </div>

      {/* --- Rotating main panel --- */}
      <main className="flex-1 min-h-0 overflow-hidden px-5 py-4">
        <div className="max-w-[1600px] mx-auto h-full">
          {activePanel === "alerts" && (
            <AlertsPanel
              alerts={sortedAlerts}
              total={alerts.length}
              criticalCount={criticalCount}
              warningCount={warningCount}
              infoCount={infoCount}
              summary={summary}
              onCallNames={onCallNames}
              openIncidents={openIncidents.length}
            />
          )}
          {activePanel === "topology" && <TopologyPanel topology={topology} summary={summary} alerts={alerts} />}
          {activePanel === "fleet" && <FleetPanel summary={summary} />}
          {activePanel === "ops" && <OpsPanel incidents={openIncidents} devicesById={devicesById} summary={summary} />}
        </div>
      </main>

      {/* --- Footer panel switcher with smooth progress bar --- */}
      <footer className="flex flex-col items-center justify-center gap-1.5 py-2.5 border-t border-slate-200 dark:border-slate-800 shrink-0 bg-white/80 dark:bg-slate-900/60 backdrop-blur-md">
        <div className="flex items-center gap-2">
          {PANELS.map((p) => (
            <button
              key={p.id}
              onClick={() => setActivePanel(p.id)}
              className={`relative overflow-hidden flex items-center gap-1.5 px-3.5 py-1.5 rounded-full text-xs font-bold transition-colors ${
                activePanel === p.id
                  ? "bg-brandblue text-white shadow-sm shadow-blue-600/30"
                  : "bg-slate-100 text-slate-500 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-400 dark:hover:bg-slate-700"
              }`}
            >
              {activePanel === p.id && !paused && (
                <span
                  key={activePanel}
                  className="absolute inset-0 bg-white/25 origin-left animate-[wallboard-progress_var(--rotate-ms)_linear_1]"
                  style={{ ["--rotate-ms" as string]: `${ROTATE_MS}ms` }}
                />
              )}
              <span className="relative">{p.label}</span>
            </button>
          ))}
        </div>
        <div className="text-[10px] text-slate-400 dark:text-slate-500 tabular-nums flex items-center gap-3">
          <span>{paused ? "Auto-rotation paused" : `Auto-rotating every ${ROTATE_MS / 1000}s`}</span>
          <span className="hidden md:inline text-slate-300 dark:text-slate-700">•</span>
          <span className="hidden md:inline">Space: Pause · ←/→: Switch · F: Fullscreen · R: Refresh</span>
        </div>
      </footer>
      <style>{`@keyframes wallboard-progress { from { transform: scaleX(0); } to { transform: scaleX(1); } }`}</style>
    </div>
  );
}

function AlertsPanel({
  alerts,
  total,
  criticalCount,
  warningCount,
  infoCount,
  summary,
  onCallNames,
  openIncidents,
}: {
  alerts: Alert[];
  total: number;
  criticalCount: number;
  warningCount: number;
  infoCount: number;
  summary: DashboardSummary | null;
  onCallNames: string[] | null;
  openIncidents: number;
}) {
  const sevRank: Record<string, number> = { critical: 3, warning: 2, info: 1 };
  const groupedAlerts = (() => {
    type AlertGroup = {
      key: string;
      deviceLabel: string;
      severity: "critical" | "warning" | "info";
      tenantName: string | null;
      latestAt: string | null;
      latestMs: number;
      critCount: number;
      warnCount: number;
      infoCount: number;
      categories: string[];
      totalCount: number;
    };
    const map = new Map<string, AlertGroup>();
    for (const a of alerts) {
      const msgPrefix = (a.message || "").split(":")[0]?.trim();
      const hasDevicePrefix = Boolean(msgPrefix && !msgPrefix.includes(" ") && msgPrefix.length <= 64);
      const deviceLabel = a.device_id
        ? (hasDevicePrefix ? msgPrefix : a.device_id.slice(0, 8))
        : (hasDevicePrefix ? msgPrefix : "System / Global");
      const key = a.device_id || `lbl:${deviceLabel.toLowerCase()}`;
      const ts = a.last_seen_at || null;
      const ms = ts ? Date.parse(ts) || 0 : 0;

      let grp = map.get(key);
      if (!grp) {
        grp = {
          key,
          deviceLabel,
          severity: a.severity,
          tenantName: a.tenant_name || null,
          latestAt: ts,
          latestMs: ms,
          critCount: 0,
          warnCount: 0,
          infoCount: 0,
          categories: [],
          totalCount: 0,
        };
        map.set(key, grp);
      }

      if ((sevRank[a.severity] || 0) > (sevRank[grp.severity] || 0)) {
        grp.severity = a.severity;
      }
      if (a.severity === "critical") grp.critCount += 1;
      else if (a.severity === "warning") grp.warnCount += 1;
      else grp.infoCount += 1;

      grp.totalCount += 1;
      if (ms > grp.latestMs) {
        grp.latestMs = ms;
        grp.latestAt = ts;
      }
      if (a.category && !grp.categories.includes(a.category)) {
        grp.categories.push(a.category);
      }
    }
    return [...map.values()].sort(
      (x, y) =>
        (sevRank[y.severity] || 0) - (sevRank[x.severity] || 0) ||
        y.totalCount - x.totalCount ||
        y.latestMs - x.latestMs
    );
  })();

  return (
    <div className="h-full flex flex-col gap-4 min-h-0">
      {/* Section Header */}
      <div className="flex items-center justify-between gap-3 flex-wrap shrink-0">
        <h2 className="text-sm font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider flex items-center gap-2">
          Top Active Alerts
          <span className="text-xs font-medium normal-case text-slate-400 dark:text-slate-500">
            ({groupedAlerts.length} device{groupedAlerts.length === 1 ? "" : "s"} · {total} alert{total === 1 ? "" : "s"})
          </span>
        </h2>
        <div className="flex items-center gap-2">
          <span className={`text-[11px] font-bold px-2.5 py-0.5 rounded-full border ${criticalCount > 0 ? SEVERITY_BADGE.critical : "bg-slate-100 text-slate-400 border-slate-200 dark:bg-slate-800 dark:text-slate-500 dark:border-slate-700"}`}>
            {criticalCount} Critical
          </span>
          <span className={`text-[11px] font-bold px-2.5 py-0.5 rounded-full border ${warningCount > 0 ? SEVERITY_BADGE.warning : "bg-slate-100 text-slate-400 border-slate-200 dark:bg-slate-800 dark:text-slate-500 dark:border-slate-700"}`}>
            {warningCount} Warning
          </span>
          <span className={`text-[11px] font-bold px-2.5 py-0.5 rounded-full border ${infoCount > 0 ? SEVERITY_BADGE.info : "bg-slate-100 text-slate-400 border-slate-200 dark:bg-slate-800 dark:text-slate-500 dark:border-slate-700"}`}>
            {infoCount} Info
          </span>
        </div>
      </div>

      {/* Grouped Alert Cards (1 card per device; highest severity wins) */}
      <div className="flex-1 min-h-0 overflow-y-auto flex flex-col gap-4">
        {groupedAlerts.length === 0 ? (
          <div className="flex-1 min-h-[140px] rounded-2xl border-2 border-dashed border-emerald-200 dark:border-emerald-900/50 bg-emerald-50/40 dark:bg-emerald-950/10 flex flex-col items-center justify-center gap-2">
            <span className="text-3xl">✅</span>
            <p className="text-lg font-bold text-emerald-700 dark:text-emerald-400">No active alerts — fleet is quiet.</p>
          </div>
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 content-start">
            {groupedAlerts.map((grp) => (
              <div
                key={grp.key}
                className={`rounded-xl border border-l-4 px-4 py-3 shadow-sm flex items-start gap-3 ${SEVERITY_ROW[grp.severity]}`}
              >
                <span className={`w-2.5 h-2.5 rounded-full mt-1.5 shrink-0 ${SEVERITY_DOT[grp.severity]}`} />
                <div className="min-w-0 flex-1">
                  <div className="flex items-center justify-between gap-2 flex-wrap">
                    <div className="flex items-center gap-2 min-w-0 flex-wrap">
                      <span className="font-extrabold text-sm text-navy dark:text-white truncate">
                        {grp.deviceLabel}
                      </span>
                      <span className={`text-[10px] font-bold uppercase px-1.5 py-0.5 rounded border shrink-0 ${SEVERITY_BADGE[grp.severity]}`}>
                        {grp.severity}
                      </span>
                      <span className="text-[10px] font-bold px-1.5 py-0.5 rounded bg-slate-900/10 dark:bg-white/10 text-slate-700 dark:text-slate-200 shrink-0">
                        {grp.totalCount} alert{grp.totalCount === 1 ? "" : "s"}
                      </span>
                      {grp.tenantName && (
                        <span className="text-[10px] font-bold text-indigo-600 dark:text-indigo-400 bg-indigo-50 dark:bg-indigo-950/40 px-1.5 py-0.5 rounded shrink-0">
                          {grp.tenantName}
                        </span>
                      )}
                    </div>
                    <span className="text-[11px] font-semibold text-slate-500 dark:text-slate-400 tabular-nums shrink-0">
                      {timeAgo(grp.latestAt)} ago
                    </span>
                  </div>
                  <p className="text-xs text-slate-700 dark:text-slate-200 mt-1 line-clamp-2 leading-snug">
                    {grp.categories.slice(0, 4).join(" · ")}
                    {grp.categories.length > 4 ? ` · +${grp.categories.length - 4} more` : ""}
                  </p>
                  {(grp.critCount > 0 || grp.warnCount > 0) && grp.totalCount > 1 && (
                    <div className="text-[11px] font-semibold text-slate-500 dark:text-slate-400 mt-1 flex items-center gap-2">
                      {grp.critCount > 0 && <span className="text-red-600 dark:text-red-400">{grp.critCount} critical</span>}
                      {grp.warnCount > 0 && <span className="text-amber-600 dark:text-amber-400">{grp.warnCount} warning</span>}
                      {grp.infoCount > 0 && <span>{grp.infoCount} info</span>}
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}

        {/* Secondary Live NOC Context Strip — keeps board informative on quiet shifts */}
        <div className="grid grid-cols-1 md:grid-cols-3 gap-3 mt-auto pt-2 shrink-0">
          {/* On-Call & Incidents */}
          <div className="rounded-xl bg-white dark:bg-slate-900/60 border border-slate-200 dark:border-slate-800 p-4 shadow-sm flex flex-col gap-2">
            <div className="flex items-center justify-between">
              <span className="text-[11px] font-extrabold uppercase tracking-wider text-slate-500 dark:text-slate-400">On-Call & Incidents</span>
              <span className={`w-2 h-2 rounded-full ${onCallNames && onCallNames.length === 0 ? "bg-red-500" : "bg-emerald-500"}`} />
            </div>
            <div className="flex items-baseline justify-between gap-2">
              <span className={`text-lg font-black ${onCallNames && onCallNames.length === 0 ? "text-red-600 dark:text-red-400" : "text-navy dark:text-white"}`}>
                {onCallNames === null ? "Unknown" : onCallNames.length === 0 ? "Unstaffed" : onCallNames.join(", ")}
              </span>
              <span className="text-xs font-bold text-slate-500 dark:text-slate-400">
                {openIncidents} open incident{openIncidents === 1 ? "" : "s"}
              </span>
            </div>
            <p className="text-[11px] text-slate-400 dark:text-slate-500">
              {onCallNames && onCallNames.length === 0
                ? "Assign an active shift under On-Call Schedules to route critical pages."
                : "Active escalation coverage is online."}
            </p>
          </div>

          {/* Top Interface Errors */}
          <div className="rounded-xl bg-white dark:bg-slate-900/60 border border-slate-200 dark:border-slate-800 p-4 shadow-sm flex flex-col gap-2">
            <span className="text-[11px] font-extrabold uppercase tracking-wider text-slate-500 dark:text-slate-400">Top Error Hotspots</span>
            {summary && summary.top_error_devices.length > 0 ? (
              <div className="flex flex-col gap-1.5">
                {summary.top_error_devices.slice(0, 3).map((d) => (
                  <div key={d.hostname} className="flex items-center justify-between text-xs">
                    <span className="font-bold text-navy dark:text-slate-200 truncate">{d.hostname}</span>
                    <span className="font-black tabular-nums text-amber-600 dark:text-amber-400 shrink-0 ml-2">
                      {d.interface_errors.toLocaleString()} errs
                    </span>
                  </div>
                ))}
              </div>
            ) : (
              <span className="text-xs text-slate-400 dark:text-slate-500">No interface error hotspots reported.</span>
            )}
          </div>

          {/* Down Ports / Flapping Snapshot */}
          <div className="rounded-xl bg-white dark:bg-slate-900/60 border border-slate-200 dark:border-slate-800 p-4 shadow-sm flex flex-col gap-2">
            <div className="flex items-center justify-between">
              <span className="text-[11px] font-extrabold uppercase tracking-wider text-slate-500 dark:text-slate-400">Ports & Links</span>
              <span className="text-xs font-bold tabular-nums text-amber-600 dark:text-amber-400">
                {summary?.down_ports?.length ?? 0} down
              </span>
            </div>
            {summary && summary.down_ports.length > 0 ? (
              <div className="flex flex-wrap gap-1.5">
                {summary.down_ports.slice(0, 6).map((p, idx) => (
                  <span key={idx} className="text-[11px] font-medium px-2 py-0.5 rounded-md bg-amber-50 border border-amber-200 text-amber-800 dark:bg-amber-500/10 dark:border-amber-500/30 dark:text-amber-300">
                    {p.hostname} · {p.interface}
                  </span>
                ))}
                {summary.down_ports.length > 6 && (
                  <span className="text-[11px] font-bold text-slate-400 px-1 py-0.5">
                    +{summary.down_ports.length - 6} more
                  </span>
                )}
              </div>
            ) : (
              <span className="text-xs text-emerald-600 dark:text-emerald-400 font-semibold">All monitored ports are up.</span>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

function TopologyPanel({
  topology,
  summary,
  alerts,
}: {
  topology: TopologyResponse | null;
  summary: DashboardSummary | null;
  alerts: Alert[];
}) {
  if (!topology) {
    return <div className="h-full flex items-center justify-center text-slate-400 dark:text-slate-600 text-xl font-bold">Loading device status…</div>;
  }

  // Build quick lookup maps from live summary & active alerts
  const cpuByHost = new Map<string, number>();
  const memByHost = new Map<string, number>();
  const bwByHost = new Map<string, number>();
  const errByHost = new Map<string, number>();
  for (const d of summary?.top_cpu_devices || []) cpuByHost.set(d.hostname, d.cpu);
  for (const d of summary?.top_memory_devices || []) memByHost.set(d.hostname, d.memory);
  for (const d of summary?.top_bandwidth_devices || []) bwByHost.set(d.hostname, d.bandwidth);
  for (const d of summary?.top_error_devices || []) errByHost.set(d.hostname, d.interface_errors);

  const downByHost = new Map<string, number>();
  for (const p of summary?.down_ports || []) {
    downByHost.set(p.hostname, (downByHost.get(p.hostname) || 0) + 1);
  }

  const alertsByDeviceId = new Map<string, { critical: number; warning: number; info: number }>();
  for (const a of alerts) {
    if (!a.device_id) continue;
    const cur = alertsByDeviceId.get(a.device_id) || { critical: 0, warning: 0, info: 0 };
    if (a.severity === "critical") cur.critical++;
    else if (a.severity === "warning") cur.warning++;
    else cur.info++;
    alertsByDeviceId.set(a.device_id, cur);
  }

  const sortedNodes = [...topology.nodes].sort((a, b) => {
    const aAlert = (alertsByDeviceId.get(a.id)?.critical || 0) * 10 + (alertsByDeviceId.get(a.id)?.warning || 0);
    const bAlert = (alertsByDeviceId.get(b.id)?.critical || 0) * 10 + (alertsByDeviceId.get(b.id)?.warning || 0);
    if (a.status === "offline" && b.status !== "offline") return -1;
    if (b.status === "offline" && a.status !== "offline") return 1;
    if (aAlert !== bAlert) return bAlert - aAlert;
    return a.hostname.localeCompare(b.hostname);
  });

  const unhealthy = sortedNodes.filter((n) => n.health_color === "red" || n.status === "offline").length;
  const totalDownPorts = summary?.down_ports?.length ?? 0;

  return (
    <div className="h-full flex gap-5 min-h-0">
      <div className="flex-1 flex flex-col min-w-0 min-h-0">
        <div className="flex items-center justify-between gap-3 flex-wrap mb-3 shrink-0">
          <h2 className="text-sm font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider">
            Device Status &amp; Health — {sortedNodes.length} devices
            {topology.edges.length > 0 && ` · ${topology.edges.length} links`}
            {unhealthy > 0 && <span className="text-red-500"> · {unhealthy} unhealthy</span>}
          </h2>
          <div className="flex items-center gap-3 text-[11px] font-semibold text-slate-500 dark:text-slate-400">
            <span className="flex items-center gap-1.5"><span className="w-2 h-2 rounded-full bg-emerald-500" /> Online</span>
            <span className="flex items-center gap-1.5"><span className="w-2 h-2 rounded-full bg-amber-400" /> Degraded</span>
            <span className="flex items-center gap-1.5"><span className="w-2 h-2 rounded-full bg-red-500" /> Offline</span>
          </div>
        </div>

        <div className="flex-1 min-h-0 overflow-y-auto grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3 content-start">
          {sortedNodes.map((n) => {
            const ac = alertsByDeviceId.get(n.id) || { critical: 0, warning: 0, info: 0 };
            const totalAlerts = ac.critical + ac.warning + ac.info;
            const cpu = cpuByHost.get(n.hostname);
            const mem = memByHost.get(n.hostname);
            const bw = bwByHost.get(n.hostname);
            const errs = errByHost.get(n.hostname);
            const downPorts = downByHost.get(n.hostname) || 0;
            const dotClass =
              n.status === "offline"
                ? STATUS_DOT.offline
                : n.health_color
                  ? HEALTH_DOT[n.health_color]
                  : STATUS_DOT[n.status] || STATUS_DOT.unknown;
            const borderAccent =
              n.status === "offline" || ac.critical > 0
                ? "border-red-200 border-l-red-500 dark:border-red-500/30 dark:border-l-red-500"
                : n.status === "degraded" || ac.warning > 0
                  ? "border-amber-200 border-l-amber-400 dark:border-amber-500/30 dark:border-l-amber-400"
                  : "border-slate-200 border-l-emerald-500 dark:border-slate-800 dark:border-l-emerald-500";

            return (
              <div
                key={n.id}
                className={`rounded-xl bg-white dark:bg-slate-900/60 border border-l-4 p-4 shadow-sm flex flex-col gap-3 ${borderAccent}`}
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className={`w-2.5 h-2.5 rounded-full shrink-0 ${dotClass}`} />
                      <span className="font-extrabold text-sm text-navy dark:text-white truncate" title={n.hostname}>
                        {n.hostname}
                      </span>
                    </div>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5 truncate">
                      {n.site || "Unassigned"} · {n.vendor || "unknown"}
                      {n.ip_address ? ` · ${n.ip_address}` : ""}
                    </p>
                  </div>
                  <span
                    className={`text-[10px] font-bold uppercase px-2 py-0.5 rounded-full shrink-0 ${
                      n.status === "offline"
                        ? "bg-red-100 text-red-700 dark:bg-red-500/20 dark:text-red-300"
                        : n.status === "degraded"
                          ? "bg-amber-100 text-amber-800 dark:bg-amber-500/20 dark:text-amber-300"
                          : "bg-emerald-100 text-emerald-700 dark:bg-emerald-500/20 dark:text-emerald-300"
                    }`}
                  >
                    {n.status}
                  </span>
                </div>

                {/* Live metrics row */}
                <div className="grid grid-cols-3 gap-2 text-center bg-slate-50 dark:bg-slate-800/50 rounded-lg py-2 px-2">
                  <div>
                    <div className={`text-sm font-black tabular-nums ${cpu != null && cpu >= 85 ? "text-red-600" : cpu != null && cpu >= 70 ? "text-amber-600" : "text-navy dark:text-white"}`}>
                      {cpu != null ? `${cpu.toFixed(0)}%` : "—"}
                    </div>
                    <div className="text-[9px] font-bold uppercase tracking-wider text-slate-400">CPU</div>
                  </div>
                  <div className="border-x border-slate-200 dark:border-slate-700">
                    <div className={`text-sm font-black tabular-nums ${mem != null && mem >= 85 ? "text-red-600" : mem != null && mem >= 75 ? "text-amber-600" : "text-navy dark:text-white"}`}>
                      {mem != null ? `${mem.toFixed(0)}%` : "—"}
                    </div>
                    <div className="text-[9px] font-bold uppercase tracking-wider text-slate-400">RAM</div>
                  </div>
                  <div>
                    <div className={`text-sm font-black tabular-nums ${bw != null && bw >= 85 ? "text-red-600" : "text-navy dark:text-white"}`}>
                      {bw != null ? `${bw.toFixed(0)}%` : "—"}
                    </div>
                    <div className="text-[9px] font-bold uppercase tracking-wider text-slate-400">BW</div>
                  </div>
                </div>

                {/* Bottom diagnostics badges */}
                <div className="flex items-center gap-1.5 flex-wrap text-[10px] font-bold">
                  {ac.critical > 0 && (
                    <span className="px-2 py-0.5 rounded-full bg-red-100 text-red-700 dark:bg-red-500/20 dark:text-red-300">
                      {ac.critical} crit
                    </span>
                  )}
                  {ac.warning > 0 && (
                    <span className="px-2 py-0.5 rounded-full bg-amber-100 text-amber-800 dark:bg-amber-500/20 dark:text-amber-300">
                      {ac.warning} warn
                    </span>
                  )}
                  {totalAlerts === 0 && (
                    <span className="px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-300">
                      No active alerts
                    </span>
                  )}
                  {downPorts > 0 && (
                    <span className="px-2 py-0.5 rounded-full bg-orange-100 text-orange-700 dark:bg-orange-500/20 dark:text-orange-300">
                      {downPorts} ports down
                    </span>
                  )}
                  {errs != null && errs > 0 && (
                    <span className="px-2 py-0.5 rounded-full bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300 ml-auto tabular-nums">
                      {errs.toLocaleString()} errs
                    </span>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* Right column: Ports Down & Offline/Degraded summary */}
      <div className="hidden lg:flex w-80 flex-col shrink-0 border-l border-slate-200 dark:border-slate-800 pl-5 min-h-0 gap-4">
        <div className="flex-1 min-h-0 flex flex-col">
          <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2.5">
            Ports Down ({totalDownPorts})
          </h2>
          {totalDownPorts === 0 ? (
            <div className="rounded-xl border border-dashed border-emerald-200 dark:border-emerald-900/50 bg-emerald-50/40 dark:bg-emerald-950/10 p-4 text-xs font-semibold text-emerald-700 dark:text-emerald-400">
              All monitored ports are up.
            </div>
          ) : (
            <div className="flex-1 min-h-0 overflow-y-auto space-y-1.5">
              {(summary?.down_ports || []).slice(0, 18).map((p, idx) => (
                <div
                  key={idx}
                  className="rounded-lg bg-white dark:bg-slate-900/60 border border-amber-200/80 dark:border-amber-500/25 px-3 py-2 flex items-center justify-between gap-2 text-xs shadow-sm"
                >
                  <span className="font-bold text-navy dark:text-white truncate">{p.hostname}</span>
                  <span className="font-mono text-[11px] text-amber-700 dark:text-amber-300 shrink-0">{p.interface}</span>
                </div>
              ))}
            </div>
          )}
        </div>

        {summary?.offline_devices && summary.offline_devices.length > 0 && (
          <div className="min-h-0 flex flex-col max-h-48">
            <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2">
              Offline &amp; Degraded ({summary.offline_devices.length})
            </h2>
            <div className="flex-1 min-h-0 overflow-y-auto space-y-1.5">
              {summary.offline_devices.map((d) => (
                <div key={d.id} className="rounded-lg bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 px-3 py-2 shadow-sm">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-bold text-xs truncate">{d.hostname}</span>
                    <span className={`text-[10px] uppercase font-bold px-1.5 py-0.5 rounded border shrink-0 ${d.status === "offline" ? "bg-red-50 text-red-700 border-red-300 dark:bg-red-500/20 dark:text-red-300 dark:border-red-500/40" : "bg-amber-50 text-amber-700 border-amber-300 dark:bg-amber-500/20 dark:text-amber-300 dark:border-amber-500/40"}`}>{d.status}</span>
                  </div>
                  {d.last_seen && <div className="text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">Last seen: {timeAgo(d.last_seen)} ago</div>}
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

function FleetPanel({ summary }: { summary: DashboardSummary | null }) {
  if (!summary) {
    return <div className="h-full flex items-center justify-center text-slate-400 dark:text-slate-600 text-xl font-bold">Loading fleet metrics…</div>;
  }
  return (
    <div className="h-full flex flex-col gap-4 min-h-0">
      <TrendChart history={summary.fleet_health_history} height={92} />
      <div className="flex-1 min-h-0 grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-4">
        <div className="min-h-0 flex flex-col">
          <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2">Top CPU</h2>
          <div className="flex-1 min-h-0 overflow-y-auto space-y-2">
            {summary.top_cpu_devices.length === 0 ? (
              <div className="text-slate-400 dark:text-slate-600 text-sm">No data.</div>
            ) : (
              summary.top_cpu_devices.slice(0, 8).map((d) => (
                <div key={d.hostname} className="flex items-center justify-between gap-2 rounded-lg bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 px-3 py-2 shadow-sm">
                  <span className="text-sm font-bold truncate">
                    {d.hostname}
                    {d.tenant_name && <span className="ml-2 text-[10px] font-normal text-slate-500 dark:text-slate-400">({d.tenant_name})</span>}
                  </span>
                  <div className="flex items-center gap-2 shrink-0">
                    <Sparkline data={d.cpu_history} color={d.cpu >= 90 ? "#ef4444" : d.cpu >= 75 ? "#f59e0b" : "#2563eb"} width={44} height={18} />
                    <span className={`text-sm font-black tabular-nums ${d.cpu >= 90 ? "text-red-600 dark:text-red-400" : d.cpu >= 75 ? "text-amber-600 dark:text-amber-400" : "text-slate-600 dark:text-slate-300"}`}>
                      {d.cpu.toFixed(0)}%
                    </span>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
        <div className="min-h-0 flex flex-col">
          <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2">Top Memory</h2>
          <div className="flex-1 min-h-0 overflow-y-auto space-y-2">
            {summary.top_memory_devices.length === 0 ? (
              <div className="text-slate-400 dark:text-slate-600 text-sm">No data.</div>
            ) : (
              summary.top_memory_devices.slice(0, 8).map((d) => (
                <div key={d.hostname} className="flex items-center justify-between gap-2 rounded-lg bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 px-3 py-2 shadow-sm">
                  <span className="text-sm font-bold truncate">
                    {d.hostname}
                    {d.tenant_name && <span className="ml-2 text-[10px] font-normal text-slate-500 dark:text-slate-400">({d.tenant_name})</span>}
                  </span>
                  <div className="flex items-center gap-2 shrink-0">
                    <Sparkline data={d.memory_history} color={d.memory >= 90 ? "#ef4444" : d.memory >= 75 ? "#f59e0b" : "#8b5cf6"} width={44} height={18} />
                    <span className={`text-sm font-black tabular-nums ${d.memory >= 90 ? "text-red-600 dark:text-red-400" : d.memory >= 75 ? "text-amber-600 dark:text-amber-400" : "text-slate-600 dark:text-slate-300"}`}>
                      {d.memory.toFixed(0)}%
                    </span>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
        <div className="min-h-0 flex flex-col">
          <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2">Top Bandwidth</h2>
          <div className="flex-1 min-h-0 overflow-y-auto space-y-2">
            {summary.top_bandwidth_devices.length === 0 ? (
              <div className="text-slate-400 dark:text-slate-600 text-sm">No data.</div>
            ) : (
              summary.top_bandwidth_devices.slice(0, 8).map((d) => (
                <div key={d.hostname} className="flex items-center justify-between gap-2 rounded-lg bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 px-3 py-2 shadow-sm">
                  <span className="text-sm font-bold truncate">
                    {d.hostname}
                    {d.tenant_name && <span className="ml-2 text-[10px] font-normal text-slate-500 dark:text-slate-400">({d.tenant_name})</span>}
                  </span>
                  <div className="flex items-center gap-2 shrink-0">
                    <Sparkline data={d.bandwidth_history} color={d.bandwidth >= 90 ? "#ef4444" : d.bandwidth >= 75 ? "#f59e0b" : "#0ea5e9"} width={44} height={18} />
                    <span className={`text-sm font-black tabular-nums ${d.bandwidth >= 90 ? "text-red-600 dark:text-red-400" : d.bandwidth >= 75 ? "text-amber-600 dark:text-amber-400" : "text-slate-600 dark:text-slate-300"}`}>
                      {d.bandwidth.toFixed(0)}%
                    </span>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
        <div className="min-h-0 flex flex-col gap-4">
          <div className="min-h-0 flex-1 flex flex-col">
            <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2">
              Uplinks{" "}
              {summary.uplink_availability && (
                <span className="text-slate-400 dark:text-slate-500 normal-case font-medium">
                  ({summary.uplink_availability.uplinks_up}/{summary.uplink_availability.uplinks_total} up
                  {summary.uplink_availability.uptime_pct !== null ? `, ${summary.uplink_availability.uptime_pct.toFixed(1)}% ${summary.uplink_availability.window_days}d` : ""})
                </span>
              )}
            </h2>
            <div className="flex-1 min-h-0 overflow-y-auto space-y-2">
              {summary.uplinks.length === 0 ? (
                <div className="text-slate-400 dark:text-slate-600 text-sm">No uplinks configured.</div>
              ) : (
                summary.uplinks.slice(0, 4).map((u) => (
                  <div key={u.hostname + (u.role || "")} className="rounded-lg bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 px-3 py-2 shadow-sm">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-sm font-bold truncate">
                        {u.hostname}
                        {u.tenant_name && <span className="ml-2 text-[10px] font-normal text-slate-500 dark:text-slate-400">({u.tenant_name})</span>}
                      </span>
                      <span className={`w-2 h-2 rounded-full shrink-0 ${STATUS_DOT[u.status] || STATUS_DOT.unknown}`} />
                    </div>
                    <div className="flex items-center justify-between text-[11px] text-slate-500 dark:text-slate-400 mt-0.5">
                      <span>{u.role || "uplink"}</span>
                      <div className="flex items-center gap-1.5">
                        <Sparkline data={u.history} color={u.utilization_pct >= 90 ? "#ef4444" : u.utilization_pct >= 75 ? "#f59e0b" : "#10b981"} width={36} height={14} fill={false} />
                        <span className="tabular-nums">{u.utilization_pct.toFixed(0)}% · {formatBps(u.throughput_bps)}</span>
                      </div>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
          <div className="min-h-0 flex-1 flex flex-col">
            <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2">Top Errors</h2>
            <div className="flex-1 min-h-0 overflow-y-auto space-y-2">
              {summary.top_error_devices.length === 0 ? (
                <div className="text-slate-400 dark:text-slate-600 text-sm">No data.</div>
              ) : (
                summary.top_error_devices.slice(0, 4).map((d) => (
                  <div key={d.hostname} className="flex items-center justify-between rounded-lg bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 px-3 py-2 shadow-sm">
                    <span className="text-sm font-bold truncate">
                      {d.hostname}
                      {d.tenant_name && <span className="ml-2 text-[10px] font-normal text-slate-500 dark:text-slate-400">({d.tenant_name})</span>}
                    </span>
                    <span className="text-sm font-black text-amber-600 dark:text-amber-400 tabular-nums">
                      {d.interface_errors}
                    </span>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

function OpsPanel({
  incidents,
  devicesById,
  summary,
}: {
  incidents: Incident[];
  devicesById: Record<string, string>;
  summary: DashboardSummary | null;
}) {
  void devicesById;
  return (
    <div className="h-full grid grid-cols-1 lg:grid-cols-3 gap-5 min-h-0">
      <div className="min-h-0 flex flex-col">
        <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-3">Open Incidents ({incidents.length})</h2>
        {incidents.length === 0 ? (
          <div className="flex-1 rounded-xl border-2 border-dashed border-slate-200 dark:border-slate-800 flex items-center justify-center text-slate-400 dark:text-slate-600 text-base font-bold">
            No open incidents.
          </div>
        ) : (
          <div className="flex-1 min-h-0 overflow-y-auto space-y-2">
            {incidents.map((inc) => (
              <div key={inc.id} className="rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900/60 px-4 py-3 flex items-center gap-4 shadow-sm">
                <span className={`text-[11px] font-bold px-2 py-0.5 rounded-full border shrink-0 ${INCIDENT_SEVERITY_BADGE[inc.severity] || INCIDENT_SEVERITY_BADGE.minor}`}>
                  {inc.severity.toUpperCase()}
                </span>
                <div className="min-w-0 flex-1">
                  <div className="font-bold truncate">
                    {inc.title}
                    {inc.tenant_name && <span className="ml-2 text-xs font-normal text-indigo-600 dark:text-indigo-400">({inc.tenant_name})</span>}
                  </div>
                  <div className="text-xs text-slate-500 dark:text-slate-400">
                    {inc.alert_ids.length} alert{inc.alert_ids.length === 1 ? "" : "s"} · status: {inc.status.replace(/_/g, " ")}
                  </div>
                </div>
                <div className="text-xs text-slate-500 dark:text-slate-400 shrink-0">open {timeAgo(inc.detected_at || inc.created_at)}</div>
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="min-h-0 flex flex-col gap-4">
        <div>
          <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2">Deployment Activity</h2>
          <div className="grid grid-cols-3 gap-2">
            <div className="rounded-lg bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 px-3 py-2.5 shadow-sm">
              <div className="text-xl font-black tabular-nums">{summary?.active_deployments ?? "—"}</div>
              <div className="text-[10px] uppercase tracking-wider text-slate-500 dark:text-slate-400 font-bold">In flight</div>
            </div>
            <div className="rounded-lg bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 px-3 py-2.5 shadow-sm">
              <div className={`text-xl font-black tabular-nums ${(summary?.failed_deployments ?? 0) > 0 ? "text-red-600 dark:text-red-400" : ""}`}>{summary?.failed_deployments ?? "—"}</div>
              <div className="text-[10px] uppercase tracking-wider text-slate-500 dark:text-slate-400 font-bold">Failed</div>
            </div>
            <div className="rounded-lg bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 px-3 py-2.5 shadow-sm">
              <div className="text-xl font-black tabular-nums">{summary?.deployment_success_rate !== undefined ? `${summary.deployment_success_rate.toFixed(0)}%` : "—"}</div>
              <div className="text-[10px] uppercase tracking-wider text-slate-500 dark:text-slate-400 font-bold">Success rate</div>
            </div>
          </div>
        </div>

        <div className="min-h-0 flex-1 flex flex-col">
          <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2">Recent Config Backups</h2>
          <div className="flex-1 min-h-0 overflow-y-auto space-y-1.5">
            {!summary || summary.recent_backups.length === 0 ? (
              <div className="text-slate-400 dark:text-slate-600 text-sm">No recent backups.</div>
            ) : (
              summary.recent_backups.slice(0, 6).map((b) => (
                <div key={b.id} className="flex items-center justify-between text-xs bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 rounded-lg px-3 py-2 shadow-sm">
                  <span className="font-bold truncate">{b.hostname}</span>
                  <span className="text-slate-500 dark:text-slate-400 tabular-nums shrink-0">{timeAgo(b.created_at)} ago</span>
                </div>
              ))
            )}
          </div>
        </div>
      </div>

      <div className="min-h-0 flex flex-col gap-4">
        <div className="min-h-0 flex-1 flex flex-col">
          <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2">Recent Automation</h2>
          <div className="flex-1 min-h-0 overflow-y-auto space-y-1.5">
            {!summary || summary.recent_protocol_operations.length === 0 ? (
              <div className="text-slate-400 dark:text-slate-600 text-sm">No recent automation runs.</div>
            ) : (
              summary.recent_protocol_operations.slice(0, 6).map((op) => (
                <div key={op.id} className="flex items-center justify-between text-xs bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 rounded-lg px-3 py-2 gap-2 shadow-sm">
                  <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${op.success ? "bg-emerald-500" : "bg-red-500"}`} />
                  <span className="font-bold truncate flex-1">{op.device_hostname} · {op.protocol} {op.operation}</span>
                  <span className="text-slate-500 dark:text-slate-400 tabular-nums shrink-0">{timeAgo(op.created_at)} ago</span>
                </div>
              ))
            )}
          </div>
        </div>
        <div className="min-h-0 flex-1 flex flex-col">
          <h2 className="text-xs font-extrabold text-slate-600 dark:text-slate-300 uppercase tracking-wider mb-2">Recent Reboots</h2>
          <div className="flex-1 min-h-0 overflow-y-auto space-y-1.5">
            {!summary || summary.recent_reboots.length === 0 ? (
              <div className="text-slate-400 dark:text-slate-600 text-sm">No recent reboots.</div>
            ) : (
              summary.recent_reboots.slice(0, 6).map((r) => (
                <div key={r.hostname} className="flex items-center justify-between text-xs bg-white border border-slate-200 dark:bg-slate-900/60 dark:border-slate-800 rounded-lg px-3 py-2 gap-2 shadow-sm">
                  <span className="w-1.5 h-1.5 rounded-full shrink-0 bg-amber-400" />
                  <span className="font-bold truncate flex-1">
                    {r.hostname}
                    {r.tenant_name && <span className="ml-2 text-[10px] font-normal text-slate-500 dark:text-slate-400">({r.tenant_name})</span>}
                  </span>
                  <span className="text-slate-500 dark:text-slate-400 tabular-nums shrink-0">Up {Math.floor(r.uptime_seconds / 60)}m</span>
                </div>
              ))
            )}
          </div>
        </div>
      </div>
    </div>
  );
}