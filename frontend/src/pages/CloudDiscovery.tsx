import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../lib/api";
import { useAuth, isAdmin } from "../lib/auth";
import { useToast, errorMessage } from "../lib/toast";
import { Device } from "../lib/types";
import PasswordInput from "../components/PasswordInput";

interface CloudCapabilities {
  aws_sdk_installed: boolean;
  aws_region: string;
  secrets_manager_enabled: boolean;
  secrets_cache_ttl_seconds: number;
  kms_configured: boolean;
  bedrock_configured: boolean;
  bedrock_model_id: string | null;
  eventbridge_configured: boolean;
  sns_configured: boolean;
  s3_telemetry_bucket: string | null;
  supported_cloud_vendors: string[];
}

interface AwsDiscoveredResource {
  hostname: string;
  ip_address: string;
  vendor: string;
  platform?: string;
  device_type?: string;
  model?: string;
  cloud_region?: string;
  cloud_account_id?: string;
  cloud_resource_id?: string;
  supports_ssm?: boolean;
}

interface MerakiDiscoverResult {
  devices: Array<{
    name?: string;
    serial?: string;
    model?: string;
    lanIp?: string;
    wan1Ip?: string;
    mac?: string;
    firmware?: string;
  }>;
  ssids: Array<{
    number?: number;
    name?: string;
    enabled?: boolean;
    authMode?: string;
  }>;
}

interface MistDiscoverResult {
  devices: Array<{
    id?: string;
    name?: string;
    model?: string;
    type?: string;
    ip?: string;
    mac?: string;
    status?: string;
    version?: string;
  }>;
  wlans: Array<{
    id?: string;
    ssid?: string;
    enabled?: boolean;
    auth?: { type?: string };
  }>;
}

interface CloudPollItem {
  device_id: string;
  hostname: string | null;
  provider: string;
  success: boolean;
  http_status: number | null;
  execution_time_ms: number;
  error: string | null;
}

export default function CloudDiscovery() {
  const { user } = useAuth();
  const admin = isAdmin(user);
  const toast = useToast();

  const [caps, setCaps] = useState<CloudCapabilities | null>(null);
  const [loadingCaps, setLoadingCaps] = useState(true);

  const [awsRegion, setAwsRegion] = useState("");
  const [multiRegions, setMultiRegions] = useState("");
  const [importSite, setImportSite] = useState("");
  const [includeEc2, setIncludeEc2] = useState(true);
  const [awsBusy, setAwsBusy] = useState(false);
  const [awsResources, setAwsResources] = useState<AwsDiscoveredResource[]>([]);
  const [importedDevices, setImportedDevices] = useState<Device[]>([]);

  const [merakiToken, setMerakiToken] = useState("");
  const [merakiNetworkId, setMerakiNetworkId] = useState("");
  const [merakiEndpoint, setMerakiEndpoint] = useState("https://api.meraki.com/api/v1");
  const [merakiResult, setMerakiResult] = useState<MerakiDiscoverResult | null>(null);
  const [merakiBusy, setMerakiBusy] = useState(false);

  const [mistToken, setMistToken] = useState("");
  const [mistSiteId, setMistSiteId] = useState("");
  const [mistEndpoint, setMistEndpoint] = useState("https://api.mist.com/api/v1");
  const [mistResult, setMistResult] = useState<MistDiscoverResult | null>(null);
  const [mistBusy, setMistBusy] = useState(false);

  const [importingKey, setImportingKey] = useState<string | null>(null);
  const [importedKeys, setImportedKeys] = useState<Record<string, string>>({});

  const [pollBusy, setPollBusy] = useState(false);
  const [pollResult, setPollResult] = useState<{ count: number; results: CloudPollItem[] } | null>(null);

  const [archiveCategory, setArchiveCategory] = useState<"flows" | "syslog">("flows");
  const [archiveDays, setArchiveDays] = useState(7);
  const [archiveBucket, setArchiveBucket] = useState("");
  const [archiveBusy, setArchiveBusy] = useState(false);
  const [archiveResult, setArchiveResult] = useState<{ archived: number; s3_uri: string | null } | null>(null);

  useEffect(() => {
    api
      .get<CloudCapabilities>("/cloud/capabilities")
      .then((res) => {
        setCaps(res.data);
        if (!awsRegion && res.data.aws_region) setAwsRegion(res.data.aws_region);
        if (!archiveBucket && res.data.s3_telemetry_bucket) setArchiveBucket(res.data.s3_telemetry_bucket);
      })
      .catch((err) => toast.error(errorMessage(err, "Failed to load cloud capabilities")))
      .finally(() => setLoadingCaps(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const discoverAws = async (multi: boolean) => {
    setAwsBusy(true);
    setImportedDevices([]);
    try {
      if (multi) {
        const regions = multiRegions
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
        const res = await api.post<{ count: number; resources: AwsDiscoveredResource[] }>(
          "/cloud/aws/discover-multi-region",
          { regions: regions.length ? regions : null, include_ec2_appliances: includeEc2 }
        );
        setAwsResources(res.data.resources || []);
        toast.success(`Discovered ${res.data.count} AWS resources across regions.`);
      } else {
        const res = await api.post<{ count: number; resources: AwsDiscoveredResource[] }>(
          "/cloud/aws/discover",
          { region: awsRegion.trim() || null, include_ec2_appliances: includeEc2 }
        );
        setAwsResources(res.data.resources || []);
        toast.success(`Discovered ${res.data.count} AWS resources.`);
      }
    } catch (err) {
      toast.error(errorMessage(err, "AWS discovery failed"));
    } finally {
      setAwsBusy(false);
    }
  };

  const importAws = async () => {
    setAwsBusy(true);
    try {
      const res = await api.post<Device[]>("/cloud/aws/import", {
        region: awsRegion.trim() || null,
        include_ec2_appliances: includeEc2,
        site: importSite.trim() || null,
      });
      setImportedDevices(res.data || []);
      toast.success(`Imported/updated ${res.data.length} AWS devices into inventory.`);
    } catch (err) {
      toast.error(errorMessage(err, "AWS import failed"));
    } finally {
      setAwsBusy(false);
    }
  };

  const importCloudDevice = async (
    key: string,
    payload: {
      hostname: string;
      ip_address: string;
      vendor: "meraki" | "mist";
      model?: string;
      device_type?: string;
      cloud_provider: string;
      cloud_account_id?: string;
      cloud_resource_id?: string;
      api_endpoint?: string;
      site?: string;
    }
  ) => {
    setImportingKey(key);
    try {
      const res = await api.post<Device>("/devices", {
        ...payload,
        supports_cloud_api: true,
      });
      setImportedKeys((prev) => ({ ...prev, [key]: res.data.id }));
      toast.success(`Imported ${payload.hostname} into NetGuard inventory.`);
    } catch (err) {
      toast.error(errorMessage(err, `Failed to import ${payload.hostname}`));
    } finally {
      setImportingKey(null);
    }
  };

  const discoverMeraki = async (e: React.FormEvent) => {
    e.preventDefault();
    setMerakiBusy(true);
    try {
      const res = await api.post<MerakiDiscoverResult>("/cloud/meraki/discover", {
        api_token: merakiToken,
        network_id: merakiNetworkId,
        api_endpoint: merakiEndpoint,
      });
      setMerakiResult(res.data);
      toast.success(`Discovered ${res.data.devices?.length ?? 0} Meraki devices and ${res.data.ssids?.length ?? 0} SSIDs.`);
    } catch (err) {
      toast.error(errorMessage(err, "Meraki discovery failed"));
    } finally {
      setMerakiBusy(false);
    }
  };

  const discoverMist = async (e: React.FormEvent) => {
    e.preventDefault();
    setMistBusy(true);
    try {
      const res = await api.post<MistDiscoverResult>("/cloud/mist/discover", {
        api_token: mistToken,
        site_id: mistSiteId,
        api_endpoint: mistEndpoint,
      });
      setMistResult(res.data);
      toast.success(`Discovered ${res.data.devices?.length ?? 0} Mist devices and ${res.data.wlans?.length ?? 0} WLANs.`);
    } catch (err) {
      toast.error(errorMessage(err, "Mist discovery failed"));
    } finally {
      setMistBusy(false);
    }
  };

  const runBatchPoll = async () => {
    setPollBusy(true);
    try {
      const res = await api.post<{ count: number; results: CloudPollItem[] }>("/cloud/health/poll-batch");
      setPollResult(res.data);
      toast.success(`Polled ${res.data.count} cloud-API devices.`);
    } catch (err) {
      toast.error(errorMessage(err, "Cloud batch health poll failed"));
    } finally {
      setPollBusy(false);
    }
  };

  const runArchive = async (e: React.FormEvent) => {
    e.preventDefault();
    setArchiveBusy(true);
    try {
      const res = await api.post<{ archived: number; s3_uri: string | null }>("/cloud/aws/archive-telemetry", {
        category: archiveCategory,
        older_than_days: archiveDays,
        bucket: archiveBucket.trim() || null,
        limit: 5000,
      });
      setArchiveResult(res.data);
      toast.success(
        res.data.archived > 0
          ? `Archived ${res.data.archived} ${archiveCategory} records to S3.`
          : `No ${archiveCategory} records older than ${archiveDays} days found.`
      );
    } catch (err) {
      toast.error(errorMessage(err, "S3 telemetry archive failed"));
    } finally {
      setArchiveBusy(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex items-start justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-2xl font-bold text-navy dark:text-white tracking-tight">
            Cloud & AWS Network Discovery
          </h1>
          <p className="text-sm text-slate-500 dark:text-slate-400 mt-0.5">
            Discover and import AWS network infrastructure (VPC, Transit Gateway, VPN, Firewall, EC2 SSM), Cisco Meraki, and Juniper Mist devices.
          </p>
        </div>
        {admin && (
          <button
            onClick={runBatchPoll}
            disabled={pollBusy}
            className="text-xs font-semibold px-3.5 py-2 rounded-lg bg-brandblue text-white hover:bg-navy shadow-sm disabled:opacity-50"
          >
            {pollBusy ? "Polling Cloud Devices…" : "Poll Cloud Health Batch"}
          </button>
        )}
      </div>

      {/* Capabilities Status */}
      <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-4 shadow-sm">
        <p className="text-xs font-semibold uppercase tracking-wider text-slate-400 mb-3">
          Instance Cloud & AWS Capabilities
        </p>
        {loadingCaps ? (
          <p className="text-xs text-slate-400">Checking capabilities…</p>
        ) : caps ? (
          <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-2 text-xs">
            {[
              { label: "AWS SDK", value: caps.aws_sdk_installed ? "Installed" : "Missing", ok: caps.aws_sdk_installed },
              { label: "Region", value: caps.aws_region || "—", ok: !!caps.aws_region },
              { label: "Secrets Mgr", value: caps.secrets_manager_enabled ? "Enabled" : "Off", ok: caps.secrets_manager_enabled },
              { label: "AWS KMS", value: caps.kms_configured ? "Configured" : "Off", ok: caps.kms_configured },
              { label: "Bedrock AI", value: caps.bedrock_configured ? "Active" : "Off", ok: caps.bedrock_configured },
              { label: "EventBridge", value: caps.eventbridge_configured ? "Configured" : "Off", ok: caps.eventbridge_configured },
              { label: "AWS SNS", value: caps.sns_configured ? "Configured" : "Off", ok: caps.sns_configured },
              { label: "S3 Archive", value: caps.s3_telemetry_bucket || "Unset", ok: !!caps.s3_telemetry_bucket },
            ].map((item) => (
              <div key={item.label} className="rounded-lg border border-slate-200 dark:border-slate-700 p-2.5">
                <p className="text-[10px] text-slate-400 uppercase font-semibold">{item.label}</p>
                <p className={`font-semibold mt-0.5 truncate ${item.ok ? "text-risklow" : "text-slate-500"}`}>
                  {item.value}
                </p>
              </div>
            ))}
          </div>
        ) : null}
      </div>

      {/* AWS Discovery & Import */}
      <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm space-y-4">
        <div className="flex items-center justify-between flex-wrap gap-2">
          <h2 className="text-base font-semibold text-navy dark:text-white">
            AWS VPC / Transit Gateway / VPN / EC2 Discovery
          </h2>
          {!admin && (
            <span className="text-xs text-amber-600 font-medium">Network Admin role required to run discovery/import</span>
          )}
        </div>

        <div className="grid grid-cols-1 md:grid-cols-4 gap-3">
          <input
            value={awsRegion}
            onChange={(e) => setAwsRegion(e.target.value)}
            placeholder="AWS Region (e.g. us-east-1)"
            className="border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-900"
          />
          <input
            value={multiRegions}
            onChange={(e) => setMultiRegions(e.target.value)}
            placeholder="Multi-region CSV (optional, blank = all enabled)"
            className="border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-900"
          />
          <input
            value={importSite}
            onChange={(e) => setImportSite(e.target.value)}
            placeholder="Import Site label (optional)"
            className="border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-900"
          />
          <label className="flex items-center gap-2 text-xs font-medium text-slate-600 dark:text-slate-300">
            <input type="checkbox" checked={includeEc2} onChange={(e) => setIncludeEc2(e.target.checked)} />
            Include EC2 network appliances
          </label>
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          <button
            onClick={() => discoverAws(false)}
            disabled={!admin || awsBusy}
            className="text-xs font-semibold px-3.5 py-2 rounded-lg border border-slate-300 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-700 disabled:opacity-50"
          >
            {awsBusy ? "Running…" : "Discover Region"}
          </button>
          <button
            onClick={() => discoverAws(true)}
            disabled={!admin || awsBusy}
            className="text-xs font-semibold px-3.5 py-2 rounded-lg border border-slate-300 dark:border-slate-600 hover:bg-slate-50 dark:hover:bg-slate-700 disabled:opacity-50"
          >
            Discover Multi-Region
          </button>
          <button
            onClick={importAws}
            disabled={!admin || awsBusy}
            className="text-xs font-semibold px-3.5 py-2 rounded-lg bg-brandblue text-white hover:bg-navy disabled:opacity-50"
          >
            Import AWS Resources to Inventory
          </button>
        </div>

        {awsResources.length > 0 && (
          <div className="overflow-x-auto border-t border-slate-100 dark:border-slate-700 pt-3">
            <p className="text-xs font-semibold text-slate-400 uppercase mb-2">
              Discovered Resources ({awsResources.length})
            </p>
            <table className="w-full text-left text-xs border-collapse">
              <thead>
                <tr className="text-slate-400 border-b border-slate-200 dark:border-slate-700">
                  <th className="py-2 pr-3">Hostname</th>
                  <th className="py-2 pr-3">IP</th>
                  <th className="py-2 pr-3">Type / Model</th>
                  <th className="py-2 pr-3">Region</th>
                  <th className="py-2 pr-3">Resource ID</th>
                  <th className="py-2">SSM</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-700/60">
                {awsResources.map((r, i) => (
                  <tr key={`${r.cloud_resource_id || r.hostname}-${i}`}>
                    <td className="py-2 pr-3 font-semibold text-navy dark:text-white">{r.hostname}</td>
                    <td className="py-2 pr-3 font-mono">{r.ip_address}</td>
                    <td className="py-2 pr-3">{r.device_type || r.model || r.vendor}</td>
                    <td className="py-2 pr-3">{r.cloud_region || "—"}</td>
                    <td className="py-2 pr-3 font-mono">{r.cloud_resource_id || "—"}</td>
                    <td className="py-2">{r.supports_ssm ? "Yes" : "No"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {importedDevices.length > 0 && (
          <div className="rounded-lg bg-emerald-50 dark:bg-emerald-950/30 border border-emerald-200 dark:border-emerald-800 p-3 text-xs">
            <p className="font-semibold text-risklow mb-1">
              Imported {importedDevices.length} devices into NetGuard Inventory:
            </p>
            <div className="flex flex-wrap gap-2">
              {importedDevices.map((d) => (
                <Link key={d.id} to={`/devices/${d.id}`} className="underline font-mono text-navy dark:text-white">
                  {d.hostname}
                </Link>
              ))}
            </div>
          </div>
        )}
      </div>

      {/* Cisco Meraki & Juniper Mist */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <form
          onSubmit={discoverMeraki}
          className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm space-y-3"
        >
          <h2 className="text-base font-semibold text-navy dark:text-white">Cisco Meraki Cloud Discovery</h2>
          <PasswordInput
            required
            value={merakiToken}
            onChange={(e) => setMerakiToken(e.target.value)}
            placeholder="Meraki Dashboard API Key"
            className="w-full border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-900"
          />
          <input
            required
            value={merakiNetworkId}
            onChange={(e) => setMerakiNetworkId(e.target.value)}
            placeholder="Meraki Network ID (e.g. L_123456789)"
            className="w-full border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-900"
          />
          <input
            value={merakiEndpoint}
            onChange={(e) => setMerakiEndpoint(e.target.value)}
            placeholder="API Endpoint"
            className="w-full border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm font-mono bg-white dark:bg-slate-900"
          />
          <button
            type="submit"
            disabled={!admin || merakiBusy}
            className="text-xs font-semibold px-4 py-2 rounded-lg bg-brandblue text-white hover:bg-navy disabled:opacity-50"
          >
            {merakiBusy ? "Discovering…" : "Discover Meraki Network"}
          </button>
          {merakiResult && (
            <div className="space-y-3 pt-2 border-t border-slate-100 dark:border-slate-700 text-xs">
              <p className="font-semibold text-slate-500">
                Devices ({merakiResult.devices?.length ?? 0}) · SSIDs ({merakiResult.ssids?.length ?? 0})
              </p>
              {(merakiResult.devices?.length ?? 0) > 0 && (
                <div className="overflow-x-auto max-h-60">
                  <table className="w-full text-left border-collapse">
                    <thead>
                      <tr className="text-slate-400 border-b border-slate-200 dark:border-slate-700">
                        <th className="py-1.5 pr-2">Name</th>
                        <th className="py-1.5 pr-2">Model / Serial</th>
                        <th className="py-1.5 pr-2">IP</th>
                        <th className="py-1.5">Action</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100 dark:divide-slate-700/60">
                      {merakiResult.devices.map((dev, i) => {
                        const key = `meraki-${dev.serial || dev.name || i}`;
                        const importedId = importedKeys[key];
                        const ip = dev.lanIp || dev.wan1Ip || "0.0.0.0";
                        const hostname = dev.name || dev.serial || `meraki-${i}`;
                        return (
                          <tr key={key}>
                            <td className="py-1.5 pr-2 font-semibold text-navy dark:text-white">{hostname}</td>
                            <td className="py-1.5 pr-2 font-mono">{dev.model} · {dev.serial}</td>
                            <td className="py-1.5 pr-2 font-mono">{ip}</td>
                            <td className="py-1.5">
                              {importedId ? (
                                <Link to={`/devices/${importedId}`} className="text-risklow font-semibold underline">
                                  View
                                </Link>
                              ) : (
                                <button
                                  type="button"
                                  disabled={importingKey === key}
                                  onClick={() =>
                                    importCloudDevice(key, {
                                      hostname,
                                      ip_address: ip,
                                      vendor: "meraki",
                                      model: dev.model,
                                      device_type: dev.model?.startsWith("MR") ? "ap" : dev.model?.startsWith("MS") ? "switch" : "firewall",
                                      cloud_provider: "meraki",
                                      cloud_account_id: merakiNetworkId,
                                      cloud_resource_id: dev.serial,
                                      api_endpoint: merakiEndpoint,
                                    })
                                  }
                                  className="text-brandblue font-semibold hover:underline disabled:opacity-40"
                                >
                                  {importingKey === key ? "Importing…" : "+ Import"}
                                </button>
                              )}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
              {(merakiResult.ssids?.length ?? 0) > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {merakiResult.ssids.map((s, idx) => (
                    <span key={idx} className="px-2 py-0.5 rounded-full bg-slate-100 dark:bg-slate-700 text-[11px]">
                      {s.name} ({s.enabled ? "on" : "off"} · {s.authMode || "—"})
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}
        </form>

        <form
          onSubmit={discoverMist}
          className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm space-y-3"
        >
          <h2 className="text-base font-semibold text-navy dark:text-white">Juniper Mist Cloud Discovery</h2>
          <PasswordInput
            required
            value={mistToken}
            onChange={(e) => setMistToken(e.target.value)}
            placeholder="Juniper Mist API Token"
            className="w-full border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-900"
          />
          <input
            required
            value={mistSiteId}
            onChange={(e) => setMistSiteId(e.target.value)}
            placeholder="Mist Site UUID"
            className="w-full border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-900"
          />
          <input
            value={mistEndpoint}
            onChange={(e) => setMistEndpoint(e.target.value)}
            placeholder="API Endpoint"
            className="w-full border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm font-mono bg-white dark:bg-slate-900"
          />
          <button
            type="submit"
            disabled={!admin || mistBusy}
            className="text-xs font-semibold px-4 py-2 rounded-lg bg-brandblue text-white hover:bg-navy disabled:opacity-50"
          >
            {mistBusy ? "Discovering…" : "Discover Mist Site"}
          </button>
          {mistResult && (
            <div className="space-y-3 pt-2 border-t border-slate-100 dark:border-slate-700 text-xs">
              <p className="font-semibold text-slate-500">
                Devices ({mistResult.devices?.length ?? 0}) · WLANs ({mistResult.wlans?.length ?? 0})
              </p>
              {(mistResult.devices?.length ?? 0) > 0 && (
                <div className="overflow-x-auto max-h-60">
                  <table className="w-full text-left border-collapse">
                    <thead>
                      <tr className="text-slate-400 border-b border-slate-200 dark:border-slate-700">
                        <th className="py-1.5 pr-2">Name</th>
                        <th className="py-1.5 pr-2">Type / Model</th>
                        <th className="py-1.5 pr-2">IP</th>
                        <th className="py-1.5">Action</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100 dark:divide-slate-700/60">
                      {mistResult.devices.map((dev, i) => {
                        const key = `mist-${dev.id || dev.mac || i}`;
                        const importedId = importedKeys[key];
                        const ip = dev.ip || "0.0.0.0";
                        const hostname = dev.name || dev.mac || `mist-${i}`;
                        return (
                          <tr key={key}>
                            <td className="py-1.5 pr-2 font-semibold text-navy dark:text-white">{hostname}</td>
                            <td className="py-1.5 pr-2 font-mono">{dev.type} · {dev.model}</td>
                            <td className="py-1.5 pr-2 font-mono">{ip}</td>
                            <td className="py-1.5">
                              {importedId ? (
                                <Link to={`/devices/${importedId}`} className="text-risklow font-semibold underline">
                                  View
                                </Link>
                              ) : (
                                <button
                                  type="button"
                                  disabled={importingKey === key}
                                  onClick={() =>
                                    importCloudDevice(key, {
                                      hostname,
                                      ip_address: ip,
                                      vendor: "mist",
                                      model: dev.model,
                                      device_type: dev.type || "ap",
                                      cloud_provider: "mist",
                                      cloud_account_id: mistSiteId,
                                      cloud_resource_id: dev.id,
                                      api_endpoint: mistEndpoint,
                                    })
                                  }
                                  className="text-brandblue font-semibold hover:underline disabled:opacity-40"
                                >
                                  {importingKey === key ? "Importing…" : "+ Import"}
                                </button>
                              )}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
              {(mistResult.wlans?.length ?? 0) > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {mistResult.wlans.map((w, idx) => (
                    <span key={idx} className="px-2 py-0.5 rounded-full bg-slate-100 dark:bg-slate-700 text-[11px]">
                      {w.ssid} ({w.enabled ? "on" : "off"} · {w.auth?.type || "—"})
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}
        </form>
      </div>

      {/* S3 Telemetry Archival + Batch Poll Results */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <form
          onSubmit={runArchive}
          className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm space-y-3"
        >
          <h2 className="text-base font-semibold text-navy dark:text-white">AWS S3 Telemetry Archival (Athena)</h2>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <select
              value={archiveCategory}
              onChange={(e) => setArchiveCategory(e.target.value as "flows" | "syslog")}
              className="border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-900"
            >
              <option value="flows">NetFlow / sFlow</option>
              <option value="syslog">Syslog</option>
            </select>
            <input
              type="number"
              min={1}
              max={365}
              value={archiveDays}
              onChange={(e) => setArchiveDays(Number(e.target.value))}
              placeholder="Older than (days)"
              className="border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-900"
            />
            <input
              value={archiveBucket}
              onChange={(e) => setArchiveBucket(e.target.value)}
              placeholder="S3 Bucket (optional)"
              className="border border-slate-300 dark:border-slate-600 rounded-lg px-3 py-2 text-sm bg-white dark:bg-slate-900"
            />
          </div>
          <button
            type="submit"
            disabled={!admin || archiveBusy}
            className="text-xs font-semibold px-4 py-2 rounded-lg bg-brandblue text-white hover:bg-navy disabled:opacity-50"
          >
            {archiveBusy ? "Archiving…" : "Archive Aged Telemetry to S3"}
          </button>
          {archiveResult && (
            <p className="text-xs text-slate-600 dark:text-slate-300 font-mono">
              Archived: {archiveResult.archived} {archiveResult.s3_uri ? `→ ${archiveResult.s3_uri}` : ""}
            </p>
          )}
        </form>

        <div className="bg-white dark:bg-slate-800 rounded-xl border border-slate-200 dark:border-slate-700 p-5 shadow-sm">
          <h2 className="text-base font-semibold text-navy dark:text-white mb-2">Cloud Health Batch Poll Output</h2>
          {pollResult ? (
            pollResult.results.length === 0 ? (
              <p className="text-xs text-slate-400">No devices with Cloud API enabled in scope.</p>
            ) : (
              <div className="overflow-x-auto max-h-56">
                <table className="w-full text-left text-xs border-collapse">
                  <thead>
                    <tr className="text-slate-400 border-b border-slate-200 dark:border-slate-700">
                      <th className="py-1.5 pr-2">Device</th>
                      <th className="py-1.5 pr-2">Provider</th>
                      <th className="py-1.5 pr-2">Status</th>
                      <th className="py-1.5 pr-2">Latency</th>
                      <th className="py-1.5">Detail</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100 dark:divide-slate-700/60">
                    {pollResult.results.map((r) => (
                      <tr key={r.device_id}>
                        <td className="py-1.5 pr-2 font-semibold text-navy dark:text-white">
                          <Link to={`/devices/${r.device_id}`} className="hover:underline">
                            {r.hostname || r.device_id}
                          </Link>
                        </td>
                        <td className="py-1.5 pr-2 uppercase">{r.provider}</td>
                        <td className="py-1.5 pr-2">
                          <span className={r.success ? "text-risklow font-semibold" : "text-riskcrit font-semibold"}>
                            {r.success ? `OK (${r.http_status ?? 200})` : `FAIL (${r.http_status ?? "err"})`}
                          </span>
                        </td>
                        <td className="py-1.5 pr-2 font-mono">{r.execution_time_ms} ms</td>
                        <td className="py-1.5 text-slate-400 truncate max-w-[180px]">{r.error || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )
          ) : (
            <p className="text-xs text-slate-400">
              Click <b>Poll Cloud Health Batch</b> above to run concurrent health checks across all devices with{" "}
              <code>supports_cloud_api=true</code>.
            </p>
          )}
        </div>
      </div>
    </div>
  );
}
