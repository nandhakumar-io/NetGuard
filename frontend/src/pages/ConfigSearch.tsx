import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ChevronDown, ChevronRight, ChevronUp, Code2, Copy, Check } from "lucide-react";
import { api } from "../lib/api";

interface ConfigSearchMatch {
  line_number: number;
  text: string;
  block_start?: number | null;
  block_end?: number | null;
}

interface ConfigSearchDeviceResult {
  device_id: string;
  hostname: string;
  ip_address: string;
  vendor: string;
  total_match_count: number;
  truncated: boolean;
  matches: ConfigSearchMatch[];
}

interface ConfigSearchResponse {
  query: string;
  regex: boolean;
  devices_searched: number;
  devices_with_no_snapshot: number;
  devices_matched: number;
  results: ConfigSearchDeviceResult[];
}

interface DeviceFullConfig {
  device_id: string;
  hostname: string;
  ip_address: string;
  vendor: string;
  snapshot_id: string;
  captured_at: string | null;
  total_lines: number;
  lines: string[];
}

const EXAMPLES = [
  { label: "Telnet still enabled", query: "transport input.*telnet", regex: true },
  { label: "SNMP community 'public'", query: "community public", regex: false },
  { label: "Default/no NTP server", query: "ntp server", regex: false },
];

function escapeRegExp(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function buildHighlightRegex(query: string, useRegex: boolean, caseSensitive: boolean): RegExp | null {
  const trimmed = query.trim();
  if (!trimmed) return null;
  try {
    const flags = caseSensitive ? "g" : "gi";
    return new RegExp(useRegex ? trimmed : escapeRegExp(trimmed), flags);
  } catch {
    return null;
  }
}

function HighlightedLine({ text, pattern }: { text: string; pattern: RegExp | null }) {
  if (!pattern) return <>{text}</>;
  const parts: Array<{ str: string; match: boolean }> = [];
  const re = new RegExp(pattern.source, pattern.flags);
  let lastIdx = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    if (m[0].length === 0) {
      re.lastIndex += 1;
      continue;
    }
    if (m.index > lastIdx) {
      parts.push({ str: text.slice(lastIdx, m.index), match: false });
    }
    parts.push({ str: m[0], match: true });
    lastIdx = m.index + m[0].length;
  }
  if (lastIdx < text.length) {
    parts.push({ str: text.slice(lastIdx), match: false });
  }
  if (parts.length === 0) return <>{text}</>;
  return (
    <>
      {parts.map((part, idx) =>
        part.match ? (
          <mark
            key={idx}
            className="bg-amber-200/80 dark:bg-amber-500/35 text-slate-900 dark:text-amber-100 rounded px-0.5 font-semibold"
          >
            {part.str}
          </mark>
        ) : (
          <span key={idx}>{part.str}</span>
        )
      )}
    </>
  );
}

export default function ConfigSearchPage() {
  const [searchParams] = useSearchParams();
  const [query, setQuery] = useState(() => searchParams.get("q") || "");
  const [regex, setRegex] = useState(false);
  const [caseSensitive, setCaseSensitive] = useState(false);
  const [result, setResult] = useState<ConfigSearchResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Lazy-loaded full configs keyed by device_id
  const [deviceConfigs, setDeviceConfigs] = useState<Record<string, DeviceFullConfig>>({});
  const [configLoading, setConfigLoading] = useState<Record<string, boolean>>({});
  const [configErrors, setConfigErrors] = useState<Record<string, string>>({});

  // Expanded inline blocks keyed by `${device_id}:${line_number}`
  const [expandedBlocks, setExpandedBlocks] = useState<Record<string, boolean>>({});
  // Open full-config panel per device_id
  const [openFullConfigs, setOpenFullConfigs] = useState<Record<string, boolean>>({});
  // Currently focused line_number inside a device's full config viewer
  const [focusedLines, setFocusedLines] = useState<Record<string, number>>({});
  // Copied state per device
  const [copiedDeviceId, setCopiedDeviceId] = useState<string | null>(null);

  const lineRefs = useRef<Record<string, HTMLDivElement | null>>({});

  const highlightPattern = useMemo(
    () => buildHighlightRegex(result?.query ?? query, result?.regex ?? regex, caseSensitive),
    [result?.query, result?.regex, query, regex, caseSensitive]
  );

  const runSearch = async (q?: string, useRegex?: boolean, filterDeviceId?: string | null) => {
    const effectiveQuery = q ?? query;
    const effectiveRegex = useRegex ?? regex;
    if (!effectiveQuery.trim()) return;
    setLoading(true);
    setError(null);
    setExpandedBlocks({});
    setOpenFullConfigs({});
    setFocusedLines({});
    try {
      const params: Record<string, any> = {
        query: effectiveQuery,
        regex: effectiveRegex,
        case_sensitive: caseSensitive,
        limit_devices: 200,
      };
      if (filterDeviceId) params.device_id = filterDeviceId;
      const res = await api.get<ConfigSearchResponse>("/config-search", { params });
      setResult(res.data);
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Search failed.");
      setResult(null);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    const initialQ = searchParams.get("q");
    const initialDeviceId = searchParams.get("device_id");
    if (initialQ) {
      runSearch(initialQ, false, initialDeviceId);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const ensureDeviceConfig = async (deviceId: string): Promise<DeviceFullConfig | null> => {
    if (deviceConfigs[deviceId]) return deviceConfigs[deviceId];
    setConfigLoading((prev) => ({ ...prev, [deviceId]: true }));
    setConfigErrors((prev) => {
      const next = { ...prev };
      delete next[deviceId];
      return next;
    });
    try {
      const res = await api.get<DeviceFullConfig>(`/config-search/${deviceId}/config`);
      setDeviceConfigs((prev) => ({ ...prev, [deviceId]: res.data }));
      return res.data;
    } catch (err: any) {
      setConfigErrors((prev) => ({
        ...prev,
        [deviceId]: err?.response?.data?.detail || "Failed to load configuration.",
      }));
      return null;
    } finally {
      setConfigLoading((prev) => ({ ...prev, [deviceId]: false }));
    }
  };

  const toggleBlockExpand = async (deviceId: string, lineNumber: number) => {
    const key = `${deviceId}:${lineNumber}`;
    const willOpen = !expandedBlocks[key];
    setExpandedBlocks((prev) => ({ ...prev, [key]: willOpen }));
    if (willOpen) {
      await ensureDeviceConfig(deviceId);
    }
  };

  const jumpToFullConfigLine = async (deviceId: string, lineNumber: number) => {
    setOpenFullConfigs((prev) => ({ ...prev, [deviceId]: true }));
    setFocusedLines((prev) => ({ ...prev, [deviceId]: lineNumber }));
    await ensureDeviceConfig(deviceId);
    window.setTimeout(() => {
      const el = lineRefs.current[`${deviceId}:${lineNumber}`];
      el?.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 60);
  };

  const toggleFullConfig = async (deviceId: string, firstMatchLine?: number) => {
    const willOpen = !openFullConfigs[deviceId];
    setOpenFullConfigs((prev) => ({ ...prev, [deviceId]: willOpen }));
    if (willOpen) {
      await ensureDeviceConfig(deviceId);
      if (firstMatchLine) {
        setFocusedLines((prev) => ({ ...prev, [deviceId]: prev[deviceId] || firstMatchLine }));
        window.setTimeout(() => {
          const target = focusedLines[deviceId] || firstMatchLine;
          lineRefs.current[`${deviceId}:${target}`]?.scrollIntoView({ behavior: "smooth", block: "center" });
        }, 60);
      }
    }
  };

  const stepMatch = (deviceResult: ConfigSearchDeviceResult, direction: -1 | 1) => {
    const lineNumbers = deviceResult.matches.map((m) => m.line_number);
    if (lineNumbers.length === 0) return;
    const current = focusedLines[deviceResult.device_id];
    const currentIdx = current ? lineNumbers.indexOf(current) : -1;
    const nextIdx =
      currentIdx === -1
        ? 0
        : (currentIdx + direction + lineNumbers.length) % lineNumbers.length;
    jumpToFullConfigLine(deviceResult.device_id, lineNumbers[nextIdx]);
  };

  const copyConfig = async (deviceId: string) => {
    const cfg = await ensureDeviceConfig(deviceId);
    if (!cfg) return;
    await navigator.clipboard.writeText(cfg.lines.join("\n"));
    setCopiedDeviceId(deviceId);
    window.setTimeout(() => setCopiedDeviceId((cur) => (cur === deviceId ? null : cur)), 1800);
  };

  return (
    <div className="pb-16 max-w-5xl mx-auto flex flex-col gap-6 pt-2">
      <div>
        <h1 className="text-3xl font-bold text-navy dark:text-white">Config Search</h1>
        <p className="text-sm text-slate-500 dark:text-slate-400 mt-1 font-medium">
          Search every device's most recent configuration backup at once — expand matched blocks or open the full
          config to jump straight to any line.
        </p>
      </div>

      <div className="bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-xl p-5 shadow-sm flex flex-col gap-3">
        <div className="flex gap-2 flex-wrap items-center">
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && runSearch()}
            placeholder={regex ? "e.g. transport input.*telnet" : "e.g. telnet"}
            className="flex-1 min-w-[240px] border border-slate-200 dark:border-slate-700 dark:bg-slate-900 rounded-lg px-3 py-2 text-sm font-mono"
          />
          <button
            onClick={() => runSearch()}
            disabled={loading || !query.trim()}
            className="text-xs font-bold uppercase tracking-wider text-white bg-brandblue hover:bg-navy px-4 py-2 rounded-lg shadow-sm disabled:opacity-50"
          >
            {loading ? "Searching…" : "Search"}
          </button>
        </div>
        <div className="flex items-center gap-4 text-xs text-slate-500 dark:text-slate-400 flex-wrap">
          <label className="flex items-center gap-1.5">
            <input type="checkbox" checked={regex} onChange={(e) => setRegex(e.target.checked)} />
            Regex
          </label>
          <label className="flex items-center gap-1.5">
            <input type="checkbox" checked={caseSensitive} onChange={(e) => setCaseSensitive(e.target.checked)} />
            Case sensitive
          </label>
          <span className="text-slate-300 dark:text-slate-600">|</span>
          <span>Try:</span>
          {EXAMPLES.map((ex) => (
            <button
              key={ex.label}
              onClick={() => {
                setQuery(ex.query);
                setRegex(ex.regex);
                runSearch(ex.query, ex.regex);
              }}
              className="font-semibold text-brandblue hover:text-navy dark:text-white underline decoration-dotted"
            >
              {ex.label}
            </button>
          ))}
        </div>
      </div>

      {error && (
        <div className="text-xs text-riskcrit bg-red-50 dark:bg-red-950/30 border border-red-200 dark:border-red-900 rounded-lg px-3 py-2">
          {error}
        </div>
      )}

      {result && (
        <>
          <div className="flex flex-wrap items-center gap-4 text-xs text-slate-500 dark:text-slate-400 bg-slate-50 dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-lg px-3 py-2">
            <span>
              <span className="font-bold text-navy dark:text-white">{result.devices_matched}</span> device
              {result.devices_matched === 1 ? "" : "s"} matched
            </span>
            <span>{result.devices_searched} devices searched</span>
            {result.devices_with_no_snapshot > 0 && (
              <span>{result.devices_with_no_snapshot} devices skipped (no backup on file)</span>
            )}
          </div>

          {result.devices_matched === 0 && !loading && (
            <p className="text-sm text-slate-400 dark:text-slate-500 italic text-center py-8">
              No matches across any device's latest config.
            </p>
          )}

          <div className="flex flex-col gap-4">
            {result.results.map((r) => {
              const matchedLineSet = new Set(r.matches.map((m) => m.line_number));
              const fullCfg = deviceConfigs[r.device_id];
              const isCfgLoading = Boolean(configLoading[r.device_id]);
              const cfgError = configErrors[r.device_id];
              const isFullOpen = Boolean(openFullConfigs[r.device_id]);
              const focusedLine = focusedLines[r.device_id];
              const focusedIdx = focusedLine ? r.matches.findIndex((m) => m.line_number === focusedLine) : -1;

              return (
                <div
                  key={r.device_id}
                  className="bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-xl p-4 shadow-sm"
                >
                  <div className="flex items-center justify-between gap-3 flex-wrap mb-2">
                    <Link
                      to={`/devices?device=${r.device_id}`}
                      className="text-sm font-bold text-navy dark:text-white hover:text-brandblue transition-colors"
                    >
                      {r.hostname}{" "}
                      <span className="text-slate-400 dark:text-slate-500 font-mono font-normal text-xs">
                        ({r.ip_address}, {r.vendor})
                      </span>
                    </Link>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => toggleFullConfig(r.device_id, r.matches[0]?.line_number)}
                        className="inline-flex items-center gap-1 text-[11px] font-semibold text-brandblue hover:text-navy dark:text-sky-400 dark:hover:text-sky-200 bg-sky-50 dark:bg-sky-950/40 border border-sky-200 dark:border-sky-800/70 px-2.5 py-0.5 rounded transition-colors"
                      >
                        <Code2 className="w-3.5 h-3.5" />
                        {isFullOpen
                          ? "Hide Full Config"
                          : `View Full Config${fullCfg ? ` (${fullCfg.total_lines} lines)` : ""}`}
                      </button>
                      <span className="text-[10px] font-bold uppercase text-slate-400 dark:text-slate-500 bg-slate-100 dark:bg-slate-700 px-2 py-0.5 rounded">
                        {r.total_match_count} match{r.total_match_count === 1 ? "" : "es"}
                      </span>
                    </div>
                  </div>

                  <div className="font-mono text-xs bg-slate-50 dark:bg-slate-900 rounded-lg overflow-hidden border border-slate-100 dark:border-slate-800">
                    {r.matches.map((m) => {
                      const blockKey = `${r.device_id}:${m.line_number}`;
                      const isBlockOpen = Boolean(expandedBlocks[blockKey]);
                      const hasBlock =
                        m.block_start != null && m.block_end != null && m.block_end > m.block_start;
                      const blockSlice =
                        hasBlock && fullCfg
                          ? fullCfg.lines.slice(m.block_start! - 1, m.block_end!)
                          : null;

                      return (
                        <div
                          key={m.line_number}
                          className="border-b border-slate-100 dark:border-slate-800 last:border-0"
                        >
                          <div className="flex items-center justify-between gap-3 px-3 py-1.5 hover:bg-slate-100/70 dark:hover:bg-slate-800/60">
                            <div className="flex gap-3 min-w-0 flex-1">
                              <span className="text-slate-400 dark:text-slate-500 select-none shrink-0 w-10 text-right">
                                {m.line_number}
                              </span>
                              <span className="text-slate-700 dark:text-slate-200 whitespace-pre-wrap break-all">
                                <HighlightedLine text={m.text} pattern={highlightPattern} />
                              </span>
                            </div>
                            <div className="flex items-center gap-1.5 shrink-0 font-sans">
                              {hasBlock && (
                                <button
                                  type="button"
                                  onClick={() => toggleBlockExpand(r.device_id, m.line_number)}
                                  className="inline-flex items-center gap-1 text-[11px] font-medium text-slate-600 dark:text-slate-300 hover:text-brandblue dark:hover:text-sky-300 bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 px-2 py-0.5 rounded"
                                  title={`Show block lines ${m.block_start}–${m.block_end}`}
                                >
                                  {isBlockOpen ? (
                                    <ChevronDown className="w-3 h-3" />
                                  ) : (
                                    <ChevronRight className="w-3 h-3" />
                                  )}
                                  {isBlockOpen
                                    ? "Hide block"
                                    : `Expand block (L${m.block_start}–${m.block_end})`}
                                </button>
                              )}
                              <button
                                type="button"
                                onClick={() => jumpToFullConfigLine(r.device_id, m.line_number)}
                                className="text-[11px] font-medium text-brandblue hover:text-navy dark:text-sky-400 dark:hover:text-sky-200 px-1.5 py-0.5 rounded hover:bg-sky-50 dark:hover:bg-sky-950/50"
                                title={`Jump to line ${m.line_number} in full config`}
                              >
                                View line
                              </button>
                            </div>
                          </div>

                          {isBlockOpen && hasBlock && (
                            <div className="bg-slate-900 text-slate-100 border-t border-slate-700/70">
                              <div className="flex items-center justify-between px-3 py-1 bg-slate-800/80 text-[11px] font-sans text-slate-300 border-b border-slate-700/70">
                                <span>
                                  Block lines {m.block_start}–{m.block_end} ({m.block_end! - m.block_start! + 1} lines)
                                </span>
                                <button
                                  type="button"
                                  onClick={() => jumpToFullConfigLine(r.device_id, m.line_number)}
                                  className="text-sky-300 hover:text-white font-medium"
                                >
                                  Open in full config →
                                </button>
                              </div>
                              {isCfgLoading && !fullCfg && (
                                <div className="px-4 py-3 text-xs font-sans text-slate-400">Loading block…</div>
                              )}
                              {cfgError && !fullCfg && (
                                <div className="px-4 py-2 text-xs font-sans text-red-400">{cfgError}</div>
                              )}
                              {blockSlice && (
                                <div className="max-h-80 overflow-y-auto py-1 font-mono text-xs">
                                  {blockSlice.map((lineText, idx) => {
                                    const ln = m.block_start! + idx;
                                    const isMatched = matchedLineSet.has(ln);
                                    return (
                                      <div
                                        key={ln}
                                        className={`flex gap-3 px-3 py-0.5 ${
                                          isMatched
                                            ? "bg-amber-500/15 border-l-2 border-amber-400"
                                            : "border-l-2 border-transparent"
                                        }`}
                                      >
                                        <span className="text-slate-500 select-none shrink-0 w-10 text-right">
                                          {ln}
                                        </span>
                                        <span className="whitespace-pre text-slate-100">
                                          <HighlightedLine text={lineText} pattern={highlightPattern} />
                                        </span>
                                      </div>
                                    );
                                  })}
                                </div>
                              )}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>

                  {r.truncated && (
                    <p className="text-[11px] text-slate-400 dark:text-slate-500 mt-2 italic">
                      Showing the first {r.matches.length} of {r.total_match_count} matches on this device.
                    </p>
                  )}

                  {isFullOpen && (
                    <div className="mt-3 rounded-lg border border-slate-700 bg-slate-950 text-slate-100 overflow-hidden">
                      <div className="flex items-center justify-between gap-2 flex-wrap px-3 py-2 bg-slate-900 border-b border-slate-800 text-xs">
                        <div className="flex items-center gap-2 text-slate-300">
                          <Code2 className="w-4 h-4 text-sky-400" />
                          <span className="font-semibold text-white">{r.hostname}</span>
                          {fullCfg && (
                            <span className="text-slate-400">
                              • {fullCfg.total_lines} lines
                              {fullCfg.captured_at
                                ? ` • snapshot ${new Date(fullCfg.captured_at).toLocaleString()}`
                                : ""}
                            </span>
                          )}
                        </div>
                        <div className="flex items-center gap-1.5">
                          <span className="text-[11px] text-slate-400 mr-1">
                            {focusedIdx >= 0
                              ? `Match ${focusedIdx + 1}/${r.matches.length} (L${focusedLine})`
                              : `${r.matches.length} match${r.matches.length === 1 ? "" : "es"}`}
                          </span>
                          <button
                            type="button"
                            onClick={() => stepMatch(r, -1)}
                            className="p-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700"
                            title="Previous match"
                          >
                            <ChevronUp className="w-3.5 h-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => stepMatch(r, 1)}
                            className="p-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700"
                            title="Next match"
                          >
                            <ChevronDown className="w-3.5 h-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => copyConfig(r.device_id)}
                            className="inline-flex items-center gap-1 px-2 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 text-[11px]"
                            title="Copy full config"
                          >
                            {copiedDeviceId === r.device_id ? (
                              <>
                                <Check className="w-3 h-3 text-emerald-400" />
                                Copied
                              </>
                            ) : (
                              <>
                                <Copy className="w-3 h-3" />
                                Copy
                              </>
                            )}
                          </button>
                          <button
                            type="button"
                            onClick={() => setOpenFullConfigs((prev) => ({ ...prev, [r.device_id]: false }))}
                            className="px-2 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700 text-[11px]"
                          >
                            Close
                          </button>
                        </div>
                      </div>

                      {isCfgLoading && !fullCfg && (
                        <div className="px-4 py-6 text-xs text-slate-400 text-center">
                          Loading full configuration snapshot…
                        </div>
                      )}
                      {cfgError && !fullCfg && (
                        <div className="px-4 py-4 text-xs text-red-400">{cfgError}</div>
                      )}
                      {fullCfg && (
                        <div className="max-h-[460px] overflow-auto py-2 font-mono text-xs">
                          {fullCfg.lines.map((lineText, idx) => {
                            const ln = idx + 1;
                            const isMatched = matchedLineSet.has(ln);
                            const isFocused = focusedLine === ln;
                            return (
                              <div
                                key={ln}
                                ref={(el) => {
                                  lineRefs.current[`${r.device_id}:${ln}`] = el;
                                }}
                                className={`flex gap-3 px-3 py-0.5 border-l-2 ${
                                  isFocused
                                    ? "bg-sky-500/25 border-sky-400"
                                    : isMatched
                                      ? "bg-amber-500/15 border-amber-400"
                                      : "border-transparent hover:bg-slate-900/80"
                                }`}
                              >
                                <span
                                  className={`select-none shrink-0 w-12 text-right ${
                                    isFocused
                                      ? "text-sky-300 font-bold"
                                      : isMatched
                                        ? "text-amber-300 font-semibold"
                                        : "text-slate-600"
                                  }`}
                                >
                                  {ln}
                                </span>
                                <span className="whitespace-pre text-slate-100">
                                  <HighlightedLine text={lineText} pattern={highlightPattern} />
                                </span>
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}