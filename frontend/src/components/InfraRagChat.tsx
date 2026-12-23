import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../lib/api";
import MarkdownMessage from "./MarkdownMessage";

interface RagSource {
  source_type: string;
  title: string;
  summary: string;
  url: string | null;
  score: number;
}

interface OrchestratorValidation {
  status: string;
  confidence: number;
  evidence_count: number;
  tools_succeeded: number;
  tools_total: number;
  warnings?: string[];
}

interface OrchestratorMeta {
  engine: string;
  default_model: string;
  runtime: string;
  intents: string[];
  tools_used: string[];
  validation: OrchestratorValidation;
  latency_ms: number;
}

interface RagStatus {
  enabled: boolean;
  llm_ready: boolean;
  provider: string;
  model: string | null;
  base_url?: string | null;
  note: string | null;
}

interface LocalLLMConfig {
  provider: "ollama" | "local_openai" | "none";
  base_url: string;
  model: string;
  num_ctx: number;
  timeout_seconds: number;
}

interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  sources?: RagSource[];
  llmUsed?: boolean;
  provider?: string;
  model?: string | null;
  orchestrator?: OrchestratorMeta;
  createdAt?: number;
}

interface ChatThread {
  id: string;
  title: string;
  updatedAt: number;
  messages: ChatMessage[];
}

const STORAGE_KEY = "netguard.ai.threads.v1";
const POS_KEY = "netguard.ai.window.v1";

const STARTER_PROMPTS = [
  "Which devices are online, degraded, or offline right now?",
  "What Junos / OS versions are the devices using?",
  "Summarize active critical alerts and likely root causes",
  "Find topology chokepoints and single points of failure",
];

function createEmptyThread(): ChatThread {
  return {
    id: `t-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
    title: "New chat",
    updatedAt: Date.now(),
    messages: [],
  };
}

function loadThreads(): ChatThread[] {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return [createEmptyThread()];
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed) && parsed.length > 0) {
      return parsed;
    }
  } catch {
    // ignore corrupted storage
  }
  return [createEmptyThread()];
}

function formatRelativeTime(ts: number): string {
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diffSec < 60) return "just now";
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  const diffDay = Math.floor(diffHr / 24);
  return `${diffDay}d ago`;
}

export default function InfraRagChat({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const navigate = useNavigate();

  // --- Threads & history (persisted in localStorage) ---
  const [threads, setThreads] = useState<ChatThread[]>(() => loadThreads());
  const [activeThreadId, setActiveThreadId] = useState<string>(() => loadThreads()[0].id);
  const [showSidebar, setShowSidebar] = useState(true);
  const [historyFilter, setHistoryFilter] = useState("");

  // --- Floating window state ---
  const [minimized, setMinimized] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [winPos, setWinPos] = useState<{ x: number; y: number }>(() => {
    try {
      const saved = JSON.parse(localStorage.getItem(POS_KEY) || "null");
      if (saved && typeof saved.x === "number" && typeof saved.y === "number") {
        return saved;
      }
    } catch {
      // ignore
    }
    return {
      x: Math.max(16, window.innerWidth - 780),
      y: Math.max(16, window.innerHeight - 660),
    };
  });
  const [winSize, setWinSize] = useState<{ w: number; h: number }>({ w: 740, h: 610 });
  const dragRef = useRef<{ startX: number; startY: number; origX: number; origY: number } | null>(null);
  const resizeRef = useRef<{ startX: number; startY: number; origW: number; origH: number } | null>(null);

  // --- Chat UI state ---
  const [status, setStatus] = useState<RagStatus | null>(null);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [expandedMsgIds, setExpandedMsgIds] = useState<Record<string, boolean>>({});
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);

  // --- Local LLM attach panel ---
  const [showLlmPanel, setShowLlmPanel] = useState(false);
  const [llmConfig, setLlmConfig] = useState<LocalLLMConfig>({
    provider: "local_openai",
    base_url: "http://llama-cpp:8080/v1",
    model: "Qwen3.5-9B",
    num_ctx: 8192,
    timeout_seconds: 90,
  });
  const [availableModels, setAvailableModels] = useState<string[]>([]);
  const [testingLlm, setTestingLlm] = useState(false);
  const [savingLlm, setSavingLlm] = useState(false);
  const [llmMsg, setLlmMsg] = useState<{ ok: boolean; text: string } | null>(null);

  // --- AI Outage Summary alert settings ---
  const [showOutagePanel, setShowOutagePanel] = useState(false);
  const [outageCfg, setOutageCfg] = useState({
    enabled: true,
    include_affected_links: true,
    include_downstream_devices: true,
    include_protocol_status: true,
    include_suggested_checks: true,
    notify_channel: true,
    attach_to_alert: true,
    cooldown_minutes: 15,
    custom_prompt: "",
  });
  const [savingOutage, setSavingOutage] = useState(false);
  const [outageMsg, setOutageMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const activeThread = useMemo(
    () => threads.find((t) => t.id === activeThreadId) ?? threads[0],
    [threads, activeThreadId]
  );
  const messages = activeThread?.messages ?? [];

  const filteredThreads = useMemo(() => {
    const q = historyFilter.trim().toLowerCase();
    const sorted = [...threads].sort((a, b) => b.updatedAt - a.updatedAt);
    if (!q) return sorted;
    return sorted.filter(
      (t) =>
        t.title.toLowerCase().includes(q) ||
        t.messages.some((m) => m.content.toLowerCase().includes(q))
    );
  }, [threads, historyFilter]);

  // Persist threads
  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(threads.slice(0, 40)));
    } catch {
      // ignore quota errors
    }
  }, [threads]);

  // Persist window position
  useEffect(() => {
    try {
      localStorage.setItem(POS_KEY, JSON.stringify(winPos));
    } catch {
      // ignore
    }
  }, [winPos]);

  // Global drag/resize listeners
  useEffect(() => {
    const onMove = (e: PointerEvent) => {
      if (dragRef.current) {
        const dx = e.clientX - dragRef.current.startX;
        const dy = e.clientY - dragRef.current.startY;
        const maxX = Math.max(8, window.innerWidth - 200);
        const maxY = Math.max(8, window.innerHeight - 64);
        setWinPos({
          x: Math.min(maxX, Math.max(8, dragRef.current.origX + dx)),
          y: Math.min(maxY, Math.max(8, dragRef.current.origY + dy)),
        });
      } else if (resizeRef.current) {
        const dx = e.clientX - resizeRef.current.startX;
        const dy = e.clientY - resizeRef.current.startY;
        setWinSize({
          w: Math.min(window.innerWidth - 24, Math.max(420, resizeRef.current.origW + dx)),
          h: Math.min(window.innerHeight - 24, Math.max(380, resizeRef.current.origH + dy)),
        });
      }
    };
    const onUp = () => {
      dragRef.current = null;
      resizeRef.current = null;
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    return () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
    };
  }, []);

  const loadStatusAndConfig = () => {
    api
      .get<RagStatus>("/ai/status")
      .then((res) => setStatus(res.data))
      .catch(() => {});
    api
      .get<LocalLLMConfig>("/ai/llm-config")
      .then((res) => {
        if (res.data) {
          setLlmConfig({
            provider: res.data.provider === "none" ? "local_openai" : res.data.provider,
            base_url: res.data.base_url || "http://llama-cpp:8080/v1",
            model: res.data.model || "Qwen3.5-9B",
            num_ctx: res.data.num_ctx || 8192,
            timeout_seconds: res.data.timeout_seconds || 90,
          });
        }
      })
      .catch(() => {});
  };

  useEffect(() => {
    if (!open) return;
    setMinimized(false);
    loadStatusAndConfig();
  }, [open]);

  useEffect(() => {
    if (!open || minimized) return;
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, busy, open, minimized, activeThreadId]);

  if (!open) return null;

  // --- Minimized floating dock pill ---
  if (minimized) {
    return (
      <button
        type="button"
        onClick={() => setMinimized(false)}
        className="fixed bottom-5 right-5 z-50 flex items-center gap-2.5 px-4 py-2.5 rounded-full bg-brandblue text-white shadow-xl border border-white/20 hover:opacity-95 transition-all text-sm font-semibold"
        title="Restore NetGuard AI chat"
      >
        <span>✨</span>
        <span>NetGuard AI</span>
        {messages.length > 0 && (
          <span className="text-[11px] bg-white/20 px-2 py-0.5 rounded-full">
            {messages.length}
          </span>
        )}
      </button>
    );
  }

  const updateThread = (threadId: string, updater: (t: ChatThread) => ChatThread) => {
    setThreads((prev) => prev.map((t) => (t.id === threadId ? updater(t) : t)));
  };

  const handleNewChat = () => {
    const fresh = createEmptyThread();
    setThreads((prev) => [fresh, ...prev]);
    setActiveThreadId(fresh.id);
    setError(null);
    setInput("");
  };

  const handleDeleteThread = (threadId: string) => {
    setThreads((prev) => {
      const remaining = prev.filter((t) => t.id !== threadId);
      if (remaining.length === 0) {
        const fresh = createEmptyThread();
        setActiveThreadId(fresh.id);
        return [fresh];
      }
      if (activeThreadId === threadId) {
        setActiveThreadId(remaining[0].id);
      }
      return remaining;
    });
  };

  const handleClearAllThreads = () => {
    const fresh = createEmptyThread();
    setThreads([fresh]);
    setActiveThreadId(fresh.id);
    setError(null);
  };

  const handleTestLlm = async () => {
    setTestingLlm(true);
    setLlmMsg(null);
    try {
      const provider = llmConfig.provider === "local_openai" ? "local_openai" : "ollama";
      const res = await api.post<{
        ok: boolean;
        models: string[];
        error: string | null;
        latency_ms: number | null;
      }>("/ai/llm-test", { provider, base_url: llmConfig.base_url.trim() });
      if (res.data.ok) {
        setAvailableModels(res.data.models || []);
        if (!llmConfig.model && res.data.models?.length) {
          setLlmConfig((prev) => ({ ...prev, model: res.data.models[0] }));
        }
        setLlmMsg({
          ok: true,
          text: `Connected (${res.data.latency_ms}ms) — ${res.data.models.length} model(s).`,
        });
      } else {
        setLlmMsg({ ok: false, text: res.data.error || "Could not connect to LLM server." });
      }
    } catch (err: any) {
      setLlmMsg({ ok: false, text: err?.response?.data?.detail || "Connection test failed." });
    } finally {
      setTestingLlm(false);
    }
  };

  const handleSaveLlm = async (disable = false) => {
    setSavingLlm(true);
    setLlmMsg(null);
    try {
      const payload = disable
        ? { ...llmConfig, provider: "none" }
        : { ...llmConfig, base_url: llmConfig.base_url.trim(), model: llmConfig.model.trim() };
      const res = await api.put<{ config: LocalLLMConfig; status: RagStatus }>(
        "/ai/llm-config",
        payload
      );
      setStatus(res.data.status);
      setLlmMsg({
        ok: true,
        text: disable
          ? "Switched back to grounded fallback mode."
          : `Connected ${res.data.config.provider} (${res.data.config.model || "default"}).`,
      });
      if (!disable && res.data.status.llm_ready) {
        setTimeout(() => setShowLlmPanel(false), 600);
      }
    } catch (err: any) {
      setLlmMsg({ ok: false, text: err?.response?.data?.detail || "Failed to save config." });
    } finally {
      setSavingLlm(false);
    }
  };

  const sendQuestion = async (rawQuestion?: string, historyOverride?: ChatMessage[]) => {
    const q = (rawQuestion ?? input).trim();
    if (!q || busy || !activeThread) return;
    setError(null);

    const threadId = activeThread.id;
    const baseHistory = historyOverride ?? activeThread.messages;
    const userMsg: ChatMessage = {
      id: `${Date.now()}-u`,
      role: "user",
      content: q,
      createdAt: Date.now(),
    };

    const nextMessages = [...baseHistory, userMsg];
    updateThread(threadId, (t) => ({
      ...t,
      title: t.messages.length === 0 || t.title === "New chat" ? q.slice(0, 48) : t.title,
      updatedAt: Date.now(),
      messages: nextMessages,
    }));
    if (!rawQuestion) setInput("");
    setBusy(true);

    try {
      const res = await api.post("/ai/chat", {
        question: q,
        history: baseHistory.slice(-8).map((m) => ({ role: m.role, content: m.content })),
      });
      const assistantMsg: ChatMessage = {
        id: `${Date.now()}-a`,
        role: "assistant",
        content: res.data.answer,
        sources: res.data.sources || [],
        llmUsed: Boolean(res.data.llm_used),
        provider: res.data.provider,
        model: res.data.model ?? null,
        orchestrator: res.data.orchestrator,
        createdAt: Date.now(),
      };
      updateThread(threadId, (t) => ({
        ...t,
        updatedAt: Date.now(),
        messages: [...t.messages, assistantMsg],
      }));
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Failed to reach NetGuard AI Gateway.");
    } finally {
      setBusy(false);
    }
  };

  const handleRegenerate = (assistantIdx: number) => {
    if (busy || assistantIdx <= 0) return;
    const prevUser = messages[assistantIdx - 1];
    if (!prevUser || prevUser.role !== "user") return;
    const trimmedHistory = messages.slice(0, assistantIdx - 1);
    sendQuestion(prevUser.content, trimmedHistory);
  };

  const windowStyle: React.CSSProperties = expanded
    ? { top: 16, right: 16, bottom: 16, left: showSidebar ? "12%" : "22%" }
    : {
        left: Math.min(Math.max(8, winPos.x), Math.max(8, window.innerWidth - 360)),
        top: Math.min(Math.max(8, winPos.y), Math.max(8, window.innerHeight - 120)),
        width: Math.min(winSize.w, window.innerWidth - 16),
        height: Math.min(winSize.h, window.innerHeight - 16),
      };

  return (
    <div
      style={windowStyle}
      className="fixed z-50 flex flex-col rounded-2xl overflow-hidden bg-white dark:bg-noc-panel border border-slate-200 dark:border-noc-border shadow-2xl shadow-black/25"
      role="dialog"
      aria-label="NetGuard AI Assistant"
    >
      {/* Draggable Header */}
      <div
        onPointerDown={(e) => {
          if (expanded) return;
          if ((e.target as HTMLElement).closest("button")) return;
          dragRef.current = {
            startX: e.clientX,
            startY: e.clientY,
            origX: winPos.x,
            origY: winPos.y,
          };
        }}
        className={`px-4 py-2.5 border-b border-slate-200 dark:border-noc-border bg-slate-50/90 dark:bg-noc-panel2/90 flex items-center justify-between gap-2 select-none ${
          expanded ? "" : "cursor-move"
        }`}
      >
        <div className="flex items-center gap-2 min-w-0">
          <button
            type="button"
            onClick={() => setShowSidebar((v) => !v)}
            className="text-xs px-2 py-1 rounded-lg border border-slate-200 dark:border-noc-border hover:bg-slate-200/70 dark:hover:bg-slate-700/60 text-slate-600 dark:text-slate-300"
            title={showSidebar ? "Hide chat history" : "Show chat history"}
          >
            ☰
          </button>
          <span className="text-base">✨</span>
          <span className="text-sm font-bold text-navy dark:text-white truncate">NetGuard AI</span>
          {status && (
            <span className="hidden sm:inline-flex text-[11px] font-medium px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-800">
              {status.model || status.provider} · Read-Only
            </span>
          )}
        </div>

        <div className="flex items-center gap-1 shrink-0">
          <button
            type="button"
            onClick={() => {
              const next = !showOutagePanel;
              setShowOutagePanel(next);
              setShowLlmPanel(false);
              setOutageMsg(null);
              if (next) {
                api
                  .get("/ai/outage-summary/config")
                  .then((res) => setOutageCfg((prev) => ({ ...prev, ...res.data })))
                  .catch(() => {});
              }
            }}
            className={`text-xs px-2 py-1 rounded-lg border transition-colors ${
              showOutagePanel
                ? "bg-brandblue text-white border-brandblue"
                : outageCfg.enabled
                ? "text-emerald-700 dark:text-emerald-300 border-emerald-200 dark:border-emerald-800 hover:border-brandblue"
                : "text-slate-500 border-slate-200 dark:border-noc-border hover:border-brandblue"
            }`}
            title="Configure automatic AI Outage Summary alerts when a switch goes down"
          >
            Outage AI
          </button>
          <button
            type="button"
            onClick={() => {
              setShowLlmPanel((v) => !v);
              setShowOutagePanel(false);
            }}
            className={`text-xs px-2 py-1 rounded-lg border transition-colors ${
              showLlmPanel
                ? "bg-brandblue text-white border-brandblue"
                : "text-slate-600 dark:text-slate-300 border-slate-200 dark:border-noc-border hover:border-brandblue"
            }`}
            title="LLM settings"
          >
            Model
          </button>
          <button
            type="button"
            onClick={() => setMinimized(true)}
            className="w-7 h-7 flex items-center justify-center rounded-lg text-slate-500 hover:bg-slate-200/80 dark:hover:bg-slate-700/70 hover:text-navy dark:hover:text-white text-sm"
            title="Minimize to floating pill"
            aria-label="Minimize chat"
          >
            ─
          </button>
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            className="w-7 h-7 flex items-center justify-center rounded-lg text-slate-500 hover:bg-slate-200/80 dark:hover:bg-slate-700/70 hover:text-navy dark:hover:text-white text-xs"
            title={expanded ? "Restore floating window" : "Expand"}
            aria-label={expanded ? "Restore chat window" : "Expand chat window"}
          >
            {expanded ? "🗗" : "□"}
          </button>
          <button
            type="button"
            onClick={onClose}
            className="w-7 h-7 flex items-center justify-center rounded-lg text-slate-500 hover:bg-red-100 dark:hover:bg-red-950/50 hover:text-red-600 text-sm"
            title="Close"
            aria-label="Close chat"
          >
            ✕
          </button>
        </div>
      </div>

      {/* Collapsible AI Outage Summary Settings */}
      {showOutagePanel && (
        <div className="px-4 py-3 border-b border-slate-200 dark:border-noc-border bg-slate-50 dark:bg-slate-900/70 text-xs flex flex-col gap-2.5">
          <div className="flex items-center justify-between gap-2">
            <label className="flex items-center gap-2 font-semibold text-navy dark:text-white cursor-pointer">
              <input
                type="checkbox"
                checked={outageCfg.enabled}
                onChange={(e) => setOutageCfg((p) => ({ ...p, enabled: e.target.checked }))}
              />
              Auto-generate AI outage summary when a switch goes down (read-only)
            </label>
            <label className="flex items-center gap-1.5 text-[11px] text-slate-500">
              Cooldown (min)
              <input
                type="number"
                min={1}
                max={1440}
                value={outageCfg.cooldown_minutes}
                onChange={(e) =>
                  setOutageCfg((p) => ({ ...p, cooldown_minutes: Number(e.target.value) || 15 }))
                }
                className="w-16 rounded border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2 py-0.5 text-xs"
              />
            </label>
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[11px] text-slate-600 dark:text-slate-300">
            {[
              ["include_affected_links", "Affected links"],
              ["include_downstream_devices", "Neighbors"],
              ["include_protocol_status", "Ping/SNMP/NETCONF/SSH"],
              ["include_suggested_checks", "Suggested checks"],
              ["attach_to_alert", "Attach as Alert"],
              ["notify_channel", "Send Notification"],
            ].map(([key, label]) => (
              <label key={key} className="flex items-center gap-1.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={Boolean((outageCfg as any)[key])}
                  onChange={(e) => setOutageCfg((p) => ({ ...p, [key]: e.target.checked }))}
                />
                {label}
              </label>
            ))}
          </div>
          <div className="flex items-center gap-2">
            <input
              value={outageCfg.custom_prompt}
              onChange={(e) => setOutageCfg((p) => ({ ...p, custom_prompt: e.target.value }))}
              placeholder="Optional custom focus (e.g. Highlight core uplinks and VLAN impact)"
              className="flex-1 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2.5 py-1.5 text-xs"
            />
            <button
              type="button"
              disabled={savingOutage}
              onClick={async () => {
                setSavingOutage(true);
                setOutageMsg(null);
                try {
                  const res = await api.put("/ai/outage-summary/config", outageCfg);
                  setOutageCfg((prev) => ({ ...prev, ...res.data }));
                  setOutageMsg({ ok: true, text: "Saved outage alert settings." });
                } catch (err: any) {
                  setOutageMsg({
                    ok: false,
                    text: err?.response?.data?.detail || "Admin role required to save.",
                  });
                } finally {
                  setSavingOutage(false);
                }
              }}
              className="px-3 py-1.5 rounded-lg bg-brandblue text-white font-semibold hover:opacity-90 disabled:opacity-50"
            >
              {savingOutage ? "Saving…" : "Save"}
            </button>
          </div>
          {outageMsg && (
            <span className={outageMsg.ok ? "text-emerald-600 text-[11px]" : "text-red-500 text-[11px]"}>
              {outageMsg.text}
            </span>
          )}
        </div>
      )}

      {/* Collapsible LLM Settings */}
      {showLlmPanel && (
        <div className="px-4 py-3 border-b border-slate-200 dark:border-noc-border bg-slate-50 dark:bg-slate-900/70 text-xs flex flex-col gap-2">
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <select
              value={llmConfig.provider}
              onChange={(e) =>
                setLlmConfig((prev) => ({
                  ...prev,
                  provider: e.target.value as "ollama" | "local_openai" | "none",
                }))
              }
              className="rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2.5 py-1.5"
            >
              <option value="local_openai">OpenAI-compatible (llama.cpp / vLLM)</option>
              <option value="ollama">Ollama</option>
            </select>
            <input
              value={llmConfig.base_url}
              onChange={(e) => setLlmConfig((prev) => ({ ...prev, base_url: e.target.value }))}
              placeholder="http://100.115.75.119:8080/v1"
              className="rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2.5 py-1.5 font-mono"
            />
            {availableModels.length > 0 ? (
              <select
                value={llmConfig.model}
                onChange={(e) => setLlmConfig((prev) => ({ ...prev, model: e.target.value }))}
                className="rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2.5 py-1.5 font-mono"
              >
                {availableModels.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            ) : (
              <input
                value={llmConfig.model}
                onChange={(e) => setLlmConfig((prev) => ({ ...prev, model: e.target.value }))}
                placeholder="Qwen3.5-9B"
                className="rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2.5 py-1.5 font-mono"
              />
            )}
          </div>
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <span className={llmMsg?.ok ? "text-emerald-600" : "text-red-500"}>
              {llmMsg?.text || ""}
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={handleTestLlm}
                disabled={testingLlm}
                className="px-2.5 py-1 rounded-lg border border-slate-300 dark:border-slate-700 hover:border-brandblue"
              >
                {testingLlm ? "Testing…" : "Test"}
              </button>
              <button
                type="button"
                onClick={() => handleSaveLlm(false)}
                disabled={savingLlm}
                className="px-3 py-1 rounded-lg bg-brandblue text-white font-semibold hover:opacity-90"
              >
                {savingLlm ? "Saving…" : "Save"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Body: History Sidebar + Conversation */}
      <div className="flex-1 flex min-h-0">
        {showSidebar && (
          <aside className="w-52 sm:w-56 shrink-0 border-r border-slate-200 dark:border-noc-border bg-slate-50/70 dark:bg-noc-bg/60 flex flex-col min-h-0">
            <div className="p-2.5 flex flex-col gap-2 border-b border-slate-200/70 dark:border-noc-border/70">
              <button
                type="button"
                onClick={handleNewChat}
                className="w-full py-2 px-3 rounded-xl bg-brandblue text-white text-xs font-semibold hover:opacity-90 flex items-center justify-center gap-1.5"
              >
                <span>+</span>
                <span>New chat</span>
              </button>
              <input
                value={historyFilter}
                onChange={(e) => setHistoryFilter(e.target.value)}
                placeholder="Search chats…"
                className="w-full text-xs rounded-lg border border-slate-200 dark:border-noc-border bg-white dark:bg-noc-panel px-2.5 py-1.5 outline-none focus:ring-1 focus:ring-brandblue/50"
              />
            </div>

            <div className="flex-1 overflow-y-auto p-1.5 flex flex-col gap-0.5">
              {filteredThreads.map((t) => {
                const isActive = t.id === activeThread?.id;
                return (
                  <div
                    key={t.id}
                    className={`group flex items-center gap-1 rounded-lg px-2.5 py-2 cursor-pointer transition-colors ${
                      isActive
                        ? "bg-slate-200/80 dark:bg-noc-panel2 text-navy dark:text-white"
                        : "hover:bg-slate-200/50 dark:hover:bg-noc-panel/80 text-slate-600 dark:text-slate-300"
                    }`}
                    onClick={() => {
                      setActiveThreadId(t.id);
                      setError(null);
                    }}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="text-xs font-medium truncate">{t.title}</div>
                      <div className="text-[10px] text-slate-400">
                        {formatRelativeTime(t.updatedAt)} · {t.messages.length} msg
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        handleDeleteThread(t.id);
                      }}
                      className="opacity-0 group-hover:opacity-100 text-slate-400 hover:text-red-500 text-xs px-1"
                      title="Delete chat"
                      aria-label="Delete chat"
                    >
                      ✕
                    </button>
                  </div>
                );
              })}
            </div>

            {threads.length > 1 && (
              <div className="p-2 border-t border-slate-200/70 dark:border-noc-border/70">
                <button
                  type="button"
                  onClick={handleClearAllThreads}
                  className="w-full text-[11px] text-slate-500 hover:text-red-500 py-1 rounded-lg hover:bg-red-50 dark:hover:bg-red-950/30"
                >
                  Clear all history
                </button>
              </div>
            )}
          </aside>
        )}

        {/* Main chat column */}
        <div className="flex-1 flex flex-col min-w-0 min-h-0">
          <div className="flex-1 overflow-y-auto px-4 sm:px-6 py-4 flex flex-col gap-5">
            {messages.length === 0 && (
              <div className="my-auto flex flex-col items-center gap-4 py-6 text-center">
                <div className="w-11 h-11 rounded-2xl bg-brandblue/10 text-brandblue flex items-center justify-center text-xl">
                  ✨
                </div>
                <div>
                  <h3 className="text-base font-bold text-navy dark:text-white">
                    How can I help with your network?
                  </h3>
                  <p className="text-xs text-slate-500 dark:text-slate-400 mt-1 max-w-sm">
                    Ask anything naturally — chat, troubleshoot issues, check versions, or analyze live telemetry. Read-only and safe.
                  </p>
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 w-full max-w-lg">
                  {STARTER_PROMPTS.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      onClick={() => sendQuestion(prompt)}
                      className="text-left text-xs px-3.5 py-2.5 rounded-xl border border-slate-200 dark:border-noc-border bg-slate-50 dark:bg-noc-panel2 hover:border-brandblue text-slate-700 dark:text-slate-200 transition-colors"
                    >
                      {prompt}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {messages.map((m, idx) => {
              const showSources = Boolean(expandedMsgIds[m.id]);
              const isCopied = copiedId === m.id;
              return m.role === "user" ? (
                <div key={m.id} className="flex justify-end">
                  <div className="max-w-[82%] rounded-2xl rounded-br-md px-4 py-2.5 bg-brandblue text-white text-[14.5px] leading-relaxed whitespace-pre-wrap shadow-sm">
                    {m.content}
                  </div>
                </div>
              ) : (
                <div key={m.id} className="flex items-start gap-3">
                  <div className="w-7 h-7 rounded-full bg-emerald-500/15 text-emerald-600 dark:text-emerald-300 flex items-center justify-center text-xs shrink-0 mt-0.5">
                    ✨
                  </div>
                  <div className="min-w-0 flex-1 flex flex-col gap-1.5">
                    <div className="text-[14.5px] leading-relaxed text-slate-800 dark:text-slate-100">
                      <MarkdownMessage content={m.content} />
                    </div>

                    <div className="flex flex-wrap items-center gap-3 pt-0.5 text-[11px] text-slate-400">
                      <button
                        type="button"
                        onClick={() => {
                          navigator.clipboard?.writeText(m.content).catch(() => {});
                          setCopiedId(m.id);
                          setTimeout(() => setCopiedId((cur) => (cur === m.id ? null : cur)), 1500);
                        }}
                        className="hover:text-navy dark:hover:text-white transition-colors"
                      >
                        {isCopied ? "✓ Copied" : "Copy"}
                      </button>
                      <button
                        type="button"
                        onClick={() => handleRegenerate(idx)}
                        disabled={busy}
                        className="hover:text-navy dark:hover:text-white transition-colors disabled:opacity-40"
                      >
                        Regenerate
                      </button>
                      {m.sources && m.sources.length > 0 && (
                        <button
                          type="button"
                          onClick={() =>
                            setExpandedMsgIds((prev) => ({ ...prev, [m.id]: !prev[m.id] }))
                          }
                          className="text-brandblue hover:underline font-medium"
                        >
                          {showSources ? "Hide sources" : `${m.sources.length} source(s)`}
                        </button>
                      )}
                      {m.orchestrator && (
                        <span>
                          {m.model ? `${m.model} · ` : ""}
                          {(m.orchestrator.latency_ms / 1000).toFixed(1)}s
                          {m.orchestrator.tools_used?.length > 0
                            ? ` · ${m.orchestrator.tools_used.length} tool(s)`
                            : ""}
                        </span>
                      )}
                    </div>

                    {showSources && m.sources && m.sources.length > 0 && (
                      <div className="mt-1 flex flex-col gap-1.5">
                        {m.sources.map((src, sIdx) => (
                          <div
                            key={`${m.id}-src-${sIdx}`}
                            className="rounded-xl border border-slate-200 dark:border-noc-border bg-slate-50 dark:bg-noc-bg px-3 py-2 text-xs"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-semibold text-navy dark:text-white truncate">
                                {src.title}
                              </span>
                              {src.url && (
                                <button
                                  type="button"
                                  onClick={() => navigate(src.url!)}
                                  className="text-xs font-semibold text-brandblue hover:underline shrink-0"
                                >
                                  Open →
                                </button>
                              )}
                            </div>
                            <p className="text-slate-500 dark:text-slate-400 font-mono text-[11px] mt-1 line-clamp-3 whitespace-pre-wrap">
                              {src.summary}
                            </p>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              );
            })}

            {busy && (
              <div className="flex items-center gap-3 text-sm text-slate-500 dark:text-slate-400">
                <div className="w-7 h-7 rounded-full bg-emerald-500/15 text-emerald-500 flex items-center justify-center text-xs">
                  ✨
                </div>
                <div className="flex items-center gap-2">
                  <span className="inline-block w-2 h-2 rounded-full bg-brandblue animate-pulse" />
                  <span>Thinking…</span>
                </div>
              </div>
            )}

            {error && (
              <p className="text-xs text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-950/30 border border-red-200 dark:border-red-800 rounded-xl px-3.5 py-2.5">
                {error}
              </p>
            )}
            <div ref={bottomRef} />
          </div>

          {/* Rounded Composer */}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              sendQuestion();
            }}
            className="px-4 py-3 border-t border-slate-200 dark:border-noc-border bg-white dark:bg-noc-panel"
          >
            <div className="flex items-end gap-2 rounded-2xl border border-slate-300 dark:border-noc-border bg-slate-50 dark:bg-noc-bg px-3 py-2 focus-within:ring-2 focus-within:ring-brandblue/40">
              <textarea
                rows={1}
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    sendQuestion();
                  }
                }}
                placeholder="Message NetGuard AI…"
                className="flex-1 resize-none bg-transparent text-sm py-1 outline-none max-h-32"
              />
              <button
                type="submit"
                disabled={busy || !input.trim()}
                className="px-4 py-1.5 rounded-xl bg-brandblue text-white text-sm font-semibold hover:opacity-90 disabled:opacity-40 shrink-0"
              >
                Send
              </button>
            </div>
          </form>
        </div>
      </div>

      {/* Bottom-right resize grip */}
      {!expanded && (
        <div
          onPointerDown={(e) => {
            e.preventDefault();
            resizeRef.current = {
              startX: e.clientX,
              startY: e.clientY,
              origW: winSize.w,
              origH: winSize.h,
            };
          }}
          className="absolute bottom-0 right-0 w-4 h-4 cursor-nwse-resize"
          title="Drag to resize"
        />
      )}
    </div>
  );
}
