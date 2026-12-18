import { Fragment, useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../lib/api";
import { useAuth, isAdmin } from "../lib/auth";
import { useToast, errorMessage } from "../lib/toast";

interface BottleneckTagMeta {
  tag: string;
  scope: "link" | "switch";
  severity: "critical" | "high" | "medium";
  weight: number;
  title: string;
  threshold: string;
  description: string;
  remediation: string;
}

interface ChokeLink {
  device_id: string;
  hostname: string | null;
  site: string | null;
  device_role: string | null;
  layer: string;
  if_index: string;
  if_descr: string;
  speed_bps: number | null;
  utilization_pct: number | null;
  errors: number;
  error_delta: number;
  flap_count_24h: number;
  is_inter_switch: boolean;
  is_bridge_spof: boolean;
  downstream_impacted: number;
  peer_device_id: string | null;
  peer_hostname: string | null;
  peer_port: string | null;
  port_mode: string | null;
  choke_score: number;
  severity: "critical" | "high" | "medium" | "healthy";
  bottleneck_tags: string[];
}

interface ChokeSwitch {
  device_id: string;
  hostname: string;
  ip_address: string;
  vendor: string | null;
  model: string | null;
  site: string;
  block: string | null;
  rack: string | null;
  device_role: string | null;
  layer: string;
  status: string;
  is_uplink: boolean;
  is_spof: boolean;
  downstream_impacted: number;
  peer_switch_count: number;
  choke_score: number;
  severity: "critical" | "high" | "medium" | "healthy";
  bottleneck_tags: string[];
  node_tags: string[];
  affected_ports_count: number;
  total_ports_monitored: number;
  max_utilization_pct: number;
  total_interface_errors: number;
  flap_count_24h: number;
  cpu_utilization_pct: number | null;
  memory_utilization_pct: number | null;
  temperature_celsius: number | null;
  attached_aps: number;
  ap_clients: number;
  active_alerts: number;
  top_constrained_ports: ChokeLink[];
  recommended_actions: string[];
}

interface SiteHotspot {
  site: string;
  total_switches: number;
  constrained_switches: number;
  critical_switches: number;
  max_choke_score: number;
  top_tags: string[];
}

interface LayerStats {
  switches: number;
  constrained: number;
  critical: number;
}

interface ChokePointsResponse {
  generated_at: string;
  analysis_ms: number;
  lookback_hours: number;
  cached: boolean;
  summary: {
    total_switches: number;
    total_links_evaluated: number;
    constrained_switches: number;
    constrained_links: number;
    critical_switches: number;
    high_switches: number;
    medium_switches: number;
    healthy_switches: number;
    spof_switches: number;
    tag_counts: Record<string, number>;
    layer_breakdown: Record<string, LayerStats>;
    site_hotspots: SiteHotspot[];
  };
  switches: ChokeSwitch[];
  choke_links: ChokeLink[];
  tag_catalog: BottleneckTagMeta[];
}

interface DeviceChokeDetail {
  switch: ChokeSwitch;
  constrained_links: ChokeLink[];
  tag_details: BottleneckTagMeta[];
}

const SEVERITY_BADGE: Record<string, string> = {
  critical: "bg-red-50 text-riskcrit border-red-200 dark:bg-red-950/40 dark:border-red-800",
  high: "bg-orange-50 text-orange-600 border-orange-200 dark:bg-orange-950/40 dark:border-orange-800 dark:text-orange-400",
  medium: "bg-amber-50 text-riskmed border-amber-200 dark:bg-amber-950/40 dark:border-amber-800",
  healthy: "bg-emerald-50 text-risklow border-emerald-200 dark:bg-emerald-950/40 dark:border-emerald-800",
};

function formatSpeed(bps: number | null): string {
  if (!bps || bps <= 0) return "—";
  if (bps >= 1_000_000_000) return `${(bps / 1_000_000_000).toFixed(bps % 1_000_000_000 === 0 ? 0 : 1)}G`;
  if (bps >= 1_000_000) return `${Math.round(bps / 1_000_000)}M`;
  return `${Math.round(bps / 1_000)}K`;
}

export default function ChokePoints() {
  const { user } = useAuth();
  const admin = isAdmin(user);
  const toast = useToast();

  const [data, setData] = useState<ChokePointsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [syncing, setSyncing] = useState(false);

  const [tab, setTab] = useState<"switches" | "links" | "catalog">("switches");
  const [lookbackHours, setLookbackHours] = useState(24);
  const [severityFilter, setSeverityFilter] = useState<string>("");
  const [tagFilter, setTagFilter] = useState<string>("");
  const [siteFilter, setSiteFilter] = useState<string>("");
  const [roleFilter, setRoleFilter] = useState<string>("");
  const [minScore, setMinScore] = useState<number>(0);
  const [onlyConstrained, setOnlyConstrained] = useState(false);
  const [search, setSearch] = useState("");

  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [deviceDetail, setDeviceDetail] = useState<Record<string, DeviceChokeDetail>>({});
  const [detailLoadingId, setDetailLoadingId] = useState<string | null>(null);

  const load = useCallback(
    async (refresh = false) => {
      setLoading(true);
      try {
        const res = await api.get<ChokePointsResponse>("/choke-points", {
          params: {
            lookback_hours: lookbackHours,
            severity: severityFilter || undefined,
            tag: tagFilter || undefined,
            site: siteFilter || undefined,
            device_role: roleFilter || undefined,
            min_score: minScore || undefined,
            only_constrained: onlyConstrained || undefined,
            limit: 500,
            refresh,
          },
        });
        setData(res.data);
      } catch (err) {
        toast.error(errorMessage(err, "Failed to load campus choke-point analysis"));
      } finally {
        setLoading(false);
      }
    },
    [lookbackHours, severityFilter, tagFilter, siteFilter, roleFilter, minScore, onlyConstrained, toast]
  );

  useEffect(() => {
    load(false);
  }, [load]);

  const toggleExpand = async (deviceId: string) => {
    if (expandedId === deviceId) {
      setExpandedId(null);
      return;
    }
    setExpandedId(deviceId);
    if (!deviceDetail[deviceId]) {
      setDetailLoadingId(deviceId);
      try {
        const res = await api.get<DeviceChokeDetail>(`/choke-points/devices/${deviceId}`, {
          params: { lookback_hours: lookbackHours },
        });
        setDeviceDetail((prev) => ({ ...prev, [deviceId]: res.data }));
      } catch {
        // Fallback to summary row data already present
      } finally {
        setDetailLoadingId(null);
      }
    }
  };

  const syncAlerts = async () => {
    setSyncing(true);
    try {
      const res = await api.post<{ alerts_created?: number; alerts_resolved?: number }>(
        "/choke-points/sync-alerts",
        null,
        { params: { lookback_hours: lookbackHours } }
      );
      const created = res.data?.alerts_created ?? 0;
      const resolved = res.data?.alerts_resolved ?? 0;
      toast.success(`Choke-point alerts synced (${created} raised/updated, ${resolved} resolved).`);
      load(true);
    } catch (err) {
      toast.error(errorMessage(err, "Failed to sync choke-point alerts"));
    } finally {
      setSyncing(false);
    }
  };

  const tagMetaMap = useMemo(() => {
    const map: Record<string, BottleneckTagMeta> = {};
    for (const item of data?.tag_catalog || []) {
      map[item.tag] = item;
    }
    return map;
  }, [data]);

  const visibleSwitches = useMemo(() => {
    const list = data?.switches || [];
    const q = search.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      (s) =>
        s.hostname.toLowerCase().includes(q) ||
        s.ip_address.toLowerCase().includes(q) ||
        (s.site || "").toLowerCase().includes(q) ||
        s.bottleneck_tags.some((t) => t.toLowerCase().includes(q))
    );
  }, [data, search]);

  const visibleLinks = useMemo(() => {
    const list = data?.choke_links || [];
    const q = search.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      (l) =>
        (l.hostname || "").toLowerCase().includes(q) ||
        l.if_descr.toLowerCase().includes(q) ||
        (l.peer_hostname || "").toLowerCase().includes(q) ||
        l.bottleneck_tags.some((t) => t.toLowerCase().includes(q))
    );
  }, [data, search]);

  const summary = data?.summary;

  const exportCsv = () => {
    const csvCell = (val: unknown) => `"${String(val ?? "").replace(/"/g, '""')}"`;
    const rows: string[] = [];
    if (tab === "links") {
      rows.push(["hostname", "if_descr", "peer_hostname", "peer_port", "speed_bps", "utilization_pct", "errors", "error_delta", "flap_count_24h", "is_bridge_spof", "downstream_impacted", "choke_score", "severity", "bottleneck_tags"].map(csvCell).join(","));
      for (const lk of visibleLinks) {
        rows.push([lk.hostname, lk.if_descr, lk.peer_hostname, lk.peer_port, lk.speed_bps, lk.utilization_pct, lk.errors, lk.error_delta, lk.flap_count_24h, lk.is_bridge_spof, lk.downstream_impacted, lk.choke_score, lk.severity, lk.bottleneck_tags.join(";")].map(csvCell).join(","));
      }
    } else {
      rows.push(["hostname", "ip_address", "site", "layer", "choke_score", "severity", "is_spof", "downstream_impacted", "max_utilization_pct", "total_interface_errors", "flap_count_24h", "bottleneck_tags"].map(csvCell).join(","));
      for (const sw of visibleSwitches) {
        rows.push([sw.hostname, sw.ip_address, sw.site, sw.layer, sw.choke_score, sw.severity, sw.is_spof, sw.downstream_impacted, sw.max_utilization_pct, sw.total_interface_errors, sw.flap_count_24h, sw.bottleneck_tags.join(";")].map(csvCell).join(","));
      }
    }
    const blob = new Blob([rows.join("\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `choke-points-${tab}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-start justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-2xl font-bold text-navy dark:text-white tracking-tight">
            Campus Choke-Point Monitor
          </h1>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-0.5">
            Real-time bottleneck ranking, SPOF blast-radius detection, and exact identifier tags across switched campus infrastructure.
          </p>
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          {data && (
            <span className="text-[11px] font-mono text-slate-500 dark:text-slate-400 bg-slate-100 dark:bg-slate-800 px-2.5 py-1.5 rounded-lg">
              {data.analysis_ms} ms {data.cached ? "· cached (15s)" : "· live"}
            </span>
          )}
          <select
            value={lookbackHours}
            onChange={(e) => setLookbackHours(Number(e.target.value))}
            className="border border-slate-300 dark:border-slate-600 rounded-lg px-2.5 py-1.5 text-xs font-medium bg-white dark:bg-slate-800 text-navy dark:text-white"
          >
            <option value={6}>Last 6h</option>
            <option value={24}>Last 24h</option>
            <option value={72}>Last 72h</option>
            <option value={168}>Last 7d</option>
          </select>
          <button
            onClick={exportCsv}
            disabled={!data || tab === "catalog"}
            className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 text-navy dark:text-white hover:bg-slate-50 dark:hover:bg-slate-700 disabled:opacity-50"
          >
            ⭳ Export CSV
          </button>
          <button
            onClick={() => load(true)}
            disabled={loading}
            className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 text-navy dark:text-white hover:bg-slate-50 dark:hover:bg-slate-700 disabled:opacity-50"
          >
            {loading ? "Analyzing…" : "↻ Live Refresh"}
          </button>
          {admin && (
            <button
              onClick={syncAlerts}
              disabled={syncing}
              className="text-xs font-semibold px-3.5 py-1.5 rounded-lg bg-brandblue text-white hover:bg-navy shadow-sm disabled:opacity-50"
            >
              {syncing ? "Syncing…" : "Sync Alerts"}
            </button>
          )}
        </div>
      </div>

      {/* Executive Summary Cards */}
      {summary && (
        <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3">
          {[
            { label: "Total Switches", value: summary.total_switches, color: "text-navy dark:text-white" },
            {
              label: "Constrained",
              value: summary.constrained_switches,
              color: summary.constrained_switches > 0 ? "text-amber-600" : "text-risklow",
            },
            {
              label: "Critical",
              value: summary.critical_switches,
              color: summary.critical_switches > 0 ? "text-riskcrit" : "text-slate-400",
            },
            {
              label: "SPOF Bridges",
              value: summary.spof_switches,
              color: summary.spof_switches > 0 ? "text-orange-600" : "text-slate-400",
            },
            {
              label: "Choke Links",
              value: summary.constrained_links,
              color: summary.constrained_links > 0 ? "text-brandblue" : "text-slate-400",
            },
            { label: "Links Evaluated", value: summary.total_links_evaluated, color: "text-slate-600 dark:text-slate-300" },
          ].map((c) => (
            <div
              key={c.label}
              className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 px-4 py-3 shadow-sm"
            >
              <p className="text-[10px] font-semibold uppercase tracking-wider text-slate-400">{c.label}</p>
              <p className={`text-2xl font-bold mt-0.5 ${c.color}`}>{c.value}</p>
            </div>
          ))}
        </div>
      )}

      {/* Layer Breakdown & Site Hotspots */}
      {summary && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-4 shadow-sm">
            <p className="text-xs font-semibold uppercase tracking-wider text-slate-400 mb-3">
              Campus Layer Breakdown
            </p>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
              {Object.entries(summary.layer_breakdown).map(([layer, st]) => {
                const active = roleFilter === layer;
                return (
                  <button
                    key={layer}
                    onClick={() => setRoleFilter(active || layer === "other" ? "" : layer)}
                    className={`text-left rounded-lg border p-2.5 transition-colors ${
                      active
                        ? "border-brandblue bg-blue-50 dark:bg-blue-950/30"
                        : "border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-700/40"
                    }`}
                  >
                    <p className="text-xs font-bold uppercase text-navy dark:text-white">{layer}</p>
                    <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
                      {st.switches} sw · <span className="text-amber-600 font-semibold">{st.constrained}</span> choked
                    </p>
                    {st.critical > 0 && (
                      <p className="text-[10px] font-bold text-riskcrit">{st.critical} critical</p>
                    )}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-4 shadow-sm">
            <p className="text-xs font-semibold uppercase tracking-wider text-slate-400 mb-3">
              Site / Building Hotspots
            </p>
            {summary.site_hotspots.length === 0 ? (
              <p className="text-xs text-slate-400 py-3">No constrained sites detected across the campus.</p>
            ) : (
              <div className="flex flex-wrap gap-2">
                {summary.site_hotspots.map((hs) => {
                  const active = siteFilter === hs.site;
                  return (
                    <button
                      key={hs.site}
                      onClick={() => setSiteFilter(active ? "" : hs.site)}
                      className={`text-left rounded-lg border px-3 py-2 text-xs transition-colors ${
                        active
                          ? "border-brandblue bg-blue-50 dark:bg-blue-950/30"
                          : "border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-700/40"
                      }`}
                    >
                      <span className="font-bold text-navy dark:text-white">{hs.site}</span>{" "}
                      <span className="text-slate-500 dark:text-slate-400">
                        ({hs.constrained_switches}/{hs.total_switches})
                      </span>{" "}
                      <span className="font-mono font-bold text-riskcrit">max {hs.max_choke_score}</span>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Exact Bottleneck Identifier Tag Pills */}
      {summary && Object.keys(summary.tag_counts).length > 0 && (
        <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-4 shadow-sm">
          <div className="flex items-center justify-between mb-2">
            <p className="text-xs font-semibold uppercase tracking-wider text-slate-400">
              Active Bottleneck Identifier Tags
            </p>
            {tagFilter && (
              <button
                onClick={() => setTagFilter("")}
                className="text-xs font-semibold text-brandblue hover:underline"
              >
                Clear tag filter
              </button>
            )}
          </div>
          <div className="flex flex-wrap gap-1.5">
            {Object.entries(summary.tag_counts).map(([tag, count]) => {
              const meta = tagMetaMap[tag];
              const active = tagFilter === tag;
              return (
                <button
                  key={tag}
                  onClick={() => setTagFilter(active ? "" : tag)}
                  title={meta ? `${meta.title}: ${meta.threshold}` : tag}
                  className={`font-mono text-[11px] font-semibold px-2.5 py-1 rounded-full border transition-colors ${
                    active
                      ? "bg-navy text-white border-navy dark:bg-brandblue dark:border-brandblue"
                      : meta?.severity === "critical"
                      ? "bg-red-50 text-riskcrit border-red-200 dark:bg-red-950/30 dark:border-red-800"
                      : "bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/30 dark:border-amber-800 dark:text-amber-300"
                  }`}
                >
                  {tag} ({count})
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* Filter Bar & View Tabs */}
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="inline-flex rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 p-1">
          {[
            { key: "switches", label: `Switches (${visibleSwitches.length})` },
            { key: "links", label: `Constrained Links (${visibleLinks.length})` },
            { key: "catalog", label: `Tag Catalog (${data?.tag_catalog.length ?? 0})` },
          ].map((t) => (
            <button
              key={t.key}
              onClick={() => setTab(t.key as "switches" | "links" | "catalog")}
              className={`px-3 py-1.5 rounded-md text-xs font-semibold transition-colors ${
                tab === t.key
                  ? "bg-brandblue text-white"
                  : "text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-700"
              }`}
            >
              {t.label}
            </button>
          ))}
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Filter hostname, IP, port, tag…"
            className="border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-1.5 text-xs bg-white dark:bg-slate-800 text-navy dark:text-white w-56"
          />
          <select
            value={severityFilter}
            onChange={(e) => setSeverityFilter(e.target.value)}
            className="border border-slate-300 dark:border-slate-600 rounded-lg px-2.5 py-1.5 text-xs bg-white dark:bg-slate-800 text-navy dark:text-white"
          >
            <option value="">All severities</option>
            <option value="critical">Critical</option>
            <option value="high">High</option>
            <option value="medium">Medium</option>
            <option value="healthy">Healthy</option>
          </select>
          <select
            value={minScore}
            onChange={(e) => setMinScore(Number(e.target.value))}
            className="border border-slate-300 dark:border-slate-600 rounded-lg px-2.5 py-1.5 text-xs bg-white dark:bg-slate-800 text-navy dark:text-white"
          >
            <option value={0}>Score: Any (0+)</option>
            <option value={40}>Score 40+ (Alerting)</option>
            <option value={60}>Score 60+ (High)</option>
            <option value={80}>Score 80+ (Critical)</option>
          </select>
          <label className="flex items-center gap-1.5 text-xs font-medium text-slate-600 dark:text-slate-300 bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 rounded-lg px-2.5 py-1.5">
            <input
              type="checkbox"
              checked={onlyConstrained}
              onChange={(e) => setOnlyConstrained(e.target.checked)}
            />
            Constrained only
          </label>
        </div>
      </div>

      {/* Switches Tab */}
      {tab === "switches" && (
        <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 shadow-sm overflow-x-auto">
          <table className="w-full text-left border-collapse">
            <thead>
              <tr className="border-b border-slate-200 dark:border-slate-700 text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                <th className="py-3 px-4">Switch</th>
                <th className="py-3 px-3">Score</th>
                <th className="py-3 px-3">Severity</th>
                <th className="py-3 px-3">Layer / Site</th>
                <th className="py-3 px-3">SPOF / Blast</th>
                <th className="py-3 px-3">Max Util / Err / Flaps</th>
                <th className="py-3 px-4">Exact Bottleneck Tags</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 dark:divide-slate-700/60 text-sm">
              {visibleSwitches.length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-10 text-center text-slate-400 text-sm">
                    {loading ? "Running campus choke-point analysis…" : "No switches match the active filters."}
                  </td>
                </tr>
              ) : (
                visibleSwitches.map((sw) => {
                  const isOpen = expandedId === sw.device_id;
                  const detail = deviceDetail[sw.device_id];
                  const ports = detail?.constrained_links ?? sw.top_constrained_ports;
                  return (
                    <Fragment key={sw.device_id}>
                      <tr
                        onClick={() => toggleExpand(sw.device_id)}
                        className="cursor-pointer hover:bg-slate-50 dark:hover:bg-slate-700/40 transition-colors"
                      >
                        <td className="py-3 px-4">
                          <Link
                            to={`/devices/${sw.device_id}`}
                            onClick={(e) => e.stopPropagation()}
                            className="font-semibold text-navy dark:text-white hover:text-brandblue"
                          >
                            {sw.hostname}
                          </Link>
                          <div className="text-[11px] font-mono text-slate-400">{sw.ip_address}</div>
                        </td>
                        <td className="py-3 px-3 font-mono font-bold text-base text-navy dark:text-white">
                          {sw.choke_score}
                        </td>
                        <td className="py-3 px-3">
                          <span
                            className={`text-[10px] font-bold uppercase px-2 py-0.5 rounded-full border ${
                              SEVERITY_BADGE[sw.severity] || SEVERITY_BADGE.healthy
                            }`}
                          >
                            {sw.severity}
                          </span>
                        </td>
                        <td className="py-3 px-3 text-xs text-slate-600 dark:text-slate-300">
                          <div className="font-semibold uppercase">{sw.layer}</div>
                          <div className="text-slate-400">{sw.site}</div>
                        </td>
                        <td className="py-3 px-3 text-xs">
                          {sw.is_spof ? (
                            <span className="font-bold text-riskcrit">
                              SPOF ({sw.downstream_impacted} downstream)
                            </span>
                          ) : sw.downstream_impacted > 0 ? (
                            <span className="text-slate-600 dark:text-slate-300">
                              {sw.downstream_impacted} downstream
                            </span>
                          ) : (
                            <span className="text-slate-400">—</span>
                          )}
                        </td>
                        <td className="py-3 px-3 text-xs font-mono text-slate-600 dark:text-slate-300">
                          {sw.max_utilization_pct}% · {sw.total_interface_errors} err · {sw.flap_count_24h} flaps
                        </td>
                        <td className="py-3 px-4">
                          <div className="flex flex-wrap gap-1">
                            {sw.bottleneck_tags.length === 0 ? (
                              <span className="text-xs text-slate-400">Healthy</span>
                            ) : (
                              sw.bottleneck_tags.map((tag) => (
                                <span
                                  key={tag}
                                  className="font-mono text-[10px] font-semibold px-2 py-0.5 rounded bg-slate-100 dark:bg-slate-700 text-navy dark:text-slate-200"
                                >
                                  {tag}
                                </span>
                              ))
                            )}
                          </div>
                        </td>
                      </tr>
                      {isOpen && (
                        <tr className="bg-slate-50/70 dark:bg-slate-900/40">
                          <td colSpan={7} className="p-4">
                            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 text-xs">
                              <div>
                                <p className="font-bold text-navy dark:text-white mb-2">
                                  Constrained Ports ({detailLoadingId === sw.device_id ? "loading…" : ports.length})
                                </p>
                                {ports.length === 0 ? (
                                  <p className="text-slate-400">No constrained interfaces on this switch.</p>
                                ) : (
                                  <div className="space-y-1.5">
                                    {ports.map((p) => (
                                      <div
                                        key={`${p.if_index}-${p.if_descr}`}
                                        className="rounded-lg border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 p-2.5"
                                      >
                                        <div className="flex items-center justify-between">
                                          <span className="font-mono font-bold text-navy dark:text-white">
                                            {p.if_descr} ({formatSpeed(p.speed_bps)})
                                            {p.peer_hostname ? ` → ${p.peer_hostname}` : ""}
                                          </span>
                                          <span className="font-mono font-bold text-riskcrit">
                                            Score {p.choke_score} · {p.utilization_pct ?? "—"}%
                                          </span>
                                        </div>
                                        <div className="flex flex-wrap gap-1 mt-1">
                                          {p.bottleneck_tags.map((t) => (
                                            <span key={t} className="font-mono text-[10px] px-1.5 py-0.5 rounded bg-amber-50 dark:bg-amber-950/40 text-amber-700 dark:text-amber-300">
                                              {t}
                                            </span>
                                          ))}
                                        </div>
                                      </div>
                                    ))}
                                  </div>
                                )}
                              </div>
                              <div className="space-y-3">
                                <div>
                                  <p className="font-bold text-navy dark:text-white mb-1">Switch Telemetry & AP Density</p>
                                  <p className="text-slate-600 dark:text-slate-300">
                                    CPU: <b>{sw.cpu_utilization_pct ?? "—"}%</b> · Memory:{" "}
                                    <b>{sw.memory_utilization_pct ?? "—"}%</b> · Temp:{" "}
                                    <b>{sw.temperature_celsius ?? "—"}°C</b> · Attached APs:{" "}
                                    <b>{sw.attached_aps}</b> ({sw.ap_clients} clients) · Active Alerts:{" "}
                                    <b>{sw.active_alerts}</b>
                                  </p>
                                </div>
                                {sw.recommended_actions.length > 0 && (
                                  <div>
                                    <p className="font-bold text-navy dark:text-white mb-1">Recommended Remediations</p>
                                    <ul className="list-disc list-inside space-y-1 text-slate-600 dark:text-slate-300">
                                      {sw.recommended_actions.map((act, idx) => (
                                        <li key={idx}>{act}</li>
                                      ))}
                                    </ul>
                                  </div>
                                )}
                              </div>
                            </div>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      )}

      {/* Links Tab */}
      {tab === "links" && (
        <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 shadow-sm overflow-x-auto">
          <table className="w-full text-left border-collapse">
            <thead>
              <tr className="border-b border-slate-200 dark:border-slate-700 text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                <th className="py-3 px-4">Switch & Interface</th>
                <th className="py-3 px-3">Peer</th>
                <th className="py-3 px-3">Speed</th>
                <th className="py-3 px-3">Util %</th>
                <th className="py-3 px-3">Errors / Flaps</th>
                <th className="py-3 px-3">Score</th>
                <th className="py-3 px-4">Bottleneck Tags</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 dark:divide-slate-700/60 text-sm">
              {visibleLinks.length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-10 text-center text-slate-400">
                    No constrained links match the active filters.
                  </td>
                </tr>
              ) : (
                visibleLinks.map((lk, idx) => (
                  <tr key={`${lk.device_id}-${lk.if_descr}-${idx}`} className="hover:bg-slate-50 dark:hover:bg-slate-700/40">
                    <td className="py-3 px-4">
                      <Link to={`/devices/${lk.device_id}`} className="font-semibold text-navy dark:text-white hover:text-brandblue">
                        {lk.hostname || lk.device_id}
                      </Link>
                      <div className="text-xs font-mono text-slate-500">{lk.if_descr}</div>
                    </td>
                    <td className="py-3 px-3 text-xs text-slate-600 dark:text-slate-300">
                      {lk.peer_hostname ? `${lk.peer_hostname}${lk.peer_port ? ` · ${lk.peer_port}` : ""}` : "—"}
                      {lk.is_bridge_spof && (
                        <div className="text-[10px] font-bold text-riskcrit">
                          BRIDGE SPOF ({lk.downstream_impacted} downstream)
                        </div>
                      )}
                    </td>
                    <td className="py-3 px-3 font-mono text-xs">{formatSpeed(lk.speed_bps)}</td>
                    <td className="py-3 px-3 font-mono text-xs">{lk.utilization_pct ?? "—"}%</td>
                    <td className="py-3 px-3 font-mono text-xs">
                      {lk.errors} (+{lk.error_delta}) / {lk.flap_count_24h}
                    </td>
                    <td className="py-3 px-3 font-mono font-bold">{lk.choke_score}</td>
                    <td className="py-3 px-4">
                      <div className="flex flex-wrap gap-1">
                        {lk.bottleneck_tags.map((tag) => (
                          <span key={tag} className="font-mono text-[10px] font-semibold px-2 py-0.5 rounded bg-slate-100 dark:bg-slate-700">
                            {tag}
                          </span>
                        ))}
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}

      {/* Tag Catalog Tab */}
      {tab === "catalog" && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {(data?.tag_catalog || []).map((t) => (
            <div
              key={t.tag}
              className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-4 shadow-sm space-y-1.5"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-mono text-xs font-bold text-navy dark:text-white">{t.tag}</span>
                <span
                  className={`text-[10px] font-bold uppercase px-2 py-0.5 rounded-full border ${
                    SEVERITY_BADGE[t.severity] || SEVERITY_BADGE.medium
                  }`}
                >
                  {t.scope} · {t.severity}
                </span>
              </div>
              <p className="text-sm font-semibold text-slate-700 dark:text-slate-200">{t.title}</p>
              <p className="text-[11px] font-mono text-brandblue">Trigger: {t.threshold}</p>
              <p className="text-xs text-slate-500 dark:text-slate-400">{t.description}</p>
              <p className="text-xs text-slate-600 dark:text-slate-300 pt-1">
                <b>Remediation:</b> {t.remediation}
              </p>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
