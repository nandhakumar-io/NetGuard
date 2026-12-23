import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../lib/api";
import { useAuth } from "../lib/auth";
import { ArchiveJob, RetentionKind, RetentionPolicy } from "../lib/types";

// MSP-staff Network Admin only, mirroring app.api.retention. Off-site
// destinations themselves are managed on the Backups page.

type BackupDestination = { id: string; name: string; type: string; enabled: boolean };

const TITLES: Record<RetentionKind, string> = {
  device_metrics: "Device Metrics",
  terminal_recordings: "Terminal Recordings",
};

const card = "bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-xl p-4 shadow-sm";
const input = "rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 px-2 py-1 text-xs";
const button = "px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 text-xs font-semibold text-slate-700 dark:text-slate-200 disabled:opacity-50";
const row = "flex items-center gap-3 flex-wrap text-xs text-slate-600 dark:text-slate-300";

function fmtBytes(n: number | null | undefined): string {
  if (n == null) return "—";
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
}

const fmtTime = (t: string | null) => (t ? new Date(t).toLocaleString() : "—");

const errorText = (err: any, fallback: string) =>
  typeof err?.response?.data?.detail === "string" ? err.response.data.detail : fallback;

function SavedPolicyReference({
  policies,
  destinations,
}: {
  policies: RetentionPolicy[];
  destinations: BackupDestination[];
}) {
  if (!policies.length) return null;

  const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
  const schedule = (policy: RetentionPolicy) => {
    if (policy.frequency === "interval") return `Every ${policy.interval_hours} hours`;
    const time = `${String(policy.hour_utc).padStart(2, "0")}:00 UTC`;
    return policy.frequency === "weekly"
      ? `Every ${weekdays[policy.day_of_week] ?? "week"} at ${time}`
      : `Daily at ${time}`;
  };
  const destinationSummary = (policy: RetentionPolicy) => {
    if (!policy.archive_enabled) return "Off";
    if (!policy.destination_ids?.length) return "All enabled destinations";
    return policy.destination_ids
      .map((id) => {
        const destination = destinations.find((item) => item.id === id);
        if (!destination) return "Unknown destination";
        return destination.enabled ? destination.name : `${destination.name} (disabled)`;
      })
      .join(", ");
  };

  return (
    <section className={`${card} mb-5`}>
      <div className="mb-3">
        <h2 className="text-sm font-bold text-navy dark:text-white">Saved Policy Reference</h2>
        <p className="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
          Read-only summary of the last saved settings. Unsaved edits above are not reflected here.
        </p>
      </div>
      <div className="grid gap-3 lg:grid-cols-2">
        {policies.map((policy) => (
          <div key={policy.kind} className="rounded-lg border border-slate-200 dark:border-slate-700 p-3">
            <div className="mb-3 flex items-center justify-between gap-2">
              <h3 className="text-xs font-bold text-navy dark:text-white">{TITLES[policy.kind]}</h3>
              <span
                title={
                  policy.enabled
                    ? "Scheduled archival runs are active."
                    : "Check 'Schedule enabled' above and click Save to activate automatic runs."
                }
                className={`rounded-full px-2 py-0.5 text-[10px] font-bold ${
                  policy.enabled
                    ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300"
                    : "bg-amber-50 text-amber-700 dark:bg-amber-950/40 dark:text-amber-300"
                }`}
              >
                {policy.enabled ? "Enabled" : "Disabled (Schedule off)"}
              </span>
            </div>
            <dl className="grid grid-cols-1 gap-x-4 gap-y-2 text-[11px] sm:grid-cols-2">
              <div>
                <dt className="font-semibold text-slate-400">Schedule</dt>
                <dd className="mt-0.5 text-slate-700 dark:text-slate-200">{schedule(policy)}</dd>
              </div>
              <div>
                <dt className="font-semibold text-slate-400">Archive format</dt>
                <dd className="mt-0.5 text-slate-700 dark:text-slate-200">{policy.compression}</dd>
              </div>
              {policy.kind === "terminal_recordings" && (
                <div>
                  <dt className="font-semibold text-slate-400">Compress recordings on disk</dt>
                  <dd className="mt-0.5 text-slate-700 dark:text-slate-200">
                    {policy.compress_local ? `After ${policy.compress_after_days} days` : "Off"}
                  </dd>
                </div>
              )}
              <div>
                <dt className="font-semibold text-slate-400">Local purge</dt>
                <dd className="mt-0.5 text-slate-700 dark:text-slate-200">
                  {policy.purge_enabled ? `Delete after ${policy.retention_days} days` : "Disabled"}
                </dd>
              </div>
              <div>
                <dt className="font-semibold text-slate-400">Remote backup</dt>
                <dd className="mt-0.5 text-slate-700 dark:text-slate-200">{destinationSummary(policy)}</dd>
              </div>
              <div>
                <dt className="font-semibold text-slate-400">Require off-site copy before purge</dt>
                <dd className="mt-0.5 text-slate-700 dark:text-slate-200">
                  {policy.require_archive_before_purge ? "Yes" : "No"}
                </dd>
              </div>
              <div>
                <dt className="font-semibold text-slate-400">Last run</dt>
                <dd className="mt-0.5 text-slate-700 dark:text-slate-200">
                  {fmtTime(policy.last_run_at)}{policy.last_run_status ? ` · ${policy.last_run_status}` : ""}
                </dd>
              </div>
              <div>
                <dt className="font-semibold text-slate-400">Next run</dt>
                <dd className="mt-0.5 text-slate-700 dark:text-slate-200">{fmtTime(policy.next_run_at)}</dd>
              </div>
            </dl>
          </div>
        ))}
      </div>
    </section>
  );
}

function PolicyCard({
  policy,
  destinations,
  onChanged,
}: {
  policy: RetentionPolicy;
  destinations: BackupDestination[];
  onChanged: () => void;
}) {
  const [cfg, setCfg] = useState(policy);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const metrics = policy.kind === "device_metrics";

  // Re-sync only when the saved settings change, so background refreshes
  // don't discard unsaved edits.
  const saved = JSON.stringify([
    policy.enabled, policy.frequency, policy.hour_utc, policy.interval_hours, policy.day_of_week,
    policy.compression, policy.compress_local, policy.compress_after_days, policy.archive_enabled,
    policy.destination_ids, policy.purge_enabled, policy.retention_days, policy.require_archive_before_purge,
  ]);
  useEffect(() => setCfg(policy), [saved]); // eslint-disable-line react-hooks/exhaustive-deps

  const set = (patch: Partial<RetentionPolicy>) => setCfg((c) => ({ ...c, ...patch }));

  const act = async (fn: () => Promise<unknown>, ok: string) => {
    setBusy(true);
    setMsg(null);
    try {
      await fn();
      setMsg({ ok: true, text: ok });
      onChanged();
    } catch (err) {
      setMsg({ ok: false, text: errorText(err, "Request failed.") });
    } finally {
      setBusy(false);
    }
  };

  const save = () =>
    act(
      () =>
        api.put(`/retention/policies/${policy.kind}`, {
          enabled: cfg.enabled,
          frequency: cfg.frequency,
          hour_utc: cfg.hour_utc,
          interval_hours: cfg.interval_hours,
          day_of_week: cfg.day_of_week,
          compression: cfg.compression,
          compress_local: cfg.compress_local,
          compress_after_days: cfg.compress_after_days,
          archive_enabled: cfg.archive_enabled,
          destination_ids: cfg.destination_ids,
          purge_enabled: cfg.purge_enabled,
          retention_days: cfg.retention_days,
          require_archive_before_purge: cfg.require_archive_before_purge,
        }),
      "Policy saved."
    );

  const toggleDestination = (id: string) => {
    const current = cfg.destination_ids ?? destinations.map((d) => d.id);
    const next = current.includes(id) ? current.filter((x) => x !== id) : [...current, id];
    set({ destination_ids: next.length ? next : null });
  };

  const number = (key: "hour_utc" | "interval_hours" | "compress_after_days" | "retention_days", min: number, max: number) => (
    <input
      type="number"
      min={min}
      max={max}
      className={`${input} w-20`}
      value={cfg[key]}
      onChange={(e) => set({ [key]: Math.min(max, Math.max(min, Number(e.target.value) || min)) })}
    />
  );

  const check = (
    key: "enabled" | "compress_local" | "archive_enabled" | "purge_enabled" | "require_archive_before_purge",
    label: string
  ) => (
    <label className="flex items-center gap-1.5 cursor-pointer">
      <input type="checkbox" className="accent-brandblue" checked={cfg[key]} onChange={(e) => set({ [key]: e.target.checked })} />
      {label}
    </label>
  );

  const usage = policy.usage;

  return (
    <div className={`${card} space-y-3`}>
      <div>
        <h2 className="text-sm font-bold text-navy dark:text-white">{TITLES[policy.kind]}</h2>
        <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
          {metrics
            ? `Exports metrics to compressed archives before they age out of the live store (kept ${policy.live_retention?.period}).`
            : "Compresses, archives off-site and purges privileged session transcripts."}
        </p>
        <p className="text-xs text-slate-400 mt-1">
          {metrics
            ? `${usage.archive_files ?? 0} local archives · ${fmtBytes(usage.archive_bytes)}`
            : `${usage.recordings ?? 0} recordings · ${usage.compressed ?? 0} compressed · ${usage.archived_offsite ?? 0} off-site · ${fmtBytes(usage.stored_bytes)} on disk (${fmtBytes(usage.raw_bytes)} original)`}
        </p>
      </div>

      {policy.warnings.map((w) => (
        <p key={w} className="text-xs rounded-lg bg-amber-50 text-amber-800 dark:bg-amber-950/40 dark:text-amber-300 px-3 py-2">{w}</p>
      ))}

      <div className={row}>
        {check("enabled", "Schedule enabled")}
        <select className={input} value={cfg.frequency} onChange={(e) => set({ frequency: e.target.value as RetentionPolicy["frequency"] })}>
          <option value="daily">Daily</option>
          <option value="weekly">Weekly</option>
          <option value="interval">Every N hours</option>
        </select>
        {cfg.frequency === "weekly" && (
          <select className={input} value={cfg.day_of_week} onChange={(e) => set({ day_of_week: Number(e.target.value) })}>
            {["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((d, i) => (
              <option key={d} value={i}>{d}</option>
            ))}
          </select>
        )}
        {cfg.frequency === "interval" ? (
          <label className="flex items-center gap-1.5">Every {number("interval_hours", 1, 720)} hrs</label>
        ) : (
          <label className="flex items-center gap-1.5">at UTC hour {number("hour_utc", 0, 23)}</label>
        )}
      </div>

      <div className={row}>
        <label className="flex items-center gap-1.5">
          Compression
          <select className={input} value={cfg.compression} onChange={(e) => set({ compression: e.target.value as RetentionPolicy["compression"] })}>
            <option value="gzip">gzip</option>
            <option value="zip">zip</option>
          </select>
        </label>
        {!metrics && check("compress_local", "Compress on disk")}
        {!metrics && cfg.compress_local && (
          <label className="flex items-center gap-1.5">after {number("compress_after_days", 0, 3650)} days</label>
        )}
      </div>

      <div className={row}>
        {check("purge_enabled", metrics ? "Delete old local archives" : "Delete old recordings")}
        <label className="flex items-center gap-1.5">Retain {number("retention_days", 1, 3650)} days</label>
      </div>

      <div className={row}>
        {check("archive_enabled", "Remote destination backup")}
        {cfg.archive_enabled && check("require_archive_before_purge", "Never delete before an off-site copy exists")}
      </div>

      {cfg.archive_enabled && (
        <div className={row}>
          {destinations.map((d) => (
            <label key={d.id} className="flex items-center gap-1.5 cursor-pointer">
              <input
                type="checkbox"
                className="accent-brandblue"
                checked={cfg.destination_ids === null || cfg.destination_ids.includes(d.id)}
                onChange={() => toggleDestination(d.id)}
              />
              {d.name} ({d.type}){!d.enabled && " · disabled"}
            </label>
          ))}
          <Link to="/backups" className="text-brandblue font-semibold">
            {destinations.length ? "Manage destinations" : "Add a destination"}
          </Link>
        </div>
      )}

      <div className="flex items-center gap-2 flex-wrap pt-3 border-t border-slate-100 dark:border-slate-800">
        <span className="text-[11px] text-slate-400">
          Last: {fmtTime(policy.last_run_at)} {policy.last_run_status ?? ""} · Next: {fmtTime(policy.next_run_at)}
        </span>
        <button className={`${button} ml-auto`} disabled={busy} onClick={() => act(() => api.post(`/retention/policies/${policy.kind}/run`), "Run queued.")}>
          Run Now
        </button>
        <button className="px-3.5 py-1.5 rounded-lg bg-brandblue text-white text-xs font-bold disabled:opacity-50" disabled={busy} onClick={save}>
          Save
        </button>
      </div>
      {policy.last_error && <p className="text-[11px] text-red-600">{policy.last_error}</p>}
      {msg && <p className={`text-[11px] font-semibold ${msg.ok ? "text-emerald-600" : "text-red-600"}`}>{msg.text}</p>}
    </div>
  );
}

export default function Retention() {
  const { user } = useAuth();
  const allowed = !!user?.is_msp_staff && user?.role === "network_admin";
  const [policies, setPolicies] = useState<RetentionPolicy[]>([]);
  const [jobs, setJobs] = useState<ArchiveJob[]>([]);
  const [destinations, setDestinations] = useState<BackupDestination[]>([]);
  const [error, setError] = useState<string | null>(null);

  const load = async () => {
    try {
      const [p, j, d] = await Promise.all([
        api.get<{ policies: RetentionPolicy[] }>("/retention/policies"),
        api.get<ArchiveJob[]>("/retention/jobs"),
        api.get<BackupDestination[]>("/backups/destinations"),
      ]);
      setPolicies(p.data.policies);
      setJobs(j.data);
      setDestinations(d.data);
      setError(null);
    } catch (err) {
      setError(errorText(err, "Failed to load retention settings."));
    }
  };

  useEffect(() => {
    if (allowed) load();
  }, [allowed]); // eslint-disable-line react-hooks/exhaustive-deps

  // Poll while something is running.
  const running = jobs.some((j) => j.status === "running");
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(load, 4000);
    return () => clearInterval(timer);
  }, [running]); // eslint-disable-line react-hooks/exhaustive-deps

  if (!allowed) {
    return <div className={`${card} text-center text-slate-500`}>Retention &amp; archival is only available to MSP Network Admins.</div>;
  }

  const download = async (job: ArchiveJob) => {
    try {
      const res = await api.get(`/retention/jobs/${job.id}/download`, { responseType: "blob" as any });
      const url = window.URL.createObjectURL(new Blob([res.data as BlobPart]));
      const a = document.createElement("a");
      a.href = url;
      a.download = job.file_name || "archive";
      a.click();
      window.URL.revokeObjectURL(url);
    } catch (err) {
      setError(errorText(err, "Download failed."));
    }
  };

  const remove = async (job: ArchiveJob) => {
    if (!window.confirm("Delete this run and its archive file? This can't be undone.")) return;
    try {
      await api.delete(`/retention/jobs/${job.id}`);
      load();
    } catch (err) {
      setError(errorText(err, "Delete failed."));
    }
  };

  return (
    <div>
      <div className="flex items-center justify-between mb-5">
        <h1 className="text-2xl font-bold text-navy dark:text-white">Retention &amp; Archival</h1>
        <button className={button} onClick={load}>↻ Refresh</button>
      </div>
      {error && <div className="mb-4 p-3 rounded-lg bg-red-50 text-red-700 text-sm">{error}</div>}

      <div className="grid lg:grid-cols-2 gap-4 mb-5 items-start">
        {policies.map((p) => (
          <PolicyCard key={p.kind} policy={p} destinations={destinations} onChanged={load} />
        ))}
      </div>

      <SavedPolicyReference policies={policies} destinations={destinations} />

      <div className={`${card} overflow-x-auto`}>
        <div className="mb-3 flex items-center justify-between gap-2">
          <h2 className="text-sm font-bold text-navy dark:text-white">Archive Run History</h2>
          <span className="text-[11px] text-slate-400">
            Local storage: <code className="font-mono">/app/data/archives</code>
          </span>
        </div>
        <table className="w-full text-xs min-w-[860px] text-slate-600 dark:text-slate-300">
          <thead>
            <tr className="text-left text-slate-400 uppercase text-[10px] tracking-wider">
              {["Started", "Type", "Status", "Archive File & Storage", "Items", "Size", "Off-site", "Actions"].map((h) => (
                <th key={h} className={`py-2 pr-3 ${h === "Actions" ? "text-right pr-0" : ""}`}>{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {jobs.length === 0 && (
              <tr><td colSpan={8} className="py-6 text-center text-slate-400">No runs yet.</td></tr>
            )}
            {jobs.map((j) => {
              const offsiteOk = j.offsite_results ? j.offsite_results.filter((r) => r.status === "success").length : 0;
              const offsiteTotal = j.offsite_results?.length ?? 0;
              const isEmptyRun = j.status === "completed" && (j.item_count ?? 0) === 0 && !j.file_name;
              return (
                <tr key={j.id} className="border-t border-slate-100 dark:border-slate-800 align-middle">
                  <td className="py-2.5 pr-3 whitespace-nowrap">
                    <div className="font-medium text-slate-700 dark:text-slate-200">{fmtTime(j.started_at)}</div>
                    <div className="text-[10px] text-slate-400">
                      {j.triggered_by || "system"}
                      {j.duration_seconds != null ? ` · ${j.duration_seconds}s` : ""}
                    </div>
                  </td>
                  <td className="py-2.5 pr-3 whitespace-nowrap">
                    <span className={`px-2 py-0.5 rounded-full text-[10px] font-semibold ${
                      j.kind === "device_metrics"
                        ? "bg-sky-50 text-sky-700 dark:bg-sky-950/50 dark:text-sky-300"
                        : "bg-purple-50 text-purple-700 dark:bg-purple-950/50 dark:text-purple-300"
                    }`}>
                      {TITLES[j.kind]}
                    </span>
                  </td>
                  <td className="py-2.5 pr-3 whitespace-nowrap" title={j.error_message ?? ""}>
                    <span className={`px-2 py-0.5 rounded-full text-[10px] font-bold uppercase ${
                      j.status === "failed"
                        ? "bg-red-100 text-red-700 dark:bg-red-950/60 dark:text-red-300"
                        : j.status === "completed"
                        ? "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300"
                        : "bg-blue-100 text-blue-700 dark:bg-blue-950/60 dark:text-blue-300"
                    }`}>
                      {j.status}
                    </span>
                  </td>
                  <td className="py-2.5 pr-3 max-w-[280px]">
                    {j.file_name ? (
                      <div className="min-w-0">
                        <div className="font-mono text-[11px] font-semibold text-navy dark:text-white truncate" title={j.file_name}>
                          {j.file_name}
                        </div>
                        <div className="font-mono text-[10px] text-slate-400 truncate" title={j.storage_location || "/app/data/archives"}>
                          {j.storage_location || "/app/data/archives"}
                        </div>
                      </div>
                    ) : j.status === "failed" ? (
                      <span className="text-[11px] text-red-600 dark:text-red-400 line-clamp-2" title={j.error_message || ""}>
                        {j.error_message || "Archive failed before creating file"}
                      </span>
                    ) : isEmptyRun ? (
                      <span className="text-[11px] text-slate-400 italic">No new data due in window</span>
                    ) : (
                      <span className="text-[11px] text-slate-400 italic">Pending…</span>
                    )}
                  </td>
                  <td className="py-2.5 pr-3 font-mono">{j.item_count ?? 0}</td>
                  <td className="py-2.5 pr-3 font-mono whitespace-nowrap">
                    {j.size_bytes != null && j.size_bytes > 0
                      ? fmtBytes(j.size_bytes)
                      : isEmptyRun
                      ? "0 B"
                      : fmtBytes(j.size_bytes)}
                  </td>
                  <td className="py-2.5 pr-3 whitespace-nowrap" title={j.offsite_results?.map((r) => `${r.name}: ${r.status}${r.error ? ` (${r.error})` : ""}`).join("\n")}>
                    {j.offsite_results && offsiteTotal > 0 ? (
                      <span className={`px-2 py-0.5 rounded-full text-[10px] font-semibold ${
                        offsiteOk === offsiteTotal
                          ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300"
                          : "bg-red-50 text-red-700 dark:bg-red-950/50 dark:text-red-300"
                      }`}>
                        {offsiteOk}/{offsiteTotal} · {j.offsite_results.map((r) => r.name).join(", ")}
                      </span>
                    ) : (
                      <span className="px-2 py-0.5 rounded-full text-[10px] font-medium bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                        Local only
                      </span>
                    )}
                  </td>
                  <td className="py-2.5 text-right whitespace-nowrap">
                    {j.downloadable && (
                      <button className="text-brandblue font-semibold mr-3 hover:underline" onClick={() => download(j)}>Download</button>
                    )}
                    {j.status !== "running" && (
                      <button className="text-red-500 font-semibold hover:underline" onClick={() => remove(j)}>Delete</button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}