import { useEffect, useMemo, useState } from "react";
import { api } from "../lib/api";
import { useAuth } from "../lib/auth";
import { useConfirm } from "../lib/confirm";
import { useToast } from "../lib/toast";
import { ConflictReport, FreeIPResult, IPReservation, StaleReservation, Subnet, SubnetAddressEntry, SubnetFingerprintResult, SubnetScanResult } from "../lib/types";
import { EmptyState, LoadingRows } from "../components/EmptyState";
import ExcelImportModal from "../components/ExcelImportModal";

const emptySubnetForm = {
  cidr: "",
  name: "",
  vlan_id: "",
  site: "",
  description: "",
  tags: "",
};

const emptyReservationForm = {
  ip_address: "",
  state: "reserved" as IPReservation["state"],
  note: "",
};

const stateStyle: Record<string, string> = {
  free: "bg-slate-100 text-slate-500 dark:bg-white/5 dark:text-slate-400",
  assigned: "bg-brandblue/10 text-brandblue",
  interface: "bg-cyan-100 text-cyan-700 dark:bg-cyan-950/60 dark:text-cyan-300",
  reserved: "bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300",
  gateway: "bg-purple-100 text-purple-700 dark:bg-purple-950/60 dark:text-purple-300",
  broadcast: "bg-slate-200 text-slate-600 dark:bg-white/10 dark:text-slate-300",
  network: "bg-slate-200 text-slate-600 dark:bg-white/10 dark:text-slate-300",
  // Found by a live nmap sweep, not by inventory/config -- an unmanaged
  // host (PC, printer, phone, IoT device) that none of the other
  // signals could have seen. Distinct emerald so it visually reads as
  // "confirmed live", not just another inference tier.
  scanned: "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300",
};

function utilizationColor(pct: number): string {
  if (pct >= 90) return "bg-riskcrit";
  if (pct >= 75) return "bg-riskmed";
  return "bg-risklow";
}

function UtilizationBar({ pct }: { pct: number }) {
  return (
    <div className="flex items-center gap-2 w-40">
      <div className="flex-1 h-2 rounded-full bg-slate-100 dark:bg-white/10 overflow-hidden">
        <div className={`h-full rounded-full ${utilizationColor(pct)}`} style={{ width: `${Math.min(pct, 100)}%` }} />
      </div>
      <span className="text-xs font-semibold text-slate-500 dark:text-slate-400 w-10 text-right">{pct}%</span>
    </div>
  );
}

export default function IPAMPage() {
  const { user } = useAuth();
  const confirm = useConfirm();
  const toast = useToast();
  // Subnets/reservations carry no tenant ownership (see backend
  // app.api.ipam module docstring) -- viewing or managing IP address
  // space is MSP-staff-only, not just role-gated, so a tenant-scoped
  // Network Admin/Engineer doesn't end up seeing another tenant's
  // subnets.
  const canView = !!user?.is_msp_staff;
  const canManage = canView && (user?.role === "network_admin" || user?.role === "network_engineer");

  const [subnets, setSubnets] = useState<Subnet[]>([]);
  const [showExcelImport, setShowExcelImport] = useState(false);
  const [subnetsLoading, setSubnetsLoading] = useState(true);
  const [subnetsError, setSubnetsError] = useState<string | null>(null);

  const [conflicts, setConflicts] = useState<ConflictReport>({ conflicts: [] });
  const [conflictsLoading, setConflictsLoading] = useState(true);
  const [conflictsError, setConflictsError] = useState<string | null>(null);

  const [staleReservations, setStaleReservations] = useState<StaleReservation[]>([]);
  const [staleLoading, setStaleLoading] = useState(true);
  const [staleError, setStaleError] = useState<string | null>(null);
  const [showStale, setShowStale] = useState(false);

  const [siteFilter, setSiteFilter] = useState("");
  const [search, setSearch] = useState("");

  const [showForm, setShowForm] = useState(false);
  const [form, setForm] = useState(emptySubnetForm);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const [detailSubnet, setDetailSubnet] = useState<Subnet | null>(null);

  const loadSubnets = () => {
    setSubnetsLoading(true);
    setSubnetsError(null);
    api.get<Subnet[]>("/ipam", { params: siteFilter ? { site: siteFilter } : {} })
      .then((res) => setSubnets(res.data))
      .catch((err) => setSubnetsError(err?.response?.data?.detail || "Failed to load subnet inventory."))
      .finally(() => setSubnetsLoading(false));
  };

  const loadConflicts = () => {
    setConflictsLoading(true);
    setConflictsError(null);
    api.get<ConflictReport>("/ipam/conflicts")
      .then((res) => setConflicts(res.data))
      .catch((err) => setConflictsError(err?.response?.data?.detail || "Failed to load conflict report."))
      .finally(() => setConflictsLoading(false));
  };

  const loadStaleReservations = () => {
    setStaleLoading(true);
    setStaleError(null);
    api.get<StaleReservation[]>("/ipam/reservations/stale")
      .then((res) => setStaleReservations(res.data))
      .catch((err) => setStaleError(err?.response?.data?.detail || "Failed to load stale reservations."))
      .finally(() => setStaleLoading(false));
  };

  const load = () => {
    loadSubnets();
    loadConflicts();
    loadStaleReservations();
  };

  useEffect(() => {
    if (!canView) {
      setSubnetsLoading(false);
      return;
    }
    loadSubnets();
  }, [siteFilter, canView]);

  useEffect(() => {
    if (!canView) {
      setConflictsLoading(false);
      setStaleLoading(false);
      return;
    }
    loadConflicts();
    loadStaleReservations();
  }, [canView]);

  const sites = useMemo(() => Array.from(new Set(subnets.map((s) => s.site).filter(Boolean))) as string[], [subnets]);

  const filteredSubnets = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return subnets;
    return subnets.filter(
      (s) =>
        s.cidr.toLowerCase().includes(q) ||
        (s.name ?? "").toLowerCase().includes(q) ||
        (s.site ?? "").toLowerCase().includes(q) ||
        String(s.vlan_id ?? "").includes(q)
    );
  }, [subnets, search]);

  const openNew = () => {
    setForm(emptySubnetForm);
    setSaveError(null);
    setShowForm(true);
  };

  const submitSubnet = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setSaveError(null);
    try {
      await api.post("/ipam", {
        cidr: form.cidr,
        name: form.name || null,
        vlan_id: form.vlan_id ? Number(form.vlan_id) : null,
        site: form.site || null,
        description: form.description || null,
        tags: form.tags
          .split(",")
          .map((t) => t.trim())
          .filter(Boolean),
      });
      setShowForm(false);
      toast.success(`Subnet ${form.cidr} created.`);
      load();
    } catch (err: any) {
      setSaveError(err?.response?.data?.detail ?? "Failed to create subnet.");
    } finally {
      setSaving(false);
    }
  };

  const deleteSubnet = async (subnet: Subnet) => {
    if (
      !(await confirm(`Delete subnet ${subnet.cidr}? Any reservations in it are removed too. Devices are untouched.`, {
        confirmLabel: "Delete subnet",
      }))
    )
      return;
    try {
      await api.delete(`/ipam/${subnet.id}`);
      toast.success(`Subnet ${subnet.cidr} deleted.`);
      if (detailSubnet?.id === subnet.id) setDetailSubnet(null);
      load();
    } catch {
      toast.error("Failed to delete subnet.");
    }
  };

  if (!canView) {
    return (
      <div className="p-6">
        <div className="bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-xl p-8 text-center text-slate-500 dark:text-slate-400">
          IP address management is only available to MSP staff.
        </div>
      </div>
    );
  }

  return (
    <div className="p-6 space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-slate-900 dark:text-white">IPAM</h1>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-1">
            Subnet inventory, utilization, and free-address lookup — no more spreadsheet-of-record.
          </p>
        </div>
        {canManage && (
          <div className="flex items-center gap-2">
            <button
              onClick={() => setShowExcelImport(true)}
              className="px-3.5 py-2 bg-white dark:bg-slate-800 border border-emerald-500/50 text-emerald-700 dark:text-emerald-300 rounded-lg text-sm font-semibold hover:bg-emerald-50 dark:hover:bg-emerald-950/30 shadow-sm transition-colors"
            >
              ⭱ Import Excel
            </button>
            <button
              onClick={openNew}
              className="px-4 py-2 bg-brandblue text-white rounded-lg text-sm font-semibold hover:bg-navy shadow-sm transition-colors"
            >
              + Add subnet
            </button>
          </div>
        )}
        {showExcelImport && (
          <ExcelImportModal
            title="Import IPAM Subnets & Reservations"
            description="Download the .xlsx template (Subnets + optional Reservations sheet) to bulk-load IP space."
            templatePath="/ipam/import/template.xlsx"
            templateFilename="netguard_ipam_template.xlsx"
            uploadPath="/ipam/import/excel"
            onClose={() => setShowExcelImport(false)}
            onImported={load}
          />
        )}
      </div>

      {/* IPAM Summary KPIs */}
      {(() => {
        const totalSubnets = subnets.length;
        const totalCapacity = subnets.reduce((acc, s) => acc + (s.usable_addresses ?? 0), 0);
        const totalUsed = subnets.reduce((acc, s) => acc + (s.used_count ?? 0), 0);
        const overallPct = totalCapacity > 0 ? Math.round((totalUsed / totalCapacity) * 100) : 0;
        const conflictCount = conflicts.conflicts.length;
        const staleCount = staleReservations.length;
        return (
          <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
            <div className="rounded-xl bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 p-4 shadow-sm">
              <div className="text-[10px] font-bold uppercase tracking-wider text-slate-400">Subnets</div>
              <div className="text-2xl font-black tabular-nums text-navy dark:text-white mt-1">{totalSubnets}</div>
              <div className="text-[11px] text-slate-400 mt-0.5">{sites.length} site{sites.length === 1 ? "" : "s"}</div>
            </div>
            <div className="rounded-xl bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 p-4 shadow-sm">
              <div className="text-[10px] font-bold uppercase tracking-wider text-slate-400">Allocated / Capacity</div>
              <div className="text-2xl font-black tabular-nums text-navy dark:text-white mt-1">
                {totalUsed.toLocaleString()}
                <span className="text-sm font-semibold text-slate-400"> / {totalCapacity.toLocaleString()}</span>
              </div>
              <div className="text-[11px] text-slate-400 mt-0.5">usable host IPs</div>
            </div>
            <div className="rounded-xl bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 p-4 shadow-sm">
              <div className="text-[10px] font-bold uppercase tracking-wider text-slate-400">Utilization</div>
              <div className={`text-2xl font-black tabular-nums mt-1 ${overallPct >= 90 ? "text-riskcrit" : overallPct >= 75 ? "text-riskmed" : "text-risklow"}`}>
                {overallPct}%
              </div>
              <div className="h-1.5 w-full rounded-full bg-slate-100 dark:bg-slate-700 mt-1.5 overflow-hidden">
                <div className={`h-full rounded-full ${utilizationColor(overallPct)}`} style={{ width: `${Math.min(100, overallPct)}%` }} />
              </div>
            </div>
            <div className="rounded-xl bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 p-4 shadow-sm">
              <div className="text-[10px] font-bold uppercase tracking-wider text-slate-400">IP Conflicts</div>
              <div className={`text-2xl font-black tabular-nums mt-1 ${conflictCount > 0 ? "text-riskcrit" : "text-risklow"}`}>
                {conflictCount}
              </div>
              <div className="text-[11px] text-slate-400 mt-0.5">duplicate assignments</div>
            </div>
            <div className="rounded-xl bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 p-4 shadow-sm">
              <div className="text-[10px] font-bold uppercase tracking-wider text-slate-400">Stale Reservations</div>
              <div className={`text-2xl font-black tabular-nums mt-1 ${staleCount > 0 ? "text-riskmed" : "text-navy dark:text-white"}`}>
                {staleCount}
              </div>
              <div className="text-[11px] text-slate-400 mt-0.5">candidates to reclaim</div>
            </div>
          </div>
        );
      })()}

      {conflictsError && (
        <div className="rounded-xl border border-riskcrit/30 bg-riskcrit/5 p-4 flex items-center justify-between">
          <p className="text-sm font-semibold text-riskcrit">{conflictsError}</p>
          <button onClick={loadConflicts} className="px-3 py-1 bg-white dark:bg-slate-800 border border-riskcrit/30 text-riskcrit rounded-md text-xs font-semibold hover:bg-riskcrit hover:text-white transition-colors">
            Retry
          </button>
        </div>
      )}

      {!conflictsError && conflicts.conflicts.length > 0 && (
        <div className="rounded-xl border border-riskcrit/30 bg-riskcrit/5 dark:bg-riskcrit/10 p-4">
          <p className="text-sm font-semibold text-riskcrit">
            {conflicts.conflicts.length} IP {conflicts.conflicts.length === 1 ? "conflict" : "conflicts"} in inventory
          </p>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5 mb-3">
            More than one device is statically assigned the same management IP.
          </p>
          <div className="space-y-1.5">
            {conflicts.conflicts.map((c) => (
              <div key={c.ip_address} className="text-xs flex items-center gap-2 flex-wrap">
                <span className="font-mono font-semibold text-slate-700 dark:text-slate-200">{c.ip_address}</span>
                <span className="text-slate-400">→</span>
                {c.hostnames.map((h, i) => (
                  <span
                    key={c.device_ids[i]}
                    className="px-2 py-0.5 rounded-full bg-white dark:bg-slate-800 border border-riskcrit/30 text-riskcrit"
                  >
                    {h}
                  </span>
                ))}
              </div>
            ))}
          </div>
        </div>
      )}
      
      {staleError && (
        <div className="rounded-xl border border-amber-400/30 bg-amber-400/5 p-4 flex items-center justify-between">
          <p className="text-sm font-semibold text-amber-700">{staleError}</p>
          <button onClick={loadStaleReservations} className="px-3 py-1 bg-white dark:bg-slate-800 border border-amber-400/30 text-amber-700 rounded-md text-xs font-semibold hover:bg-amber-400 hover:text-white transition-colors">
            Retry
          </button>
        </div>
      )}

      {!staleError && staleReservations.length > 0 && (
        <div className="rounded-xl border border-amber-400/30 bg-amber-400/5 dark:bg-amber-400/10 p-4">
          <button
            className="flex items-center justify-between w-full text-left"
            onClick={() => setShowStale((v) => !v)}
          >
            <div>
              <p className="text-sm font-semibold text-amber-700 dark:text-amber-400">
                {staleReservations.length} reserved {staleReservations.length === 1 ? "address" : "addresses"} with no
                confirmed host
              </p>
              <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
                IPAM planned for these — discovery scans haven't found anything live there yet.
              </p>
            </div>
            <span className="text-xs text-amber-700 dark:text-amber-400">{showStale ? "Hide" : "Show"}</span>
          </button>
          {showStale && (
            <div className="space-y-1.5 mt-3">
              {staleReservations.map((r) => (
                <div key={r.reservation_id} className="text-xs flex items-center gap-2 flex-wrap">
                  <span className="font-mono font-semibold text-slate-700 dark:text-slate-200">{r.ip_address}</span>
                  <span className="text-slate-400">in</span>
                  <span className="font-mono text-slate-500 dark:text-slate-400">{r.subnet_cidr}</span>
                  <span
                    className={`px-2 py-0.5 rounded-full border ${
                      r.coverage === "never_scanned"
                        ? "bg-white dark:bg-slate-800 border-slate-300 text-slate-500"
                        : "bg-white dark:bg-slate-800 border-amber-400/40 text-amber-700 dark:text-amber-400"
                    }`}
                  >
                    {r.coverage === "never_scanned" ? "never scanned" : "scanned, no response"}
                  </span>
                  {r.note && <span className="text-slate-400 italic">— {r.note}</span>}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      <div className="flex items-center gap-3">
        <input
          className="border border-slate-300 dark:border-slate-600 dark:bg-slate-800 rounded-lg px-3 py-2 text-sm w-64"
          placeholder="Search CIDR, name, VLAN, site…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        <select
          className="border border-slate-300 dark:border-slate-600 dark:bg-slate-800 rounded-lg px-3 py-2 text-sm"
          value={siteFilter}
          onChange={(e) => setSiteFilter(e.target.value)}
        >
          <option value="">All sites</option>
          {sites.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
      </div>

      {subnetsError && (
        <div className="flex items-center gap-3 p-4 bg-riskcrit/5 border border-riskcrit/30 rounded-xl mb-4">
          <p className="text-riskcrit text-sm font-semibold">{subnetsError}</p>
          <button onClick={loadSubnets} className="px-3 py-1 bg-white dark:bg-slate-800 border border-riskcrit/30 text-riskcrit rounded-md text-xs font-semibold hover:bg-riskcrit hover:text-white transition-colors">
            Retry loading subnets
          </button>
        </div>
      )}

      <div className="bg-white dark:bg-slate-800 border border-slate-200 dark:border-slate-700 rounded-xl shadow-sm overflow-hidden">
        {subnetsLoading ? (
          <LoadingRows rows={5} className="p-4" />
        ) : filteredSubnets.length === 0 ? (
          <EmptyState
            title="No subnets found"
            message={subnets.length === 0 ? "Add your first managed subnet to get started." : "Try adjusting your search or filters."}
          />
        ) : (
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wide border-b border-slate-200 dark:border-slate-700">
                <th className="px-4 py-3">CIDR</th>
                <th className="px-4 py-3">Name</th>
                <th className="px-4 py-3">VLAN</th>
                <th className="px-4 py-3">Site</th>
                <th className="px-4 py-3">Utilization</th>
                <th className="px-4 py-3">Free / Usable</th>
                <th className="px-4 py-3" />
              </tr>
            </thead>
            <tbody>
              {filteredSubnets.map((s) => (
                <tr
                  key={s.id}
                  className="border-b border-slate-100 dark:border-slate-700/60 last:border-0 hover:bg-slate-50 dark:hover:bg-white/5 cursor-pointer"
                  onClick={() => setDetailSubnet(s)}
                >
                  <td className="px-4 py-3 font-mono font-semibold text-slate-800 dark:text-slate-100">{s.cidr}</td>
                  <td className="px-4 py-3 text-slate-600 dark:text-slate-300">{s.name ?? "—"}</td>
                  <td className="px-4 py-3 text-slate-600 dark:text-slate-300">{s.vlan_id ?? "—"}</td>
                  <td className="px-4 py-3 text-slate-600 dark:text-slate-300">{s.site ?? "—"}</td>
                  <td className="px-4 py-3">
                    <UtilizationBar pct={s.utilization_pct} />
                  </td>
                  <td className="px-4 py-3 text-slate-600 dark:text-slate-300">
                    {s.free_count} / {s.usable_addresses}
                  </td>
                  <td className="px-4 py-3 text-right" onClick={(e) => e.stopPropagation()}>
                    {canManage && (
                      <button
                        onClick={() => deleteSubnet(s)}
                        className="text-xs font-medium text-riskcrit hover:underline"
                      >
                        Delete
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {showForm && (
        <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
          <div className="bg-white dark:bg-slate-800 rounded-xl shadow-xl max-w-lg w-full p-6">
            <h2 className="text-lg font-bold text-navy dark:text-white mb-4">Add Subnet</h2>
            <form onSubmit={submitSubnet} className="flex flex-col gap-3">
              <input
                className="border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded-lg px-3 py-2 text-sm font-mono"
                placeholder="CIDR (e.g. 10.20.30.0/24)"
                value={form.cidr}
                onChange={(e) => setForm({ ...form, cidr: e.target.value })}
                required
              />
              <input
                className="border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded-lg px-3 py-2 text-sm"
                placeholder="Name (optional, e.g. Branch-East Access VLAN)"
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
              />
              <div className="grid grid-cols-2 gap-3">
                <input
                  className="border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded-lg px-3 py-2 text-sm"
                  placeholder="VLAN ID (optional)"
                  type="number"
                  value={form.vlan_id}
                  onChange={(e) => setForm({ ...form, vlan_id: e.target.value })}
                />
                <input
                  className="border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded-lg px-3 py-2 text-sm"
                  placeholder="Site (optional)"
                  value={form.site}
                  onChange={(e) => setForm({ ...form, site: e.target.value })}
                />
              </div>
              <textarea
                className="border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded-lg px-3 py-2 text-sm"
                placeholder="Description (optional)"
                rows={2}
                value={form.description}
                onChange={(e) => setForm({ ...form, description: e.target.value })}
              />
              <input
                className="border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded-lg px-3 py-2 text-sm"
                placeholder="Tags, comma-separated (optional)"
                value={form.tags}
                onChange={(e) => setForm({ ...form, tags: e.target.value })}
              />
              {saveError && <p className="text-riskcrit text-xs">{saveError}</p>}
              <div className="flex justify-end gap-2 mt-2">
                <button
                  type="button"
                  onClick={() => setShowForm(false)}
                  className="px-4 py-2 rounded-md text-sm font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-white/5"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={saving}
                  className="px-4 py-2 bg-blue-600 text-white rounded-md text-sm font-medium hover:bg-blue-700 disabled:opacity-50"
                >
                  {saving ? "Creating…" : "Create subnet"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {detailSubnet && (
        <SubnetDetailModal
          subnet={detailSubnet}
          canManage={canManage}
          onClose={() => setDetailSubnet(null)}
          onChanged={load}
        />
      )}
    </div>
  );
}

function SubnetDetailModal({
  subnet,
  canManage,
  onClose,
  onChanged,
}: {
  subnet: Subnet;
  canManage: boolean;
  onClose: () => void;
  onChanged: () => void;
}) {
  const confirm = useConfirm();
  const toast = useToast();

  const [addresses, setAddresses] = useState<SubnetAddressEntry[]>([]);
  const [reservations, setReservations] = useState<IPReservation[]>([]);
  const [loading, setLoading] = useState(true);
  const [addrError, setAddrError] = useState<string | null>(null);
  const [findingFree, setFindingFree] = useState(false);
  const [freeResult, setFreeResult] = useState<FreeIPResult | null>(null);
  const [onlyFree, setOnlyFree] = useState(false);

  // Live utilization figures (used_count/free_count/utilization_pct/
  // last_scanned_at/scanned_only_count) refresh after a scan without
  // waiting on the parent list's own refetch to flow back down as a new
  // `subnet` prop -- otherwise the modal would keep showing pre-scan
  // numbers until it's closed and reopened.
  const [liveSubnet, setLiveSubnet] = useState<Subnet>(subnet);
  useEffect(() => setLiveSubnet(subnet), [subnet]);

  const [scanning, setScanning] = useState(false);
  const [scanError, setScanError] = useState<string | null>(null);
  const [lastScanResult, setLastScanResult] = useState<SubnetScanResult | null>(null);

  const [fingerprinting, setFingerprinting] = useState(false);
  const [fingerprintError, setFingerprintError] = useState<string | null>(null);
  const [lastFingerprintResult, setLastFingerprintResult] = useState<SubnetFingerprintResult | null>(null);

  const [showReserve, setShowReserve] = useState(false);
  const [reserveForm, setReserveForm] = useState(emptyReservationForm);
  const [reserveError, setReserveError] = useState<string | null>(null);
  const [reserving, setReserving] = useState(false);

  const loadAddresses = () => {
    setLoading(true);
    Promise.all([
      api.get<SubnetAddressEntry[]>(`/ipam/${subnet.id}/addresses`),
      api.get<IPReservation[]>(`/ipam/${subnet.id}/reservations`),
    ])
      .then(([addrRes, resvRes]) => {
        setAddresses(addrRes.data);
        setReservations(resvRes.data);
        setAddrError(null);
      })
      .catch((err) => setAddrError(err?.response?.data?.detail ?? "Failed to load address table."))
      .finally(() => setLoading(false));
  };

  useEffect(loadAddresses, [subnet.id]);

  const runScan = async () => {
    setScanning(true);
    setScanError(null);
    try {
      const res = await api.post<SubnetScanResult>(`/ipam/${subnet.id}/scan`);
      setLastScanResult(res.data);
      toast.success(`Scan complete — ${res.data.hosts_found} live host${res.data.hosts_found === 1 ? "" : "s"} found.`);
      // Pull the refreshed subnet (updated used_count/utilization_pct/
      // last_scanned_at) rather than recomputing client-side, so this
      // modal always shows exactly what the backend just calculated.
      const subRes = await api.get<Subnet>(`/ipam/${subnet.id}`);
      setLiveSubnet(subRes.data);
      loadAddresses();
      onChanged();
    } catch (err: any) {
      setScanError(err?.response?.data?.detail ?? "Scan failed.");
    } finally {
      setScanning(false);
    }
  };

  const runFingerprint = async () => {
    setFingerprinting(true);
    setFingerprintError(null);
    try {
      const res = await api.post<SubnetFingerprintResult>(`/ipam/${subnet.id}/fingerprint`);
      setLastFingerprintResult(res.data);
      toast.success(
        `Fingerprint complete — ${res.data.hosts_fingerprinted} host${res.data.hosts_fingerprinted === 1 ? "" : "s"} identified.`
      );
      loadAddresses();
      onChanged();
    } catch (err: any) {
      // 403 here specifically means the backend lacks the raw-socket
      // capability -O needs (root, or CAP_NET_RAW+CAP_NET_ADMIN) --
      // surface that distinctly from a generic failure so it's clear
      // this is a deployment config issue, not a bug.
      setFingerprintError(err?.response?.data?.detail ?? "Fingerprinting failed.");
    } finally {
      setFingerprinting(false);
    }
  };

  const findFreeIP = async () => {
    setFindingFree(true);
    setFreeResult(null);
    try {
      const res = await api.get<FreeIPResult>(`/ipam/${subnet.id}/free-ip`);
      setFreeResult(res.data);
    } catch {
      toast.error("Failed to find a free IP.");
    } finally {
      setFindingFree(false);
    }
  };

  const submitReservation = async (e: React.FormEvent) => {
    e.preventDefault();
    setReserving(true);
    setReserveError(null);
    try {
      await api.post(`/ipam/${subnet.id}/reservations`, {
        ip_address: reserveForm.ip_address,
        state: reserveForm.state,
        note: reserveForm.note || null,
      });
      setShowReserve(false);
      setReserveForm(emptyReservationForm);
      toast.success(`${reserveForm.ip_address} reserved.`);
      loadAddresses();
      onChanged();
    } catch (err: any) {
      setReserveError(err?.response?.data?.detail ?? "Failed to reserve address.");
    } finally {
      setReserving(false);
    }
  };

  const deleteReservation = async (entry: SubnetAddressEntry) => {
    const reservation = reservations.find((r) => r.ip_address === entry.ip_address);
    if (!reservation) return; // gateway/broadcast/network on a small subnet may be structural, not a stored row
    if (!(await confirm(`Remove the ${entry.state} hold on ${entry.ip_address}?`, { confirmLabel: "Remove" }))) return;
    try {
      await api.delete(`/ipam/${subnet.id}/reservations/${reservation.id}`);
      toast.success(`Removed hold on ${entry.ip_address}.`);
      loadAddresses();
      onChanged();
    } catch {
      toast.error("Failed to remove reservation.");
    }
  };

  const visibleAddresses = onlyFree ? addresses.filter((a) => a.state === "free") : addresses;
  const util = subnet.total_addresses ? Math.round((subnet.used_count / subnet.total_addresses) * 1000) / 10 : 0;

  return (
    <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4">
      <div className="bg-white dark:bg-slate-800 rounded-xl shadow-xl max-w-3xl w-full max-h-[90vh] overflow-y-auto p-6">
        <div className="flex items-start justify-between mb-1">
          <div>
            <h2 className="text-lg font-bold text-navy dark:text-white font-mono">{subnet.cidr}</h2>
            <p className="text-sm text-slate-500 dark:text-slate-400">
              {subnet.name ?? "Unnamed subnet"}
              {subnet.vlan_id != null && ` · VLAN ${subnet.vlan_id}`}
              {subnet.site && ` · ${subnet.site}`}
            </p>
          </div>
          <button onClick={onClose} className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 text-sm">
            ✕
          </button>
        </div>

        <div className="flex items-center gap-4 mt-4 mb-4">
          <UtilizationBar pct={subnet.utilization_pct} />
          <span className="text-xs text-slate-500 dark:text-slate-400">
            {subnet.used_count} used · {subnet.free_count} free · {subnet.usable_addresses} usable of{" "}
            {subnet.total_addresses} total
          </span>
        </div>

        {canManage && (
          <div className="flex items-center gap-2 mb-2 flex-wrap">
            <button
              onClick={runScan}
              disabled={scanning}
              title="Live nmap ping-sweep -- finds unmanaged hosts (PCs, printers, phones) with no Device row"
              className="px-3 py-1.5 rounded-md text-xs font-medium bg-slate-100 dark:bg-white/10 text-slate-700 dark:text-slate-200 hover:bg-slate-200 dark:hover:bg-white/20 disabled:opacity-50"
            >
              {scanning ? "Scanning…" : "Scan subnet"}
            </button>
            <button
              onClick={runFingerprint}
              disabled={fingerprinting}
              title="OS/device-type fingerprint (nmap -O) -- needs a raw socket on the backend, see docs"
              className="px-3 py-1.5 rounded-md text-xs font-medium bg-slate-100 dark:bg-white/10 text-slate-700 dark:text-slate-200 hover:bg-slate-200 dark:hover:bg-white/20 disabled:opacity-50"
            >
              {fingerprinting ? "Fingerprinting…" : "Fingerprint hosts"}
            </button>
            <button
              onClick={findFreeIP}
              disabled={findingFree}
              className="px-3 py-1.5 rounded-md text-xs font-medium bg-slate-100 dark:bg-white/10 text-slate-700 dark:text-slate-200 hover:bg-slate-200 dark:hover:bg-white/20 disabled:opacity-50"
            >
              {findingFree ? "Finding…" : "Find free IP"}
            </button>
            {freeResult && (
              <span className="text-xs font-mono">
                {freeResult.free_ip ? (
                  <span className="text-risklow font-semibold">{freeResult.free_ip}</span>
                ) : (
                  <span className="text-riskcrit">{freeResult.message}</span>
                )}
              </span>
            )}
            <button
              onClick={() => {
                setReserveForm(emptyReservationForm);
                setReserveError(null);
                setShowReserve(true);
              }}
              className="px-3 py-1.5 rounded-md text-xs font-medium bg-blue-600 text-white hover:bg-blue-700 ml-auto"
            >
              Reserve address
            </button>
          </div>
        )}

        {(scanError || fingerprintError || lastScanResult || lastFingerprintResult) && (
          <div className="mb-3 flex flex-col gap-1 text-xs">
            {scanError && <p className="text-riskcrit">Scan: {scanError}</p>}
            {fingerprintError && <p className="text-riskcrit">Fingerprint: {fingerprintError}</p>}
            {lastScanResult && !scanError && (
              <p className="text-slate-500 dark:text-slate-400">
                Last scan: {lastScanResult.hosts_found} live host{lastScanResult.hosts_found === 1 ? "" : "s"} of{" "}
                {lastScanResult.addresses_scanned} addresses, {new Date(lastScanResult.scanned_at).toLocaleTimeString()}
              </p>
            )}
            {lastFingerprintResult && !fingerprintError && (
              <p className="text-slate-500 dark:text-slate-400">
                Last fingerprint: {lastFingerprintResult.hosts_fingerprinted} host
                {lastFingerprintResult.hosts_fingerprinted === 1 ? "" : "s"} identified,{" "}
                {new Date(lastFingerprintResult.fingerprinted_at).toLocaleTimeString()}
              </p>
            )}
          </div>
        )}
        {subnet.last_scanned_at && !scanError && !lastScanResult && (
          <p className="text-xs text-slate-400 dark:text-slate-500 mb-3">
            Last scanned {new Date(subnet.last_scanned_at).toLocaleString()}
          </p>
        )}

        <div className="flex items-center gap-2 mb-2">
          <label className="flex items-center gap-1.5 text-xs text-slate-500 dark:text-slate-400">
            <input type="checkbox" checked={onlyFree} onChange={(e) => setOnlyFree(e.target.checked)} />
            Free addresses only
          </label>
        </div>

        {addrError && <p className="text-riskcrit text-sm mb-2">{addrError}</p>}

        <div className="border border-slate-200 dark:border-slate-700 rounded-lg overflow-hidden">
          {loading ? (
            <LoadingRows rows={6} className="p-4" />
          ) : (
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs font-medium text-slate-500 dark:text-slate-400 uppercase tracking-wide border-b border-slate-200 dark:border-slate-700">
                  <th className="px-3 py-2">IP</th>
                  <th className="px-3 py-2">MAC</th>
                  <th className="px-3 py-2">State</th>
                  <th className="px-3 py-2">Device / Note</th>
                  <th className="px-3 py-2" />
                </tr>
              </thead>
              <tbody className="max-h-96">
                {visibleAddresses.map((a) => {
                  const hasReservation = reservations.some((r) => r.ip_address === a.ip_address);
                  return (
                    <tr key={a.ip_address} className="border-b border-slate-100 dark:border-slate-700/60 last:border-0">
                      <td className="px-3 py-2 font-mono text-slate-700 dark:text-slate-200">{a.ip_address}</td>
                      <td className="px-3 py-2 font-mono text-xs text-slate-500 dark:text-slate-400" title={a.mac_vendor || undefined}>
                        {a.mac_address ? (
                          <span>
                            {a.mac_address}
                            {a.mac_vendor && <span className="ml-1 font-sans text-[10px] text-slate-400">({a.mac_vendor})</span>}
                          </span>
                        ) : (
                          a.mac_vendor ? <span className="font-sans text-[10px] text-slate-400">{a.mac_vendor}</span> : "—"
                        )}
                      </td>
                      <td className="px-3 py-2">
                        <span className={`px-2 py-0.5 rounded-full text-[11px] font-semibold ${stateStyle[a.state]}`}>
                          {a.state}
                        </span>
                      </td>
                      <td className="px-3 py-2 text-slate-600 dark:text-slate-300">
                        {a.hostname ?? a.note ?? "—"}
                        {(a.os_guess || a.device_type) && (
                          <span className="ml-2 inline-flex items-center gap-1">
                            {a.device_type && (
                              <span className="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-purple-100 text-purple-700 dark:bg-purple-950/60 dark:text-purple-300">
                                {a.device_type}
                              </span>
                            )}
                            {a.os_guess && (
                              <span className="text-[10px] text-slate-400 dark:text-slate-500" title={`nmap OS match, ${a.os_accuracy ?? "?"}% confidence`}>
                                {a.os_guess}
                                {a.os_accuracy != null ? ` (${a.os_accuracy}%)` : ""}
                              </span>
                            )}
                          </span>
                        )}
                      </td>
                      <td className="px-3 py-2 text-right">
                        {canManage && hasReservation && (
                          <button
                            onClick={() => deleteReservation(a)}
                            className="text-xs font-medium text-riskcrit hover:underline"
                          >
                            Remove
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>

        {showReserve && (
          <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-[60] p-4">
            <div className="bg-white dark:bg-slate-800 rounded-xl shadow-xl max-w-sm w-full p-6">
              <h3 className="text-base font-bold text-navy dark:text-white mb-3">Reserve address</h3>
              <form onSubmit={submitReservation} className="flex flex-col gap-3">
                <input
                  className="border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded-lg px-3 py-2 text-sm font-mono"
                  placeholder={`IP inside ${subnet.cidr}`}
                  value={reserveForm.ip_address}
                  onChange={(e) => setReserveForm({ ...reserveForm, ip_address: e.target.value })}
                  required
                />
                <select
                  className="border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded-lg px-3 py-2 text-sm"
                  value={reserveForm.state}
                  onChange={(e) => setReserveForm({ ...reserveForm, state: e.target.value as IPReservation["state"] })}
                >
                  <option value="reserved">Reserved (admin hold)</option>
                  <option value="gateway">Gateway</option>
                  <option value="broadcast">Broadcast</option>
                  <option value="network">Network</option>
                </select>
                <input
                  className="border border-slate-300 dark:border-slate-600 dark:bg-slate-900 rounded-lg px-3 py-2 text-sm"
                  placeholder="Note (optional)"
                  value={reserveForm.note}
                  onChange={(e) => setReserveForm({ ...reserveForm, note: e.target.value })}
                />
                {reserveError && <p className="text-riskcrit text-xs">{reserveError}</p>}
                <div className="flex justify-end gap-2 mt-1">
                  <button
                    type="button"
                    onClick={() => setShowReserve(false)}
                    className="px-4 py-2 rounded-md text-sm font-medium text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-white/5"
                  >
                    Cancel
                  </button>
                  <button
                    type="submit"
                    disabled={reserving}
                    className="px-4 py-2 bg-blue-600 text-white rounded-md text-sm font-medium hover:bg-blue-700 disabled:opacity-50"
                  >
                    {reserving ? "Reserving…" : "Reserve"}
                  </button>
                </div>
              </form>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}