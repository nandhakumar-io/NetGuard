import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../lib/api";
import NetworkLoader from "./NetworkLoader";

interface ComplianceRuleFailure {
  rule_id: string;
  title: string;
  severity: string;
  failing_devices: number;
}

interface ComplianceDevice {
  device_id: string;
  hostname: string;
  ip_address: string;
  score: number | null;
  passed: number;
  failed: number;
  total_rules: number;
}

interface ComplianceSummary {
  total_devices: number;
  evaluated_devices: number;
  without_backup: number;
  fleet_score: number | null;
  passing_devices: number;
  failing_devices: number;
  top_failing_rules: ComplianceRuleFailure[];
  devices: ComplianceDevice[];
}

interface CveMatch {
  cve_id: string;
  severity: string;
  cvss?: number | null;
  fixed_in?: string | null;
}

interface ExposureDevice {
  device_id: string;
  hostname: string;
  os_version: string | null;
  is_eol: boolean;
  is_eos: boolean;
  cve_count: number;
  critical_cve_count: number;
  cves: CveMatch[];
}

interface CveEolSummary {
  mode: string;
  database_source: string;
  database_entries: number;
  total_devices: number;
  affected_device_count: number;
  devices_with_cves: number;
  critical_cve_matches: number;
  high_cve_matches: number;
  eol_device_count: number;
  eos_device_count: number;
  affected_devices: ExposureDevice[];
}

const SEV_BADGE: Record<string, string> = {
  critical: "bg-red-100 text-red-700 dark:bg-red-950/60 dark:text-red-300",
  high: "bg-orange-100 text-orange-700 dark:bg-orange-950/60 dark:text-orange-300",
  medium: "bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300",
  low: "bg-slate-100 text-slate-600 dark:bg-slate-700 dark:text-slate-300",
};

export default function SecurityHygieneCard() {
  const [compliance, setCompliance] = useState<ComplianceSummary | null>(null);
  const [exposure, setExposure] = useState<CveEolSummary | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    Promise.all([
      api.get<ComplianceSummary>("/security-hygiene/compliance/summary").catch(() => null),
      api.get<CveEolSummary>("/security-hygiene/cve-eol/summary").catch(() => null),
    ])
      .then(([cRes, eRes]) => {
        if (cancelled) return;
        if (cRes?.data) setCompliance(cRes.data);
        if (eRes?.data) setExposure(eRes.data);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const scoreColor =
    compliance?.fleet_score == null
      ? "text-slate-400"
      : compliance.fleet_score >= 85
      ? "text-emerald-600 dark:text-emerald-400"
      : compliance.fleet_score >= 65
      ? "text-amber-600 dark:text-amber-400"
      : "text-red-600 dark:text-red-400";

  return (
    <section className="grid grid-cols-1 lg:grid-cols-2 gap-5 mt-6">
      {/* Config Compliance Rules */}
      <div className="bg-white dark:bg-noc-panel rounded-xl border border-slate-200 dark:border-noc-border p-5 shadow-sm">
        <div className="flex items-start justify-between gap-3 mb-4">
          <div>
            <p className="text-xs font-semibold text-slate-400 uppercase tracking-wide">
              Config Compliance Checks
            </p>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              Rule-based audit: Telnet, weak SNMP, HTTP, SSH v2, NTP, Syslog, Admin VLANs
            </p>
          </div>
          <div className="text-right shrink-0">
            <div className={`text-2xl font-bold ${scoreColor}`}>
              {compliance?.fleet_score != null ? `${compliance.fleet_score}%` : "—"}
            </div>
            <div className="text-[11px] text-slate-400">fleet score</div>
          </div>
        </div>

        {loading ? (
          <div className="py-8">
            <NetworkLoader size="sm" label="Evaluating compliance rules…" />
          </div>
        ) : !compliance || compliance.evaluated_devices === 0 ? (
          <p className="text-xs text-slate-400 py-6 text-center">
            No backed-up configs found yet. Run a config backup to score devices.
          </p>
        ) : (
          <div className="space-y-4">
            <div className="flex items-center gap-3 flex-wrap text-xs">
              <span className="px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300 font-semibold">
                {compliance.passing_devices} passing (≥80%)
              </span>
              <span className="px-2 py-0.5 rounded-full bg-red-50 text-red-700 dark:bg-red-950/40 dark:text-red-300 font-semibold">
                {compliance.failing_devices} failing
              </span>
              {compliance.without_backup > 0 && (
                <span className="px-2 py-0.5 rounded-full bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                  {compliance.without_backup} no backup
                </span>
              )}
            </div>

            {compliance.top_failing_rules.length > 0 && (
              <div className="space-y-1.5">
                <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                  Top Failing Rules
                </div>
                {compliance.top_failing_rules.slice(0, 5).map((r) => (
                  <div
                    key={r.rule_id}
                    className="flex items-center justify-between gap-2 text-xs py-1 px-2.5 rounded-lg bg-slate-50 dark:bg-slate-800/60"
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      <span className={`text-[10px] font-bold uppercase px-1.5 py-0.5 rounded ${SEV_BADGE[r.severity] || SEV_BADGE.medium}`}>
                        {r.severity}
                      </span>
                      <span className="text-navy dark:text-slate-100 truncate">{r.title}</span>
                    </div>
                    <span className="text-slate-500 dark:text-slate-400 shrink-0 font-medium">
                      {r.failing_devices} device{r.failing_devices === 1 ? "" : "s"}
                    </span>
                  </div>
                ))}
              </div>
            )}

            {compliance.devices.some((d) => (d.score ?? 100) < 80) && (
              <div className="pt-2 border-t border-slate-100 dark:border-noc-border space-y-1">
                <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                  Lowest Scoring Switches
                </div>
                {compliance.devices
                  .filter((d) => (d.score ?? 100) < 80)
                  .slice(0, 4)
                  .map((d) => (
                    <Link
                      key={d.device_id}
                      to={`/devices/${d.device_id}`}
                      className="flex items-center justify-between text-xs py-1 px-2 rounded hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
                    >
                      <span className="font-medium text-navy dark:text-white truncate">{d.hostname}</span>
                      <span className="font-mono font-semibold text-red-600 dark:text-red-400">
                        {d.score}% ({d.passed}/{d.total_rules})
                      </span>
                    </Link>
                  ))}
              </div>
            )}
          </div>
        )}
      </div>

      {/* Offline CVE & EoL Exposure */}
      <div className="bg-white dark:bg-noc-panel rounded-xl border border-slate-200 dark:border-noc-border p-5 shadow-sm">
        <div className="flex items-start justify-between gap-3 mb-4">
          <div>
            <p className="text-xs font-semibold text-slate-400 uppercase tracking-wide">
              Offline CVE &amp; EoL Exposure
            </p>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
              Air-gapped OS version check against local CVE/EoL database ({exposure?.database_entries ?? 0} rules)
            </p>
          </div>
          <span className="text-[11px] font-bold px-2 py-0.5 rounded-full bg-blue-50 text-brandblue dark:bg-blue-950/50 dark:text-blue-300 shrink-0">
            AIR-GAPPED
          </span>
        </div>

        {loading ? (
          <div className="py-8">
            <NetworkLoader size="sm" label="Checking OS versions offline…" />
          </div>
        ) : !exposure ? (
          <p className="text-xs text-slate-400 py-6 text-center">Unable to load CVE/EoL summary.</p>
        ) : (
          <div className="space-y-4">
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5 text-center">
              <div className="rounded-lg bg-slate-50 dark:bg-slate-800/60 p-2.5">
                <div className="text-lg font-bold text-navy dark:text-white">{exposure.affected_device_count}</div>
                <div className="text-[10px] text-slate-400 uppercase font-semibold">At Risk</div>
              </div>
              <div className="rounded-lg bg-red-50/70 dark:bg-red-950/30 p-2.5">
                <div className="text-lg font-bold text-red-600 dark:text-red-400">{exposure.critical_cve_matches}</div>
                <div className="text-[10px] text-red-500 uppercase font-semibold">Crit CVEs</div>
              </div>
              <div className="rounded-lg bg-orange-50/70 dark:bg-orange-950/30 p-2.5">
                <div className="text-lg font-bold text-orange-600 dark:text-orange-400">{exposure.high_cve_matches}</div>
                <div className="text-[10px] text-orange-500 uppercase font-semibold">High CVEs</div>
              </div>
              <div className="rounded-lg bg-amber-50/70 dark:bg-amber-950/30 p-2.5">
                <div className="text-lg font-bold text-amber-600 dark:text-amber-400">
                  {exposure.eol_device_count + exposure.eos_device_count}
                </div>
                <div className="text-[10px] text-amber-600 uppercase font-semibold">EoL / EoS</div>
              </div>
            </div>

            {exposure.affected_devices.length === 0 ? (
              <p className="text-xs text-emerald-600 dark:text-emerald-400 py-3 text-center font-medium">
                No known CVE or EoL matches across {exposure.total_devices} inventoried device(s).
              </p>
            ) : (
              <div className="space-y-1.5 pt-1">
                <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                  Affected Switches
                </div>
                {exposure.affected_devices.slice(0, 5).map((d) => (
                  <Link
                    key={d.device_id}
                    to={`/devices/${d.device_id}`}
                    className="flex items-center justify-between gap-2 text-xs py-1.5 px-2.5 rounded-lg bg-slate-50 dark:bg-slate-800/60 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors"
                  >
                    <div className="min-w-0">
                      <span className="font-semibold text-navy dark:text-white">{d.hostname}</span>
                      <span className="text-slate-400 font-mono ml-2 text-[11px]">{d.os_version || "unknown OS"}</span>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {d.is_eol && (
                        <span className="text-[10px] font-bold px-1.5 py-0.5 rounded bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300">
                          EoL
                        </span>
                      )}
                      {d.cve_count > 0 && (
                        <span className={`text-[10px] font-bold px-1.5 py-0.5 rounded ${d.critical_cve_count > 0 ? SEV_BADGE.critical : SEV_BADGE.high}`}>
                          {d.cve_count} CVE{d.cve_count === 1 ? "" : "s"}
                        </span>
                      )}
                    </div>
                  </Link>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
