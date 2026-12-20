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
  note: string | null;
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
  "Which devices are offline or degraded?",
  "Summarize active critical alerts and incidents",
  "Show recent config drift or pending changes",
  "What LLDP topology links are discovered?",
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

  useEffect(() => {
    if (!open || status) return;
    api
      .get<RagStatus>("/rag/status")
      .then((res) => setStatus(res.data))
      .catch(() => {});
  }, [open, status]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, busy, open]);

  if (!open) return null;

  const sendQuestion = async (rawQuestion?: string) => {
    const q = (rawQuestion ?? input).trim();
    if (!q || busy) return;
    setError(null);
    const userMsg: ChatMessage = {
      id: `${Date.now()}-u`,
      role: "user",
      content: q,
    };
    const nextHistory = [...messages, userMsg];
    setMessages(nextHistory);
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
          <div>
            <div className="flex items-center gap-2">
              <span className="text-base">✨</span>
              <h2 className="text-sm font-bold text-navy dark:text-white">Ask NetGuard Infra AI</h2>
              {status && (
                <span className="text-[10px] font-semibold uppercase tracking-wide px-2 py-0.5 rounded-full bg-slate-100 dark:bg-noc-panel2 text-slate-600 dark:text-slate-300 border border-slate-200 dark:border-noc-border">
                  {status.llm_ready ? `${status.provider}${status.model ? ` · ${status.model}` : ""}` : "Retrieval Mode"}
                </span>
              )}
            </div>
            <p className="text-[11px] text-slate-500 dark:text-slate-400">
              Read-only Q&amp;A across live inventory, topology, alerts, configs, syslogs &amp; audit logs (secrets redacted)
            </p>
          </div>
          <div className="flex items-center gap-2">
            {messages.length > 0 && (
              <button
                type="button"
                onClick={() => {
                  setMessages([]);
                  setError(null);
                }}
                className="text-[11px] text-slate-500 hover:text-navy dark:hover:text-white px-2 py-1 rounded border border-slate-200 dark:border-noc-border"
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
          className="p-3.5 border-t border-slate-200 dark:border-noc-border flex items-center gap-2"
        >
          <input
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="Ask about devices, alerts, links, configs, syslogs…"
            className="flex-1 text-xs rounded-xl border border-slate-200 dark:border-noc-border bg-slate-50 dark:bg-noc-bg px-3 py-2.5 text-slate-800 dark:text-slate-100 focus:outline-none focus:border-brandblue"
            disabled={busy}
          />
          <button
            type="submit"
            disabled={busy || input.trim().length < 2}
            className="text-xs font-bold text-white bg-brandblue hover:bg-navy disabled:opacity-50 px-4 py-2.5 rounded-xl transition-colors"
          >
            Ask
          </button>
        </form>
      </div>
    </div>
  );
}
