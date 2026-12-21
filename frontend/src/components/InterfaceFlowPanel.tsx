import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { useFocusTrap } from "../hooks/useFocusTrap";
import { InterfaceFlowRecord } from "../lib/types";

const PROTOCOLS = ["TCP", "UDP", "ICMP", "ICMPv6", "GRE", "ESP", "OSPF"];
const WINDOWS = [
  { label: "5m", minutes: 5 },
  { label: "15m", minutes: 15 },
  { label: "1h", minutes: 60 },
  { label: "6h", minutes: 360 },
  { label: "24h", minutes: 1440 },
] as const;

function formatBytes(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(2)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

interface Props {
  deviceId: string;
  hostname: string;
  ifDescr: string;
  onClose: () => void;
}

export default function InterfaceFlowPanel({ deviceId, hostname, ifDescr, onClose }: Props) {
  const [minutes, setMinutes] = useState(15);
  const [protocol, setProtocol] = useState("");
  const [portInput, setPortInput] = useState("");
  const [port, setPort] = useState<number | undefined>();
  const [direction, setDirection] = useState<"all" | "inbound" | "outbound">("all");
  const [search, setSearch] = useState("");
  const [rows, setRows] = useState<InterfaceFlowRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const requestSeq = useRef(0);
  const containerRef = useRef<HTMLDivElement>(null);

  useFocusTrap(containerRef, true, onClose);

  const load = useCallback(
    async (silent = false) => {
      const seq = ++requestSeq.current;
      if (!silent) setLoading(true);
      try {
        const params: Record<string, string | number> = {
          if_descr: ifDescr,
          minutes,
          limit: 200,
          direction,
        };
        if (protocol) params.protocol = protocol;
        if (port !== undefined) params.port = port;
        const response = await api.get<InterfaceFlowRecord[]>(
          `/flows/devices/${deviceId}/interfaces/records`,
          { params },
        );
        if (seq !== requestSeq.current) return;
        setRows(response.data);
        setError(null);
      } catch (err: any) {
        if (seq !== requestSeq.current) return;
        setError(err?.response?.data?.detail || "Failed to load interface flow records.");
      } finally {
        if (seq === requestSeq.current) setLoading(false);
      }
    },
    [deviceId, direction, ifDescr, minutes, port, protocol],
  );

  useEffect(() => {
    setRows([]);
    load();
  }, [load]);

  useEffect(() => {
    if (!autoRefresh) return;
    const timer = window.setInterval(() => load(true), 5000);
    return () => window.clearInterval(timer);
  }, [autoRefresh, load]);

  const applyPort = () => {
    const value = portInput.trim() ? Number(portInput) : undefined;
    if (value !== undefined && (!Number.isInteger(value) || value < 1 || value > 65535)) {
      setError("Enter a port between 1 and 65535.");
      return;
    }
    setPort(value);
  };

  const filteredRows = rows.filter((flow) => {
    const query = search.trim().toLowerCase();
    return !query
      || `${flow.src_ip}:${flow.src_port ?? ""} ${flow.dst_ip}:${flow.dst_port ?? ""} ${flow.protocol} ${flow.exporter_ip}`
        .toLowerCase()
        .includes(query);
  });
  const totalPackets = filteredRows.reduce((total, flow) => total + flow.packets, 0);
  const totalBytes = filteredRows.reduce((total, flow) => total + flow.bytes, 0);

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        ref={containerRef}
        role="dialog"
        aria-modal="true"
        aria-label={`Live traffic flows for ${ifDescr}`}
        className="flex max-h-[92vh] w-full max-w-6xl flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xl dark:border-slate-700 dark:bg-slate-900"
      >
        <div className="flex items-start justify-between gap-4 border-b border-slate-200 px-5 py-4 dark:border-slate-700">
          <div className="min-w-0">
            <h2 className="truncate text-base font-bold text-navy dark:text-white">
              Live Packet Flows · {ifDescr} <span className="font-semibold text-slate-400">· {hostname}</span>
            </h2>
            <p className="mt-1 text-[11px] text-slate-500 dark:text-slate-400">
              NetFlow/IPFIX flow records and sampled sFlow packets, refreshed every 5 seconds. These are summaries, not packet payloads.
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-3">
            <label className="flex cursor-pointer items-center gap-1.5 text-[11px] text-slate-500 dark:text-slate-400">
              <input type="checkbox" checked={autoRefresh} onChange={(event) => setAutoRefresh(event.target.checked)} />
              Live refresh
            </label>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close"
              className="text-xl leading-none text-slate-400 hover:text-slate-700 dark:hover:text-white"
            >
              ×
            </button>
          </div>
        </div>

        <div className="flex flex-wrap items-end gap-3 border-b border-slate-200 px-5 py-3 dark:border-slate-700">
          <label className="flex flex-col gap-1 text-[10px] font-bold uppercase text-slate-400">
            Window
            <select
              value={minutes}
              onChange={(event) => setMinutes(Number(event.target.value))}
              className="rounded border border-slate-300 bg-white px-2 py-1 text-xs font-normal text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-200"
            >
              {WINDOWS.map((window) => (
                <option key={window.minutes} value={window.minutes}>{window.label}</option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1 text-[10px] font-bold uppercase text-slate-400">
            Protocol
            <select
              value={protocol}
              onChange={(event) => setProtocol(event.target.value)}
              className="rounded border border-slate-300 bg-white px-2 py-1 text-xs font-normal text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-200"
            >
              <option value="">All</option>
              {PROTOCOLS.map((item) => <option key={item} value={item}>{item}</option>)}
            </select>
          </label>
          <label className="flex flex-col gap-1 text-[10px] font-bold uppercase text-slate-400">
            Port
            <input
              type="number"
              min={1}
              max={65535}
              value={portInput}
              onChange={(event) => setPortInput(event.target.value)}
              placeholder="Any"
              className="w-24 rounded border border-slate-300 bg-white px-2 py-1 text-xs font-normal text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-200"
            />
          </label>
          <button type="button" onClick={applyPort} className="rounded bg-brandblue px-3 py-1.5 text-xs font-semibold text-white hover:bg-navy">
            Apply port
          </button>
          <label className="flex flex-col gap-1 text-[10px] font-bold uppercase text-slate-400">
            Direction
            <select
              value={direction}
              onChange={(event) => setDirection(event.target.value as typeof direction)}
              className="rounded border border-slate-300 bg-white px-2 py-1 text-xs font-normal text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-200"
            >
              <option value="all">Both directions</option>
              <option value="inbound">Inbound</option>
              <option value="outbound">Outbound</option>
            </select>
          </label>
          <input
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Filter IP, protocol, exporter…"
            className="min-w-48 flex-1 rounded border border-slate-300 bg-white px-2 py-1.5 text-xs text-slate-700 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-200"
          />
          <button
            type="button"
            onClick={() => load()}
            disabled={loading}
            className="rounded border border-slate-300 px-3 py-1.5 text-xs font-semibold text-slate-600 disabled:opacity-50 dark:border-slate-600 dark:text-slate-300"
          >
            {loading ? "Loading…" : "Refresh"}
          </button>
        </div>

        <div className="min-h-0 flex-1 overflow-auto p-5">
          {error && (
            <p role="alert" className="mb-3 rounded bg-red-50 px-3 py-2 text-xs text-red-700 dark:bg-red-950/40 dark:text-red-300">
              {error}
            </p>
          )}
          <p className="mb-3 text-xs text-slate-500 dark:text-slate-400">
            {filteredRows.length} records · {totalPackets.toLocaleString()} packets · {formatBytes(totalBytes)}
            {rows.length === 200 ? " · showing latest 200" : ""}
          </p>
          {filteredRows.length === 0 ? (
            <p className="rounded-lg border border-dashed border-slate-300 py-10 text-center text-sm text-slate-400 dark:border-slate-700">
              {loading
                ? "Loading flow records…"
                : "No flow records match this interface and filter. Configure NetFlow, IPFIX, or sFlow export with input/output interface indexes to see traffic."}
            </p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[850px] text-left text-xs text-slate-600 dark:text-slate-300">
                <thead className="sticky top-0 bg-slate-50 text-[10px] uppercase text-slate-400 dark:bg-slate-800">
                  <tr>
                    <th className="px-2 py-2">Received</th>
                    <th className="px-2 py-2">Direction</th>
                    <th className="px-2 py-2">Source</th>
                    <th className="px-2 py-2">Destination</th>
                    <th className="px-2 py-2">Protocol</th>
                    <th className="px-2 py-2 text-right">Packets</th>
                    <th className="px-2 py-2 text-right">Bytes</th>
                    <th className="px-2 py-2">Exporter</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredRows.map((flow) => (
                    <tr key={flow.id} className="border-t border-slate-100 dark:border-slate-800">
                      <td className="whitespace-nowrap px-2 py-2">{new Date(flow.received_at).toLocaleTimeString()}</td>
                      <td className="whitespace-nowrap px-2 py-2">{flow.direction}</td>
                      <td className="px-2 py-2 font-mono">{flow.src_ip}:{flow.src_port ?? "—"}</td>
                      <td className="px-2 py-2 font-mono">{flow.dst_ip}:{flow.dst_port ?? "—"}</td>
                      <td className="px-2 py-2">
                        {flow.protocol}{flow.sampling_rate > 1 ? ` · sampled 1:${flow.sampling_rate}` : ""}
                      </td>
                      <td className="px-2 py-2 text-right tabular-nums">{flow.packets.toLocaleString()}</td>
                      <td className="px-2 py-2 text-right tabular-nums">{formatBytes(flow.bytes)}</td>
                      <td className="px-2 py-2 font-mono">{flow.exporter_ip}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
