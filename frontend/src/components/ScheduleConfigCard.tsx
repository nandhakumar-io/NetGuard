import { useEffect, useMemo, useState } from "react";
import { api } from "../lib/api";

interface ScheduleConfig {
  enabled: boolean;
  frequency: "daily" | "interval" | "weekly";
  hour_utc: number;
  interval_hours: number;
  baseline?: string;
  include_database?: boolean;
  include_metrics?: boolean;
  retention_days?: number;
  last_run_at: string | null;
}

function formatCadence(cfg: ScheduleConfig): string {
  const hh = String(cfg.hour_utc).padStart(2, "0");
  if (cfg.frequency === "interval") return `Every ${cfg.interval_hours} hour${cfg.interval_hours === 1 ? "" : "s"}`;
  if (cfg.frequency === "weekly") return `Weekly on Monday at ${hh}:00 UTC`;
  return `Daily at ${hh}:00 UTC`;
}

export default function ScheduleConfigCard({
  kind,
  title,
  description,
  canEdit,
}: {
  kind: "drift" | "backups";
  title: string;
  description: string;
  canEdit: boolean;
}) {
  const endpoint = kind === "drift" ? "/drift/schedule" : "/backups/schedule";
  const [savedCfg, setSavedCfg] = useState<ScheduleConfig | null>(null);
  const [cfg, setCfg] = useState<ScheduleConfig | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [running, setRunning] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    let active = true;
    setLoadError(null);
    api
      .get<ScheduleConfig>(endpoint)
      .then((res) => {
        if (!active) return;
        setSavedCfg(res.data);
        setCfg(res.data);
      })
      .catch((err: any) => {
        if (!active) return;
        setLoadError(err?.response?.data?.detail || "Unable to load schedule configuration.");
      });
    return () => {
      active = false;
    };
  }, [endpoint]);

  const isDirty = useMemo(() => {
    if (!savedCfg || !cfg) return false;
    return (
      savedCfg.enabled !== cfg.enabled ||
      savedCfg.frequency !== cfg.frequency ||
      savedCfg.hour_utc !== cfg.hour_utc ||
      savedCfg.interval_hours !== cfg.interval_hours ||
      (kind === "drift" && savedCfg.baseline !== cfg.baseline) ||
      (kind === "backups" &&
        (savedCfg.retention_days !== cfg.retention_days ||
          Boolean(savedCfg.include_database) !== Boolean(cfg.include_database) ||
          Boolean(savedCfg.include_metrics) !== Boolean(cfg.include_metrics)))
    );
  }, [savedCfg, cfg, kind]);

  if (loadError) {
    return (
      <div className="bg-red-50 dark:bg-red-950/30 border border-red-200 dark:border-red-900/50 rounded-xl p-4 mb-5 text-xs text-red-700 dark:text-red-300">
        <span className="font-bold">{title}:</span> {loadError}
      </div>
    );
  }

  if (!cfg || !savedCfg) {
    return (
      <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-xl p-4 shadow-sm mb-5 animate-pulse h-24" />
    );
  }

  const save = async (next: ScheduleConfig) => {
    setSaving(true);
    setMsg(null);
    const payload =
      kind === "drift"
        ? {
            enabled: next.enabled,
            frequency: next.frequency,
            hour_utc: next.hour_utc,
            interval_hours: next.interval_hours,
            baseline: next.baseline || "previous_backup",
          }
        : {
            enabled: next.enabled,
            frequency: next.frequency,
            hour_utc: next.hour_utc,
            interval_hours: next.interval_hours,
            include_database: Boolean(next.include_database),
            include_metrics: Boolean(next.include_metrics),
            retention_days: next.retention_days ?? 30,
          };
    try {
      const res = await api.put<ScheduleConfig>(endpoint, payload);
      setSavedCfg(res.data);
      setCfg(res.data);
      setMsg({ ok: true, text: "Schedule saved." });
    } catch (err: any) {
      setMsg({ ok: false, text: err?.response?.data?.detail || "Failed to save schedule." });
    } finally {
      setSaving(false);
    }
  };

  const runNow = async () => {
    setRunning(true);
    setMsg(null);
    try {
      const res = await api.post(`${endpoint}/run-now`);
      const nowIso = new Date().toISOString();
      setSavedCfg((prev) => (prev ? { ...prev, last_run_at: nowIso } : prev));
      setCfg((prev) => (prev ? { ...prev, last_run_at: nowIso } : prev));
      const failedCount = Object.keys(res.data?.failed || {}).length;
      const skippedCount = Object.keys(res.data?.skipped || {}).length;
      const succeededCount = Array.isArray(res.data?.succeeded) ? res.data.succeeded.length : null;
      setMsg({
        ok: kind === "drift" || (failedCount === 0 && skippedCount === 0),
        text:
          kind === "drift"
            ? "Fleet drift sweep queued."
            : succeededCount === null
            ? "Fleet backup triggered."
            : `Fleet backup complete: ${succeededCount} succeeded, ${failedCount} failed, ${skippedCount} skipped as unreachable.`,
      });
    } catch (err: any) {
      setMsg({ ok: false, text: err?.response?.data?.detail || "Failed to trigger run." });
    } finally {
      setRunning(false);
    }
  };

  return (
    <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-xl p-4 shadow-sm mb-5">
      <div className="flex items-start justify-between gap-4 flex-wrap">
        <div>
          <div className="flex items-center gap-2">
            <h3 className="text-sm font-bold text-navy dark:text-white">{title}</h3>
            <span
              className={`text-[10px] font-bold uppercase px-2 py-0.5 rounded-full ${
                savedCfg.enabled
                  ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300"
                  : "bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400"
              }`}
            >
              {savedCfg.enabled ? "Enabled" : "Paused"}
            </span>
            {isDirty && (
              <span className="text-[10px] font-bold uppercase px-2 py-0.5 rounded-full bg-amber-50 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300">
                Unsaved changes
              </span>
            )}
          </div>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">{description}</p>
        </div>
        {savedCfg.last_run_at && (
          <span className="text-[11px] text-slate-400">
            Last run: {new Date(savedCfg.last_run_at).toLocaleString()}
          </span>
        )}
      </div>

      <div className="mt-3 pt-3 border-t border-slate-100 dark:border-slate-800 flex items-center gap-3 flex-wrap text-xs">
        <label className="flex items-center gap-1.5 font-semibold text-slate-700 dark:text-slate-200 cursor-pointer">
          <input
            type="checkbox"
            disabled={!canEdit}
            checked={cfg.enabled}
            onChange={(e) => setCfg({ ...cfg, enabled: e.target.checked })}
            className="accent-brandblue rounded"
          />
          Auto-run enabled
        </label>

        <select
          disabled={!canEdit}
          value={cfg.frequency}
          onChange={(e) => setCfg({ ...cfg, frequency: e.target.value as ScheduleConfig["frequency"] })}
          className="rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 px-2.5 py-1.5 text-xs"
        >
          <option value="daily">Daily</option>
          <option value="weekly">Weekly</option>
          <option value="interval">Every N hours</option>
        </select>

        {cfg.frequency === "interval" ? (
          <label className="flex items-center gap-1.5 text-slate-600 dark:text-slate-300">
            Every
            <input
              type="number"
              min={1}
              max={720}
              disabled={!canEdit}
              value={cfg.interval_hours}
              onChange={(e) => setCfg({ ...cfg, interval_hours: Number(e.target.value) || 24 })}
              className="w-16 rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 px-2 py-1 text-xs"
            />
            hrs
          </label>
        ) : (
          <label className="flex items-center gap-1.5 text-slate-600 dark:text-slate-300">
            at UTC hour
            <input
              type="number"
              min={0}
              max={23}
              disabled={!canEdit}
              value={cfg.hour_utc}
              onChange={(e) => setCfg({ ...cfg, hour_utc: Number(e.target.value) || 0 })}
              className="w-14 rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 px-2 py-1 text-xs"
            />
            :00
          </label>
        )}

        {kind === "drift" && (
          <select
            disabled={!canEdit}
            value={cfg.baseline || "previous_backup"}
            onChange={(e) => setCfg({ ...cfg, baseline: e.target.value })}
            className="rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 px-2.5 py-1.5 text-xs"
          >
            <option value="previous_backup">Baseline: Previous Backup</option>
            <option value="golden_config">Baseline: Golden Config</option>
          </select>
        )}

        {kind === "backups" && (
          <>
            <label className="flex items-center gap-1.5 text-slate-600 dark:text-slate-300">
              Retain
              <input
                type="number"
                min={1}
                max={365}
                disabled={!canEdit}
                value={cfg.retention_days ?? 30}
                onChange={(e) => setCfg({ ...cfg, retention_days: Number(e.target.value) || 30 })}
                className="w-14 rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 px-2 py-1 text-xs"
              />
              days
            </label>
            <label className="flex items-center gap-1.5 text-slate-600 dark:text-slate-300 cursor-pointer">
              <input
                type="checkbox"
                disabled={!canEdit}
                checked={Boolean(cfg.include_database)}
                onChange={(e) =>
                  setCfg({
                    ...cfg,
                    include_database: e.target.checked,
                    include_metrics: e.target.checked ? cfg.include_metrics : false,
                  })
                }
                className="accent-brandblue rounded"
              />
              Include DB
            </label>
            <label className="flex items-center gap-1.5 text-slate-600 dark:text-slate-300 cursor-pointer">
              <input
                type="checkbox"
                disabled={!canEdit || !cfg.include_database}
                checked={Boolean(cfg.include_metrics)}
                onChange={(e) => setCfg({ ...cfg, include_metrics: e.target.checked })}
                className="accent-brandblue rounded"
              />
              Include VictoriaMetrics
            </label>
          </>
        )}

        {canEdit && (
          <div className="flex items-center gap-2 ml-auto">
            <button
              type="button"
              onClick={runNow}
              disabled={running}
              className="px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 font-semibold text-slate-700 dark:text-slate-200 hover:bg-slate-50 dark:hover:bg-slate-800 disabled:opacity-50"
            >
              {running ? "Running…" : "Run Now"}
            </button>
            <button
              type="button"
              onClick={() => save(cfg)}
              disabled={saving}
              className="px-3.5 py-1.5 rounded-lg bg-brandblue text-white font-bold hover:opacity-90 disabled:opacity-50"
            >
              {saving ? "Saving…" : "Save Schedule"}
            </button>
          </div>
        )}
      </div>

      {/* Persistent Active Schedule summary (reflects saved backend config across refreshes) */}
      <div className="mt-3 rounded-lg bg-slate-50 dark:bg-slate-800/60 border border-slate-200/80 dark:border-slate-700/70 px-3 py-2 flex items-center justify-between gap-3 flex-wrap text-[11px] text-slate-600 dark:text-slate-300">
        <div className="flex items-center gap-2 flex-wrap">
          <span className="font-bold uppercase tracking-wide text-slate-500 dark:text-slate-400">
            Active Schedule:
          </span>
          <span className="font-semibold text-navy dark:text-white">
            {savedCfg.enabled ? formatCadence(savedCfg) : "Paused"}
          </span>
          {kind === "drift" && (
            <>
              <span className="text-slate-300 dark:text-slate-600">•</span>
              <span>
                Baseline:{" "}
                <strong className="text-slate-800 dark:text-slate-100">
                  {savedCfg.baseline === "golden_config" ? "Golden Config" : "Previous Backup"}
                </strong>
              </span>
            </>
          )}
          {kind === "backups" && (
            <>
              <span className="text-slate-300 dark:text-slate-600">•</span>
              <span>
                Retention:{" "}
                <strong className="text-slate-800 dark:text-slate-100">
                  {savedCfg.retention_days ?? 30} days
                </strong>
              </span>
              <span className="text-slate-300 dark:text-slate-600">•</span>
              <span>
                Database:{" "}
                <strong className="text-slate-800 dark:text-slate-100">
                  {savedCfg.include_database ? "Included" : "Configs only"}
                </strong>
              </span>
              {savedCfg.include_database && (
                <>
                  <span className="text-slate-300 dark:text-slate-600">•</span>
                  <span>
                    VictoriaMetrics:{" "}
                    <strong className="text-slate-800 dark:text-slate-100">
                      {savedCfg.include_metrics ? "Included" : "Not included"}
                    </strong>
                  </span>
                </>
              )}
            </>
          )}
        </div>
        <span className="text-slate-400">
          {savedCfg.last_run_at
            ? `Last run: ${new Date(savedCfg.last_run_at).toLocaleString()}`
            : "Not triggered yet"}
        </span>
      </div>

      {msg && (
        <p className={`text-[11px] font-semibold mt-2 ${msg.ok ? "text-emerald-600" : "text-red-600"}`}>
          {msg.text}
        </p>
      )}
    </div>
  );
}
