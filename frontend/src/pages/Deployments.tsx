import React, { useEffect, useMemo, useState, useRef } from "react";
import { api, getAccessToken, getWebSocketUrl } from "../lib/api";
import { DeploymentRecord, DeploymentLog, DeploymentRollbackPreview } from "../lib/types";
import PipelineStages, { Stage, StageState, stagesFromStatus } from "../components/PipelineStages";
import ConfigDiff from "../components/ConfigDiff";
import { useToast, errorMessage } from "../lib/toast";

const STATUS_STYLES: Record<DeploymentRecord["status"], string> = {
  queued: "bg-slate-100 text-slate-600",
  in_progress: "bg-blue-100 text-blue-700",
  succeeded: "bg-green-100 text-green-700",
  failed: "bg-red-100 text-red-700",
  rolled_back: "bg-amber-100 text-amber-700",
};

const STATUS_FILTERS: { value: DeploymentRecord["status"] | "all"; label: string }[] = [
  { value: "all", label: "All" },
  { value: "queued", label: "Queued" },
  { value: "in_progress", label: "In Progress" },
  { value: "succeeded", label: "Succeeded" },
  { value: "failed", label: "Failed" },
  { value: "rolled_back", label: "Rolled Back" },
];

function DeploymentDetails({ deployment }: { deployment: DeploymentRecord }) {
  const toast = useToast();
  const [logs, setLogs] = useState<DeploymentLog[]>([]);
  const [loading, setLoading] = useState(true);
  const logEndRef = useRef<HTMLDivElement>(null);

  // Rollback dry-run preview -- fetched on demand when the user clicks
  // "Roll Back" / "Partial Rollback", shown in a confirmation modal
  // before anything is actually queued. Mirrors the same preview-first
  // pattern used for device-level rollbacks on the Devices page.
  const [showRollbackPreview, setShowRollbackPreview] = useState(false);
  const [rollbackPreview, setRollbackPreview] = useState<DeploymentRollbackPreview | null>(null);
  const [rollbackPreviewLoading, setRollbackPreviewLoading] = useState(false);
  const [rollbackPreviewError, setRollbackPreviewError] = useState<string | null>(null);
  const [rollbackConfirmBusy, setRollbackConfirmBusy] = useState(false);

  const openRollbackPreview = () => {
    setShowRollbackPreview(true);
    setRollbackPreview(null);
    setRollbackPreviewError(null);
    setRollbackPreviewLoading(true);
    api
      .get<DeploymentRollbackPreview>(`/deployments/${deployment.id}/rollback/preview`)
      .then((res) => setRollbackPreview(res.data))
      .catch((err) => setRollbackPreviewError(errorMessage(err, "Failed to load rollback preview.")))
      .finally(() => setRollbackPreviewLoading(false));
  };

  const confirmRollback = async () => {
    setRollbackConfirmBusy(true);
    try {
      const res = await api.post<{ message: string; change_request_id: string }>(
        `/deployments/${deployment.id}/rollback`
      );
      toast.success(res.data.message);
      setShowRollbackPreview(false);
    } catch (err) {
      toast.error(errorMessage(err, "Failed to queue partial rollback"));
    } finally {
      setRollbackConfirmBusy(false);
    }
  };

  useEffect(() => {
    // 1. Fetch historical logs
    api.get<DeploymentLog[]>(`/deployments/${deployment.id}/logs`).then((res) => {
      setLogs(res.data);
      setLoading(false);
    });

    // 2. Subscribe to realtime logs via WS
    const wsUrl = getWebSocketUrl(`/deployments/ws?token=${encodeURIComponent(getAccessToken() || "")}`);
    const ws = new WebSocket(wsUrl);

    ws.onmessage = (event) => {
      const data = JSON.parse(event.data);
      if (data.event === "deployment_log" && data.deployment_id === deployment.id) {
        setLogs((prev) => [...prev, data.log]);
      }
    };

    return () => ws.close();
  }, [deployment.id]);

  useEffect(() => {
    if (logEndRef.current) {
      logEndRef.current.scrollIntoView({ behavior: "smooth" });
    }
  }, [logs]);

  // Derived progress steps
  const steps = [
    { label: "Snapshot", key: "SNAPSHOT" },
    { label: "Deploy", key: "DEPLOY" },
    { label: "Verify", key: "VERIFY" },
    { label: "Complete / Rollback", key: "COMPLETE_ROLLBACK" }, 
  ];

  const currentStep = logs.length > 0 ? logs[logs.length - 1].step : "PRE-FLIGHT";

  function getStepStatus(stepKey: string) {
    if (deployment.status === "succeeded" && stepKey === "COMPLETE_ROLLBACK") return "passed";
    if (deployment.status === "rolled_back" && stepKey === "COMPLETE_ROLLBACK") return "rolled_back";
    if (deployment.status === "failed" && stepKey === "COMPLETE_ROLLBACK") return "failed";
    
    const hasLog = logs.some((l) => {
      if (stepKey === "COMPLETE_ROLLBACK") return l.step === "COMPLETE" || l.step === "ROLLBACK";
      return l.step === stepKey;
    });

    const isCurrent = currentStep === stepKey;
    const isPast = logs.findIndex(l => {
      if (stepKey === "COMPLETE_ROLLBACK") return l.step === "COMPLETE" || l.step === "ROLLBACK";
      return l.step === stepKey;
    }) !== -1 && !isCurrent;

    if (hasLog && deployment.status === "failed") return "failed";
    if (hasLog) return "passed";
    if (isCurrent && (deployment.status === "queued" || deployment.status === "in_progress")) return "running";
    return "pending";
  }

  // Same four stages driven by real log data (not the coarse status-only
  // heuristic PipelineStages falls back to elsewhere) -- this is the
  // ground truth Jenkins-style strip for a single deployment run.
  const pipelineStages: Stage[] = steps.map((st) => ({
    key: st.key,
    label: st.label,
    state: (getStepStatus(st.key) === "rolled_back" ? "skipped" : getStepStatus(st.key)) as StageState,
  }));

  return (
    <div className="flex flex-col gap-6 p-4 bg-slate-50 dark:bg-slate-900 border-t border-slate-200 dark:border-slate-800">
      <div className="overflow-x-auto pb-1">
        <PipelineStages stages={pipelineStages} />
      </div>
      <div className="flex flex-col md:flex-row gap-6">

      {/* LEFT PANE: Progress & Health Checks */}
      <div className="w-full md:w-1/3 flex flex-col gap-6 p-2">
        <div>
          <h4 className="text-xs uppercase font-bold text-slate-500 mb-2 tracking-wider">Health Sweeps</h4>
          {deployment.health_checks.length > 0 ? (
            <ul className="space-y-1">
              {deployment.health_checks.map((c, idx) => (
                <li key={idx} className="text-xs flex gap-2 items-center bg-white border border-slate-100 p-1.5 rounded shadow-sm">
                  <span className={c.passed ? "text-green-600 font-bold" : "text-riskcrit font-bold"}>
                    {c.passed ? "✓" : "✗"}
                  </span>
                  <span className="font-medium text-slate-700">
                    {c.category}/{c.check_name}
                  </span>
                  {c.detail && <span className="text-slate-400 truncate w-32" title={c.detail}>— {c.detail}</span>}
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-xs text-slate-400 italic">No health check results yet.</p>
          )}
          {deployment.op_state_diff && (
            <div className="mt-3 bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded p-2.5 text-xs space-y-1">
              <p className="font-bold uppercase tracking-wider text-slate-500 text-[10px]">
                Operational State Pre/Post Diff
              </p>
              <p className="font-mono text-slate-700 dark:text-slate-200">
                BGP Peers Up: {deployment.op_state_diff.before.bgp_peers_up} → {deployment.op_state_diff.after.bgp_peers_up}
              </p>
              <p className="font-mono text-slate-700 dark:text-slate-200">
                BGP Prefixes: {deployment.op_state_diff.before.bgp_prefixes} → {deployment.op_state_diff.after.bgp_prefixes}
              </p>
              <p className="font-mono text-slate-700 dark:text-slate-200">
                OSPF FULL: {deployment.op_state_diff.before.ospf_neighbors_full} → {deployment.op_state_diff.after.ospf_neighbors_full}
              </p>
            </div>
          )}
        </div>
      </div>

      {/* RIGHT PANE: Live Logs Terminal */}
      <div className="w-full md:w-2/3 flex flex-col">
        <h4 className="text-xs uppercase font-bold text-slate-500 mb-2 tracking-wider flex justify-between items-center">
          <span>Live Logs</span>
          {(deployment.status === "queued" || deployment.status === "in_progress") && (
            <span className="text-brandblue flex items-center gap-1.5 normal-case font-medium">
              <span className="w-1.5 h-1.5 rounded-full bg-brandblue animate-pulse" /> Tailing...
            </span>
          )}
          {(deployment.status === "failed" || deployment.status === "rolled_back") && (
            <button
              onClick={async () => {
                try {
                  await api.post(`/deployments/${deployment.id}/retry`);
                  toast.success("Pipeline retry triggered.");
                } catch (err) {
                  toast.error(errorMessage(err, "Failed to trigger retry"));
                }
              }}
              className="bg-amber-500 text-white rounded px-3 py-1 text-[10px] hover:bg-amber-600 font-bold uppercase transition-colors shadow-sm"
            >
              ↻ Retry Pipeline
            </button>
          )}
          {deployment.status === "failed" && (
            <button
              onClick={openRollbackPreview}
              title={
                deployment.target_device_count > 1
                  ? "Roll back only this device — the rest of the batch is untouched"
                  : "Roll back this device to its pre-deployment configuration"
              }
              className="bg-red-600 text-white rounded px-3 py-1 text-[10px] hover:bg-red-700 font-bold uppercase transition-colors shadow-sm"
            >
              ⤺ {deployment.target_device_count > 1 ? "Partial Rollback (this device)" : "Roll Back"}
            </button>
          )}
        </h4>
        <div className="bg-[#1e1e1e] border-4 border-slate-800 rounded-lg h-72 overflow-y-auto p-4 font-mono text-[11px] text-slate-300 relative shadow-inner leading-relaxed">
          {loading ? (
            <p className="text-slate-500 italic">Fetching terminal logs...</p>
          ) : logs.length === 0 ? (
            <p className="text-slate-500 italic">No logs available.</p>
          ) : (
            <div className="space-y-1">
              {logs.map((log) => (
                <div key={log.id} className="flex gap-3 hover:bg-slate-800/80 px-1 -mx-1 rounded transition-colors break-all">
                  <span className="text-slate-500 shrink-0 select-none">
                    {new Date(log.timestamp).toISOString().split('T')[1].slice(0, -1)}
                  </span>
                  <span className={`shrink-0 w-16 text-left font-bold ${
                    log.level === 'ERROR' ? 'text-red-400' :
                    log.level === 'WARN' ? 'text-amber-400' :
                    'text-blue-400'
                  }`}>
                    [{log.step}]
                  </span>
                  <span className={log.level === 'ERROR' ? 'text-red-300' : log.level === 'WARN' ? 'text-amber-200' : 'text-slate-300'}>
                    {log.message}
                  </span>
                </div>
              ))}
              <div ref={logEndRef} className="h-2" />
            </div>
          )}
        </div>
      </div>
      </div>

      {showRollbackPreview && (
        <div className="fixed inset-0 bg-navy/60 backdrop-blur-sm flex items-center justify-center z-50 px-4">
          <div className="bg-white dark:bg-slate-800 rounded-2xl shadow-2xl max-w-2xl w-full p-6 max-h-[85vh] overflow-y-auto">
            <h3 className="text-xl font-bold text-navy dark:text-white">
              {deployment.target_device_count > 1 ? "Partial rollback" : "Roll back"} this deployment?
            </h3>
            <p className="text-[13px] text-slate-500 dark:text-slate-400 mt-2 leading-relaxed">
              Restores this device's pre-deploy configuration snapshot.
              {deployment.target_device_count > 1
                ? ` Only this device is affected — the other ${deployment.target_device_count - 1} device(s) on this change request are left as-is.`
                : ""}
            </p>

            <div className="mt-4">
              <h4 className="text-xs font-bold text-slate-600 dark:text-slate-300 uppercase tracking-wide mb-2">
                Preview: What This Rollback Will Change
              </h4>
              {rollbackPreviewLoading ? (
                <p className="text-xs text-slate-400">Loading preview…</p>
              ) : rollbackPreviewError ? (
                <p className="text-xs text-riskcrit">{rollbackPreviewError}</p>
              ) : rollbackPreview ? (
                <div>
                  {rollbackPreview.warning && (
                    <p className="text-xs text-amber-700 bg-amber-50 dark:bg-amber-950/30 border border-amber-200 dark:border-amber-900 rounded-lg px-3 py-2 mb-2">
                      {rollbackPreview.warning}
                    </p>
                  )}
                  {rollbackPreview.blocked && (
                    <p className="text-xs text-riskcrit bg-red-50 dark:bg-red-950/30 border border-red-200 dark:border-red-900 rounded-lg px-3 py-2 mb-2 font-semibold">
                      {rollbackPreview.blocked_reason}
                    </p>
                  )}
                  {rollbackPreview.identical ? (
                    <p className="text-xs text-risklow bg-green-50 dark:bg-green-950/20 border border-green-100 dark:border-green-900 rounded-lg px-3 py-2">
                      No difference -- the live configuration already matches this deployment's pre-deploy snapshot.
                    </p>
                  ) : (
                    <>
                      <p className="text-[11px] text-slate-500 dark:text-slate-400 mb-1.5 font-mono">
                        +{rollbackPreview.added_lines}/-{rollbackPreview.removed_lines} lines · comparing{" "}
                        {rollbackPreview.current_source === "live"
                          ? "live configuration"
                          : rollbackPreview.current_source === "last_snapshot"
                          ? "most recent snapshot"
                          : "nothing (no baseline available)"}{" "}
                        against pre-deploy v{rollbackPreview.target_version}
                      </p>
                      <div className="max-h-64 overflow-y-auto border border-slate-200 dark:border-slate-700 rounded-lg">
                        <ConfigDiff diffText={rollbackPreview.diff} />
                      </div>
                    </>
                  )}
                </div>
              ) : null}
            </div>

            <div className="flex justify-end gap-2 mt-6">
              <button
                onClick={() => setShowRollbackPreview(false)}
                className="px-4 py-2 rounded-lg text-sm font-semibold text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-700 transition-colors"
              >
                Cancel
              </button>
              <button
                onClick={confirmRollback}
                disabled={
                  rollbackConfirmBusy ||
                  rollbackPreviewLoading ||
                  !rollbackPreview ||
                  rollbackPreview.blocked ||
                  rollbackPreview.identical
                }
                className="px-4 py-2 rounded-lg text-sm font-semibold bg-red-600 text-white hover:bg-red-700 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
              >
                {rollbackConfirmBusy ? "Rolling back…" : "Confirm & Roll Back"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default function Deployments() {
  const [deployments, setDeployments] = useState<DeploymentRecord[]>([]);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [statusFilter, setStatusFilter] = useState<DeploymentRecord["status"] | "all">("all");
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);

  const load = () => {
    api.get<DeploymentRecord[]>("/deployments").then((res) => {
      setDeployments(res.data);
      setLoading(false);
      setLastUpdated(new Date());
    });
  };

  useEffect(() => {
    load();
    const wsUrl = getWebSocketUrl(`/deployments/ws?token=${encodeURIComponent(getAccessToken() || "")}`);
    const ws = new WebSocket(wsUrl);

    ws.onmessage = (event) => {
      const data = JSON.parse(event.data);
      if (data.event === "deployment_status_changed") {
        setTimeout(load, 500); 
      }
    };
    
    const interval = setInterval(load, 30000);
    return () => {
      clearInterval(interval);
      ws.close();
    };
  }, []);

  const filtered = useMemo(
    () => (statusFilter === "all" ? deployments : deployments.filter((d) => d.status === statusFilter)),
    [deployments, statusFilter]
  );

  const hasActive = deployments.some((d) => d.status === "queued" || d.status === "in_progress");

  return (
    <div className="pb-16 flex flex-col gap-6 md:p-2 text-slate-800 dark:text-slate-200">
      <div className="flex items-start justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-3xl font-bold text-navy dark:text-white">Deployments & Logs</h1>
          <p className="text-sm text-slate-500 mt-1">
            Jenkins-style pipeline view (Snapshot → Deploy → Verify → Complete) with real-time logs.
          </p>
        </div>
        <div className="text-right text-xs text-slate-400">
          {hasActive && (
            <span className="inline-flex items-center gap-1.5 text-brandblue font-medium mr-2 bg-blue-50 px-2 py-1 rounded">
              <span className="w-1.5 h-1.5 rounded-full bg-brandblue animate-pulse" /> Active Deployments Running
            </span>
          )}
          {lastUpdated && <span className="mr-3">Updated {lastUpdated.toLocaleTimeString()}</span>}
          <button onClick={load} className="text-brandblue font-medium hover:text-navy bg-white border border-brandblue hover:bg-slate-50 px-3 py-1 rounded-full transition shadow-sm">
            ↻ Refresh now
          </button>
        </div>
      </div>

      <div className="flex flex-wrap gap-2">
        {STATUS_FILTERS.map((f) => (
          <button
            key={f.value}
            onClick={() => setStatusFilter(f.value)}
            className={`px-4 py-1.5 rounded-full text-[13px] font-semibold border transition-all shadow-sm ${
              statusFilter === f.value
                ? "bg-navy text-white border-navy"
                : "bg-white text-slate-600 border-slate-200 hover:border-slate-300 hover:bg-slate-50"
            }`}
          >
            {f.label}
          </button>
        ))}
      </div>

      <div className="bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-xl overflow-hidden shadow-sm">
        <table className="w-full text-sm">
          <thead className="bg-slate-100/80 dark:bg-slate-700/80 border-b border-slate-200 dark:border-slate-600">
            <tr>
              <th className="text-left px-5 py-3.5 font-bold text-slate-600 uppercase text-xs tracking-wider">Started</th>
              <th className="text-left px-5 py-3.5 font-bold text-slate-600 uppercase text-xs tracking-wider">Change Request</th>
              <th className="text-left px-5 py-3.5 font-bold text-slate-600 uppercase text-xs tracking-wider">Device</th>
              <th className="text-left px-5 py-3.5 font-bold text-slate-600 uppercase text-xs tracking-wider">Protocol</th>
              <th className="text-left px-5 py-3.5 font-bold text-slate-600 uppercase text-xs tracking-wider">Status</th>
              <th className="text-left px-5 py-3.5 font-bold text-slate-600 uppercase text-xs tracking-wider">Pipeline</th>
              <th className="text-left px-5 py-3.5 font-bold text-slate-600 uppercase text-xs tracking-wider">Health Checks</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100 dark:divide-slate-700">
            {loading && (
              <tr>
                <td colSpan={7} className="text-center text-slate-400 py-12">
                  <div className="inline-block w-5 h-5 border-2 border-slate-200 border-t-brandblue rounded-full animate-spin mb-2" />
                  <p>Loading deployments…</p>
                </td>
              </tr>
            )}
            {!loading && filtered.length === 0 && (
              <tr>
                <td colSpan={7} className="text-center text-slate-400 py-12">
                  {deployments.length === 0
                    ? "No deployments yet. Approve a change request to trigger the pipeline."
                    : "No deployments match the selected filter."}
                </td>
              </tr>
            )}
            {filtered.map((d) => (
              <React.Fragment key={d.id}>
                <tr
                  className={`cursor-pointer transition-colors hover:bg-slate-50/70 dark:hover:bg-slate-700/50 border-l-4 ${
                    expanded === d.id ? "bg-slate-50 dark:bg-slate-700 border-l-brandblue" : "border-l-transparent bg-white dark:bg-transparent"
                  }`}
                  onClick={() => setExpanded(expanded === d.id ? null : d.id)}
                >
                  <td className="px-5 py-4 text-slate-600 dark:text-slate-300 whitespace-nowrap font-medium">{new Date(d.created_at).toLocaleString()}</td>
                  <td className="px-5 py-4 font-mono text-xs text-brandblue font-semibold">{d.change_request_id.slice(0, 8)}</td>
                  <td className="px-5 py-4 font-mono text-xs text-slate-500 font-semibold">
                    {d.device_id.slice(0, 8)}
                    {d.target_device_count > 1 && (
                      <span
                        className="ml-1.5 font-sans text-[10px] font-semibold text-slate-400 normal-case"
                        title={`Part of a ${d.target_device_count}-device batch change request`}
                      >
                        (1 of {d.target_device_count})
                      </span>
                    )}
                  </td>
                  <td className="px-5 py-4 text-slate-600 font-bold tracking-wide">{d.protocol.toUpperCase()}</td>
                  <td className="px-5 py-4">
                    <span className={`px-2.5 py-1 rounded-md text-[11px] font-bold uppercase tracking-wider shadow-sm ${STATUS_STYLES[d.status]}`}>
                      {d.status.replace(/_/g, " ")}
                    </span>
                  </td>
                  <td className="px-5 py-4">
                    <PipelineStages stages={stagesFromStatus(d.status, d.health_checks.length > 0)} compact />
                  </td>
                  <td className="px-5 py-4 text-slate-500 font-medium whitespace-nowrap">
                    {d.health_checks.length > 0
                      ? <span className="bg-slate-100 px-2 py-0.5 rounded-full text-slate-700 text-xs shadow-sm font-semibold border border-slate-200">{d.health_checks.filter((c) => c.passed).length}/{d.health_checks.length} passed</span>
                      : <span className="text-slate-300 italic">Pending</span>}
                    <span className={`text-slate-400 ml-4 inline-block transition-transform duration-200 ${expanded === d.id ? "rotate-90 text-brandblue" : "rotate-0"}`}>▶</span>
                  </td>
                </tr>
                {expanded === d.id && (
                  <tr>
                    <td colSpan={7} className="p-0 border-b-2 border-slate-200">
                      <DeploymentDetails deployment={d} />
                    </td>
                  </tr>
                )}
              </React.Fragment>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}