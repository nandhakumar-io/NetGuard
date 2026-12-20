import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../lib/api";
import { useAuth } from "../lib/auth";
import {
  CaptureFiltersResponse,
  CaptureStatus,
  PacketCaptureDetail,
  PacketCaptureMeta,
} from "../lib/types";

export interface PacketCaptureTarget {
  label: string;
  deviceId: string;
  deviceHostname: string;
  peerDeviceId?: string;
  peerHostname?: string;
  interfaceName?: string;
  peerInterface?: string;
  sourceIp?: string | null;
  targetIp?: string | null;
  subnet?: string | null;
  vlan?: string | null;
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function CopyButton({ value, label = "Copy" }: { value: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  const handleCopy = () => {
    navigator.clipboard?.writeText(value).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    }).catch(() => {});
  };
  return (
    <button
      type="button"
      onClick={handleCopy}
      className="text-[10px] font-bold uppercase tracking-wide px-2 py-0.5 rounded border border-slate-300 dark:border-slate-600 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-700 shrink-0"
    >
      {copied ? "Copied" : label}
    </button>
  );
}

const CAN_CAPTURE_ROLES = new Set(["network_admin", "network_engineer", "noc_engineer"]);
const CAN_DELETE_ROLES = new Set(["network_admin", "network_engineer"]);

export default function PacketCapturePanel({
  target,
  onClose,
}: {
  target: PacketCaptureTarget;
  onClose: () => void;
}) {
  const { user } = useAuth();
  const canCapture = !!user && CAN_CAPTURE_ROLES.has(user.role);
  const canDelete = !!user && CAN_DELETE_ROLES.has(user.role);

  const [status, setStatus] = useState<CaptureStatus | null>(null);
  const [filters, setFilters] = useState<CaptureFiltersResponse | null>(null);
  const [captures, setCaptures] = useState<PacketCaptureMeta[]>([]);
  const [activeCapture, setActiveCapture] = useState<PacketCaptureDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [durationSeconds, setDurationSeconds] = useState(10);
  const [packetCount, setPacketCount] = useState(200);
  const [protoFilter, setProtoFilter] = useState("");
  const [packetSearch, setPacketSearch] = useState("");
  const fileInputRef = useRef<HTMLInputElement>(null);

  const loadAll = async () => {
    setLoading(true);
    setError(null);
    try {
      const filterParams: Record<string, string | number> = {
        device_id: target.deviceId,
        packet_count: packetCount,
      };
      if (target.peerDeviceId) filterParams.peer_device_id = target.peerDeviceId;
      if (target.interfaceName) filterParams.interface_name = target.interfaceName;
      if (target.peerInterface) filterParams.peer_interface = target.peerInterface;
      if (target.sourceIp) filterParams.source_ip = target.sourceIp;
      if (target.targetIp) filterParams.target_ip = target.targetIp;
      if (target.subnet) filterParams.subnet = target.subnet;
      if (target.vlan) filterParams.vlan = target.vlan;

      const listParams: Record<string, string> = { device_id: target.deviceId };
      if (target.peerDeviceId) listParams.peer_device_id = target.peerDeviceId;
      if (target.interfaceName && !target.peerDeviceId) listParams.interface_name = target.interfaceName;

      const [statusRes, filtersRes, listRes] = await Promise.all([
        api.get<CaptureStatus>("/captures/status"),
        api.get<CaptureFiltersResponse>("/captures/filters", { params: filterParams }),
        api.get<PacketCaptureMeta[]>("/captures", { params: listParams }),
      ]);
      setStatus(statusRes.data);
      setFilters(filtersRes.data);
      setCaptures(listRes.data);
      if (listRes.data.length > 0 && !activeCapture) {
        const detail = await api.get<PacketCaptureDetail>(`/captures/${listRes.data[0].id}`);
        setActiveCapture(detail.data);
      }
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Failed to load packet capture context.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    setActiveCapture(null);
    loadAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [target.deviceId, target.peerDeviceId, target.interfaceName, target.peerInterface]);

  const openCaptureDetail = async (captureId: string) => {
    setError(null);
    try {
      const res = await api.get<PacketCaptureDetail>(`/captures/${captureId}`);
      setActiveCapture(res.data);
      setProtoFilter("");
      setPacketSearch("");
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Failed to load capture details.");
    }
  };

  const handleStartCapture = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await api.post<PacketCaptureDetail>("/captures/start", {
        device_id: target.deviceId,
        peer_device_id: target.peerDeviceId || null,
        interface_name: target.interfaceName || null,
        peer_interface: target.peerInterface || null,
        vlan: target.vlan || null,
        subnet: target.subnet || null,
        duration_seconds: durationSeconds,
        packet_count: packetCount,
      });
      setActiveCapture(res.data);
      setCaptures((prev) => [res.data, ...prev.filter((c) => c.id !== res.data.id)]);
      setNotice(`Captured ${res.data.packet_count} packet(s) to ${res.data.wireshark_path}.`);
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Failed to start packet capture.");
    } finally {
      setBusy(false);
    }
  };

  const handleUpload = async (file: File) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const form = new FormData();
      form.append("file", file);
      form.append("device_id", target.deviceId);
      if (target.peerDeviceId) form.append("peer_device_id", target.peerDeviceId);
      if (target.interfaceName) form.append("interface_name", target.interfaceName);
      if (target.peerInterface) form.append("peer_interface", target.peerInterface);

      const res = await api.post<PacketCaptureDetail>("/captures/upload", form, {
        headers: { "Content-Type": "multipart/form-data" },
      });
      setActiveCapture(res.data);
      setCaptures((prev) => [res.data, ...prev.filter((c) => c.id !== res.data.id)]);
      setNotice(`Uploaded ${res.data.packet_count} packet(s) — open ${res.data.wireshark_path} in Wireshark.`);
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Failed to upload PCAP file.");
    } finally {
      setBusy(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  const handleDownload = async (cap: PacketCaptureMeta) => {
    try {
      const res = await api.get(`/captures/${cap.id}/download`, { responseType: "blob" });
      const url = URL.createObjectURL(res.data);
      const a = document.createElement("a");
      a.href = url;
      a.download = cap.stored_filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch {
      setError("Failed to download capture file.");
    }
  };

  const handleDelete = async (cap: PacketCaptureMeta) => {
    setError(null);
    try {
      await api.delete(`/captures/${cap.id}`);
      const remaining = captures.filter((c) => c.id !== cap.id);
      setCaptures(remaining);
      if (activeCapture?.id === cap.id) {
        if (remaining.length > 0) {
          openCaptureDetail(remaining[0].id);
        } else {
          setActiveCapture(null);
        }
      }
      setNotice(`Deleted ${cap.stored_filename}.`);
    } catch (err: any) {
      setError(err?.response?.data?.detail || "Failed to delete capture.");
    }
  };

  const filteredPackets = useMemo(() => {
    const rows = activeCapture?.summary.packets || [];
    const pq = protoFilter.trim().toLowerCase();
    const sq = packetSearch.trim().toLowerCase();
    return rows.filter((p) => {
      if (pq && p.protocol.toLowerCase() !== pq) return false;
      if (sq) {
        const hay = `${p.src} ${p.dst} ${p.protocol} ${p.info}`.toLowerCase();
        if (!hay.includes(sq)) return false;
      }
      return true;
    });
  }, [activeCapture, protoFilter, packetSearch]);

  const maxProtoCount = Math.max(
    1,
    ...(activeCapture?.summary.protocol_counts.map((x) => x.count) || [1])
  );

  return (
    <div
      className="fixed inset-0 z-50 bg-black/50 backdrop-blur-sm flex items-center justify-center p-4"
      onClick={onClose}
    >
      <div
        className="w-full max-w-5xl max-h-[90vh] bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded-2xl shadow-2xl flex flex-col overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="px-5 py-3.5 border-b border-slate-200 dark:border-slate-700 flex items-center justify-between gap-3 bg-slate-50 dark:bg-slate-800/70">
          <div className="min-w-0">
            <h3 className="text-base font-bold text-navy dark:text-white truncate">
              Packet Analysis — {target.label}
            </h3>
            <p className="text-[11px] text-slate-500 dark:text-slate-400 font-mono truncate">
              {target.deviceHostname}
              {target.interfaceName ? ` (${target.interfaceName})` : ""}
              {target.peerHostname ? ` ↔ ${target.peerHostname}${target.peerInterface ? ` (${target.peerInterface})` : ""}` : ""}
            </p>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {status && (
              <span
                className={`text-[10px] font-bold uppercase tracking-wide px-2 py-1 rounded-full border ${
                  status.reachable
                    ? "bg-emerald-50 text-emerald-700 border-emerald-200 dark:bg-emerald-950/40 dark:text-emerald-300 dark:border-emerald-800"
                    : "bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/40 dark:text-amber-300 dark:border-amber-800"
                }`}
              >
                {status.reachable ? "● Wireshark Online" : "○ Wireshark Offline"}
              </span>
            )}
            {status?.wireshark_url && (
              <a
                href={status.wireshark_url}
                target="_blank"
                rel="noopener noreferrer"
                className="text-xs font-bold text-white bg-brandblue hover:bg-navy px-3 py-1.5 rounded-full transition-colors"
              >
                Open Wireshark ↗
              </a>
            )}
            <button
              type="button"
              onClick={onClose}
              className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 text-lg leading-none px-1"
              aria-label="Close packet analyzer"
            >
              ✕
            </button>
          </div>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-5 flex flex-col gap-4">
          {status && !status.reachable && status.hint && (
            <div className="flex items-center justify-between gap-3 bg-amber-50 dark:bg-amber-950/30 border border-amber-200 dark:border-amber-800 rounded-xl px-3.5 py-2.5 text-xs text-amber-800 dark:text-amber-200">
              <span>{status.hint}</span>
              <CopyButton value="docker compose --profile capture up -d wireshark" label="Copy command" />
            </div>
          )}

          {error && (
            <p className="text-xs font-semibold text-red-700 dark:text-red-300 bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 rounded-lg px-3 py-2">
              {error}
            </p>
          )}
          {notice && (
            <p className="text-xs font-medium text-blue-700 dark:text-blue-300 bg-blue-50 dark:bg-blue-950/40 border border-blue-200 dark:border-blue-800 rounded-lg px-3 py-2">
              {notice}
            </p>
          )}

          {loading ? (
            <p className="text-xs text-slate-400 py-8 text-center">Loading capture filters and saved traces…</p>
          ) : (
            <>
              {/* Filters & Actions */}
              {filters && (
                <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                  <div className="border border-slate-200 dark:border-slate-700 rounded-xl p-3 bg-slate-50/70 dark:bg-slate-800/40 flex flex-col gap-2">
                    <div className="flex items-center justify-between">
                      <span className="text-[10px] font-bold uppercase tracking-wide text-slate-500">Wireshark Display Filter</span>
                      <CopyButton value={filters.display_filter} />
                    </div>
                    <code className="text-[11px] font-mono bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded px-2 py-1 break-all">
                      {filters.display_filter}
                    </code>
                    <div className="flex items-center justify-between mt-1">
                      <span className="text-[10px] font-bold uppercase tracking-wide text-slate-500">Device CLI Capture Command</span>
                      <CopyButton value={filters.vendor_command} />
                    </div>
                    <pre className="text-[10px] font-mono bg-slate-900 text-emerald-300 rounded px-2.5 py-2 overflow-x-auto whitespace-pre-wrap break-all">
                      {filters.vendor_command}
                    </pre>
                  </div>

                  <div className="border border-slate-200 dark:border-slate-700 rounded-xl p-3 bg-slate-50/70 dark:bg-slate-800/40 flex flex-col gap-2.5">
                    <span className="text-[10px] font-bold uppercase tracking-wide text-slate-500">Capture or Import Trace (.pcap / .pcapng)</span>
                    <div className="flex items-center gap-2 flex-wrap text-xs">
                      <label className="flex items-center gap-1 text-slate-500">
                        Duration (s)
                        <input
                          type="number"
                          min={1}
                          max={filters.max_duration_seconds}
                          value={durationSeconds}
                          onChange={(e) => setDurationSeconds(Number(e.target.value) || 10)}
                          className="w-16 border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded px-1.5 py-0.5 text-xs"
                        />
                      </label>
                      <label className="flex items-center gap-1 text-slate-500">
                        Packets
                        <input
                          type="number"
                          min={1}
                          max={5000}
                          value={packetCount}
                          onChange={(e) => setPacketCount(Number(e.target.value) || 200)}
                          className="w-20 border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded px-1.5 py-0.5 text-xs"
                        />
                      </label>
                    </div>
                    <div className="flex items-center gap-2 flex-wrap">
                      {canCapture && filters.gns3_capturable && (
                        <button
                          type="button"
                          onClick={handleStartCapture}
                          disabled={busy}
                          className="text-xs font-bold text-white bg-emerald-600 hover:bg-emerald-700 disabled:opacity-50 px-3 py-1.5 rounded-lg"
                        >
                          {busy ? "Capturing…" : "Capture GNS3 Link"}
                        </button>
                      )}
                      {canCapture && (
                        <>
                          <input
                            ref={fileInputRef}
                            type="file"
                            accept=".pcap,.pcapng,.cap"
                            className="hidden"
                            onChange={(e) => {
                              const file = e.target.files?.[0];
                              if (file) handleUpload(file);
                            }}
                          />
                          <button
                            type="button"
                            onClick={() => fileInputRef.current?.click()}
                            disabled={busy}
                            className="text-xs font-bold text-white bg-brandblue hover:bg-navy disabled:opacity-50 px-3 py-1.5 rounded-lg"
                          >
                            {busy ? "Working…" : "Upload .pcap / .pcapng"}
                          </button>
                        </>
                      )}
                    </div>
                    <p className="text-[11px] text-slate-500 dark:text-slate-400">
                      {filters.gns3_capturable
                        ? "This link is GNS3-backed — capture streams directly into the shared Wireshark /captures volume."
                        : "For physical devices, run the CLI command on the left (or capture a SPAN port) and upload the PCAP here. Uploaded files are instantly mounted inside Wireshark at /captures/."}
                    </p>
                    <div className="flex items-center justify-between mt-auto">
                      <span className="text-[10px] font-bold uppercase tracking-wide text-slate-500">SPAN / Mirror tshark</span>
                      <CopyButton value={filters.span_command} />
                    </div>
                    <code className="text-[10px] font-mono bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-700 rounded px-2 py-1 break-all">
                      {filters.span_command}
                    </code>
                  </div>
                </div>
              )}

              {/* Saved captures list */}
              <div>
                <h4 className="text-[11px] font-bold uppercase tracking-wide text-slate-500 mb-1.5">
                  Saved Captures ({captures.length})
                </h4>
                {captures.length === 0 ? (
                  <p className="text-xs text-slate-400 italic border border-dashed border-slate-200 dark:border-slate-700 rounded-xl px-4 py-4 text-center">
                    No captures saved for this link/interface yet. Upload a .pcap/.pcapng file or start a GNS3 capture above.
                  </p>
                ) : (
                  <div className="flex flex-wrap gap-2">
                    {captures.map((cap) => (
                      <div
                        key={cap.id}
                        onClick={() => openCaptureDetail(cap.id)}
                        className={`cursor-pointer border rounded-lg px-3 py-2 text-xs flex items-center gap-2 transition-colors ${
                          activeCapture?.id === cap.id
                            ? "border-brandblue bg-blue-50 dark:bg-blue-950/30"
                            : "border-slate-200 dark:border-slate-700 hover:border-blue-300"
                        }`}
                      >
                        <div className="min-w-0">
                          <p className="font-mono font-semibold text-slate-800 dark:text-slate-100 truncate max-w-[240px]">
                            {cap.stored_filename}
                          </p>
                          <p className="text-[10px] text-slate-400">
                            {cap.packet_count} pkts · {formatBytes(cap.size_bytes)} · {cap.source}
                          </p>
                        </div>
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleDownload(cap);
                          }}
                          className="text-[10px] font-bold text-brandblue hover:underline"
                        >
                          DL
                        </button>
                        {canDelete && (
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              handleDelete(cap);
                            }}
                            className="text-[10px] text-slate-400 hover:text-red-500"
                            title="Delete capture"
                          >
                            ✕
                          </button>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>

              {/* Active capture inline packet inspector */}
              {activeCapture && (
                <div className="border border-slate-200 dark:border-slate-700 rounded-xl overflow-hidden flex flex-col">
                  <div className="px-4 py-2.5 bg-slate-50 dark:bg-slate-800/70 border-b border-slate-200 dark:border-slate-700 flex items-center justify-between gap-3 flex-wrap">
                    <div className="text-xs">
                      <span className="font-bold text-navy dark:text-white font-mono">{activeCapture.wireshark_path}</span>
                      <span className="text-slate-400 ml-2">
                        {activeCapture.summary.packet_count} packets · {formatBytes(activeCapture.summary.byte_count)} ·{" "}
                        {activeCapture.summary.duration_seconds}s
                      </span>
                    </div>
                    <div className="flex items-center gap-2">
                      <CopyButton value={activeCapture.wireshark_path} label="Copy Wireshark path" />
                      <button
                        type="button"
                        onClick={() => handleDownload(activeCapture)}
                        className="text-[10px] font-bold uppercase tracking-wide px-2 py-0.5 rounded border border-brandblue text-brandblue hover:bg-blue-50 dark:hover:bg-blue-950/40"
                      >
                        Download PCAP
                      </button>
                    </div>
                  </div>

                  {/* Protocol & Top Talkers */}
                  <div className="p-3 grid grid-cols-1 md:grid-cols-2 gap-3 border-b border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-900">
                    <div>
                      <p className="text-[10px] font-bold uppercase text-slate-400 mb-1.5">Protocols</p>
                      <div className="space-y-1">
                        {activeCapture.summary.protocol_counts.slice(0, 6).map((p) => (
                          <button
                            type="button"
                            key={p.protocol}
                            onClick={() => setProtoFilter(protoFilter === p.protocol ? "" : p.protocol)}
                            className={`w-full flex items-center gap-2 text-[11px] rounded px-1 py-0.5 ${
                              protoFilter === p.protocol ? "bg-blue-50 dark:bg-blue-950/40" : "hover:bg-slate-50 dark:hover:bg-slate-800"
                            }`}
                          >
                            <span className="w-20 text-left font-mono font-semibold truncate">{p.protocol}</span>
                            <div className="flex-1 h-2 rounded-full bg-slate-100 dark:bg-slate-800 overflow-hidden">
                              <div
                                className="h-full bg-brandblue"
                                style={{ width: `${(p.count / maxProtoCount) * 100}%` }}
                              />
                            </div>
                            <span className="w-10 text-right font-mono text-slate-500">{p.count}</span>
                          </button>
                        ))}
                      </div>
                    </div>
                    <div>
                      <p className="text-[10px] font-bold uppercase text-slate-400 mb-1.5">Top Talkers</p>
                      <div className="flex flex-wrap gap-1.5">
                        {activeCapture.summary.top_talkers.slice(0, 8).map((t) => (
                          <button
                            type="button"
                            key={t.address}
                            onClick={() => setPacketSearch(packetSearch === t.address ? "" : t.address)}
                            className="text-[10px] font-mono bg-slate-100 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded px-2 py-0.5 hover:border-brandblue"
                          >
                            {t.address} ({t.packets})
                          </button>
                        ))}
                      </div>
                      {Object.keys(activeCapture.summary.tcp_flag_counts).length > 0 && (
                        <div className="mt-2.5 flex flex-wrap gap-1.5">
                          <span className="text-[10px] font-bold uppercase text-slate-400 self-center mr-1">TCP flags:</span>
                          {Object.entries(activeCapture.summary.tcp_flag_counts).map(([flag, count]) => (
                            <span
                              key={flag}
                              className={`text-[10px] font-mono px-1.5 py-0.5 rounded ${
                                flag === "RST" ? "bg-red-100 text-red-700 dark:bg-red-950/40 dark:text-red-300" : "bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300"
                              }`}
                            >
                              {flag}:{count}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>

                  {/* Packet Table Filter */}
                  <div className="px-3 py-2 bg-slate-50 dark:bg-slate-800/40 border-b border-slate-200 dark:border-slate-700 flex items-center gap-2">
                    <input
                      value={packetSearch}
                      onChange={(e) => setPacketSearch(e.target.value)}
                      placeholder="Filter packets (IP, MAC, protocol, info)…"
                      className="flex-1 text-xs border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded px-2.5 py-1 outline-none focus:ring-2 focus:ring-brandblue"
                    />
                    {(protoFilter || packetSearch) && (
                      <button
                        type="button"
                        onClick={() => {
                          setProtoFilter("");
                          setPacketSearch("");
                        }}
                        className="text-[11px] text-slate-500 hover:text-slate-800 dark:hover:text-slate-200"
                      >
                        Clear filters
                      </button>
                    )}
                    <span className="text-[10px] text-slate-400 font-mono shrink-0">
                      Showing {filteredPackets.length} of {activeCapture.summary.packets.length}
                    </span>
                  </div>

                  {/* Packet Table */}
                  <div className="max-h-72 overflow-auto">
                    <table className="w-full text-[11px] font-mono">
                      <thead className="sticky top-0 bg-slate-100 dark:bg-slate-800 text-slate-500 text-left">
                        <tr>
                          <th className="px-2.5 py-1.5 w-10">#</th>
                          <th className="px-2.5 py-1.5 w-20">Time</th>
                          <th className="px-2.5 py-1.5">Source</th>
                          <th className="px-2.5 py-1.5">Destination</th>
                          <th className="px-2.5 py-1.5 w-20">Proto</th>
                          <th className="px-2.5 py-1.5 w-14 text-right">Len</th>
                          <th className="px-2.5 py-1.5">Info</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100 dark:divide-slate-800">
                        {filteredPackets.length === 0 ? (
                          <tr>
                            <td colSpan={7} className="px-4 py-6 text-center text-slate-400 font-sans italic">
                              No packets match the current filter.
                            </td>
                          </tr>
                        ) : (
                          filteredPackets.map((pkt) => (
                            <tr key={pkt.index} className="hover:bg-slate-50 dark:hover:bg-slate-800/50">
                              <td className="px-2.5 py-1 text-slate-400">{pkt.index}</td>
                              <td className="px-2.5 py-1 text-slate-500">{pkt.relative_seconds.toFixed(4)}s</td>
                              <td className="px-2.5 py-1 text-slate-700 dark:text-slate-200">{pkt.src}</td>
                              <td className="px-2.5 py-1 text-slate-700 dark:text-slate-200">{pkt.dst}</td>
                              <td className="px-2.5 py-1 font-bold text-brandblue">{pkt.protocol}</td>
                              <td className="px-2.5 py-1 text-right text-slate-500">{pkt.length}</td>
                              <td className="px-2.5 py-1 text-slate-600 dark:text-slate-300">
                                {pkt.vlan != null ? `[VLAN ${pkt.vlan}] ` : ""}
                                {pkt.info}
                              </td>
                            </tr>
                          ))
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
