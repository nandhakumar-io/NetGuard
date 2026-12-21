import { useState } from "react";
import { api } from "../lib/api";
import { Device } from "../lib/types";

type DiagnosticOperation = "get_facts" | "get_bgp_neighbors" | "get_ospf_neighbors" | "get_vpn_status";

interface DiagnosticResult {
  device_id: string;
  hostname: string | null;
  success: boolean;
  output: string;
  error: string | null;
  executed_at: string | null;
  protocol: string | null;
  execution_time_ms: number | null;
  output_truncated: boolean;
}

interface BulkDiagnosticResponse {
  operation: DiagnosticOperation;
  requested_count: number;
  succeeded_count: number;
  failed_count: number;
  results: DiagnosticResult[];
}

const OPERATIONS: { value: DiagnosticOperation; label: string; description: string }[] = [
  { value: "get_facts", label: "Collect system facts", description: "Read device model, OS version, serial, and uptime. May fill blank inventory metadata." },
  { value: "get_bgp_neighbors", label: "BGP neighbor status", description: "Read BGP peer state and summary." },
  { value: "get_ospf_neighbors", label: "OSPF neighbor status", description: "Read OSPF adjacency state and summary." },
  { value: "get_vpn_status", label: "VPN status", description: "Read VPN/IPsec status." },
];

export default function BulkDiagnosticsModal({
  devices,
  onClose,
}: {
  devices: Device[];
  onClose: () => void;
}) {
  const [operation, setOperation] = useState<DiagnosticOperation>("get_facts");
  const [confirmStep, setConfirmStep] = useState(false);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [response, setResponse] = useState<BulkDiagnosticResponse | null>(null);
  const selectedOperation = OPERATIONS.find((item) => item.value === operation)!;

  const runDiagnostics = async () => {
    setRunning(true);
    setError(null);
    try {
      const { data } = await api.post<BulkDiagnosticResponse>(
        "/devices/bulk/diagnostics",
        { device_ids: devices.map((device) => device.id), operation },
        { timeout: 50_000 },
      );
      setResponse(data);
    } catch (err: any) {
      const detail = err?.response?.data?.detail;
      setError(typeof detail === "string" ? detail : "Bulk diagnostics could not be completed.");
    } finally {
      setRunning(false);
    }
  };

  return (
    <div className="fixed inset-0 z-[100] bg-black/60 backdrop-blur-sm flex items-center justify-center p-4" onMouseDown={(event) => {
      if (event.target === event.currentTarget && !running) onClose();
    }}>
      <div className="bg-white dark:bg-slate-900 rounded-2xl shadow-2xl w-full max-w-3xl max-h-[90vh] overflow-y-auto border border-slate-200 dark:border-slate-700">
        <div className="p-6 border-b border-slate-200 dark:border-slate-700 flex items-start justify-between gap-4">
          <div>
            <h2 className="text-xl font-extrabold text-navy dark:text-white">Bulk diagnostics</h2>
            <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
              Run one vetted read-only operation on {devices.length} selected device{devices.length === 1 ? "" : "s"}.
            </p>
          </div>
          <button type="button" onClick={onClose} disabled={running} className="text-slate-400 hover:text-navy dark:hover:text-white disabled:opacity-40" aria-label="Close">
            ✕
          </button>
        </div>

        <div className="p-6 space-y-5">
          {!response && (
            <>
              <label className="block">
                <span className="text-sm font-bold text-navy dark:text-white">Diagnostic operation</span>
                <select
                  value={operation}
                  onChange={(event) => setOperation(event.target.value as DiagnosticOperation)}
                  disabled={confirmStep || running}
                  className="mt-2 w-full border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-800 text-navy dark:text-white"
                >
                  {OPERATIONS.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
                </select>
              </label>
              <p className="text-sm text-slate-600 dark:text-slate-300">{selectedOperation.description}</p>
              <div className="rounded-lg border border-amber-300 dark:border-amber-800 bg-amber-50 dark:bg-amber-950/30 p-3 text-sm text-amber-900 dark:text-amber-200">
                Only these fixed diagnostics are available; arbitrary CLI commands and configuration reads are not accepted. Runs are capped at 10 devices with at most 5 executing at once.
              </div>

              {confirmStep && (
                <div className="rounded-lg border border-slate-200 dark:border-slate-700 p-3">
                  <p className="font-bold text-sm text-navy dark:text-white mb-2">Confirm devices</p>
                  <ul className="max-h-36 overflow-y-auto text-sm text-slate-600 dark:text-slate-300 space-y-1">
                    {devices.map((device) => <li key={device.id}>{device.hostname} <span className="text-slate-400">({device.ip_address})</span></li>)}
                  </ul>
                </div>
              )}
            </>
          )}

          {error && <p role="alert" className="text-sm text-riskcrit bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 rounded-lg p-3">{error}</p>}

          {running && (
            <p role="status" className="text-sm text-brandblue">Running {selectedOperation.label.toLowerCase()} on {devices.length} devices…</p>
          )}

          {response && (
            <>
              <div className="rounded-lg border border-slate-200 dark:border-slate-700 px-4 py-3 text-sm text-navy dark:text-white">
                Finished: <strong>{response.succeeded_count} succeeded</strong>, <strong>{response.failed_count} failed</strong>.
              </div>
              <div className="space-y-3">
                {response.results.map((result) => (
                  <section key={result.device_id} className="rounded-lg border border-slate-200 dark:border-slate-700 p-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <strong className="text-sm text-navy dark:text-white">{result.hostname || result.device_id}</strong>
                      <span className={`text-xs font-bold ${result.success ? "text-risklow" : "text-riskcrit"}`}>
                        {result.success ? "Succeeded" : "Failed"}
                        {result.protocol ? ` · ${result.protocol}` : ""}
                        {result.execution_time_ms != null ? ` · ${Math.round(result.execution_time_ms)} ms` : ""}
                      </span>
                    </div>
                    {result.error && <p className="mt-2 text-sm text-riskcrit">{result.error}</p>}
                    {result.output && (
                      <details className="mt-2">
                        <summary className="cursor-pointer text-xs font-semibold text-brandblue">View output{result.output_truncated ? " (first 20,000 characters)" : ""}</summary>
                        <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-words rounded bg-slate-950 p-3 text-xs text-emerald-300">{result.output}</pre>
                      </details>
                    )}
                  </section>
                ))}
              </div>
            </>
          )}
        </div>

        <div className="p-6 border-t border-slate-200 dark:border-slate-700 flex justify-end gap-3">
          {response ? (
            <button type="button" onClick={onClose} className="rounded-lg bg-navy dark:bg-slate-700 px-5 py-2 text-sm font-bold text-white">Close</button>
          ) : confirmStep ? (
            <>
              <button type="button" onClick={() => setConfirmStep(false)} disabled={running} className="rounded-lg border border-slate-300 dark:border-slate-600 px-5 py-2 text-sm font-semibold text-slate-600 dark:text-slate-300 disabled:opacity-50">Back</button>
              <button type="button" onClick={runDiagnostics} disabled={running} className="rounded-lg bg-brandblue px-5 py-2 text-sm font-bold text-white disabled:opacity-50">
                {running ? "Running…" : `Confirm & run on ${devices.length}`}
              </button>
            </>
          ) : (
            <>
              <button type="button" onClick={onClose} className="rounded-lg border border-slate-300 dark:border-slate-600 px-5 py-2 text-sm font-semibold text-slate-600 dark:text-slate-300">Cancel</button>
              <button type="button" onClick={() => setConfirmStep(true)} disabled={devices.length < 1 || devices.length > 10} className="rounded-lg bg-brandblue px-5 py-2 text-sm font-bold text-white disabled:opacity-50">Review & run</button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
