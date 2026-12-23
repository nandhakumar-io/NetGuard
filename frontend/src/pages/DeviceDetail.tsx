import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api } from "../lib/api";
import { useAuth, isAdmin } from "../lib/auth";
import { DeviceOverview, DeviceTimelineEvent } from "../lib/types";
import { useToast, errorMessage } from "../lib/toast";
import StatCard from "../components/StatCard";

interface ConnectionDiagResult {
  steps: Array<{ name: string; success: boolean; detail: string }>;
  overall_success: boolean;
  status_before: string;
  status_after: string;
  fix_applied: boolean;
  fix_detail?: string | null;
}

interface OpticalReading {
  id?: string;
  sensor_index: string;
  interface_name: string;
  tx_power_dbm?: number | null;
  rx_power_dbm?: number | null;
  temperature_c?: number | null;
  bias_ma?: number | null;
  status: string;
}

interface MacEntry {
  id?: string;
  mac_address: string;
  ip_address?: string | null;
  vlan_id?: number | null;
  if_index?: string | null;
  interface_name?: string | null;
  is_trunk: boolean;
  last_seen_at?: string;
}

interface DeviceAdvisory {
  cve_id: string;
  severity: string;
  cvss: number;
  title: string;
  fixed_version: string;
  mitigation: string;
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
  const canOperate = admin || user?.role === "network_engineer" || user?.role === "noc_engineer";
  const toast = useToast();

  const [overview, setOverview] = useState<DeviceOverview | null>(null);
  const [hours, setHours] = useState(72);
  const [loading, setLoading] = useState(true);
  const [kindFilter, setKindFilter] = useState<DeviceTimelineEvent["kind"] | "all">("all");

  const [diagBusy, setDiagBusy] = useState(false);
  const [diagResult, setDiagResult] = useState<ConnectionDiagResult | null>(null);
  const [pollBusy, setPollBusy] = useState(false);
  const [fhrpBusy, setFhrpBusy] = useState(false);
  const [fhrpResult, setFhrpResult] = useState<FhrpPoeResult | null>(null);
  const [optics, setOptics] = useState<OpticalReading[]>([]);
  const [opticsBusy, setOpticsBusy] = useState(false);
  const [macEntries, setMacEntries] = useState<MacEntry[]>([]);
  const [macBusy, setMacBusy] = useState(false);
  const [hideTrunks, setHideTrunks] = useState(true);
  const [advisories, setAdvisories] = useState<DeviceAdvisory[]>([]);
  const [cyclingPort, setCyclingPort] = useState<string | null>(null);
  const [portTab, setPortTab] = useState<"optical" | "normal">("optical");
  const [macSearch, setMacSearch] = useState("");
  const [ifaceStatuses, setIfaceStatuses] = useState<Array<{ if_descr: string; status: string }>>([]);
  const [ifaceMetrics, setIfaceMetrics] = useState<Array<{ if_descr: string; speed_bps?: number | null; utilization_pct?: number | null; errors?: number | null; error_delta?: number | null }>>([]);

  const loadOverview = useCallback(() => {
    if (!deviceId) return;
    setLoading(true);
    api
      .get<DeviceOverview>(`/devices/${deviceId}/overview`, { params: { hours } })
      .then((res) => setOverview(res.data))
      .catch((err) => toast.error(errorMessage(err, "Failed to load device overview")))
      .finally(() => setLoading(false));
    api
      .get<OpticalReading[]>(`/devices/${deviceId}/optics`)
      .then((res) => setOptics(res.data))
      .catch(() => setOptics([]));
    api
      .get<Array<{ if_descr: string; status: string }>>(`/devices/${deviceId}/interfaces`)
      .then((res) => setIfaceStatuses(res.data || []))
      .catch(() => setIfaceStatuses([]));
    api
      .get<Array<{ if_descr: string; speed_bps?: number | null; utilization_pct?: number | null; errors?: number | null; error_delta?: number | null }>>(`/devices/${deviceId}/metrics/interfaces`)
      .then((res) => setIfaceMetrics(res.data || []))
      .catch(() => setIfaceMetrics([]));
    api
      .get<MacEntry[]>(`/devices/${deviceId}/mac-table`, { params: { include_trunks: !hideTrunks } })
      .then((res) => setMacEntries(res.data))
      .catch(() => setMacEntries([]));
    api
      .get<{ advisories: DeviceAdvisory[] }>(`/devices/${deviceId}/advisories`)
      .then((res) => setAdvisories(res.data.advisories || []))
      .catch(() => setAdvisories([]));
    api
      .get<FhrpPoeResult>(`/devices/${deviceId}/fhrp-poe`)
      .then((res) => setFhrpResult(res.data))
      .catch(() => setFhrpResult(null));
  }, [deviceId, hours, hideTrunks, toast]);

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

  const runOpticsPoll = async () => {
    if (!deviceId) return;
    setOpticsBusy(true);
    try {
      const res = await api.post<OpticalReading[]>(`/devices/${deviceId}/optics/poll`);
      setOptics(res.data);
      toast.success(`Polled ${res.data.length} optical transceiver(s).`);
    } catch (err) {
      toast.error(errorMessage(err, "Optical DOM poll failed"));
    } finally {
      setOpticsBusy(false);
    }
  };

  const runMacSync = async () => {
    if (!deviceId) return;
    setMacBusy(true);
    try {
      await api.post(`/devices/${deviceId}/mac-table/sync`);
      const res = await api.get<MacEntry[]>(`/devices/${deviceId}/mac-table`, {
        params: { include_trunks: !hideTrunks },
      });
      setMacEntries(res.data);
      toast.success(`Synced ${res.data.length} MAC entry(s).`);
    } catch (err) {
      toast.error(errorMessage(err, "MAC table sync failed"));
    } finally {
      setMacBusy(false);
    }
  };

  const cyclePoePort = async (iface: string) => {
    if (!deviceId) return;
    setCyclingPort(iface);
    try {
      await api.post(`/devices/${deviceId}/ports/${encodeURIComponent(iface)}/poe-cycle`);
      toast.success(`PoE cycled on ${iface}.`);
    } catch (err) {
      toast.error(errorMessage(err, `Failed to cycle PoE on ${iface}`));
    } finally {
      setCyclingPort(null);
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

  // Separate real optical transceivers (fiber interfaces or non-zero DOM telemetry)
  // from normal copper/unpopulated ports reporting 0 dBm / 0°C.
  const isOpticalPort = (o: OpticalReading) => {
    const name = (o.interface_name || "").toLowerCase();
    const looksFiber = /^(xe|et|te|fo|hu|twe|sfp|qsfp|xge|10ge|25ge|40ge|100ge|fc)/.test(name);
    const hasSignal =
      (o.rx_power_dbm != null && o.rx_power_dbm !== 0) ||
      (o.tx_power_dbm != null && o.tx_power_dbm !== 0) ||
      (o.temperature_c != null && o.temperature_c !== 0);
    return looksFiber || hasSignal;
  };
  const opticalPorts = optics.filter(isOpticalPort);
  const normalPorts = optics.filter((o) => !isOpticalPort(o));

  return (
    <div className="p-6 space-y-6 w-full">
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

      {advisories.length > 0 && (
        <div className="bg-red-50 dark:bg-red-950/20 rounded-xl border border-red-200 dark:border-red-800 p-4 shadow-sm space-y-2">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-bold uppercase tracking-wider text-riskcrit">
              Security Advisories Matched ({advisories.length})
            </span>
            <Link to="/firmware-upgrades" className="text-xs font-semibold text-brandblue hover:underline">
              Schedule Firmware Upgrade →
            </Link>
          </div>
          <div className="space-y-1.5 text-xs">
            {advisories.map((adv) => (
              <div key={adv.cve_id} className="bg-white/80 dark:bg-slate-900/70 rounded-lg border border-red-200/70 dark:border-red-900 px-3 py-2">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="font-mono font-bold text-riskcrit">{adv.cve_id}</span>
                  <span className="uppercase text-[10px] font-bold px-1.5 py-0.5 rounded bg-red-100 text-red-700 dark:bg-red-950 dark:text-red-300">
                    {adv.severity} · CVSS {adv.cvss}
                  </span>
                  <span className="font-semibold text-navy dark:text-white">{adv.title}</span>
                  <span className="text-slate-500 ml-auto font-mono">Fixed in {adv.fixed_version}</span>
                </div>
                <p className="text-slate-600 dark:text-slate-300 mt-1">{adv.mitigation}</p>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Optical Transceivers (DOM) — separated from normal/copper ports, full width */}
      <div className="bg-white dark:bg-slate-900 rounded-xl border border-slate-200 dark:border-slate-700 shadow-sm overflow-hidden">
        <div className="px-5 py-3.5 border-b border-slate-100 dark:border-slate-800 flex items-center justify-between gap-3 flex-wrap">
          <div className="flex items-center gap-3 flex-wrap">
            <h2 className="font-semibold text-navy dark:text-white text-sm">
              Transceivers &amp; Port Telemetry
            </h2>
            <div className="flex rounded-lg bg-slate-100 dark:bg-slate-800 p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setPortTab("optical")}
                className={`px-3 py-1 rounded-md font-semibold transition-colors ${
                  portTab === "optical"
                    ? "bg-white dark:bg-slate-700 text-navy dark:text-white shadow-sm"
                    : "text-slate-500 hover:text-navy dark:hover:text-white"
                }`}
              >
                Optical Transceivers ({opticalPorts.length})
              </button>
              <button
                type="button"
                onClick={() => setPortTab("normal")}
                className={`px-3 py-1 rounded-md font-semibold transition-colors ${
                  portTab === "normal"
                    ? "bg-white dark:bg-slate-700 text-navy dark:text-white shadow-sm"
                    : "text-slate-500 hover:text-navy dark:hover:text-white"
                }`}
              >
                Copper / Unpopulated ({normalPorts.length})
              </button>
            </div>
          </div>
          <button
            onClick={runOpticsPoll}
            disabled={opticsBusy}
            className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-800 disabled:opacity-50 transition-colors"
          >
            {opticsBusy ? "Polling…" : "Poll Optics"}
          </button>
        </div>

        {(() => {
          const rows = portTab === "optical" ? opticalPorts : normalPorts;
          if (rows.length === 0) {
            return (
              <p className="px-5 py-8 text-center text-xs text-slate-400">
                {portTab === "optical"
                  ? "No active fiber/SFP optical transceivers detected with DOM telemetry on this device."
                  : "No normal/copper or unpopulated ports reported."}
              </p>
            );
          }
          const norm = (name: string) => name.trim().toLowerCase().replace(/\.\d+$/, "");
          const statusMap = new Map<string, string>();
          for (const s of ifaceStatuses) {
            statusMap.set(s.if_descr.trim().toLowerCase(), s.status);
            statusMap.set(norm(s.if_descr), s.status);
          }
          const metricMap = new Map<string, { speed_bps?: number | null; utilization_pct?: number | null; errors?: number | null; error_delta?: number | null }>();
          for (const m of ifaceMetrics) {
            metricMap.set(m.if_descr.trim().toLowerCase(), m);
            metricMap.set(norm(m.if_descr), m);
          }
          const formatSpeed = (bps?: number | null) => {
            if (!bps || bps <= 0) return "—";
            if (bps >= 1_000_000_000) return `${Math.round((bps / 1_000_000_000) * 10) / 10}G`;
            if (bps >= 1_000_000) return `${Math.round(bps / 1_000_000)}M`;
            if (bps >= 1_000) return `${Math.round(bps / 1_000)}K`;
            return `${bps} bps`;
          };

          return (
            <div className="overflow-x-auto max-h-80 overflow-y-auto">
              <table className="w-full text-xs">
                <thead className="sticky top-0 bg-slate-50 dark:bg-slate-800/90 text-left text-slate-500 dark:text-slate-400 uppercase tracking-wider text-[10px]">
                  <tr>
                    <th className="py-2.5 px-5">Interface</th>
                    <th className="py-2.5 px-4">Type</th>
                    {portTab === "optical" ? (
                      <>
                        <th className="py-2.5 px-4">Rx Power (dBm)</th>
                        <th className="py-2.5 px-4">Tx Power (dBm)</th>
                        <th className="py-2.5 px-4">Temperature</th>
                      </>
                    ) : (
                      <>
                        <th className="py-2.5 px-4">Link Status</th>
                        <th className="py-2.5 px-4">Link Speed</th>
                        <th className="py-2.5 px-4">Utilization</th>
                        <th className="py-2.5 px-4">Errors</th>
                      </>
                    )}
                    <th className="py-2.5 px-5 text-right">State</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800 font-mono">
                  {rows.map((o, idx) => {
                    const keyLow = o.interface_name.trim().toLowerCase();
                    const linkStatus = statusMap.get(keyLow) ?? statusMap.get(norm(o.interface_name)) ?? null;
                    const metric = metricMap.get(keyLow) ?? metricMap.get(norm(o.interface_name)) ?? null;
                    const errCount = metric?.error_delta ?? metric?.errors ?? null;
                    const utilPct = metric?.utilization_pct ?? null;
                    const displayState =
                      portTab === "normal" && linkStatus === "down"
                        ? "down"
                        : o.status;
                    return (
                      <tr
                        key={o.id || `${o.sensor_index}-${idx}`}
                        className="hover:bg-slate-50/70 dark:hover:bg-slate-800/40 transition-colors"
                      >
                        <td className="py-2.5 px-5 font-semibold text-navy dark:text-white">{o.interface_name}</td>
                        <td className="py-2.5 px-4 font-sans">
                          <span
                            className={`text-[10px] font-semibold px-2 py-0.5 rounded-full ${
                              portTab === "optical"
                                ? "bg-indigo-50 text-indigo-700 dark:bg-indigo-950/50 dark:text-indigo-300"
                                : "bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-400"
                            }`}
                          >
                            {portTab === "optical" ? "Optical / SFP" : "Copper / No DOM"}
                          </span>
                        </td>
                        {portTab === "optical" ? (
                          <>
                            <td className={`py-2.5 px-4 ${o.rx_power_dbm != null && o.rx_power_dbm < -15 && o.rx_power_dbm !== 0 ? "text-red-600 font-bold" : ""}`}>
                              {o.rx_power_dbm ?? "—"}
                            </td>
                            <td className="py-2.5 px-4">{o.tx_power_dbm ?? "—"}</td>
                            <td className={`py-2.5 px-4 ${o.temperature_c != null && o.temperature_c >= 65 ? "text-amber-600 font-bold" : ""}`}>
                              {o.temperature_c != null ? `${o.temperature_c}°C` : "—"}
                            </td>
                          </>
                        ) : (
                          <>
                            <td className="py-2.5 px-4 font-sans">
                              {linkStatus ? (
                                <span className={`text-[10px] font-bold uppercase px-2 py-0.5 rounded-full ${
                                  linkStatus === "up"
                                    ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300"
                                    : "bg-red-50 text-red-700 dark:bg-red-950/50 dark:text-red-300"
                                }`}>
                                  {linkStatus}
                                </span>
                              ) : (
                                "—"
                              )}
                            </td>
                            <td className="py-2.5 px-4">{formatSpeed(metric?.speed_bps)}</td>
                            <td className={`py-2.5 px-4 ${utilPct != null && utilPct >= 80 ? "text-red-600 font-bold" : utilPct != null && utilPct >= 60 ? "text-amber-600 font-bold" : ""}`}>
                              {utilPct != null ? `${utilPct.toFixed(1)}%` : "—"}
                            </td>
                            <td className={`py-2.5 px-4 ${errCount != null && errCount > 0 ? "text-amber-600 font-bold" : ""}`}>
                              {errCount != null ? errCount : "—"}
                            </td>
                          </>
                        )}
                        <td className="py-2.5 px-5 text-right">
                          <span
                            className={`px-2 py-0.5 rounded-full text-[10px] font-sans font-bold uppercase ${
                              displayState === "critical" || displayState === "down"
                                ? "bg-red-100 text-red-700 dark:bg-red-950/60 dark:text-red-300"
                                : displayState === "warning"
                                  ? "bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300"
                                  : "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300"
                            }`}
                          >
                            {displayState}
                          </span>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          );
        })()}
      </div>

      {/* End-Host MAC / Switchport Tracker — full width with search */}
      <div className="bg-white dark:bg-slate-900 rounded-xl border border-slate-200 dark:border-slate-700 shadow-sm overflow-hidden">
        <div className="px-5 py-3.5 border-b border-slate-100 dark:border-slate-800 flex items-center justify-between gap-3 flex-wrap">
          <h2 className="font-semibold text-navy dark:text-white text-sm">
            End-Host MAC / Port Table ({macEntries.length})
          </h2>
          <div className="flex items-center gap-3 flex-wrap">
            <input
              type="text"
              value={macSearch}
              onChange={(e) => setMacSearch(e.target.value)}
              placeholder="Filter port, MAC, IP, or VLAN…"
              className="text-xs rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 px-3 py-1.5 w-56 outline-none focus:ring-2 focus:ring-brandblue/40"
            />
            <label className="text-xs text-slate-500 flex items-center gap-1.5 cursor-pointer">
              <input
                type="checkbox"
                checked={hideTrunks}
                onChange={(e) => setHideTrunks(e.target.checked)}
                className="rounded border-slate-300 accent-brandblue"
              />
              Access ports only
            </label>
            <button
              onClick={runMacSync}
              disabled={macBusy}
              className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-800 disabled:opacity-50 transition-colors"
            >
              {macBusy ? "Syncing…" : "Sync MACs"}
            </button>
          </div>
        </div>
        {(() => {
          const q = macSearch.trim().toLowerCase();
          const filteredMacs = q
            ? macEntries.filter(
                (m) =>
                  (m.interface_name || "").toLowerCase().includes(q) ||
                  (m.mac_address || "").toLowerCase().includes(q) ||
                  (m.ip_address || "").toLowerCase().includes(q) ||
                  String(m.vlan_id ?? "").includes(q)
              )
            : macEntries;
          if (filteredMacs.length === 0) {
            return (
              <p className="px-5 py-8 text-center text-xs text-slate-400">
                {macEntries.length === 0 ? "No MAC entries synced yet." : "No entries match your filter."}
              </p>
            );
          }
          return (
            <div className="overflow-x-auto max-h-80 overflow-y-auto">
              <table className="w-full text-xs">
                <thead className="sticky top-0 bg-slate-50 dark:bg-slate-800/90 text-left text-slate-500 dark:text-slate-400 uppercase tracking-wider text-[10px]">
                  <tr>
                    <th className="py-2.5 px-5">Port</th>
                    <th className="py-2.5 px-4">Mode</th>
                    <th className="py-2.5 px-4">MAC Address</th>
                    <th className="py-2.5 px-4">IP Address</th>
                    <th className="py-2.5 px-4">VLAN</th>
                    <th className="py-2.5 px-4">PoE</th>
                    {canOperate && <th className="py-2.5 px-5 text-right">Action</th>}
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800 font-mono">
                  {filteredMacs.slice(0, 100).map((m, idx) => {
                    const poeSupported = Boolean(fhrpResult?.poe);
                    return (
                      <tr
                        key={m.id || `${m.mac_address}-${idx}`}
                        className="hover:bg-slate-50/70 dark:hover:bg-slate-800/40 transition-colors"
                      >
                        <td className="py-2.5 px-5 font-semibold text-navy dark:text-white">
                          {m.interface_name || m.if_index || "—"}
                        </td>
                        <td className="py-2.5 px-4 font-sans">
                          <span
                            className={`text-[10px] font-bold uppercase px-2 py-0.5 rounded-full ${
                              m.is_trunk
                                ? "bg-indigo-50 text-indigo-700 dark:bg-indigo-950/50 dark:text-indigo-300"
                                : "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300"
                            }`}
                          >
                            {m.is_trunk ? "Trunk" : "Access"}
                          </span>
                        </td>
                        <td className="py-2.5 px-4">{m.mac_address}</td>
                        <td className="py-2.5 px-4">{m.ip_address || "—"}</td>
                        <td className="py-2.5 px-4">{m.vlan_id ?? "—"}</td>
                        <td className="py-2.5 px-4 font-sans">
                          {(() => {
                            const ifLow = (m.interface_name || "").toLowerCase();
                            const isFiberOrLag = /^(xe-|et-|te\d|sfp|qsfp|ae\d|po\d|port-channel|bond)/.test(ifLow);
                            const isNonPoePort = m.is_trunk || isFiberOrLag || !poeSupported;
                            const totalMw = (fhrpResult?.poe?.pses || []).reduce(
                              (sum, p) => sum + (p.consumption_mw || 0),
                              0
                            );
                            const poweredCount = fhrpResult?.poe?.powered_port_count ?? 0;

                            if (isNonPoePort) {
                              return (
                                <span
                                  title={
                                    m.is_trunk
                                      ? "Trunk port — PoE disabled/N/A"
                                      : isFiberOrLag
                                      ? "Fiber/high-speed/LAG interface — does not carry PoE"
                                      : "Switch does not report PoE capability"
                                  }
                                  className="text-[10px] font-semibold px-2 py-0.5 rounded-full bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400"
                                >
                                  Non-PoE
                                </span>
                              );
                            }

                            if (poweredCount > 0 || totalMw > 0) {
                              return (
                                <span
                                  title={`Switch PoE active: ${poweredCount} powered port(s), ${(totalMw / 1000).toFixed(1)}W total draw`}
                                  className="text-[10px] font-semibold px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300"
                                >
                                  {totalMw > 0 ? `PoE · ${(totalMw / 1000).toFixed(1)}W` : "PoE · Active"}
                                </span>
                              );
                            }

                            return (
                              <span
                                title="Switch supports PoE; 0W currently drawn"
                                className="text-[10px] font-semibold px-2 py-0.5 rounded-full bg-amber-50 text-amber-700 dark:bg-amber-950/40 dark:text-amber-300"
                              >
                                PoE · Idle (0W)
                              </span>
                            );
                          })()}
                        </td>
                        {canOperate && (
                          <td className="py-2.5 px-5 text-right">
                            {m.interface_name && !m.is_trunk && poeSupported ? (
                              <button
                                onClick={() => cyclePoePort(m.interface_name!)}
                                disabled={cyclingPort === m.interface_name}
                                className="text-[10px] font-sans font-semibold px-2.5 py-1 rounded-md bg-amber-50 text-amber-700 border border-amber-200 hover:bg-amber-100 dark:bg-amber-950/40 dark:text-amber-300 dark:border-amber-800 disabled:opacity-50"
                              >
                                {cyclingPort === m.interface_name ? "Cycling…" : "Cycle PoE"}
                              </button>
                            ) : (
                              <span className="text-[10px] font-sans text-slate-400">—</span>
                            )}
                          </td>
                        )}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
              {filteredMacs.length > 100 && (
                <p className="px-5 py-2 text-[11px] text-slate-400 border-t border-slate-100 dark:border-slate-800">
                  Showing first 100 of {filteredMacs.length} matching entries. Use the filter above to narrow results.
                </p>
              )}
            </div>
          );
        })()}
      </div>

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