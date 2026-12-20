import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../lib/api";

interface RagSource {
  source_type: string;
  title: string;
  summary: string;
  url: string | null;
  score: number;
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
}

const STARTER_PROMPTS = [
  "Which devices are offline or degraded right now?",
  "Summarize active critical alerts and root-cause clues",
  "Show recent config drift and pending changes",
  "Check optical/interface error hotspots for troubleshooting",
];

export default function InfraRagChat({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const [status, setStatus] = useState<RagStatus | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [expandedMsgIds, setExpandedMsgIds] = useState<Record<string, boolean>>({});
  const bottomRef = useRef<HTMLDivElement | null>(null);

  // --- Local LLM attach panel (no API keys required) ---
  const [showLlmPanel, setShowLlmPanel] = useState(false);
  const [llmConfig, setLlmConfig] = useState<LocalLLMConfig>({
    provider: "ollama",
    base_url: "http://host.docker.internal:11434",
    model: "",
    num_ctx: 8192,
    timeout_seconds: 60,
  });
  const [availableModels, setAvailableModels] = useState<string[]>([]);
  const [testingLlm, setTestingLlm] = useState(false);
  const [savingLlm, setSavingLlm] = useState(false);
  const [llmMsg, setLlmMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const loadStatusAndConfig = () => {
    api
      .get<RagStatus>("/rag/status")
      .then((res) => setStatus(res.data))
      .catch(() => {});
    api
      .get<LocalLLMConfig>("/rag/llm-config")
      .then((res) => {
        if (res.data) {
          setLlmConfig({
            provider: res.data.provider === "none" ? "ollama" : res.data.provider,
            base_url: res.data.base_url || "http://host.docker.internal:11434",
            model: res.data.model || "",
            num_ctx: res.data.num_ctx || 8192,
            timeout_seconds: res.data.timeout_seconds || 60,
          });
        }
      })
      .catch(() => {});
  };

  useEffect(() => {
    if (!open) return;
    loadStatusAndConfig();
  }, [open]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, busy, open]);

  if (!open) return null;

  const handleTestLlm = async () => {
    setTestingLlm(true);
    setLlmMsg(null);
    try {
      const provider = llmConfig.provider === "local_openai" ? "local_openai" : "ollama";
      const res = await api.post<{ ok: boolean; models: string[]; error: string | null; latency_ms: number | null }>(
        "/rag/llm-test",
        { provider, base_url: llmConfig.base_url.trim() }
      );
      if (res.data.ok) {
        setAvailableModels(res.data.models || []);
        if (!llmConfig.model && res.data.models?.length) {
          setLlmConfig((prev) => ({ ...prev, model: res.data.models[0] }));
        }
        setLlmMsg({
          ok: true,
          text: `Connected (${res.data.latency_ms}ms) — found ${res.data.models.length} model(s).`,
        });
      } else {
        setLlmMsg({ ok: false, text: res.data.error || "Could not connect to local LLM server." });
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
      const res = await api.put<{ config: LocalLLMConfig; status: RagStatus }>("/rag/llm-config", payload);
      setStatus(res.data.status);
      setLlmMsg({
        ok: true,
        text: disable
          ? "Switched back to grounded Retrieval Mode."
          : `Attached ${res.data.config.provider} (${res.data.config.model || "no model selected"}).`,
      });
      if (!disable && res.data.status.llm_ready) {
        setTimeout(() => setShowLlmPanel(false), 700);
      }
    } catch (err: any) {
      setLlmMsg({ ok: false, text: err?.response?.data?.detail || "Failed to save local LLM config." });
    } finally {
      setSavingLlm(false);
    }
  };

  const sendQuestion = async (rawQuestion?: string) => {
    const q = (rawQuestion ?? input).trim();
    if (!q || busy) return;
    setError(null);
    const userMsg: ChatMessage = {
      id: `${Date.now()}-u`,
      role: "user",
      content: q,
    };
    setMessages((prev) => [...prev, userMsg]);
    if (!rawQuestion) setInput("");
    setBusy(true);

    try {
      const res = await api.post("/rag/chat", {
        question: q,
        history: messages.slice(-6).map((m) => ({ role: m.role, content: m.content })),
      });
      const assistantMsg: ChatMessage = {
        id: `${Date.now()}-a`,
        role: "assistant",
        content: res.data.answer,
        sources: res.data.sources || [],
        llmUsed: Boolean(res.data.llm_used),
        provider: res.data.provider,
      };
      setMessages((prev) => [...prev, assistantMsg]);
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Failed to query infrastructure knowledge base.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/40 backdrop-blur-[1px]">
      <div
        className="w-full max-w-xl h-full bg-white dark:bg-noc-panel border-l border-slate-200 dark:border-noc-border shadow-2xl flex flex-col"
        role="dialog"
        aria-modal="true"
        aria-label="Infra RAG Chat"
      >
        {/* Header */}
        <div className="px-5 py-3.5 border-b border-slate-200 dark:border-noc-border flex items-center justify-between gap-3">
          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-base">✨</span>
              <h2 className="text-sm font-bold text-navy dark:text-white">Ask NetGuard Infra AI</h2>
              {status && (
                <span
                  className={`text-[10px] font-semibold uppercase tracking-wide px-2 py-0.5 rounded-full border ${
                    status.llm_ready
                      ? "bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-800"
                      : "bg-slate-100 text-slate-600 border-slate-200 dark:bg-noc-panel2 dark:text-slate-300 dark:border-noc-border"
                  }`}
                >
                  {status.llm_ready ? `${status.provider}${status.model ? ` · ${status.model}` : ""}` : "Retrieval Mode"}
                </span>
              )}
            </div>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              Read-only troubleshooting across live inventory, topology, alerts, configs &amp; syslogs (100% local, no API key)
            </p>
          </div>
          <div className="flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              onClick={() => setShowLlmPanel((v) => !v)}
              className={`text-[11px] font-semibold px-2.5 py-1 rounded-lg border transition-colors ${
                showLlmPanel
                  ? "bg-brandblue text-white border-brandblue"
                  : "text-slate-600 dark:text-slate-300 border-slate-200 dark:border-noc-border hover:border-brandblue"
              }`}
            >
              Local LLM
            </button>
            {messages.length > 0 && (
              <button
                type="button"
                onClick={() => {
                  setMessages([]);
                  setError(null);
                }}
                className="text-[11px] text-slate-500 hover:text-navy dark:hover:text-white px-2 py-1 rounded-lg border border-slate-200 dark:border-noc-border"
              >
                Clear
              </button>
            )}
            <button
              type="button"
              onClick={onClose}
              className="text-slate-400 hover:text-slate-700 dark:hover:text-white text-lg leading-none px-1.5"
              aria-label="Close Infra AI chat"
            >
              ✕
            </button>
          </div>
        </div>

        {/* Inline Local LLM Setup Panel (Zero API Keys) */}
        {showLlmPanel && (
          <div className="px-5 py-4 bg-slate-50 dark:bg-slate-900/70 border-b border-slate-200 dark:border-noc-border space-y-3 text-xs">
            <div className="flex items-center justify-between">
              <p className="font-bold text-navy dark:text-white">Attach Local LLM Server (No API Key Required)</p>
              <button
                type="button"
                onClick={() => setShowLlmPanel(false)}
                className="text-slate-400 hover:text-slate-700 dark:hover:text-white text-[11px]"
              >
                Hide
              </button>
            </div>

            <div className="grid grid-cols-2 gap-2">
              <button
                type="button"
                onClick={() =>
                  setLlmConfig((prev) => ({
                    ...prev,
                    provider: "ollama",
                    base_url: prev.base_url.includes("1234") ? "http://host.docker.internal:11434" : prev.base_url,
                  }))
                }
                className={`py-2 px-3 rounded-lg border text-left transition-colors ${
                  llmConfig.provider === "ollama"
                    ? "bg-white dark:bg-slate-800 border-brandblue text-brandblue font-bold"
                    : "border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300"
                }`}
              >
                <div>Ollama</div>
                <div className="text-[10px] font-normal text-slate-400">Default :11434</div>
              </button>
              <button
                type="button"
                onClick={() =>
                  setLlmConfig((prev) => ({
                    ...prev,
                    provider: "local_openai",
                    base_url: prev.base_url.includes("11434") ? "http://host.docker.internal:1234/v1" : prev.base_url,
                  }))
                }
                className={`py-2 px-3 rounded-lg border text-left transition-colors ${
                  llmConfig.provider === "local_openai"
                    ? "bg-white dark:bg-slate-800 border-brandblue text-brandblue font-bold"
                    : "border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300"
                }`}
              >
                <div>LM Studio / vLLM</div>
                <div className="text-[10px] font-normal text-slate-400">OpenAI-compatible local</div>
              </button>
            </div>

            <div>
              <label className="block text-[10px] font-semibold uppercase tracking-wider text-slate-500 mb-1">
                Server URL
              </label>
              <div className="flex gap-2">
                <input
                  value={llmConfig.base_url}
                  onChange={(e) => setLlmConfig((prev) => ({ ...prev, base_url: e.target.value }))}
                  placeholder={llmConfig.provider === "ollama" ? "http://host.docker.internal:11434" : "http://host.docker.internal:1234/v1"}
                  className="flex-1 rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2.5 py-1.5 font-mono text-[11px] outline-none focus:ring-2 focus:ring-brandblue/40"
                />
                <button
                  type="button"
                  onClick={handleTestLlm}
                  disabled={testingLlm}
                  className="px-3 py-1.5 rounded-lg border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-800 font-semibold hover:bg-slate-100 dark:hover:bg-slate-700 disabled:opacity-50 whitespace-nowrap"
                >
                  {testingLlm ? "Testing…" : "Test & Load Models"}
                </button>
              </div>
            </div>

            <div>
              <label className="block text-[10px] font-semibold uppercase tracking-wider text-slate-500 mb-1">
                Model
              </label>
              {availableModels.length > 0 ? (
                <select
                  value={llmConfig.model}
                  onChange={(e) => setLlmConfig((prev) => ({ ...prev, model: e.target.value }))}
                  className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2.5 py-1.5 font-mono text-[11px] outline-none focus:ring-2 focus:ring-brandblue/40"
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
                  placeholder="e.g. llama3.1, qwen2.5:7b, mistral"
                  className="w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-800 px-2.5 py-1.5 font-mono text-[11px] outline-none focus:ring-2 focus:ring-brandblue/40"
                />
              )}
            </div>

            {llmMsg && (
              <p
                className={`text-[11px] rounded-lg px-2.5 py-1.5 font-medium ${
                  llmMsg.ok
                    ? "bg-emerald-50 text-emerald-700 border border-emerald-200 dark:bg-emerald-950/30 dark:text-emerald-300 dark:border-emerald-800"
                    : "bg-red-50 text-red-700 border border-red-200 dark:bg-red-950/30 dark:text-red-300 dark:border-red-800"
                }`}
              >
                {llmMsg.text}
              </p>
            )}

            <div className="flex items-center justify-between gap-2 pt-1">
              <button
                type="button"
                onClick={() => handleSaveLlm(true)}
                disabled={savingLlm}
                className="text-[11px] text-slate-500 hover:text-red-600 font-medium"
              >
                Use Retrieval Mode only
              </button>
              <button
                type="button"
                onClick={() => handleSaveLlm(false)}
                disabled={savingLlm || !llmConfig.base_url.trim() || !llmConfig.model.trim()}
                className="px-3.5 py-1.5 rounded-lg bg-brandblue text-white font-bold hover:opacity-90 disabled:opacity-50"
              >
                {savingLlm ? "Saving…" : "Save & Connect"}
              </button>
            </div>
          </div>
        )}

        {/* Messages */}
        <div className="flex-1 overflow-y-auto p-4 flex flex-col gap-3">
          {messages.length === 0 && (
            <div className="my-auto flex flex-col gap-3 py-6">
              <div className="text-center">
                <p className="text-xs font-semibold text-slate-700 dark:text-slate-200">
                  Ask anything about your current network infrastructure
                </p>
                {status?.note && (
                  <p className="text-[11px] text-slate-500 dark:text-slate-400 mt-1 max-w-md mx-auto">
                    {status.note}
                  </p>
                )}
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 mt-2">
                {STARTER_PROMPTS.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    onClick={() => sendQuestion(prompt)}
                    className="text-left text-xs px-3 py-2.5 rounded-xl border border-slate-200 dark:border-noc-border bg-slate-50 dark:bg-noc-panel2 hover:border-brandblue text-slate-700 dark:text-slate-200 transition-colors"
                  >
                    {prompt}
                  </button>
                ))}
              </div>
            </div>
          )}

          {messages.map((m) => {
            const showSources = Boolean(expandedMsgIds[m.id]);
            return (
              <div
                key={m.id}
                className={`flex flex-col gap-1.5 ${m.role === "user" ? "items-end" : "items-start"}`}
              >
                <div
                  className={`max-w-[92%] rounded-2xl px-3.5 py-2.5 text-xs leading-relaxed whitespace-pre-wrap ${
                    m.role === "user"
                      ? "bg-brandblue text-white"
                      : "bg-slate-100 dark:bg-noc-panel2 text-slate-800 dark:text-slate-100 border border-slate-200 dark:border-noc-border"
                  }`}
                >
                  {m.content}
                </div>

                {m.role === "assistant" && m.sources && m.sources.length > 0 && (
                  <div className="w-full max-w-[92%]">
                    <button
                      type="button"
                      onClick={() =>
                        setExpandedMsgIds((prev) => ({ ...prev, [m.id]: !prev[m.id] }))
                      }
                      className="text-[11px] font-semibold text-brandblue hover:underline"
                    >
                      {showSources ? "▾ Hide" : "▸ Show"} {m.sources.length} cited source(s)
                    </button>
                    {showSources && (
                      <div className="mt-1.5 flex flex-col gap-1.5">
                        {m.sources.map((src, idx) => (
                          <div
                            key={`${m.id}-src-${idx}`}
                            className="rounded-lg border border-slate-200 dark:border-noc-border bg-white dark:bg-noc-bg px-2.5 py-2 text-[11px]"
                          >
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-semibold text-navy dark:text-white truncate">
                                [{src.source_type}] {src.title}
                              </span>
                              {src.url && (
                                <button
                                  type="button"
                                  onClick={() => {
                                    navigate(src.url!);
                                    onClose();
                                  }}
                                  className="text-[10px] font-bold text-brandblue hover:underline shrink-0"
                                >
                                  Open →
                                </button>
                              )}
                            </div>
                            <p className="text-slate-500 dark:text-slate-400 font-mono text-[10px] mt-1 line-clamp-3 whitespace-pre-wrap">
                              {src.summary}
                            </p>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}

          {busy && (
            <div className="text-xs text-slate-400 italic px-1">Searching live infra &amp; preparing answer…</div>
          )}
          {error && (
            <p className="text-xs text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-950/30 border border-red-200 dark:border-red-800 rounded-lg px-3 py-2">
              {error}
            </p>
          )}
          <div ref={bottomRef} />
        </div>

        {/* Input */}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            sendQuestion();
          }}
          className="p-3 border-t border-slate-200 dark:border-noc-border flex gap-2 bg-white dark:bg-noc-panel"
        >
          <input
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="Ask about devices, alerts, drift, optics, or topology…"
            className="flex-1 text-xs rounded-xl border border-slate-300 dark:border-noc-border bg-slate-50 dark:bg-noc-bg px-3.5 py-2.5 outline-none focus:ring-2 focus:ring-brandblue/40"
          />
          <button
            type="submit"
            disabled={busy || !input.trim()}
            className="px-4 py-2.5 rounded-xl bg-brandblue text-white text-xs font-bold hover:opacity-90 disabled:opacity-50"
          >
            Send
          </button>
        </form>
      </div>
    </div>
  );
}
