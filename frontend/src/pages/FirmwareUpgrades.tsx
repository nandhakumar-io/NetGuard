import { useEffect, useState } from "react";
import { api } from "../lib/api";
import { Device, FirmwareUpgrade, FirmwareUpgradeStatus, ImpactSimulationPreview } from "../lib/types";
import { useAuth } from "../lib/auth";
import ImpactSimulationPanel from "../components/ImpactSimulationPanel";
import { downloadCsv, exportButtonClass, toCsv, todayStamp } from "../lib/csv";

const statusStyle: Record<FirmwareUpgradeStatus, string> = {
  pending: "bg-slate-100 text-slate-600 dark:bg-slate-700 dark:text-slate-300",
  scheduled: "bg-blue-100 text-blue-700 dark:bg-blue-950/40 dark:text-blue-300",
  downloading: "bg-indigo-100 text-indigo-700 dark:bg-indigo-950/40 dark:text-indigo-300",
  installing: "bg-indigo-100 text-indigo-700 dark:bg-indigo-950/40 dark:text-indigo-300",
  rebooting: "bg-amber-100 text-amber-700 dark:bg-amber-950/40 dark:text-amber-300",
  verifying: "bg-amber-100 text-amber-700 dark:bg-amber-950/40 dark:text-amber-300",
  completed: "bg-green-100 text-green-700 dark:bg-green-950/40 dark:text-green-300",
  failed: "bg-red-100 text-red-700 dark:bg-red-950/40 dark:text-red-300",
  rolled_back: "bg-orange-100 text-orange-700 dark:bg-orange-950/40 dark:text-orange-300",
  cancelled: "bg-slate-100 text-slate-500 dark:bg-slate-700 dark:text-slate-400",
};

const IN_FLIGHT: FirmwareUpgradeStatus[] = ["downloading", "installing", "rebooting", "verifying"];

const emptyForm = {
  device_ids: [] as string[],
  target_version: "",
  image_filename: "",
  reboot_wait_seconds: 90,
};

export default function FirmwareUpgradesPage() {
  const { user } = useAuth();
  const canManage = user?.role === "network_admin";

  const [jobs, setJobs] = useState<FirmwareUpgrade[]>([]);
  const [devices, setDevices] = useState<Device[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [showForm, setShowForm] = useState(false);
  const [form, setForm] = useState(emptyForm);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  // Reboot-window reachability preview (GET /firmware-upgrades/preview/{id}),
  // reusing app.services.impact_simulation_service the same way the New
  // Change Request form does. Only meaningful for a single target device
  // -- a batch job's devices are previewed independently rather than
  // trying to fold N reboots into one combined graph mutation.
  const [preview, setPreview] = useState<ImpactSimulationPreview | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [upgradePlan, setUpgradePlan] = useState<{
    netmiko_device_type: string;
    pre_check_commands: string[];
    install_commands: string[];
    reboot_command: string;
  } | null>(null);

  useEffect(() => {
    if (!showForm || form.device_ids.length !== 1) {
      setPreview(null);
      setUpgradePlan(null);
      return;
    }
    const deviceId = form.device_ids[0];
    setPreviewLoading(true);
    const t = setTimeout(() => {
      api
        .get<ImpactSimulationPreview>(`/firmware-upgrades/preview/${deviceId}`)
        .then((res) => setPreview(res.data))
        .catch(() => setPreview(null))
        .finally(() => setPreviewLoading(false));
      if (form.image_filename.trim() && form.target_version.trim()) {
        api
          .get(`/firmware-upgrades/plan/${deviceId}`, {
            params: {
              image_filename: form.image_filename.trim(),
              target_version: form.target_version.trim(),
            },
          })
          .then((res) => setUpgradePlan(res.data))
          .catch(() => setUpgradePlan(null));
      } else {
        setUpgradePlan(null);
      }
    }, 250);
    return () => clearTimeout(t);
  }, [showForm, form.device_ids, form.image_filename, form.target_version]);

  const load = () => {
    api
      .get<FirmwareUpgrade[]>("/firmware-upgrades")
      .then((res) => {
        setJobs(res.data);
        setError(null);
      })
      .catch(() => setError("Failed to load firmware upgrade jobs."))
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    load();
    api.get<Device[]>("/devices").then((res) => setDevices(res.data)).catch(() => {});
  }, []);

  // Light polling while anything is in flight, so progress (downloading
  // -> installing -> rebooting -> verifying) updates without a manual
  // refresh -- mirrors how Deployments.tsx already polls.
  useEffect(() => {
    const hasInFlight = jobs.some((j) => IN_FLIGHT.includes(j.status) || j.status === "pending");
    if (!hasInFlight) return;
    const t = setInterval(load, 3000);
    return () => clearInterval(t);
  }, [jobs]);

  const openNew = () => {
    setForm(emptyForm);
    setSaveError(null);
    setShowForm(true);
  };

  const toggleDevice = (id: string) => {
    setForm((f) => ({
      ...f,
      device_ids: f.device_ids.includes(id) ? f.device_ids.filter((d) => d !== id) : [...f.device_ids, id],
    }));
  };

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (form.device_ids.length === 0) {
      setSaveError("Select at least one device.");
      return;
    }
    setSaving(true);
    setSaveError(null);
    try {
      if (form.device_ids.length === 1) {
        await api.post("/firmware-upgrades", {
          device_id: form.device_ids[0],
          target_version: form.target_version,
          image_filename: form.image_filename,
          reboot_wait_seconds: form.reboot_wait_seconds,
        });
      } else {
        await api.post("/firmware-upgrades/batch", {
          device_ids: form.device_ids,
          target_version: form.target_version,
          image_filename: form.image_filename,
          reboot_wait_seconds: form.reboot_wait_seconds,
        });
      }
      setShowForm(false);
      load();
    } catch (err: any) {
      setSaveError(err?.response?.data?.detail ?? "Failed to start firmware upgrade.");
    } finally {
      setSaving(false);
    }
  };

  const retry = async (id: string) => {
    try {
      await api.post(`/firmware-upgrades/${id}/retry`);
      load();
    } catch {
      setError("Failed to retry job.");
    }
  };

  const cancelJob = async (id: string) => {
    try {
      await api.post(`/firmware-upgrades/${id}/cancel`);
      load();
    } catch {
      setError("Failed to cancel job.");
    }
  };

  const deviceHostname = (id: string) => devices.find((d) => d.id === id)?.hostname ?? id;

  const exportCsv = () => {
    downloadCsv(
      `netguard-firmware-upgrades-${todayStamp()}.csv`,
      toCsv(jobs, [
        { header: "Device", value: (r) => deviceHostname(r.device_id) },
        { header: "From Version", value: (r) => r.from_version || "" },
        { header: "Target Version", value: (r) => r.target_version },
        { header: "Status", value: (r) => r.status },
        { header: "Attempts", value: (r) => r.attempts },
        { header: "Error", value: (r) => r.error_message || "" },
        { header: "Initiated By", value: (r) => r.initiated_by },
        { header: "Scheduled At", value: (r) => (r.scheduled_at ? new Date(r.scheduled_at).toISOString() : "") },
        { header: "Started At", value: (r) => (r.started_at ? new Date(r.started_at).toISOString() : "") },
        { header: "Completed At", value: (r) => (r.completed_at ? new Date(r.completed_at).toISOString() : "") },
        { header: "Created At", value: (r) => new Date(r.created_at).toISOString() },
      ])
    );
  };

  return (
    <div className="p-6 space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-navy dark:text-white">Firmware &amp; OS Upgrades</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
            Push a target image to one or many devices at once and track download → install → reboot → verify,
            with automatic rollback if a device doesn't come back healthy.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button onClick={exportCsv} disabled={jobs.length === 0} className={`${exportButtonClass} disabled:opacity-40`}>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4" /><path d="M7 10l5 5 5-5" /><path d="M12 15V3" />
            </svg>
            Export CSV
          </button>
          {canManage && (
            <button onClick={openNew} className="px-4 py-2 bg-blue-600 text-white rounded-md text-sm font-medium hover:bg-blue-700">
              Start upgrade
            </button>
          )}
        </div>
      </div>

      {error && <div className="p-3 bg-red-50 dark:bg-red-950/20 text-red-700 dark:text-red-400 rounded-md text-sm">{error}</div>}

      <div className="bg-white dark:bg-slate-800 rounded-lg border border-slate-200 dark:border-slate-700 overflow-x-auto">
        <table className="w-full text-sm min-w-[640px]">
          <thead className="bg-slate-50 dark:bg-slate-900 text-slate-500 dark:text-slate-400 text-xs uppercase">
            <tr>
              <th className="text-left px-4 py-3">Device</th>
              <th className="text-left px-4 py-3">From → To</th>
              <th className="text-left px-4 py-3">Image</th>
              <th className="text-left px-4 py-3">Status</th>
              <th className="text-left px-4 py-3">Detail</th>
              <th className="text-left px-4 py-3">Started</th>
              <th className="px-4 py-3" />
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100 dark:divide-slate-700">
            {loading && (
              <tr>
                <td colSpan={7} className="px-4 py-6 text-center text-slate-400 dark:text-slate-500">
                  Loading…
                </td>
              </tr>
            )}
            {!loading && jobs.length === 0 && (
              <tr>
                <td colSpan={7} className="px-4 py-6 text-center text-slate-400 dark:text-slate-500">
                  No firmware upgrade jobs yet.
                </td>
              </tr>
            )}
            {jobs.map((j) => (
              <tr key={j.id}>
                <td className="px-4 py-3 font-medium text-navy dark:text-white">{deviceHostname(j.device_id)}</td>
                <td className="px-4 py-3 text-slate-600 dark:text-slate-300">
                  {j.from_version || "unknown"} → {j.target_version}
                </td>
                <td className="px-4 py-3 text-slate-500 dark:text-slate-400 font-mono text-xs">{j.image_filename}</td>
                <td className="px-4 py-3">
                  <span className={`px-2 py-0.5 rounded-full text-xs font-medium ${statusStyle[j.status]}`}>
                    {j.status.replace("_", " ")}
                  </span>
                </td>
                <td className="px-4 py-3 text-slate-500 dark:text-slate-400 text-xs max-w-xs truncate" title={j.error_message ?? j.current_step_detail ?? ""}>
                  {j.error_message ?? j.current_step_detail ?? "—"}
                </td>
                <td className="px-4 py-3 text-slate-500 dark:text-slate-400">{j.started_at ? new Date(j.started_at).toLocaleString() : "—"}</td>
                <td className="px-4 py-3 text-right space-x-3">
                  {canManage && (j.status === "failed" || j.status === "rolled_back") && (
                    <button onClick={() => retry(j.id)} className="text-xs text-blue-600 dark:text-blue-400 hover:underline">
                      Retry
                    </button>
                  )}
                  {canManage && (j.status === "pending" || j.status === "scheduled") && (
                    <button onClick={() => cancelJob(j.id)} className="text-xs text-red-600 dark:text-red-400 hover:underline">
                      Cancel
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {showForm && (
        <div className="fixed inset-0 bg-black/30 flex items-center justify-center z-50">
          <form onSubmit={submit} className="bg-white dark:bg-slate-800 rounded-lg p-6 w-full max-w-lg space-y-4">
            <h2 className="text-lg font-semibold text-navy dark:text-white">Start firmware/OS upgrade</h2>

            <div>
              <label className="block text-xs font-medium text-slate-500 dark:text-slate-400 mb-1">
                Devices ({form.device_ids.length} selected)
              </label>
              <div className="border border-slate-300 dark:border-slate-600 rounded-md max-h-40 overflow-y-auto divide-y divide-slate-100 dark:divide-slate-700 dark:divide-slate-700">
                {devices.map((d) => (
                  <label key={d.id} className="flex items-center gap-2 px-3 py-2 text-sm hover:bg-slate-50 dark:hover:bg-slate-700/50 cursor-pointer">
                    <input type="checkbox" checked={form.device_ids.includes(d.id)} onChange={() => toggleDevice(d.id)} />
                    <span className="font-medium text-navy dark:text-white">{d.hostname}</span>
                    <span className="text-slate-400 dark:text-slate-500 text-xs">{d.ip_address}</span>
                  </label>
                ))}
              </div>
              <p className="text-xs text-slate-400 dark:text-slate-500 mt-1">Selecting more than one starts a batch job (one row per device).</p>
            </div>

            {form.device_ids.length === 1 && (
              <ImpactSimulationPanel
                sim={preview}
                loading={previewLoading}
                title="Reboot-Window Impact Preview"
                loadingLabel="Checking who loses reachability while this device reloads…"
              />
            )}

            <div>
              <label className="block text-xs font-medium text-slate-500 dark:text-slate-400 mb-1">Target version</label>
              <input
                required
                value={form.target_version}
                onChange={(e) => setForm({ ...form, target_version: e.target.value })}
                className="w-full border border-slate-300 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-100 rounded-md px-3 py-2 text-sm"
                placeholder="e.g. 17.9.4a"
              />
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-500 dark:text-slate-400 mb-1">Image filename</label>
              <input
                required
                value={form.image_filename}
                onChange={(e) => setForm({ ...form, image_filename: e.target.value })}
                className="w-full border border-slate-300 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-100 rounded-md px-3 py-2 text-sm font-mono"
                placeholder="cat9k_iosxe.17.09.04a.SPA.bin"
              />
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-500 dark:text-slate-400 mb-1">Expected reboot wait (seconds)</label>
              <input
                type="number"
                min={10}
                value={form.reboot_wait_seconds}
                onChange={(e) => setForm({ ...form, reboot_wait_seconds: Number(e.target.value) })}
                className="w-full border border-slate-300 dark:border-slate-600 dark:bg-slate-900 dark:text-slate-100 rounded-md px-3 py-2 text-sm"
              />
            </div>

            {saveError && <div className="text-sm text-red-600 dark:text-red-400">{saveError}</div>}

            {upgradePlan && (
              <div className="bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-md p-3 text-xs space-y-1">
                <p className="font-semibold text-slate-600 dark:text-slate-300">
                  Planned CLI Sequence ({upgradePlan.netmiko_device_type})
                </p>
                <pre className="font-mono text-[11px] text-slate-500 dark:text-slate-400 whitespace-pre-wrap">
                  {[
                    ...upgradePlan.pre_check_commands.map((c) => `# pre: ${c}`),
                    ...upgradePlan.install_commands,
                    upgradePlan.reboot_command,
                  ].join("\n")}
                </pre>
              </div>
            )}

            <div className="flex justify-end gap-2 pt-2">
              <button type="button" onClick={() => setShowForm(false)} className="px-4 py-2 text-sm text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white">
                Cancel
              </button>
              <button
                type="submit"
                disabled={saving}
                className="px-4 py-2 bg-blue-600 text-white rounded-md text-sm font-medium hover:bg-blue-700 disabled:opacity-50"
              >
                {saving ? "Starting…" : "Start upgrade"}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}