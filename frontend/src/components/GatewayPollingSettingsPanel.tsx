import { FormEvent, useEffect, useState } from "react";
import { api } from "../lib/api";

interface SnmpPollingSettings {
  max_concurrent_polls: number;
  effective_max_concurrent_polls: number;
  updated_by: string | null;
  updated_at: string | null;
}

function responseError(error: any): string {
  const detail = error?.response?.data?.detail;
  return typeof detail === "string" ? detail : "Unable to update polling concurrency.";
}

export default function GatewayPollingSettingsPanel() {
  const [settings, setSettings] = useState<SnmpPollingSettings | null>(null);
  const [value, setValue] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    api.get<SnmpPollingSettings>("/device-gateway-settings/snmp-polling")
      .then(({ data }) => {
        if (!active) return;
        setSettings(data);
        setValue(String(data.max_concurrent_polls));
      })
      .catch((err) => {
        if (active) setError(responseError(err));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => { active = false; };
  }, []);

  const save = async (event: FormEvent) => {
    event.preventDefault();
    const concurrency = Number(value);
    if (!Number.isInteger(concurrency) || concurrency < 1 || concurrency > 32) {
      setError("Enter a whole number from 1 to 32.");
      return;
    }

    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const { data } = await api.put<SnmpPollingSettings>(
        "/device-gateway-settings/snmp-polling",
        { max_concurrent_polls: concurrency },
      );
      setSettings(data);
      setValue(String(data.max_concurrent_polls));
      setNotice("Saved. The Device Gateway applies the new limit within five seconds.");
    } catch (err: any) {
      setError(responseError(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className="rounded-xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900 p-5 space-y-4">
      <div>
        <h2 className="text-lg font-bold text-navy dark:text-white">SNMP poll concurrency</h2>
        <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
          Set the install-wide maximum number of SNMP polls the Device Gateway runs at once. Scheduled and manual polls share this limit.
        </p>
      </div>

      <div className="rounded-lg border border-blue-200 dark:border-blue-800 bg-blue-50 dark:bg-blue-950/30 p-3 text-sm text-blue-900 dark:text-blue-200">
        The poller currently dispatches up to 16 scheduled jobs; this setting controls how many the Gateway executes concurrently. Lower it to reduce load. Existing polls finish normally when you lower the limit.
      </div>

      {loading ? (
        <p role="status" className="text-sm text-slate-500 dark:text-slate-400">Loading polling settings…</p>
      ) : (
        <form onSubmit={save} className="flex flex-wrap items-end gap-3">
          <label className="block">
            <span className="block text-xs font-bold text-slate-600 dark:text-slate-300 mb-1">Maximum concurrent polls (1–32)</span>
            <input
              type="number"
              min={1}
              max={32}
              step={1}
              value={value}
              onChange={(event) => setValue(event.target.value)}
              disabled={saving}
              className="w-40 rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 px-3 py-2 text-sm text-navy dark:text-white"
            />
          </label>
          <button
            type="submit"
            disabled={saving || loading || !settings}
            className="rounded-lg bg-brandblue px-4 py-2 text-sm font-bold text-white disabled:opacity-50"
          >
            {saving ? "Saving…" : "Save concurrency"}
          </button>
          {settings && (
            <p className="text-xs text-slate-500 dark:text-slate-400">
              Effective limit: {settings.effective_max_concurrent_polls}
              {settings.updated_by ? ` · Last changed by ${settings.updated_by}` : ""}
            </p>
          )}
        </form>
      )}

      {error && <p role="alert" className="text-sm text-riskcrit">{error}</p>}
      {notice && <p role="status" className="text-sm text-risklow">{notice}</p>}
    </section>
  );
}
