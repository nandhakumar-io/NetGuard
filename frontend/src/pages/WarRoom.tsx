import { useCallback, useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../lib/api";
import { useToast, errorMessage } from "../lib/toast";

interface WarRoomAlert {
  id: string;
  severity: string;
  category: string;
  message: string;
  device_id: string | null;
  acknowledged: boolean;
  resolved: boolean;
  created_at: string | null;
}

interface WarRoomDevice {
  id: string;
  hostname: string;
  ip_address?: string | null;
  status?: string | null;
  device_role?: string | null;
  site: string | null;
  vendor: string | null;
}

interface WarRoomCr {
  id: string;
  status: string;
  priority: string;
  description: string;
  device_id: string;
  created_at: string | null;
}

interface WarRoomConfigChange {
  id: string;
  actor: string;
  action: string;
  device_hostname: string | null;
  result: string;
  detail: string | null;
  change_request_id: string | null;
  created_at: string | null;
}

interface WarRoomPayload {
  anchor: { type: "alert" | "incident"; id: string; title?: string; category?: string };
  alert_group: WarRoomAlert[];
  affected_devices: WarRoomDevice[];
  active_change_requests: WarRoomCr[];
  recent_config_changes: WarRoomConfigChange[];
  slack_summary: string;
}

interface QuickAlertOption {
  id: string;
  severity: string;
  category: string;
  message: string;
  created_at: string;
}

interface QuickIncidentOption {
  id: string;
  title: string;
  severity: string;
  status: string;
}

const STATUS_DOT: Record<string, string> = {
  online: "bg-risklow",
  degraded: "bg-riskmed",
  offline: "bg-riskcrit",
  unknown: "bg-slate-400",
};

export default function WarRoom() {
  const [searchParams, setSearchParams] = useSearchParams();
  const toast = useToast();

  const alertId = searchParams.get("alert_id");
  const incidentId = searchParams.get("incident_id");

  const [lookbackHours, setLookbackHours] = useState(24);
  const [data, setData] = useState<WarRoomPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [posting, setPosting] = useState(false);
  const [copied, setCopied] = useState(false);

  const [activeAlerts, setActiveAlerts] = useState<QuickAlertOption[]>([]);
  const [openIncidents, setOpenIncidents] = useState<QuickIncidentOption[]>([]);

  const loadWarRoom = useCallback(async () => {
    if (!alertId && !incidentId) {
      setData(null);
      return;
    }
    setLoading(true);
    try {
      const res = await api.get<WarRoomPayload>("/war-room", {
        params: {
          alert_id: alertId || undefined,
          incident_id: incidentId || undefined,
          config_change_lookback_hours: lookbackHours,
        },
      });
      setData(res.data);
    } catch (err) {
      toast.error(errorMessage(err, "Failed to assemble war room"));
      setData(null);
    } finally {
      setLoading(false);
    }
  }, [alertId, incidentId, lookbackHours, toast]);

  useEffect(() => {
    loadWarRoom();
  }, [loadWarRoom]);

  useEffect(() => {
    if (alertId || incidentId) return;
    api
      .get<QuickAlertOption[]>("/alerts", { params: { status: "active", limit: 15 } })
      .then((res) => setActiveAlerts(res.data || []))
      .catch(() => {});
    api
      .get<QuickIncidentOption[]>("/incidents")
      .then((res) => setOpenIncidents((res.data || []).filter((i) => i.status !== "closed")))
      .catch(() => {});
  }, [alertId, incidentId]);

  const copySummary = async () => {
    if (!data?.slack_summary) return;
    try {
      await navigator.clipboard.writeText(data.slack_summary);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      toast.error("Clipboard unavailable");
    }
  };

  const postToChannels = async () => {
    if (!alertId && !incidentId) return;
    setPosting(true);
    try {
      await api.post("/war-room/post", {
        alert_id: alertId || null,
        incident_id: incidentId || null,
      });
      toast.success("War-room summary posted to configured Slack/Teams channels.");
    } catch (err) {
      toast.error(errorMessage(err, "Failed to post war-room summary"));
    } finally {
      setPosting(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex items-start justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-2xl font-bold text-navy dark:text-white tracking-tight">
            Incident War Room
          </h1>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-0.5">
            Single-screen outage triage: correlated alerts, impacted devices, in-flight changes, recent config activity, and instant Slack/Teams broadcast.
          </p>
        </div>

        {(alertId || incidentId) && (
          <div className="flex items-center gap-2 flex-wrap">
            <select
              value={lookbackHours}
              onChange={(e) => setLookbackHours(Number(e.target.value))}
              className="border border-slate-300 dark:border-slate-600 rounded-lg px-2.5 py-1.5 text-xs bg-white dark:bg-slate-800 text-navy dark:text-white"
            >
              <option value={6}>Changes: last 6h</option>
              <option value={24}>Changes: last 24h</option>
              <option value={72}>Changes: last 72h</option>
              <option value={168}>Changes: last 7d</option>
            </select>
            <button
              onClick={loadWarRoom}
              disabled={loading}
              className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 hover:bg-slate-50 dark:hover:bg-slate-700 disabled:opacity-50"
            >
              {loading ? "Refreshing…" : "↻ Refresh Live"}
            </button>
            <button
              onClick={() => setSearchParams({})}
              className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-700"
            >
              Switch Incident / Alert
            </button>
          </div>
        )}
      </div>

      {/* Picker when opened without ?alert_id or ?incident_id */}
      {!alertId && !incidentId && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm space-y-3">
            <h2 className="text-sm font-bold uppercase tracking-wider text-slate-400">
              Active Alerts ({activeAlerts.length})
            </h2>
            {activeAlerts.length === 0 ? (
              <p className="text-xs text-slate-400 py-4">No active alerts right now.</p>
            ) : (
              <div className="space-y-2 max-h-96 overflow-y-auto">
                {activeAlerts.map((a) => (
                  <button
                    key={a.id}
                    onClick={() => setSearchParams({ alert_id: a.id })}
                    className="w-full text-left rounded-lg border border-slate-200 dark:border-slate-700 p-3 hover:border-brandblue transition-colors"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs font-bold uppercase text-riskcrit">{a.severity} · {a.category}</span>
                      <span className="text-[11px] text-slate-400">{new Date(a.created_at).toLocaleString()}</span>
                    </div>
                    <p className="text-xs text-navy dark:text-white mt-1 line-clamp-2">{a.message}</p>
                  </button>
                ))}
              </div>
            )}
          </div>

          <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm space-y-3">
            <h2 className="text-sm font-bold uppercase tracking-wider text-slate-400">
              Open Incidents ({openIncidents.length})
            </h2>
            {openIncidents.length === 0 ? (
              <p className="text-xs text-slate-400 py-4">No open incidents right now.</p>
            ) : (
              <div className="space-y-2 max-h-96 overflow-y-auto">
                {openIncidents.map((inc) => (
                  <button
                    key={inc.id}
                    onClick={() => setSearchParams({ incident_id: inc.id })}
                    className="w-full text-left rounded-lg border border-slate-200 dark:border-slate-700 p-3 hover:border-brandblue transition-colors"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-sm text-navy dark:text-white">{inc.title}</span>
                      <span className="text-[10px] font-bold uppercase px-2 py-0.5 rounded-full bg-red-50 text-riskcrit">
                        {inc.severity} · {inc.status.replace(/_/g, " ")}
                      </span>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {loading && !data && (
        <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-10 text-center text-sm text-slate-400">
          Assembling war room…
        </div>
      )}

      {data && (
        <div className="space-y-5">
          {/* Anchor Header */}
          <div className="bg-red-50 dark:bg-red-950/30 border border-red-200 dark:border-red-800 rounded-xl p-4 flex items-center justify-between gap-4 flex-wrap">
            <div>
              <p className="text-[10px] font-bold uppercase tracking-wider text-riskcrit">
                Active {data.anchor.type} War Room
              </p>
              <h2 className="text-lg font-bold text-navy dark:text-white">
                {data.anchor.title || data.anchor.category || data.anchor.id}
              </h2>
              <p className="text-xs text-slate-600 dark:text-slate-300 mt-0.5">
                {data.alert_group.length} correlated alert(s) · {data.affected_devices.length} affected device(s) ·{" "}
                {data.active_change_requests.length} in-flight change(s) · {data.recent_config_changes.length} recent config event(s)
              </p>
            </div>
            <div className="flex items-center gap-2">
              <Link
                to="/choke-points"
                className="text-xs font-semibold px-3 py-1.5 rounded-lg bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 hover:border-brandblue"
              >
                ⚡ Choke-Point Monitor
              </Link>
              <Link
                to="/topology"
                className="text-xs font-semibold px-3 py-1.5 rounded-lg bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 hover:border-brandblue"
              >
                Topology Map
              </Link>
            </div>
          </div>

          {/* Affected Devices */}
          <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm">
            <h3 className="text-xs font-bold uppercase tracking-wider text-slate-400 mb-3">
              Affected Devices ({data.affected_devices.length})
            </h3>
            {data.affected_devices.length === 0 ? (
              <p className="text-xs text-slate-400">No devices attached to these alerts.</p>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
                {data.affected_devices.map((d) => (
                  <div
                    key={d.id}
                    className="rounded-lg border border-slate-200 dark:border-slate-700 p-3 flex items-start justify-between gap-2"
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className={`w-2 h-2 rounded-full ${STATUS_DOT[d.status || "unknown"] || STATUS_DOT.unknown}`} />
                        <Link to={`/devices/${d.id}`} className="font-semibold text-sm text-navy dark:text-white hover:text-brandblue truncate">
                          {d.hostname}
                        </Link>
                      </div>
                      <p className="text-xs font-mono text-slate-400 mt-0.5">
                        {d.ip_address || "—"} {d.vendor ? `· ${d.vendor}` : ""} {d.device_role ? `· ${d.device_role}` : ""}
                      </p>
                      {d.site && <p className="text-[11px] text-slate-400">{d.site}</p>}
                    </div>
                    <div className="flex flex-col items-end gap-1 shrink-0 text-[11px] font-semibold">
                      <Link to={`/devices/${d.id}`} className="text-brandblue hover:underline">
                        Triage →
                      </Link>
                      <Link to={`/devices/config?device=${d.id}`} className="text-orange-600 hover:underline">
                        Config / Rollback
                      </Link>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
            {/* In-Flight Change Requests */}
            <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm">
              <h3 className="text-xs font-bold uppercase tracking-wider text-slate-400 mb-3">
                In-Flight Change Requests ({data.active_change_requests.length})
              </h3>
              {data.active_change_requests.length === 0 ? (
                <p className="text-xs text-slate-400">No active/deploying change requests touching these devices.</p>
              ) : (
                <div className="space-y-2">
                  {data.active_change_requests.map((cr) => (
                    <div key={cr.id} className="rounded-lg border border-amber-200 dark:border-amber-800 bg-amber-50/50 dark:bg-amber-950/20 p-3 text-xs">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-bold uppercase text-amber-700 dark:text-amber-300">
                          {cr.status.replace(/_/g, " ")} · {cr.priority}
                        </span>
                        <span className="font-mono text-slate-400">{cr.id.slice(0, 8)}</span>
                      </div>
                      <p className="text-navy dark:text-white font-medium mt-1">{cr.description}</p>
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* Correlated Alerts */}
            <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm">
              <h3 className="text-xs font-bold uppercase tracking-wider text-slate-400 mb-3">
                Correlated Alerts ({data.alert_group.length})
              </h3>
              <div className="space-y-2 max-h-72 overflow-y-auto">
                {data.alert_group.map((a) => (
                  <div key={a.id} className="rounded-lg border border-slate-200 dark:border-slate-700 p-2.5 text-xs">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-bold uppercase text-riskcrit">{a.severity} · {a.category}</span>
                      <span className="text-slate-400">{a.resolved ? "Resolved" : a.acknowledged ? "Acked" : "Active"}</span>
                    </div>
                    <p className="text-slate-600 dark:text-slate-300 mt-1">{a.message}</p>
                  </div>
                ))}
              </div>
            </div>
          </div>

          {/* Recent Config & Audit Activity */}
          <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm">
            <h3 className="text-xs font-bold uppercase tracking-wider text-slate-400 mb-3">
              Recent Config & Device Activity ({data.recent_config_changes.length})
            </h3>
            {data.recent_config_changes.length === 0 ? (
              <p className="text-xs text-slate-400">No config changes logged on affected devices in the selected lookback window.</p>
            ) : (
              <div className="overflow-x-auto max-h-64">
                <table className="w-full text-left text-xs border-collapse">
                  <thead>
                    <tr className="text-slate-400 border-b border-slate-200 dark:border-slate-700">
                      <th className="py-2 pr-3">Time</th>
                      <th className="py-2 pr-3">Device</th>
                      <th className="py-2 pr-3">Action</th>
                      <th className="py-2 pr-3">Actor</th>
                      <th className="py-2">Detail</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100 dark:divide-slate-700/60">
                    {data.recent_config_changes.map((c) => (
                      <tr key={c.id}>
                        <td className="py-2 pr-3 whitespace-nowrap text-slate-400">
                          {c.created_at ? new Date(c.created_at).toLocaleString() : "—"}
                        </td>
                        <td className="py-2 pr-3 font-semibold text-navy dark:text-white">{c.device_hostname || "—"}</td>
                        <td className="py-2 pr-3">{c.action} ({c.result})</td>
                        <td className="py-2 pr-3 font-mono">{c.actor}</td>
                        <td className="py-2 text-slate-500 max-w-md truncate">{c.detail || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          {/* Slack / Teams Summary */}
          <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm space-y-3">
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <h3 className="text-xs font-bold uppercase tracking-wider text-slate-400">
                Slack / Teams War-Room Broadcast
              </h3>
              <div className="flex items-center gap-2">
                <button
                  onClick={copySummary}
                  className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-700"
                >
                  {copied ? "Copied!" : "Copy Summary"}
                </button>
                <button
                  onClick={postToChannels}
                  disabled={posting}
                  className="text-xs font-semibold px-3.5 py-1.5 rounded-lg bg-riskcrit text-white hover:bg-red-700 disabled:opacity-50"
                >
                  {posting ? "Posting…" : "Post to Slack / Teams"}
                </button>
              </div>
            </div>
            <pre className="text-xs font-mono bg-slate-50 dark:bg-slate-900 p-3 rounded-lg whitespace-pre-wrap text-slate-700 dark:text-slate-200">
              {data.slack_summary}
            </pre>
          </div>
        </div>
      )}
    </div>
  );
}
