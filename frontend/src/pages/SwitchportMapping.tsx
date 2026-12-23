import { FormEvent, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../lib/api";
import NetworkLoader from "../components/NetworkLoader";

interface SwitchportHit {
  device_id: string;
  switch_hostname: string;
  switch_ip: string;
  switch_site?: string | null;
  switch_status?: string | null;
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
  neighbor_platform?: string | null;
  endpoint_hostname?: string | null;
  endpoint_os?: string | null;
  endpoint_device_type?: string | null;
  mac_vendor?: string | null;
  last_seen_at: string;
}

function timeAgo(iso: string): string {
  const diff = Math.max(0, Date.now() - new Date(iso).getTime());
  const secs = Math.floor(diff / 1000);
  if (secs < 60) return `${secs}s ago`;
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.floor(hrs / 24)}d ago`;
}

export default function SwitchportMappingPage() {
  const [query, setQuery] = useState("");
  const [includeTrunks, setIncludeTrunks] = useState(false);
  const [hits, setHits] = useState<SwitchportHit[]>([]);
  const [loading, setLoading] = useState(false);
  const [searched, setSearched] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const runSearch = async (rawQuery?: string, trunksOverride?: boolean) => {
    const q = (rawQuery ?? query).trim();
    if (!q) {
      setError("Enter an IP address, MAC address, hostname, switch, or port name.");
      return;
    }
    setError(null);
    setLoading(true);
    setSearched(true);
    try {
      const res = await api.get<SwitchportHit[]>("/devices/locate-endpoint", {
        params: {
          q,
          include_trunks: trunksOverride ?? includeTrunks,
        },
      });
      setHits(Array.isArray(res.data) ? res.data : []);
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Failed to look up switchport mapping.");
      setHits([]);
    } finally {
      setLoading(false);
    }
  };

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    runSearch();
  };

  const handleToggleTrunks = (checked: boolean) => {
    setIncludeTrunks(checked);
    if (query.trim()) {
      runSearch(query, checked);
    }
  };

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-navy dark:text-white">Switchport Mapping</h1>
        <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
          Find exactly where an IP, MAC address, or host is physically plugged in across your switches — combining
          FDB/MAC tables, ARP, LLDP/CDP neighbors, and IPAM metadata.
        </p>
      </div>

      {/* Search card */}
      <form
        onSubmit={handleSubmit}
        className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm space-y-3"
      >
        <div className="flex flex-col sm:flex-row gap-3">
          <input
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search IP (10.0.10.42), MAC (aa:bb:cc:dd:ee:ff or aabb.ccdd.eeff), hostname, or port (ge-0/0/12)…"
            className="flex-1 text-sm border border-slate-300 dark:border-slate-600 rounded-lg px-3.5 py-2.5 bg-slate-50 dark:bg-slate-900 text-navy dark:text-white focus:ring-2 focus:ring-brandblue/30 focus:border-brandblue outline-none"
          />
          <button
            type="submit"
            disabled={loading}
            className="px-5 py-2.5 rounded-lg bg-brandblue hover:bg-navy text-white text-sm font-semibold shadow-sm disabled:opacity-50 transition-colors shrink-0"
          >
            {loading ? "Locating…" : "Locate Port"}
          </button>
        </div>

        <div className="flex items-center justify-between gap-4 flex-wrap">
          <label className="inline-flex items-center gap-2 text-xs text-slate-600 dark:text-slate-300 cursor-pointer select-none">
            <input
              type="checkbox"
              checked={includeTrunks}
              onChange={(e) => handleToggleTrunks(e.target.checked)}
              className="rounded border-slate-300 dark:border-slate-600 text-brandblue focus:ring-brandblue/40"
            />
            <span className="font-medium">Include trunk / uplink ports</span>
            <span className="text-[11px] text-slate-400">(hidden by default to jump straight to access edge ports)</span>
          </label>
          {searched && !loading && (
            <span className="text-xs text-slate-500 dark:text-slate-400">
              {hits.length} match{hits.length === 1 ? "" : "es"}
            </span>
          )}
        </div>

        {error && <p className="text-sm text-riskcrit">{error}</p>}
      </form>

      {/* Results */}
      {loading ? (
        <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 py-16">
          <NetworkLoader
            size="lg"
            label="Tracing switchport mapping…"
            sublabel="Correlating FDB/MAC tables, ARP, LLDP/CDP, and IPAM"
          />
        </div>
      ) : !searched ? (
        <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-12 text-center">
          <div className="text-4xl mb-3">🔌</div>
          <h3 className="text-base font-semibold text-navy dark:text-white">Locate any connected endpoint</h3>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-1 max-w-md mx-auto">
            Enter a partial or full MAC address, IP, hostname, or interface name above to see the exact switch,
            port mode, VLAN, link status, and LLDP neighbor.
          </p>
        </div>
      ) : hits.length === 0 ? (
        <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-12 text-center">
          <h3 className="text-base font-semibold text-navy dark:text-white">No switchport matches found</h3>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-1 max-w-md mx-auto">
            Try enabling <span className="font-medium">Include trunk / uplink ports</span>, using a shorter partial
            MAC/IP, or syncing MAC tables from the{" "}
            <Link to="/devices" className="text-brandblue hover:underline font-medium">
              Devices
            </Link>{" "}
            page.
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          {hits.map((hit, idx) => {
            const isUp = hit.interface_status === "up";
            const isDown = hit.interface_status === "down";
            const modeLabel = (hit.port_mode || (hit.is_trunk ? "trunk" : "access")).toUpperCase();
            return (
              <div
                key={`${hit.device_id}-${hit.mac_address}-${hit.interface_name}-${idx}`}
                className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-4 shadow-sm hover:border-brandblue/40 transition-colors"
              >
                <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4">
                  {/* Visual path: Switch -> Port -> Endpoint */}
                  <div className="flex flex-col sm:flex-row sm:items-center gap-3 min-w-0 flex-1">
                    {/* Switch */}
                    <div className="min-w-0 sm:w-52 shrink-0">
                      <div className="text-[10px] font-semibold uppercase tracking-wider text-slate-400">Switch</div>
                      <Link
                        to={`/devices/${hit.device_id}`}
                        className="text-sm font-bold text-navy dark:text-white hover:text-brandblue truncate block"
                      >
                        {hit.switch_hostname}
                      </Link>
                      <div className="text-xs text-slate-400 font-mono">
                        {hit.switch_ip}
                        {hit.switch_site ? ` · ${hit.switch_site}` : ""}
                      </div>
                    </div>

                    <span className="hidden sm:inline text-slate-300 dark:text-slate-600 text-lg shrink-0">→</span>

                    {/* Interface / VLAN / Mode */}
                    <div className="min-w-0 sm:w-56 shrink-0">
                      <div className="text-[10px] font-semibold uppercase tracking-wider text-slate-400">Interface</div>
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="text-sm font-mono font-semibold text-navy dark:text-white">
                          {hit.interface_name || (hit.if_index ? `ifIndex ${hit.if_index}` : "Unknown")}
                        </span>
                        <span
                          className={`text-[10px] font-bold px-1.5 py-0.5 rounded ${
                            hit.is_trunk
                              ? "bg-indigo-50 text-indigo-700 dark:bg-indigo-950/50 dark:text-indigo-300"
                              : "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300"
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
                      <div className="text-xs text-slate-400 mt-0.5">
                        {hit.vlan_id != null ? `VLAN ${hit.vlan_id}` : "VLAN unknown"}
                        {hit.trunk_vlans ? ` · tagged ${hit.trunk_vlans}` : ""}
                      </div>
                    </div>

                    <span className="hidden sm:inline text-slate-300 dark:text-slate-600 text-lg shrink-0">→</span>

                    {/* Endpoint */}
                    <div className="min-w-0 flex-1">
                      <div className="text-[10px] font-semibold uppercase tracking-wider text-slate-400">
                        Connected Endpoint
                      </div>
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="text-sm font-semibold text-navy dark:text-white font-mono">
                          {hit.ip_address || hit.mac_address}
                        </span>
                        {hit.endpoint_hostname && (
                          <span className="text-xs font-medium text-brandblue bg-blue-50 dark:bg-blue-950/40 px-1.5 py-0.5 rounded">
                            {hit.endpoint_hostname}
                          </span>
                        )}
                        {hit.mac_vendor && (
                          <span className="text-[11px] text-slate-500 dark:text-slate-400">{hit.mac_vendor}</span>
                        )}
                      </div>
                      <div className="text-xs text-slate-400 mt-0.5 flex items-center gap-2 flex-wrap">
                        <span className="font-mono">{hit.mac_address}</span>
                        {hit.endpoint_device_type && <span>· {hit.endpoint_device_type}</span>}
                        {hit.endpoint_os && <span>· {hit.endpoint_os}</span>}
                        {hit.neighbor_name && (
                          <span className="text-indigo-600 dark:text-indigo-300">
                            · LLDP: {hit.neighbor_name}
                            {hit.neighbor_port ? ` (${hit.neighbor_port})` : ""}
                          </span>
                        )}
                      </div>
                    </div>
                  </div>

                  {/* Right meta & Diagnostics */}
                  <div className="flex items-center gap-3 shrink-0 border-t lg:border-t-0 pt-2 lg:pt-0 border-slate-100 dark:border-slate-700">
                    <span className="text-[11px] text-slate-400">Seen {timeAgo(hit.last_seen_at)}</span>
                    <Link
                      to={`/devices/${hit.device_id}`}
                      className="text-xs font-semibold px-3 py-1.5 rounded-lg border border-emerald-200 dark:border-emerald-800 text-emerald-700 dark:text-emerald-300 hover:bg-emerald-50 dark:hover:bg-emerald-950/40 transition-colors"
                    >
                      Diagnostics
                    </Link>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
