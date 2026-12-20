/**
 * PushSettings — per-user push notification subscription manager.
 *
 * Supports two providers wired by the backend:
 *   1. ntfy    — user pastes their topic URL (self-hosted ntfy or ntfy.sh)
 *   2. Browser — registers the current browser via the Web Push API (VAPID)
 *
 * All subscriptions are self-scoped (GET /push-subscriptions returns only the
 * current user's) so no admin role is needed.
 */
import { useEffect, useRef, useState } from "react";
import { api } from "../lib/api";

// ─── Types ──────────────────────────────────────────────────────────────────

type PushProvider = "ntfy" | "browser";

interface PushSub {
  id: string;
  label: string;
  provider: PushProvider;
  target: string;
  include_non_critical: boolean;
  include_actions: string[] | null;
  enabled: boolean;
  created_at: string | null;
  last_pushed_at: string | null;
}

interface PushConfig {
  configured: boolean;
  public_key: string | null;
  ntfy_public_url?: string | null;
}

const PROVIDER_META: Record<
  PushProvider,
  {
    label: string;
    icon: string;
    color: string;
    bg: string;
    border: string;
    text: string;
    placeholder: string;
    hint: string;
  }
> = {
  ntfy: {
    label: "ntfy",
    icon: "📨",
    color: "from-cyan-500 to-teal-600",
    bg: "bg-cyan-50 dark:bg-cyan-950/30",
    border: "border-cyan-200 dark:border-cyan-800",
    text: "text-cyan-700 dark:text-cyan-300",
    placeholder: "http://localhost:8090/netguard-alerts",
    hint: "Paste the full topic URL from your self-hosted ntfy server or https://ntfy.sh.",
  },
  browser: {
    label: "Browser",
    icon: "🌐",
    color: "from-violet-500 to-indigo-600",
    bg: "bg-violet-50 dark:bg-violet-950/30",
    border: "border-violet-200 dark:border-violet-800",
    text: "text-violet-700 dark:text-violet-300",
    placeholder: "",
    hint: "Subscribes this browser session via the Web Push API. Requires your browser to grant notification permission.",
  },
};

const ALL_ACTIONS = [
  { key: "acknowledge", label: "Acknowledge" },
  { key: "escalate", label: "Escalate" },
  { key: "run_runbook", label: "Run Runbook" },
];

function fmtDate(iso: string | null) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

function urlBase64ToUint8Array(base64String: string): Uint8Array {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const rawData = window.atob(base64);
  const outputArray = new Uint8Array(rawData.length);
  for (let i = 0; i < rawData.length; ++i) {
    outputArray[i] = rawData.charCodeAt(i);
  }
  return outputArray;
}

// ─── Add / Edit modal ────────────────────────────────────────────────────────

function SubscriptionModal({
  editSub,
  vapid,
  onClose,
  onSaved,
}: {
  editSub: PushSub | null;
  vapid: PushConfig;
  onClose: () => void;
  onSaved: (sub: PushSub) => void;
}) {
  const isEditing = !!editSub;
  const ntfyBase = (vapid.ntfy_public_url || "http://localhost:8090").replace(/\/$/, "");
  const [provider, setProvider] = useState<PushProvider>(editSub?.provider || "ntfy");
  const [label, setLabel] = useState(editSub?.label || (provider === "browser" ? "This Browser" : "My Phone"));
  const [target, setTarget] = useState(
    editSub && editSub.provider !== "browser" ? editSub.target : ""
  );
  const [includeNonCritical, setIncludeNonCritical] = useState(
    editSub?.include_non_critical || false
  );
  const [includeActions, setIncludeActions] = useState<string[]>(
    editSub?.include_actions || []
  );
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const toggleAction = (key: string) => {
    setIncludeActions((prev) =>
      prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key]
    );
  };

  const subscribeBrowser = async (): Promise<{ endpoint: string; p256dh: string; auth: string }> => {
    if (!vapid.public_key) {
      throw new Error("Server VAPID public key is not configured.");
    }
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      throw new Error("Web Push requires a modern browser over HTTPS or http://localhost.");
    }
    // Ensure our service worker is actually registered before waiting on .ready.
    await navigator.serviceWorker.register("/sw.js", { scope: "/" });
    const reg = await navigator.serviceWorker.ready;
    const existing = await reg.pushManager.getSubscription();
    if (existing) await existing.unsubscribe();
    const keyBytes = urlBase64ToUint8Array(vapid.public_key);
    const sub = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: keyBytes.buffer as ArrayBuffer,
    });
    const json = sub.toJSON() as { endpoint: string; keys: { p256dh: string; auth: string } };
    if (!json?.endpoint || !json?.keys?.p256dh || !json?.keys?.auth) {
      throw new Error("Browser returned an incomplete push subscription.");
    }
    return { endpoint: json.endpoint, p256dh: json.keys.p256dh, auth: json.keys.auth };
  };

  const handleSave = async () => {
    setError(null);
    if (provider !== "browser" && !target.trim()) {
      setError("Enter a topic URL first.");
      return;
    }
    setSaving(true);
    try {
      let payload: Record<string, unknown>;
      if (isEditing) {
        payload = {
          label,
          include_non_critical: includeNonCritical,
          include_actions: includeActions.length ? includeActions : null,
        };
        if (provider !== "browser") payload.target = target;
        const res = await api.patch<PushSub>(`/push-subscriptions/${editSub!.id}`, payload);
        onSaved(res.data);
      } else {
        if (provider === "browser") {
          if (!("Notification" in window)) {
            setError("This browser does not support notifications (or requires HTTPS / localhost).");
            setSaving(false);
            return;
          }
          const perm = await Notification.requestPermission();
          if (perm !== "granted") {
            setError("Notification permission denied. Allow notifications for this site and try again.");
            setSaving(false);
            return;
          }
          const keys = await subscribeBrowser();
          payload = {
            label,
            provider,
            include_non_critical: includeNonCritical,
            include_actions: includeActions.length ? includeActions : null,
            ...keys,
          };
        } else {
          payload = {
            label,
            provider,
            target: target.trim(),
            include_non_critical: includeNonCritical,
            include_actions: includeActions.length ? includeActions : null,
          };
        }
        const res = await api.post<PushSub>("/push-subscriptions", payload);
        onSaved(res.data);
      }
      onClose();
    } catch (e: unknown) {
      const err = e as { response?: { data?: { detail?: string } }; message?: string };
      if (err?.response) {
        setError(err.response.data?.detail || "Failed to save subscription.");
      } else {
        setError(err?.message || "Could not reach the server. Check your connection and try again.");
      }
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    if (!target.trim() && provider !== "browser") {
      setError("Enter a topic URL first.");
      return;
    }
    if (provider === "browser") {
      setError("Save first, then test from the subscription card.");
      return;
    }
    setTesting(true);
    setTestResult(null);
    setError(null);
    try {
      const res = await api.post<{ sent: boolean; message: string }>("/push-subscriptions/test-target", {
        provider,
        target: target.trim(),
      });
      setTestResult(res.data.message);
    } catch (e: unknown) {
      const err = e as { response?: { data?: { detail?: string } } };
      setError(err?.response?.data?.detail || "Test failed.");
    } finally {
      setTesting(false);
    }
  };

  const meta = PROVIDER_META[provider];

  return (
    <div className="fixed inset-0 z-50 bg-black/50 backdrop-blur-sm flex items-center justify-center p-4">
      <div className="bg-white dark:bg-slate-900 rounded-2xl shadow-2xl border border-slate-200 dark:border-slate-700 w-full max-w-lg">
        <div className={`bg-gradient-to-r ${meta.color} px-6 py-4 rounded-t-2xl`}>
          <h2 className="text-lg font-bold text-white">
            {isEditing ? `Edit ${meta.label} Subscription` : "Add Push Subscription"}
          </h2>
          <p className="text-white/70 text-xs mt-0.5">
            Push notifications delivered to your device on critical alerts.
          </p>
        </div>

        <div className="p-6 flex flex-col gap-5">
          {/* Provider selector (add mode only) */}
          {!isEditing && (
            <div>
              <label className="block text-xs font-semibold text-slate-500 dark:text-slate-400 mb-2 uppercase tracking-wider">Provider</label>
              <div className="grid grid-cols-2 gap-3">
                {(["ntfy", "browser"] as const).map((p) => {
                  const m = PROVIDER_META[p];
                  const disabled = p === "browser" && !vapid.configured;
                  return (
                    <button
                      key={p}
                      type="button"
                      disabled={disabled}
                      onClick={() => {
                        setProvider(p);
                        if (label === "My Phone" && p === "browser") setLabel("This Browser");
                        if (label === "This Browser" && p === "ntfy") setLabel("My Phone");
                      }}
                      className={`flex flex-col items-center gap-1.5 py-3 px-3 rounded-xl border-2 transition-all ${
                        provider === p
                          ? `${m.border} ${m.bg}`
                          : "border-slate-200 dark:border-slate-700 hover:border-slate-300"
                      } ${disabled ? "opacity-40 cursor-not-allowed" : "cursor-pointer"}`}
                    >
                      <span className="text-xl">{m.icon}</span>
                      <span className={`text-xs font-bold ${provider === p ? m.text : "text-slate-500"}`}>{m.label}</span>
                      {disabled && <span className="text-[9px] text-slate-400">Not configured</span>}
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          {/* Label */}
          <div>
            <label className="block text-xs font-semibold text-slate-500 dark:text-slate-400 mb-1.5 uppercase tracking-wider">Device Label</label>
            <input
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              placeholder={provider === "browser" ? "e.g. Work Laptop Browser" : "e.g. Work iPhone"}
              className="w-full border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 rounded-lg px-3 py-2 text-sm outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>

          {/* Target (ntfy only) */}
          {provider === "ntfy" && (
            <div>
              <label className="block text-xs font-semibold text-slate-500 dark:text-slate-400 mb-1.5 uppercase tracking-wider">
                Topic URL
              </label>
              <div className="flex gap-2">
                <input
                  value={target}
                  onChange={(e) => setTarget(e.target.value)}
                  placeholder={`${ntfyBase}/netguard-alerts`}
                  className="flex-1 border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 rounded-lg px-3 py-2 text-sm outline-none focus:ring-2 focus:ring-blue-500 font-mono"
                />
                <button
                  type="button"
                  onClick={handleTest}
                  disabled={testing || !target.trim()}
                  className="text-xs font-bold px-3 py-2 rounded-lg border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800 disabled:opacity-40 transition-colors whitespace-nowrap"
                >
                  {testing ? "…" : "Test"}
                </button>
              </div>
              <p className="text-[11px] text-slate-400 mt-1">
                Self-hosted server: <code className="text-cyan-600 dark:text-cyan-400">{ntfyBase}</code> — or use <code className="text-cyan-600 dark:text-cyan-400">https://ntfy.sh/your-topic</code>.
              </p>
            </div>
          )}

          {provider === "browser" && (
            <div className={`${meta.bg} ${meta.border} border rounded-lg px-4 py-3 text-sm ${meta.text}`}>
              {meta.hint}
            </div>
          )}

          {/* Options */}
          <div className="flex flex-col gap-3">
            <label className="flex items-start gap-3 cursor-pointer">
              <input
                type="checkbox"
                checked={includeNonCritical}
                onChange={(e) => setIncludeNonCritical(e.target.checked)}
                className="mt-0.5 accent-blue-600 shrink-0"
              />
              <div>
                <p className="text-sm font-semibold text-slate-700 dark:text-slate-200">Include warnings</p>
                <p className="text-xs text-slate-400">Also receive warning and info alerts, not just critical ones.</p>
              </div>
            </label>

            {provider === "ntfy" && (
              <div>
                <p className="text-xs font-semibold text-slate-500 dark:text-slate-400 uppercase tracking-wider mb-2">Quick-action buttons (ntfy only)</p>
                <div className="flex gap-2 flex-wrap">
                  {ALL_ACTIONS.map(({ key, label: alabel }) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => toggleAction(key)}
                      className={`text-xs font-semibold px-3 py-1.5 rounded-full border transition-colors ${
                        includeActions.includes(key)
                          ? "bg-blue-600 text-white border-blue-600"
                          : "border-slate-200 dark:border-slate-700 text-slate-500 hover:border-blue-400"
                      }`}
                    >
                      {alabel}
                    </button>
                  ))}
                </div>
              </div>
            )}
          </div>

          {testResult && (
            <p className={`text-xs rounded-lg px-3 py-2 font-medium ${testResult.includes("sent") ? "bg-emerald-50 dark:bg-emerald-950/30 text-emerald-700 dark:text-emerald-300 border border-emerald-200 dark:border-emerald-800" : "bg-red-50 dark:bg-red-950/30 text-red-700 dark:text-red-300 border border-red-200 dark:border-red-800"}`}>
              {testResult}
            </p>
          )}
          {error && <p className="text-xs rounded-lg px-3 py-2 bg-red-50 dark:bg-red-950/30 text-red-700 dark:text-red-300 border border-red-200 dark:border-red-800">{error}</p>}

          <div className="flex gap-2 pt-1">
            <button onClick={onClose} className="flex-1 text-sm font-semibold border border-slate-200 dark:border-slate-700 rounded-lg py-2 text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800 transition-colors">Cancel</button>
            <button
              onClick={handleSave}
              disabled={saving}
              className="flex-1 text-sm font-bold bg-blue-600 hover:bg-blue-500 disabled:opacity-50 text-white rounded-lg py-2 transition-colors"
            >
              {saving ? "Saving…" : isEditing ? "Save Changes" : "Add Subscription"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

// ─── Subscription card ───────────────────────────────────────────────────────

function SubCard({
  sub,
  onEdit,
  onDelete,
  onToggle,
  onTest,
}: {
  sub: PushSub;
  onEdit: () => void;
  onDelete: () => void;
  onToggle: () => void;
  onTest: () => void;
}) {
  const meta = PROVIDER_META[sub.provider] || PROVIDER_META.ntfy;
  const [testing, setTesting] = useState(false);
  const [testMsg, setTestMsg] = useState<string | null>(null);
  const [testOk, setTestOk] = useState(false);

  const handleTest = async () => {
    setTesting(true);
    setTestMsg(null);
    try {
      const res = await api.post<{ sent: boolean; message: string }>(`/push-subscriptions/${sub.id}/test`);
      setTestOk(res.data.sent);
      setTestMsg(res.data.message);
    } catch {
      setTestOk(false);
      setTestMsg("Test failed — check your target.");
    } finally {
      setTesting(false);
      setTimeout(() => setTestMsg(null), 5000);
    }
    onTest();
  };

  return (
    <div className={`rounded-xl border overflow-hidden transition-all ${sub.enabled ? "shadow-sm" : "opacity-60"} bg-white dark:bg-slate-800 border-slate-200 dark:border-slate-700`}>
      <div className={`h-1 bg-gradient-to-r ${meta.color}`} />

      <div className="px-4 py-3 flex items-start gap-3 flex-wrap sm:flex-nowrap">
        <div className={`w-9 h-9 rounded-lg shrink-0 flex items-center justify-center text-lg ${meta.bg} border ${meta.border}`}>
          {meta.icon}
        </div>
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-sm font-bold text-slate-800 dark:text-slate-100 truncate">{sub.label}</span>
            <span className={`text-[10px] font-bold uppercase tracking-wider px-1.5 py-0.5 rounded ${meta.bg} ${meta.text} ${meta.border} border`}>
              {meta.label}
            </span>
            {sub.include_non_critical && (
              <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-amber-50 dark:bg-amber-950/30 text-amber-600 dark:text-amber-400 border border-amber-200 dark:border-amber-800">
                All severities
              </span>
            )}
          </div>
          <p className="text-xs text-slate-400 dark:text-slate-500 mt-0.5 truncate font-mono">
            {sub.provider === "browser" ? "Browser Web Push" : sub.target}
          </p>
          <p className="text-[11px] text-slate-400 mt-1">
            Last push: {fmtDate(sub.last_pushed_at)}
          </p>
          {testMsg && (
            <p className={`text-[11px] mt-1 font-semibold ${testOk ? "text-emerald-600 dark:text-emerald-400" : "text-red-500"}`}>
              {testMsg}
            </p>
          )}
        </div>

        <div className="flex items-center gap-1.5 shrink-0 flex-wrap justify-end">
          <button
            onClick={onToggle}
            title={sub.enabled ? "Disable" : "Enable"}
            type="button"
            className={`relative shrink-0 rounded-full transition-colors ${sub.enabled ? "bg-emerald-500" : "bg-slate-300 dark:bg-slate-600"}`}
            style={{ width: 32, height: 18 }}
          >
            <span className={`absolute top-0.5 w-3.5 h-3.5 rounded-full bg-white shadow transition-transform ${sub.enabled ? "translate-x-[15px]" : "translate-x-0.5"}`} />
          </button>
          <div className="w-px h-5 bg-slate-200 dark:bg-slate-600 mx-0.5" />
          <button
            onClick={handleTest}
            disabled={testing}
            title="Send test push"
            type="button"
            className="shrink-0 flex items-center justify-center w-7 h-7 rounded-md text-slate-400 hover:text-blue-600 hover:bg-blue-50 dark:hover:bg-blue-950/40 dark:hover:text-blue-400 transition-colors disabled:opacity-50"
          >
            {testing ? (
              <span className="w-3.5 h-3.5 rounded-full border-2 border-current border-t-transparent animate-spin" />
            ) : (
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M22 2L11 13M22 2l-7 20-4-9-9-4 20-7z" /></svg>
            )}
          </button>
          <button
            onClick={onEdit}
            title="Edit"
            type="button"
            className="shrink-0 flex items-center justify-center w-7 h-7 rounded-md text-slate-400 hover:text-slate-700 hover:bg-slate-100 dark:hover:bg-slate-700 dark:hover:text-slate-200 transition-colors"
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M11 4H4a2 2 0 00-2 2v14a2 2 0 002 2h14a2 2 0 002-2v-7" /><path d="M18.5 2.5a2.12 2.12 0 013 3L12 15l-4 1 1-4 9.5-9.5z" /></svg>
          </button>
          <button
            onClick={onDelete}
            title="Delete"
            type="button"
            className="shrink-0 flex items-center justify-center w-7 h-7 rounded-md text-slate-400 hover:text-red-500 hover:bg-red-50 dark:hover:bg-red-950/40 transition-colors"
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M3 6h18M8 6V4a2 2 0 012-2h4a2 2 0 012 2v2m3 0v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6h14z" /></svg>
          </button>
        </div>
      </div>
    </div>
  );
}

// ─── Main page ───────────────────────────────────────────────────────────────

export default function PushSettings() {
  const [subs, setSubs] = useState<PushSub[]>([]);
  const [vapid, setVapid] = useState<PushConfig>({ configured: false, public_key: null, ntfy_public_url: null });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [editSub, setEditSub] = useState<PushSub | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    Promise.all([
      api.get<PushSub[]>("/push-subscriptions"),
      api.get<PushConfig>("/push-subscriptions/vapid-public-key"),
    ])
      .then(([subsRes, vapidRes]) => {
        if (!mountedRef.current) return;
        setSubs(subsRes.data);
        setVapid(vapidRes.data);
      })
      .catch(() => {
        if (mountedRef.current) setError("Failed to load push subscriptions.");
      })
      .finally(() => {
        if (mountedRef.current) setLoading(false);
      });
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const openAdd = () => {
    setEditSub(null);
    setModalOpen(true);
  };
  const openEdit = (sub: PushSub) => {
    setEditSub(sub);
    setModalOpen(true);
  };

  const handleSaved = (saved: PushSub) => {
    setSubs((prev) => {
      const idx = prev.findIndex((s) => s.id === saved.id);
      if (idx >= 0) {
        const next = [...prev];
        next[idx] = saved;
        return next;
      }
      return [saved, ...prev];
    });
  };

  const handleDelete = async (sub: PushSub) => {
    if (!window.confirm(`Delete "${sub.label}"?`)) return;
    try {
      await api.delete(`/push-subscriptions/${sub.id}`);
      setSubs((prev) => prev.filter((s) => s.id !== sub.id));
    } catch {
      /* best effort */
    }
  };

  const handleToggle = async (sub: PushSub) => {
    try {
      const res = await api.patch<PushSub>(`/push-subscriptions/${sub.id}`, { enabled: !sub.enabled });
      handleSaved(res.data);
    } catch {
      /* best effort */
    }
  };

  const ntfyUrl = vapid.ntfy_public_url || "http://localhost:8090";

  return (
    <div className="max-w-2xl mx-auto py-8 px-4 flex flex-col gap-6">
      {/* Header */}
      <div className="flex items-start justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-2xl font-bold text-slate-900 dark:text-white">Push Notifications</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
            Get real-time alerts on your phone or browser. Each subscription is private to your account.
          </p>
        </div>
        <button
          onClick={openAdd}
          className="bg-blue-600 hover:bg-blue-500 text-white font-bold text-sm px-4 py-2.5 rounded-xl shadow-sm shadow-blue-600/30 transition-colors flex items-center gap-2 shrink-0"
        >
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5"><path d="M12 5v14M5 12h14" /></svg>
          Add Device
        </button>
      </div>

      {/* Provider explainer */}
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        {(["ntfy", "browser"] as const).map((p) => {
          const m = PROVIDER_META[p];
          return (
            <div key={p} className={`rounded-xl ${m.bg} border ${m.border} px-4 py-3`}>
              <div className="flex items-center gap-2 mb-1">
                <span className="text-lg">{m.icon}</span>
                <span className={`text-sm font-bold ${m.text}`}>{m.label}</span>
                {p === "ntfy" && (
                  <span className="text-[9px] font-bold text-cyan-700 dark:text-cyan-300 bg-cyan-100 dark:bg-cyan-900/50 rounded px-1.5 py-0.5 leading-none">
                    SELF-HOSTED
                  </span>
                )}
                {p === "browser" && vapid.configured && (
                  <span className="text-[9px] font-bold text-emerald-700 dark:text-emerald-300 bg-emerald-100 dark:bg-emerald-900/50 rounded px-1.5 py-0.5 leading-none">
                    READY
                  </span>
                )}
                {p === "browser" && !vapid.configured && (
                  <span className="text-[9px] font-bold text-slate-400 bg-slate-100 dark:bg-slate-800 rounded px-1.5 py-0.5 leading-none">
                    NOT CONFIGURED
                  </span>
                )}
              </div>
              <p className="text-[11px] text-slate-500 dark:text-slate-400">
                {p === "ntfy" && (
                  <>
                    Open-source self-hosted server at{" "}
                    <a href={ntfyUrl} target="_blank" rel="noreferrer" className="underline font-mono text-cyan-700 dark:text-cyan-300">
                      {ntfyUrl}
                    </a>
                    , or use ntfy.sh for free.
                  </>
                )}
                {p === "browser" &&
                  (vapid.configured
                    ? "Delivers via Web Push (VAPID). Works on desktop and mobile browsers."
                    : "Requires VAPID keys configured server-side.")}
              </p>
            </div>
          );
        })}
      </div>

      {/* Subscriptions list */}
      {loading ? (
        <div className="flex items-center justify-center py-12 gap-3">
          <div className="w-5 h-5 rounded-full border-2 border-blue-500 border-t-transparent animate-spin" />
          <p className="text-sm text-slate-400">Loading subscriptions…</p>
        </div>
      ) : error ? (
        <p className="text-sm text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-950/30 border border-red-200 dark:border-red-800 px-4 py-3 rounded-xl">
          {error}
        </p>
      ) : subs.length === 0 ? (
        <div className="text-center py-16 border-2 border-dashed border-slate-200 dark:border-slate-700 rounded-2xl">
          <p className="text-4xl mb-3">🔕</p>
          <p className="text-sm font-semibold text-slate-600 dark:text-slate-300">No push subscriptions yet</p>
          <p className="text-xs text-slate-400 mt-1 mb-5">Add a device to receive real-time alert notifications.</p>
          <button
            onClick={openAdd}
            className="bg-blue-600 hover:bg-blue-500 text-white font-bold text-sm px-5 py-2.5 rounded-xl shadow-sm transition-colors"
          >
            + Add Device
          </button>
        </div>
      ) : (
        <div className="flex flex-col gap-3">
          {subs.map((sub) => (
            <SubCard
              key={sub.id}
              sub={sub}
              onEdit={() => openEdit(sub)}
              onDelete={() => handleDelete(sub)}
              onToggle={() => handleToggle(sub)}
              onTest={() => {}}
            />
          ))}
        </div>
      )}

      {/* Quick tips */}
      <div className="bg-slate-50 dark:bg-slate-900/50 border border-slate-200 dark:border-slate-700 rounded-xl px-4 py-4">
        <p className="text-xs font-bold text-slate-500 dark:text-slate-400 uppercase tracking-wider mb-3">How it works</p>
        <ul className="flex flex-col gap-1.5 text-xs text-slate-500 dark:text-slate-400">
          <li>• Critical alerts always fire. Enable <strong className="text-slate-700 dark:text-slate-200">Include warnings</strong> to receive lower-severity alerts too.</li>
          <li>• <strong className="text-slate-700 dark:text-slate-200">ntfy</strong> supports action buttons in the notification — acknowledge or escalate without opening the browser.</li>
          <li>• <strong className="text-slate-700 dark:text-slate-200">Browser Push</strong> delivers OS notifications directly via the service worker (works on HTTPS or <code className="font-mono">http://localhost</code>).</li>
          <li>• Subscriptions are scoped to your account only — other users cannot see or manage them.</li>
        </ul>
      </div>

      {modalOpen && (
        <SubscriptionModal
          editSub={editSub}
          vapid={vapid}
          onClose={() => setModalOpen(false)}
          onSaved={handleSaved}
        />
      )}
    </div>
  );
}