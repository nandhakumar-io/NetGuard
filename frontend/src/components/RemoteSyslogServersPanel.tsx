import { FormEvent, useEffect, useState } from "react";
import { api } from "../lib/api";
import { useConfirm } from "../lib/confirm";
import { useToast } from "../lib/toast";
import { SyslogDestination } from "../lib/types";

const FACILITY_OPTIONS: { value: string; label: string }[] = [
  { value: "16", label: "16 — local0 (default)" },
  { value: "17", label: "17 — local1" },
  { value: "18", label: "18 — local2" },
  { value: "19", label: "19 — local3" },
  { value: "20", label: "20 — local4" },
  { value: "21", label: "21 — local5" },
  { value: "22", label: "22 — local6" },
  { value: "23", label: "23 — local7 (network gear)" },
  { value: "3", label: "3 — daemon" },
  { value: "1", label: "1 — user" },
  { value: "4", label: "4 — auth" },
  { value: "10", label: "10 — authpriv" },
];

const emptySyslogDestForm = {
  name: "",
  host: "",
  port: "514",
  protocol: "udp" as "udp" | "tcp",
  facility: "16",
  min_severity: "info" as "info" | "warning" | "critical",
  use_rfc5424: false,
  enabled: true,
};

interface Props {
  canManage: boolean;
  onCountChange?: (count: number) => void;
}

export default function RemoteSyslogServersPanel({ canManage, onCountChange }: Props) {
  const toast = useToast();
  const confirm = useConfirm();

  const [dests, setDests] = useState<SyslogDestination[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [showForm, setShowForm] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [form, setForm] = useState(emptySyslogDestForm);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [testingId, setTestingId] = useState<string | null>(null);
  const [togglingId, setTogglingId] = useState<string | null>(null);

  const load = () => {
    setLoading(true);
    setLoadError(null);
    api
      .get<SyslogDestination[]>("/syslog/destinations")
      .then((res) => {
        setDests(res.data);
        onCountChange?.(res.data.length);
      })
      .catch((err) => {
        setLoadError(err?.response?.data?.detail || "Failed to load remote syslog servers.");
      })
      .finally(() => setLoading(false));
  };

  useEffect(load, []);

  const openAdd = () => {
    setEditingId(null);
    setForm(emptySyslogDestForm);
    setFormError(null);
    setShowForm(true);
  };

  const openEdit = (d: SyslogDestination) => {
    setEditingId(d.id);
    setForm({
      name: d.name,
      host: d.host,
      port: String(d.port),
      protocol: (d.protocol === "tcp" ? "tcp" : "udp") as "udp" | "tcp",
      facility: String(d.facility),
      min_severity: d.min_severity as "info" | "warning" | "critical",
      use_rfc5424: d.use_rfc5424,
      enabled: d.enabled,
    });
    setFormError(null);
    setShowForm(true);
  };

  const save = async (e: FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setFormError(null);
    const portNum = Number(form.port);
    if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
      setFormError("Port must be a number between 1 and 65535.");
      setSaving(false);
      return;
    }
    const facilityNum = Number(form.facility);
    if (!Number.isInteger(facilityNum) || facilityNum < 0 || facilityNum > 23) {
      setFormError("Facility must be between 0 and 23.");
      setSaving(false);
      return;
    }
    const payload = {
      name: form.name.trim(),
      host: form.host.trim(),
      port: portNum,
      protocol: form.protocol,
      facility: facilityNum,
      min_severity: form.min_severity,
      use_rfc5424: form.use_rfc5424,
      enabled: form.enabled,
    };
    try {
      if (editingId) {
        await api.patch(`/syslog/destinations/${editingId}`, payload);
        toast.success("Remote syslog server updated.");
      } else {
        await api.post("/syslog/destinations", payload);
        toast.success("Remote syslog server added — NetGuard alerts and events will now forward there.");
      }
      setShowForm(false);
      load();
    } catch (err: any) {
      setFormError(err?.response?.data?.detail || "Failed to save remote syslog server.");
    } finally {
      setSaving(false);
    }
  };

  const toggleEnabled = async (d: SyslogDestination) => {
    setTogglingId(d.id);
    try {
      await api.patch(`/syslog/destinations/${d.id}`, { enabled: !d.enabled });
      toast.success(`${d.name} ${d.enabled ? "disabled" : "enabled"}.`);
      load();
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || "Failed to update syslog server status.");
    } finally {
      setTogglingId(null);
    }
  };

  const remove = async (d: SyslogDestination) => {
    if (
      !(await confirm(
        `Remove remote syslog server "${d.name}" (${d.host}:${d.port})? NetGuard will stop forwarding events there.`,
        { confirmLabel: "Remove" }
      ))
    ) {
      return;
    }
    try {
      await api.delete(`/syslog/destinations/${d.id}`);
      toast.success("Remote syslog server removed.");
      load();
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || "Failed to remove remote syslog server.");
    }
  };

  const test = async (d: SyslogDestination) => {
    setTestingId(d.id);
    try {
      await api.post(`/syslog/destinations/${d.id}/test`);
      toast.success(`Test syslog message sent to ${d.name} (${d.host}:${d.port}).`);
      load();
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || "Test message failed to send.");
      load();
    } finally {
      setTestingId(null);
    }
  };

  return (
    <section className="rounded-xl overflow-hidden border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 shadow-sm">
      <div className="p-5 flex items-start justify-between gap-3 border-b border-slate-200 dark:border-slate-700">
        <div className="flex items-start gap-3">
          <div className="w-9 h-9 rounded-lg bg-blue-600/10 dark:bg-blue-400/10 border border-blue-600/25 dark:border-blue-400/25 text-blue-600 dark:text-blue-400 flex items-center justify-center shrink-0">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <rect x="2" y="4" width="20" height="16" rx="2" />
              <path d="M2 8h20M6 12h.01M6 16h.01" />
            </svg>
          </div>
          <div>
            <h2 className="text-lg font-bold text-navy dark:text-white">Remote Syslog Servers</h2>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-1 max-w-2xl leading-relaxed">
              Configure external remote syslog collectors (Splunk, Graylog, rsyslog, SIEM, SolarWinds) to receive
              forwarded NetGuard alerts and operational events over UDP or TCP in RFC 3164 or RFC 5424 framing.
            </p>
          </div>
        </div>
        {canManage && (
          <button
            type="button"
            onClick={openAdd}
            className="shrink-0 text-xs font-bold uppercase tracking-wider bg-brandblue text-white hover:bg-navy px-3 py-1.5 rounded-lg shadow-sm transition-colors"
          >
            + Add Syslog Server
          </button>
        )}
      </div>

      <div className="p-5">
        {loadError && (
          <div className="mb-3 rounded-lg bg-red-50 dark:bg-red-950/30 border border-red-200 dark:border-red-900 px-3 py-2 text-xs text-riskcrit">
            {loadError}
          </div>
        )}

        {loading ? (
          <p className="text-xs text-slate-400 dark:text-slate-500">Loading remote syslog servers…</p>
        ) : dests.length === 0 ? (
          <p className="text-xs text-slate-400 dark:text-slate-500">
            No remote syslog servers configured yet. Click <span className="font-semibold">+ Add Syslog Server</span> to forward alerts to Splunk, Graylog, or rsyslog.
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="text-left text-slate-400 dark:text-slate-500 uppercase tracking-wider text-[10px] border-b border-slate-100 dark:border-slate-700">
                  <th className="pb-2 pr-3">Name</th>
                  <th className="pb-2 pr-3">Target</th>
                  <th className="pb-2 pr-3">Facility</th>
                  <th className="pb-2 pr-3">Min severity</th>
                  <th className="pb-2 pr-3">Format</th>
                  <th className="pb-2 pr-3">Status</th>
                  <th className="pb-2 pr-3">Last sent</th>
                  <th className="pb-2 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-700/70">
                {dests.map((d) => (
                  <tr key={d.id}>
                    <td className="py-2.5 pr-3 font-bold text-navy dark:text-white">{d.name}</td>
                    <td className="py-2.5 pr-3 font-mono text-slate-600 dark:text-slate-300">
                      {d.host}:{d.port}{" "}
                      <span className="uppercase text-slate-400 dark:text-slate-500">({d.protocol})</span>
                    </td>
                    <td className="py-2.5 pr-3 font-mono text-slate-600 dark:text-slate-400">{d.facility}</td>
                    <td className="py-2.5 pr-3 capitalize text-slate-600 dark:text-slate-300">{d.min_severity}</td>
                    <td className="py-2.5 pr-3 text-slate-600 dark:text-slate-300">
                      {d.use_rfc5424 ? "RFC 5424" : "RFC 3164"}
                    </td>
                    <td className="py-2.5 pr-3">
                      {!d.enabled ? (
                        <span className="text-[10px] font-bold uppercase tracking-wider px-2 py-0.5 rounded-full bg-slate-100 dark:bg-slate-700 text-slate-500 dark:text-slate-400">
                          Disabled
                        </span>
                      ) : d.last_error ? (
                        <span
                          title={d.last_error}
                          className="text-[10px] font-bold uppercase tracking-wider px-2 py-0.5 rounded-full bg-red-600/10 dark:bg-red-400/10 text-red-600 dark:text-red-400"
                        >
                          Error
                        </span>
                      ) : (
                        <span className="text-[10px] font-bold uppercase tracking-wider px-2 py-0.5 rounded-full bg-emerald-600/10 dark:bg-emerald-400/10 text-emerald-600 dark:text-emerald-400">
                          Enabled
                        </span>
                      )}
                    </td>
                    <td className="py-2.5 pr-3 text-slate-500 dark:text-slate-400">
                      {d.last_sent_at ? new Date(d.last_sent_at).toLocaleString() : "—"}
                    </td>
                    <td className="py-2.5 text-right whitespace-nowrap">
                      <button
                        type="button"
                        onClick={() => test(d)}
                        disabled={testingId === d.id}
                        className="text-blue-600 dark:text-blue-400 hover:brightness-110 font-bold mr-3 disabled:opacity-50"
                      >
                        {testingId === d.id ? "Testing…" : "Test"}
                      </button>
                      {canManage && (
                        <>
                          <button
                            type="button"
                            onClick={() => toggleEnabled(d)}
                            disabled={togglingId === d.id}
                            className="text-slate-500 dark:text-slate-400 hover:text-navy dark:hover:text-slate-100 font-bold mr-3 disabled:opacity-50"
                          >
                            {d.enabled ? "Disable" : "Enable"}
                          </button>
                          <button
                            type="button"
                            onClick={() => openEdit(d)}
                            className="text-slate-500 dark:text-slate-400 hover:text-navy dark:hover:text-slate-100 font-bold mr-3"
                          >
                            Edit
                          </button>
                          <button
                            type="button"
                            onClick={() => remove(d)}
                            className="text-red-600 dark:text-red-400 hover:brightness-110 font-bold"
                          >
                            Remove
                          </button>
                        </>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {showForm && canManage && (
          <form
            onSubmit={save}
            className="mt-4 border border-slate-200 dark:border-slate-700 rounded-lg p-4 bg-slate-50/70 dark:bg-slate-900/60 flex flex-col gap-3 max-w-xl"
          >
            <h3 className="text-sm font-bold text-navy dark:text-white">
              {editingId ? "Edit remote syslog server" : "Add remote syslog server"}
            </h3>

            <div>
              <label className="block text-[11px] font-semibold text-slate-500 dark:text-slate-400 uppercase mb-1">
                Server Name
              </label>
              <input
                placeholder="e.g. Splunk Prod / Graylog SIEM"
                value={form.name}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                className="w-full border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 rounded-md px-3 py-2 text-sm outline-none focus:border-brandblue"
                required
              />
            </div>

            <div className="grid grid-cols-3 gap-2">
              <div className="col-span-2">
                <label className="block text-[11px] font-semibold text-slate-500 dark:text-slate-400 uppercase mb-1">
                  Host / IP Address
                </label>
                <input
                  placeholder="e.g. 10.10.20.50 or syslog.corp.local"
                  value={form.host}
                  onChange={(e) => setForm((f) => ({ ...f, host: e.target.value }))}
                  className="w-full border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 rounded-md px-3 py-2 text-sm outline-none focus:border-brandblue"
                  required
                />
              </div>
              <div>
                <label className="block text-[11px] font-semibold text-slate-500 dark:text-slate-400 uppercase mb-1">
                  Port
                </label>
                <input
                  type="number"
                  min={1}
                  max={65535}
                  value={form.port}
                  onChange={(e) => setForm((f) => ({ ...f, port: e.target.value }))}
                  className="w-full border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 rounded-md px-3 py-2 text-sm outline-none focus:border-brandblue"
                  required
                />
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <div>
                <label className="block text-[11px] font-semibold text-slate-500 dark:text-slate-400 uppercase mb-1">
                  Protocol
                </label>
                <select
                  value={form.protocol}
                  onChange={(e) => setForm((f) => ({ ...f, protocol: e.target.value as "udp" | "tcp" }))}
                  className="w-full border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 rounded-md px-3 py-2 text-sm outline-none focus:border-brandblue"
                >
                  <option value="udp">UDP</option>
                  <option value="tcp">TCP</option>
                </select>
              </div>
              <div>
                <label className="block text-[11px] font-semibold text-slate-500 dark:text-slate-400 uppercase mb-1">
                  Facility
                </label>
                <select
                  value={form.facility}
                  onChange={(e) => setForm((f) => ({ ...f, facility: e.target.value }))}
                  className="w-full border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 rounded-md px-3 py-2 text-sm outline-none focus:border-brandblue"
                >
                  {FACILITY_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label className="block text-[11px] font-semibold text-slate-500 dark:text-slate-400 uppercase mb-1">
                  Min Severity
                </label>
                <select
                  value={form.min_severity}
                  onChange={(e) =>
                    setForm((f) => ({ ...f, min_severity: e.target.value as "info" | "warning" | "critical" }))
                  }
                  className="w-full border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 rounded-md px-3 py-2 text-sm outline-none focus:border-brandblue"
                >
                  <option value="info">Info and worse</option>
                  <option value="warning">Warning and critical</option>
                  <option value="critical">Critical only</option>
                </select>
              </div>
            </div>

            <div className="flex flex-wrap gap-6 pt-1">
              <label className="flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300">
                <input
                  type="checkbox"
                  checked={form.use_rfc5424}
                  onChange={(e) => setForm((f) => ({ ...f, use_rfc5424: e.target.checked }))}
                  className="accent-brandblue"
                />
                Use RFC 5424 framing (uncheck for RFC 3164)
              </label>
              <label className="flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300">
                <input
                  type="checkbox"
                  checked={form.enabled}
                  onChange={(e) => setForm((f) => ({ ...f, enabled: e.target.checked }))}
                  className="accent-brandblue"
                />
                Enabled
              </label>
            </div>

            {formError && <p className="text-red-600 dark:text-red-400 text-xs">{formError}</p>}

            <div className="flex gap-2 pt-1">
              <button
                type="submit"
                disabled={saving || !form.name.trim() || !form.host.trim()}
                className="bg-brandblue text-white rounded-md px-4 py-2 text-xs font-bold hover:bg-navy transition disabled:opacity-50"
              >
                {saving ? "Saving…" : editingId ? "Save Changes" : "Add Syslog Server"}
              </button>
              <button
                type="button"
                onClick={() => setShowForm(false)}
                className="border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-400 rounded-md px-4 py-2 text-xs font-bold hover:border-brandblue hover:text-brandblue transition"
              >
                Cancel
              </button>
            </div>
          </form>
        )}
      </div>
    </section>
  );
}
