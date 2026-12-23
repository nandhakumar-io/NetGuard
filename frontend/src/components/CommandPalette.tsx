import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../lib/api";
import { GlobalSearchResponse, GlobalSearchResultItem } from "../lib/types";
import NetworkLoader from "./NetworkLoader";

/** Cmd+K (or Ctrl+K on non-Mac) global command palette -- unifies device
 * lookup, device groups, alerts, change requests, config search, and
 * Switchport Mapping (IP / MAC / hostname / port -> switch & interface)
 * behind one overlay available above every page. */

interface SwitchportHit {
  device_id: string;
  switch_hostname: string;
  switch_ip: string;
  switch_site?: string | null;
  mac_address: string;
  ip_address: string | null;
  vlan_id: number | null;
  if_index: string | null;
  interface_name: string | null;
  interface_status?: string | null;
  is_trunk: boolean;
  port_mode?: string | null;
  trunk_vlans?: string | null;
  neighbor_name?: string | null;
  neighbor_port?: string | null;
  endpoint_hostname?: string | null;
  endpoint_os?: string | null;
  endpoint_device_type?: string | null;
  mac_vendor?: string | null;
  last_seen_at: string;
}

const SECTION_META: Array<{ key: keyof Omit<GlobalSearchResponse, "query" | "is_ip_query">; label: string; icon: string }> = [
  { key: "devices", label: "Devices", icon: "🖧" },
  { key: "groups", label: "Groups", icon: "🗂️" },
  { key: "alerts", label: "Alerts", icon: "🚨" },
  { key: "change_requests", label: "Change Requests", icon: "📝" },
  { key: "templates", label: "Config Templates", icon: "📄" },
  { key: "incidents", label: "Incidents", icon: "🔥" },
  { key: "jit_requests", label: "JIT Requests", icon: "🔐" },
  { key: "configs", label: "Config matches", icon: "🔎" },
];

const RECENTS_KEY = "netguard_palette_recents_v1";
const MAX_RECENTS = 8;

type RecentEntry = GlobalSearchResultItem & {
  section: string;
  sectionLabel: string;
  icon: string;
  hitCount: number;
  lastUsedAt: number;
};

type PaletteMode = "all" | "switchport";

function loadRecents(): RecentEntry[] {
  try {
    const raw = localStorage.getItem(RECENTS_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function recordRecent(item: GlobalSearchResultItem, section: string, sectionLabel: string, icon: string) {
  const existing = loadRecents();
  const idx = existing.findIndex((r) => r.section === section && r.id === item.id);
  if (idx >= 0) {
    existing[idx] = { ...existing[idx], ...item, hitCount: existing[idx].hitCount + 1, lastUsedAt: Date.now() };
  } else {
    existing.push({ ...item, section, sectionLabel, icon, hitCount: 1, lastUsedAt: Date.now() });
  }
  existing.sort((a, b) => b.hitCount - a.hitCount || b.lastUsedAt - a.lastUsedAt);
  const trimmed = existing.slice(0, MAX_RECENTS);
  try {
    localStorage.setItem(RECENTS_KEY, JSON.stringify(trimmed));
  } catch {
    // ignore storage errors
  }
  return trimmed;
}

function switchportToItem(hit: SwitchportHit): GlobalSearchResultItem {
  const portLabel = hit.interface_name || (hit.if_index ? `ifIndex ${hit.if_index}` : "unknown port");
  const modeLabel = (hit.port_mode || (hit.is_trunk ? "trunk" : "access")).toUpperCase();
  const endpointLabel = hit.endpoint_hostname
    ? `${hit.ip_address || hit.mac_address} (${hit.endpoint_hostname})`
    : hit.ip_address || hit.mac_address;
  const parts = [
    `${modeLabel}`,
    hit.interface_status ? hit.interface_status.toUpperCase() : null,
    hit.vlan_id != null ? `VLAN ${hit.vlan_id}` : null,
    hit.mac_address,
    hit.mac_vendor || null,
    hit.neighbor_name ? `LLDP: ${hit.neighbor_name}${hit.neighbor_port ? ` (${hit.neighbor_port})` : ""}` : null,
  ].filter(Boolean);
  return {
    id: `${hit.device_id}:${hit.mac_address}:${portLabel}`,
    title: `${hit.switch_hostname} → ${portLabel} → ${endpointLabel}`,
    subtitle: parts.join(" · "),
    url: `/devices/${hit.device_id}`,
  };
}

export default function CommandPalette() {
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<PaletteMode>("all");
  const [includeTrunks, setIncludeTrunks] = useState(false);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<GlobalSearchResponse | null>(null);
  const [switchports, setSwitchports] = useState<SwitchportHit[]>([]);
  const [loading, setLoading] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const [recents, setRecents] = useState<RecentEntry[]>([]);
  const inputRef = useRef<HTMLInputElement>(null);
  const navigate = useNavigate();

  // Open/close on Cmd+K / Ctrl+K from anywhere; Escape closes
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setOpen((v) => !v);
      } else if (e.key === "Escape") {
        setOpen(false);
      }
    };
    const onCustomOpen = (e: Event) => {
      const detail = (e as CustomEvent<{ mode?: PaletteMode }>).detail;
      if (detail?.mode) setMode(detail.mode);
      setOpen(true);
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("open-command-palette", onCustomOpen);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("open-command-palette", onCustomOpen);
    };
  }, []);

  useEffect(() => {
    if (open) {
      setQuery("");
      setResults(null);
      setSwitchports([]);
      setActiveIndex(0);
      setRecents(loadRecents());
      setTimeout(() => inputRef.current?.focus(), 10);
    }
  }, [open]);

  // Debounced search -- runs global search and/or switchport lookup depending on mode
  useEffect(() => {
    const q = query.trim();
    if (!open || !q) {
      setResults(null);
      setSwitchports([]);
      setLoading(false);
      return;
    }
    let cancelled = false;
    setLoading(true);
    const handle = setTimeout(async () => {
      try {
        if (mode === "switchport") {
          const spRes = await api
            .get<SwitchportHit[]>("/devices/locate-endpoint", {
              params: { q, include_trunks: includeTrunks },
            })
            .catch(() => ({ data: [] as SwitchportHit[] }));
          if (!cancelled) {
            setResults(null);
            setSwitchports(Array.isArray(spRes.data) ? spRes.data : []);
          }
        } else {
          const [gRes, spRes] = await Promise.all([
            api.get<GlobalSearchResponse>(`/search?query=${encodeURIComponent(q)}`).catch(() => ({ data: null })),
            api
              .get<SwitchportHit[]>("/devices/locate-endpoint", {
                params: { q, include_trunks: includeTrunks },
              })
              .catch(() => ({ data: [] as SwitchportHit[] })),
          ]);
          if (!cancelled) {
            setResults(gRes.data);
            setSwitchports(Array.isArray(spRes.data) ? spRes.data.slice(0, 12) : []);
          }
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    }, 200);
    return () => {
      cancelled = true;
      clearTimeout(handle);
    };
  }, [query, open, mode, includeTrunks]);

  const showingRecents = mode === "all" && !query.trim() && recents.length > 0;

  const flatResults: Array<GlobalSearchResultItem & { section: string; sectionLabel: string; icon: string }> = useMemo(() => {
    if (showingRecents) return recents;
    const spItems = switchports.map((h) => ({
      ...switchportToItem(h),
      section: "switchports",
      sectionLabel: "Switchport Mapping",
      icon: "🔌",
    }));
    if (mode === "switchport") return spItems;
    const globalItems = results
      ? SECTION_META.flatMap((s) =>
          results[s.key].map((item) => ({ ...item, section: s.key, sectionLabel: s.label, icon: s.icon }))
        )
      : [];
    return [...spItems, ...globalItems];
  }, [showingRecents, recents, results, switchports, mode]);

  const goTo = (item: GlobalSearchResultItem, section: string, sectionLabel: string, icon: string) => {
    setRecents(recordRecent(item, section, sectionLabel, icon));
    setOpen(false);
    navigate(item.url);
  };

  const onKeyDownInput = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActiveIndex((i) => Math.min(i + 1, Math.max(0, flatResults.length - 1)));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActiveIndex((i) => Math.max(i - 1, 0));
    } else if (e.key === "Enter" && flatResults[activeIndex]) {
      e.preventDefault();
      const item = flatResults[activeIndex];
      goTo(item, item.section, item.sectionLabel, item.icon);
    }
  };

  if (!open) return null;

  let runningIndex = -1;

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center pt-[10vh] px-4 bg-black/45 backdrop-blur-sm"
      onClick={() => setOpen(false)}
    >
      <div
        className="w-full max-w-2xl bg-white dark:bg-slate-800 rounded-xl shadow-2xl border border-slate-200 dark:border-slate-700 overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Search bar */}
        <div className="flex items-center gap-2.5 px-4 py-3 border-b border-slate-200 dark:border-slate-700">
          <span className="text-xs font-mono px-1.5 py-0.5 rounded bg-slate-100 dark:bg-slate-700 text-slate-500 dark:text-slate-300">
            ⌘K
          </span>
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setActiveIndex(0);
            }}
            onKeyDown={onKeyDownInput}
            placeholder={
              mode === "switchport"
                ? "Locate IP (10.0.10.42), MAC (aa:bb:cc:dd:ee:ff), hostname, or port (ge-0/0/12)…"
                : "Search devices, IP/MAC switchports, alerts, groups, configs, or CIDR…"
            }
            className="flex-1 bg-transparent outline-none text-sm text-navy dark:text-white placeholder:text-slate-400"
          />
          {loading && <NetworkLoader size="sm" />}
        </div>

        {/* Mode toggle bar */}
        <div className="flex items-center justify-between gap-3 px-4 py-2 bg-slate-50/80 dark:bg-slate-900/50 border-b border-slate-200/80 dark:border-slate-700/80 flex-wrap">
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => {
                setMode("all");
                setActiveIndex(0);
                inputRef.current?.focus();
              }}
              className={`px-2.5 py-1 rounded-md text-xs font-semibold transition-colors ${
                mode === "all"
                  ? "bg-brandblue text-white shadow-sm"
                  : "text-slate-600 dark:text-slate-300 hover:bg-slate-200/70 dark:hover:bg-slate-700"
              }`}
            >
              All Search
            </button>
            <button
              type="button"
              onClick={() => {
                setMode("switchport");
                setActiveIndex(0);
                inputRef.current?.focus();
              }}
              className={`px-2.5 py-1 rounded-md text-xs font-semibold transition-colors ${
                mode === "switchport"
                  ? "bg-brandblue text-white shadow-sm"
                  : "text-slate-600 dark:text-slate-300 hover:bg-slate-200/70 dark:hover:bg-slate-700"
              }`}
            >
              🔌 Switchport Mapping
            </button>
          </div>
          <label className="inline-flex items-center gap-1.5 text-[11px] text-slate-500 dark:text-slate-400 cursor-pointer select-none">
            <input
              type="checkbox"
              checked={includeTrunks}
              onChange={(e) => setIncludeTrunks(e.target.checked)}
              className="rounded border-slate-300 dark:border-slate-600 text-brandblue focus:ring-brandblue/40"
            />
            Include trunks / uplinks
          </label>
        </div>

        <div className="max-h-[60vh] overflow-y-auto py-2">
          {!query.trim() && mode === "switchport" && (
            <p className="px-4 py-8 text-center text-xs text-slate-400">
              Type an <span className="font-medium text-slate-500 dark:text-slate-300">IP address</span>,{" "}
              <span className="font-medium text-slate-500 dark:text-slate-300">MAC address</span> (any format),{" "}
              <span className="font-medium text-slate-500 dark:text-slate-300">hostname</span>, or{" "}
              <span className="font-medium text-slate-500 dark:text-slate-300">port name</span> to see the exact switch,
              interface, VLAN, link status, and LLDP neighbor.
            </p>
          )}

          {!query.trim() && mode === "all" && recents.length === 0 && (
            <p className="px-4 py-8 text-center text-xs text-slate-400">
              Start typing to search across devices, switchport mappings (IP/MAC), groups, alerts, change requests,
              templates, incidents, JIT requests, and configs — or paste an IP/CIDR.
            </p>
          )}

          {showingRecents && (
            <div className="mb-1">
              <p className="px-4 pt-2 pb-1 text-[10px] font-bold uppercase tracking-wider text-slate-400">
                🕐 Recent &amp; frequent
              </p>
              {recents.map((item) => {
                runningIndex += 1;
                const isActive = runningIndex === activeIndex;
                return (
                  <button
                    key={`recent-${item.section}-${item.id}`}
                    onClick={() => goTo(item, item.section, item.sectionLabel, item.icon)}
                    onMouseEnter={() => setActiveIndex(runningIndex)}
                    className={`w-full text-left px-4 py-2 flex items-center justify-between gap-2 transition-colors ${
                      isActive ? "bg-brandblue/10 dark:bg-brandblue/20" : "hover:bg-slate-50 dark:hover:bg-slate-700/50"
                    }`}
                  >
                    <span className="flex flex-col gap-0.5 min-w-0">
                      <span className="text-sm font-medium text-navy dark:text-white truncate">
                        {item.icon} {item.title}
                      </span>
                      {item.subtitle && (
                        <span className="text-xs text-slate-400 dark:text-slate-500 truncate">{item.subtitle}</span>
                      )}
                    </span>
                    <span className="text-[9px] font-bold uppercase tracking-wide text-slate-300 dark:text-slate-500 shrink-0">
                      {item.sectionLabel}
                    </span>
                  </button>
                );
              })}
            </div>
          )}

          {query.trim() && !loading && flatResults.length === 0 && (
            <p className="px-4 py-8 text-center text-xs text-slate-400">
              No {mode === "switchport" ? "switchport " : ""}matches for "{query}".
              {!includeTrunks && mode === "switchport" ? " Try enabling 'Include trunks / uplinks'." : ""}
            </p>
          )}

          {/* Switchport Mapping section (shown in both modes when matches exist) */}
          {!showingRecents && switchports.length > 0 && (
            <div className="mb-1">
              <p className="px-4 pt-2 pb-1 text-[10px] font-bold uppercase tracking-wider text-slate-400">
                🔌 Switchport Mapping ({switchports.length})
              </p>
              {switchports.map((hit) => {
                const item = switchportToItem(hit);
                runningIndex += 1;
                const currentIdx = runningIndex;
                const isActive = currentIdx === activeIndex;
                const isUp = hit.interface_status === "up";
                const isDown = hit.interface_status === "down";
                const modeLabel = (hit.port_mode || (hit.is_trunk ? "trunk" : "access")).toUpperCase();
                return (
                  <button
                    key={`sp-${item.id}`}
                    onClick={() => goTo(item, "switchports", "Switchport Mapping", "🔌")}
                    onMouseEnter={() => setActiveIndex(currentIdx)}
                    className={`w-full text-left px-4 py-2.5 flex items-center justify-between gap-3 transition-colors ${
                      isActive ? "bg-brandblue/10 dark:bg-brandblue/20" : "hover:bg-slate-50 dark:hover:bg-slate-700/50"
                    }`}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5 flex-wrap text-sm">
                        <span className="font-bold text-navy dark:text-white">{hit.switch_hostname}</span>
                        <span className="text-slate-400">→</span>
                        <span className="font-mono font-semibold text-brandblue">
                          {hit.interface_name || (hit.if_index ? `ifIndex ${hit.if_index}` : "?")}
                        </span>
                        <span
                          className={`text-[10px] font-bold px-1.5 py-0.5 rounded ${
                            hit.is_trunk
                              ? "bg-indigo-50 text-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-300"
                              : "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300"
                          }`}
                        >
                          {modeLabel}
                        </span>
                        {hit.interface_status && (
                          <span
                            className={`text-[10px] font-bold px-1.5 py-0.5 rounded ${
                              isUp
                                ? "bg-green-50 text-risklow"
                                : isDown
                                ? "bg-red-50 text-riskcrit"
                                : "bg-slate-100 text-slate-500"
                            }`}
                          >
                            {hit.interface_status.toUpperCase()}
                          </span>
                        )}
                      </div>
                      <div className="text-xs text-slate-500 dark:text-slate-400 mt-0.5 truncate">
                        <span className="font-mono">{hit.ip_address || hit.mac_address}</span>
                        {hit.endpoint_hostname ? ` (${hit.endpoint_hostname})` : ""}
                        {hit.vlan_id != null ? ` · VLAN ${hit.vlan_id}` : ""}
                        {hit.ip_address ? ` · ${hit.mac_address}` : ""}
                        {hit.mac_vendor ? ` · ${hit.mac_vendor}` : ""}
                        {hit.neighbor_name ? ` · LLDP: ${hit.neighbor_name}` : ""}
                      </div>
                    </div>
                    <span className="text-[10px] font-semibold text-emerald-600 dark:text-emerald-400 shrink-0">
                      Open ↗
                    </span>
                  </button>
                );
              })}
            </div>
          )}

          {mode === "all" && !showingRecents && results && results.is_ip_query && (
            <p className="px-4 pt-2 pb-1 text-[10px] text-slate-400">
              Matched as an IP/CIDR range — showing devices with a management or interface address inside it.
            </p>
          )}

          {mode === "all" &&
            !showingRecents &&
            results &&
            SECTION_META.map((section) => {
              const items = results[section.key];
              if (items.length === 0) return null;
              return (
                <div key={section.key} className="mb-1">
                  <p className="px-4 pt-2 pb-1 text-[10px] font-bold uppercase tracking-wider text-slate-400">
                    {section.icon} {section.label}
                  </p>
                  {items.map((item) => {
                    runningIndex += 1;
                    const currentIdx = runningIndex;
                    const isActive = currentIdx === activeIndex;
                    return (
                      <button
                        key={`${section.key}-${item.id}`}
                        onClick={() => goTo(item, section.key, section.label, section.icon)}
                        onMouseEnter={() => setActiveIndex(currentIdx)}
                        className={`w-full text-left px-4 py-2 flex flex-col gap-0.5 transition-colors ${
                          isActive ? "bg-brandblue/10 dark:bg-brandblue/20" : "hover:bg-slate-50 dark:hover:bg-slate-700/50"
                        }`}
                      >
                        <span className="text-sm font-medium text-navy dark:text-white truncate">{item.title}</span>
                        {item.subtitle && (
                          <span className="text-xs text-slate-400 dark:text-slate-500 truncate">{item.subtitle}</span>
                        )}
                      </button>
                    );
                  })}
                </div>
              );
            })}
        </div>

        <div className="px-4 py-2 border-t border-slate-200 dark:border-slate-700 bg-slate-50/70 dark:bg-slate-900/50 flex items-center justify-between text-[11px] text-slate-400">
          <span>↑↓ navigate · Enter open · Esc close</span>
          <span>Switchport Mapping powered by FDB · ARP · LLDP · IPAM</span>
        </div>
      </div>
    </div>
  );
}