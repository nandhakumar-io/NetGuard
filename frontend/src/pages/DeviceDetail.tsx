import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api } from "../lib/api";
import { useAuth, isAdmin } from "../lib/auth";
import { DeviceOverview, DeviceTimelineEvent } from "../lib/types";
import { useToast, errorMessage } from "../lib/toast";
import StatCard from "../components/StatCard";

interface DeviceChokeSummary {
  switch: {
    choke_score: number;
    severity: string;
    is_spof: boolean;
    downstream_impacted: number;
    bottleneck_tags: string[];
    recommended_actions: string[];
  };
  constrained_links: Array<{
    if_descr: string;
    utilization_pct: number | null;
    choke_score: number;
    bottleneck_tags: string[];
  }>;
}

interface ConnectionDiagResult {
  steps: Array<{ name: string; success: boolean; detail: string }>;
  overall_success: boolean;
  status_before: string;
  status_after: string;
  fix_applied: boolean;
  fix_detail?: string | null;
}

interface FhrpPoeResult {
  fhrp_groups: Array<{
    protocol: string;
    group_id: string;
    if_index: string;
    state: string;
    virtual_ip?: string | null;
  }>;
  fhrp_issues: Array<{
    protocol: string;
    group_id: string;
    issue: string;
    detail: string;
  }>;
  poe: {
    pses: Array<{ pse_index: string; consumption_mw: number; usage_threshold_percent?: number | null }>;
    powered_port_count: number;
  } | null;
}

// Health/alerts/drift/syslog/deployments used to live on four separate
// pages, so triaging "why is this device unhealthy" meant tab-hopping
// between them and correlating timestamps by hand. This page is the
// single-panel answer: current health, recent-source counts, and one
// merged timeline (GET /devices/{id}/overview), reachable directly from
// Alert Center / Incidents instead of starting a fresh hunt each time.

const HEALTH_COLOR_STYLE: Record<string, string> = {
  green: "bg-risklow/10 text-risklow border-risklow/20",
  yellow: "bg-riskmed/10 text-riskmed border-riskmed/20",
  red: "bg-riskcrit/10 text-riskcrit border-riskcrit/20",
  gray: "bg-slate-100 text-slate-500 border-slate-200",
  unknown: "bg-slate-100 text-slate-500 border-slate-200",
};

const EVENT_STYLE: Record<DeviceTimelineEvent["kind"], { icon: string; label: string }> = {
  alert_raised: { icon: "🚨", label: "Alert" },
  alert_resolved: { icon: "✅", label: "Alert resolved" },
  config_drift: { icon: "🔀", label: "Config drift" },
  syslog: { icon: "🖥️", label: "Syslog" },
  deployment: { icon: "🚀", label: "Deployment" },
};

const SEVERITY_DOT: Record<DeviceTimelineEvent["severity"], string> = {
  critical: "bg-riskcrit",
  warning: "bg-riskmed",
  info: "bg-brandblue",
};

const WINDOW_OPTIONS = [
  { hours: 24, label: "24h" },
  { hours: 72, label: "3d" },
  { hours: 24 * 7, label: "7d" },
  { hours: 24 * 30, label: "30d" },
];

function timeAgo(iso: string): string {
  const diffMs = Date.now() - new Date(iso).getTime();
  const mins = Math.floor(diffMs / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.floor(hrs / 24)}d ago`;
}

export default function DeviceDetail() {
  const { deviceId } = useParams<{ deviceId: string }>();
  const navigate = useNavigate();
  const { user } = useAuth();
  const admin = isAdmin(user);
  const toast = useToast();

  const [overview, setOverview] = useState<DeviceOverview | null>(null);
  const [choke, setChoke] = useState<DeviceChokeSummary | null>(null);
  const [hours, setHours] = useState(72);
  const [loading, setLoading] = useState(true);
  const [kindFilter, setKindFilter] = useState<DeviceTimelineEvent["kind"] | "all">("all");

  const [diagBusy, setDiagBusy] = useState(false);
  const [diagResult, setDiagResult] = useState<ConnectionDiagResult | null>(null);
  const [pollBusy, setPollBusy] = useState(false);
  const [fhrpBusy, setFhrpBusy] = useState(false);
  const [fhrpResult, setFhrpResult] = useState<FhrpPoeResult | null>(null);

  const loadOverview = useCallback(() => {
    if (!deviceId) return;
    setLoading(true);
    api
      .get<DeviceOverview>(`/devices/${deviceId}/overview`, { params: { hours } })
      .then((res) => setOverview(res.data))
      .catch((err) => toast.error(errorMessage(err, "Failed to load device overview")))
      .finally(() => setLoading(false));
    api
      .get<DeviceChokeSummary>(`/choke-points/devices/${deviceId}`, { params: { lookback_hours: Math.min(168, hours) } })
      .then((res) => setChoke(res.data))
      .catch(() => setChoke(null));
  }, [deviceId, hours, toast]);

  useEffect(() => {
    loadOverview();
  }, [loadOverview]);

  const runTestAndFix = async () => {
    if (!deviceId) return;
    setDiagBusy(true);
    try {
      const res = await api.post<ConnectionDiagResult>(`/devices/${deviceId}/connection/test-and-fix`);
      setDiagResult(res.data);
      if (res.data.fix_applied) {
        toast.success(`Status updated: ${res.data.status_before} → ${res.data.status_after}`);
        loadOverview();
      } else {
        toast.info(`Diagnostics completed (${res.data.overall_success ? "healthy" : "issues found"}).`);
      }
    } catch (err) {
      toast.error(errorMessage(err, "Connection diagnostic failed"));
    } finally {
      setDiagBusy(false);
    }
  };

  const runLivePoll = async () => {
    if (!deviceId) return;
    setPollBusy(true);
    try {
      await api.post(`/devices/${deviceId}/metrics/poll`);
      toast.success("Live telemetry poll completed.");
      loadOverview();
    } catch (err) {
      toast.error(errorMessage(err, "On-demand poll failed"));
    } finally {
      setPollBusy(false);
    }
  };

  const runFhrpPoe = async () => {
    if (!deviceId) return;
    setFhrpBusy(true);
    try {
      const res = await api.get<FhrpPoeResult>(`/devices/${deviceId}/fhrp-poe`);
      setFhrpResult(res.data);
    } catch (err) {
      toast.error(errorMessage(err, "FHRP/PoE check failed"));
    } finally {
      setFhrpBusy(false);
    }
  };

  if (loading && !overview) {
    return <div className="p-8 text-sm text-slate-400">Loading device overview…</div>;
  }
  if (!overview) {
    return <div className="p-8 text-sm text-slate-400">Device not found.</div>;
  }

  const healthColor = overview.health?.health_color || "unknown";
  const events = overview.timeline.filter((e) => kindFilter === "all" || e.kind === kindFilter);

  return (
    <div className="p-6 space-y-6 max-w-5xl mx-auto">
      <div className="flex items-start justify-between gap-4 flex-wrap">
        <div>
          <button
            onClick={() => navigate(-1)}
            className="text-xs font-medium text-slate-400 hover:text-navy dark:hover:text-white mb-2"
          >
            ← Back
          </button>
          <div className="flex items-center gap-3 flex-wrap">
            <h1 className="text-2xl font-bold text-navy dark:text-white">{overview.hostname}</h1>
            <span
              className={`text-xs font-bold uppercase tracking-wide px-2.5 py-1 rounded-full border ${HEALTH_COLOR_STYLE[healthColor]}`}
            >
              {healthColor}
              {overview.health?.health_score != null ? ` · ${overview.health.health_score}` : ""}
            </span>
          </div>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
            {overview.ip_address} · {overview.vendor} · {overview.status}
          </p>
        </div>

        <div className="flex items-center gap-1 bg-slate-100 dark:bg-slate-800 rounded-lg p-1">
          {WINDOW_OPTIONS.map((w) => (
            <button
              key={w.hours}
              onClick={() => setHours(w.hours)}
              className={`text-xs font-semibold px-3 py-1.5 rounded-md transition-colors ${
                hours === w.hours
                  ? "bg-white dark:bg-slate-700 text-navy dark:text-white shadow-sm"
                  : "text-slate-500 hover:text-navy dark:hover:text-white"
              }`}
            >
              {w.label}
            </button>
          ))}
        </div>
      </div>

      {/* Emergency Triage & Live Diagnostics Bar */}
      <div className="bg-white dark:bg-slate-900 rounded-xl border border-slate-200 dark:border-slate-700 p-4 shadow-sm space-y-3">
        <div className="flex items-center justify-between gap-3 flex-wrap">
          <span className="text-xs font-bold uppercase tracking-wider text-slate-400">
            Emergency Triage & Live Diagnostics
          </span>
          <div className="flex items-center gap-2 flex-wrap">
            <button
              onClick={runTestAndFix}
              disabled={diagBusy}
              className="text-xs font-semibold px-3 py-1.5 rounded-lg bg-brandblue text-white hover:bg-navy disabled:opacity-50"
            >
              {diagBusy ? "Probing…" : "Test & Fix Connection"}
            </button>
            {admin && (
              <>
                <button
                  onClick={runLivePoll}
                  disabled={pollBusy}
                  className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-800 disabled:opacity-50"
                >
                  {pollBusy ? "Polling…" : "Poll Live Metrics"}
                </button>
                <button
                  onClick={runFhrpPoe}
                  disabled={fhrpBusy}
                  className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-800 disabled:opacity-50"
                >
                  {fhrpBusy ? "Checking…" : "Check FHRP / PoE"}
                </button>
              </>
            )}
            <Link
              to={`/devices/config?device=${deviceId}`}
              className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-orange-300 dark:border-orange-700 text-orange-700 dark:text-orange-300 bg-orange-50 dark:bg-orange-950/30 hover:bg-orange-100"
            >
              Config / Rollback
            </Link>
            <Link
              to="/path-trace"
              className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-800"
            >
              Path Trace
            </Link>
          </div>
        </div>

        {diagResult && (
          <div className="border-t border-slate-100 dark:border-slate-800 pt-3 space-y-2 text-xs">
            <div className="flex items-center gap-2 flex-wrap">
              <span className={`font-bold ${diagResult.overall_success ? "text-risklow" : "text-riskcrit"}`}>
                {diagResult.overall_success ? "Reachable" : "Connection Issues Detected"}
              </span>
              <span className="font-mono text-slate-500">
                Status: {diagResult.status_before} → {diagResult.status_after}
              </span>
              {diagResult.fix_detail && <span className="text-brandblue font-medium">{diagResult.fix_detail}</span>}
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
              {diagResult.steps.map((s, idx) => (
                <div key={idx} className="rounded-lg border border-slate-200 dark:border-slate-700 px-3 py-2">
                  <span className={s.success ? "text-risklow font-bold" : "text-riskcrit font-bold"}>
                    {s.success ? "✓" : "✕"} {s.name}
                  </span>
                  <p className="text-slate-500 dark:text-slate-400 mt-0.5">{s.detail}</p>
                </div>
              ))}
            </div>
          </div>
        )}

        {fhrpResult && (
          <div className="border-t border-slate-100 dark:border-slate-800 pt-3 grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
            <div>
              <p className="font-bold text-navy dark:text-white mb-1">
                HSRP / VRRP / GLBP ({fhrpResult.fhrp_groups.length})
              </p>
              {fhrpResult.fhrp_issues.length > 0 && (
                <div className="mb-2 space-y-1">
                  {fhrpResult.fhrp_issues.map((iss, i) => (
                    <p key={i} className="text-riskcrit font-semibold">
                      ⚠ {iss.protocol.toUpperCase()} grp {iss.group_id}: {iss.detail}
                    </p>
                  ))}
                </div>
              )}
              {fhrpResult.fhrp_groups.length === 0 ? (
                <p className="text-slate-400">No FHRP groups reported by SNMP.</p>
              ) : (
                <div className="space-y-1">
                  {fhrpResult.fhrp_groups.map((g, i) => (
                    <p key={i} className="font-mono text-slate-600 dark:text-slate-300">
                      {g.protocol.toUpperCase()} #{g.group_id} (if {g.if_index}): <b>{g.state}</b>
                      {g.virtual_ip ? ` · VIP ${g.virtual_ip}` : ""}
                    </p>
                  ))}
                </div>
              )}
            </div>
            <div>
              <p className="font-bold text-navy dark:text-white mb-1">PoE Power Budget</p>
              {!fhrpResult.poe ? (
                <p className="text-slate-400">No PoE PSE telemetry reported by SNMP.</p>
              ) : (
                <div className="space-y-1">
                  <p className="text-slate-600 dark:text-slate-300">
                    Powered ports: <b>{fhrpResult.poe.powered_port_count}</b>
                  </p>
                  {fhrpResult.poe.pses.map((pse) => (
                    <p key={pse.pse_index} className="font-mono text-slate-600 dark:text-slate-300">
                      PSE #{pse.pse_index}: {(pse.consumption_mw / 1000).toFixed(1)} W
                      {pse.usage_threshold_percent != null ? ` (threshold ${pse.usage_threshold_percent}%)` : ""}
                    </p>
                  ))}
                </div>
              )}
            </div>
          </div>
        )}
      </div>

      <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
        <StatCard label="Active Alerts" value={overview.active_alert_count} accent={overview.active_alert_count > 0 ? "red" : "green"} />
        <StatCard label={`Drift (${hours}h)`} value={overview.drift_count} accent={overview.drift_count > 0 ? "amber" : "green"} />
        <StatCard label={`Notable Syslog (${hours}h)`} value={overview.notable_syslog_count} accent={overview.notable_syslog_count > 0 ? "amber" : "green"} />
        <StatCard label={`Config Changes (${hours}h)`} value={overview.deployment_count} accent="blue" />
      </div>

      {choke && (
        <div className="bg-white dark:bg-slate-900 rounded-xl border border-slate-200 dark:border-slate-700 p-4 shadow-sm flex items-start justify-between gap-4 flex-wrap">
          <div className="space-y-1.5">
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-xs font-bold uppercase tracking-wider text-slate-400">Choke-Point Profile</span>
              <span className="font-mono text-xs font-bold text-navy dark:text-white">
                Score {choke.switch.choke_score}/100 ({choke.switch.severity})
              </span>
              {choke.switch.is_spof && (
                <span className="text-[10px] font-bold uppercase px-2 py-0.5 rounded-full bg-red-50 text-riskcrit border border-red-200 dark:bg-red-950/40 dark:border-red-800">
                  SPOF · {choke.switch.downstream_impacted} downstream
                </span>
              )}
            </div>
            {choke.switch.bottleneck_tags.length > 0 ? (
              <div className="flex flex-wrap gap-1.5">
                {choke.switch.bottleneck_tags.map((t) => (
                  <span key={t} className="font-mono text-[10px] font-semibold px-2 py-0.5 rounded bg-amber-50 dark:bg-amber-950/40 text-amber-700 dark:text-amber-300">
                    {t}
                  </span>
                ))}
              </div>
            ) : (
              <p className="text-xs text-slate-400">No active bottleneck tags detected on this device.</p>
            )}
          </div>
          <Link to="/choke-points" className="text-xs font-semibold text-brandblue hover:underline shrink-0">
            Choke-Point Monitor →
          </Link>
        </div>
      )}

      <div className="bg-white dark:bg-slate-900 rounded-xl border border-slate-200 dark:border-slate-700 shadow-sm">
        <div className="flex items-center justify-between px-5 py-4 border-b border-slate-100 dark:border-slate-800 flex-wrap gap-3">
          <h2 className="font-semibold text-navy dark:text-white text-sm">Timeline</h2>
          <div className="flex items-center gap-1.5 flex-wrap">
            {(["all", "alert_raised", "config_drift", "syslog", "deployment"] as const).map((k) => (
              <button
                key={k}
                onClick={() => setKindFilter(k)}
                className={`text-[11px] font-semibold px-2.5 py-1 rounded-full transition-colors ${
                  kindFilter === k
                    ? "bg-navy text-white dark:bg-white dark:text-navy"
                    : "bg-slate-100 dark:bg-slate-800 text-slate-500 hover:text-navy dark:hover:text-white"
                }`}
              >
                {k === "all" ? "All" : EVENT_STYLE[k].label}
              </button>
            ))}
          </div>
        </div>

        <div className="divide-y divide-slate-100 dark:divide-slate-800">
          {events.length === 0 && (
            <p className="px-5 py-8 text-center text-sm text-slate-400">
              No {kindFilter === "all" ? "" : `${EVENT_STYLE[kindFilter].label.toLowerCase()} `}events in the last {hours}h.
            </p>
          )}
          {events.map((e) => (
            <div key={`${e.kind}-${e.ref_id}-${e.occurred_at}`} className="flex items-start gap-3 px-5 py-3.5">
              <span className={`mt-1.5 w-2 h-2 rounded-full shrink-0 ${SEVERITY_DOT[e.severity]}`} />
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="text-sm">{EVENT_STYLE[e.kind].icon}</span>
                  <span className="text-[11px] font-bold uppercase tracking-wide text-slate-400">
                    {EVENT_STYLE[e.kind].label}
                  </span>
                  <span className="text-[11px] text-slate-400">{timeAgo(e.occurred_at)}</span>
                </div>
                <p className="text-sm font-medium text-navy dark:text-white mt-0.5">{e.title}</p>
                <p className="text-sm text-slate-500 dark:text-slate-400 mt-0.5 break-words">{e.detail}</p>
              </div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}