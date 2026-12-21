import { useState } from "react";
import { api } from "../lib/api";
import { Device } from "../lib/types";
import PasswordInput from "./PasswordInput";

type FieldKind = "text" | "number" | "select" | "boolean" | "csv" | "json";
type FieldMode = "unchanged" | "set" | "clear";

interface BulkField {
  key: string;
  label: string;
  kind: FieldKind;
  nullable?: boolean;
  placeholder?: string;
  options?: { value: string; label: string }[];
}

interface FieldGroup {
  label: string;
  fields: BulkField[];
}

interface BulkEditResult {
  settingsUpdated: number;
  credentialsUpdated: number;
  failures: string[];
}

const enumOptions = (values: string[]) => values.map((value) => ({ value, label: value }));

const FIELD_GROUPS: FieldGroup[] = [
  {
    label: "Inventory",
    fields: [
      { key: "vendor", label: "Vendor", kind: "select", options: [
        { value: "cisco", label: "Cisco" }, { value: "juniper", label: "Juniper" },
        { value: "arista", label: "Arista" }, { value: "linux", label: "Linux" },
        { value: "tplink", label: "TP-Link" }, { value: "meraki", label: "Meraki" },
        { value: "mist", label: "Mist" }, { value: "aws", label: "AWS" },
        { value: "aruba", label: "Aruba" }, { value: "ubiquiti", label: "Ubiquiti" },
        { value: "fortinet", label: "Fortinet" }, { value: "paloalto", label: "Palo Alto" },
      ] },
      { key: "device_type", label: "Device type", kind: "text", nullable: true, placeholder: "switch, router, firewall…" },
      { key: "device_role", label: "Role", kind: "text", nullable: true, placeholder: "core, distribution, access…" },
      { key: "site", label: "Site", kind: "text", nullable: true },
      { key: "lifecycle_state", label: "Lifecycle", kind: "select", options: enumOptions(["staging", "production", "decommissioned"]) },
      { key: "block", label: "Block", kind: "text", nullable: true },
      { key: "data_center", label: "Data center", kind: "text", nullable: true },
      { key: "rack", label: "Rack", kind: "text", nullable: true },
      { key: "rack_position", label: "Rack position (U)", kind: "number", nullable: true },
      { key: "tags", label: "Tags", kind: "csv", nullable: true, placeholder: "comma-separated tags" },
      { key: "custom_fields", label: "Custom fields (JSON)", kind: "json", nullable: true, placeholder: '{"owner_team":"Network"}' },
      { key: "is_uplink", label: "WAN/uplink", kind: "boolean" },
      { key: "is_pinned_critical", label: "Pin as critical", kind: "boolean" },
    ],
  },
  {
    label: "SSH & SNMP",
    fields: [
      { key: "ssh_credential_ref", label: "SSH credential reference", kind: "text", nullable: true },
      { key: "supports_snmp", label: "Enable SNMP", kind: "boolean" },
      { key: "snmp_stack_aware", label: "Stack-aware SNMP", kind: "boolean" },
      { key: "snmp_version", label: "SNMP version", kind: "select", nullable: true, options: enumOptions(["v1", "v2c", "v3"]) },
      { key: "snmp_port", label: "SNMP port", kind: "number", nullable: true, placeholder: "161" },
      { key: "snmp_community_ref", label: "SNMP community reference", kind: "text", nullable: true },
      { key: "snmp_username", label: "SNMPv3 username", kind: "text", nullable: true },
      { key: "snmp_auth_credential_ref", label: "SNMP auth reference", kind: "text", nullable: true },
      { key: "snmp_privacy_credential_ref", label: "SNMP privacy reference", kind: "text", nullable: true },
      { key: "snmp_security_level", label: "SNMPv3 security", kind: "select", nullable: true, options: enumOptions(["noAuthNoPriv", "authNoPriv", "authPriv"]) },
      { key: "snmp_auth_protocol", label: "SNMPv3 auth protocol", kind: "select", nullable: true, options: enumOptions(["MD5", "SHA", "SHA224", "SHA256", "SHA384", "SHA512"]) },
      { key: "snmp_priv_protocol", label: "SNMPv3 privacy protocol", kind: "select", nullable: true, options: enumOptions(["DES", "3DES", "AES128", "AES192", "AES256"]) },
    ],
  },
  {
    label: "Management protocols",
    fields: [
      { key: "supports_netconf", label: "Enable NETCONF", kind: "boolean" },
      { key: "netconf_port", label: "NETCONF port", kind: "number", nullable: true, placeholder: "830" },
      { key: "netconf_use_lock", label: "Lock NETCONF datastore", kind: "boolean" },
      { key: "supports_restconf", label: "Enable RESTCONF", kind: "boolean" },
      { key: "restconf_url", label: "RESTCONF URL", kind: "text", nullable: true },
      { key: "supports_cloud_api", label: "Enable cloud API", kind: "boolean" },
      { key: "supports_ssm", label: "Enable AWS SSM", kind: "boolean" },
      { key: "cloud_provider", label: "Cloud provider", kind: "text", nullable: true },
      { key: "cloud_region", label: "Cloud region", kind: "text", nullable: true },
      { key: "cloud_account_id", label: "Cloud account ID", kind: "text", nullable: true },
      { key: "cloud_resource_id", label: "Cloud resource ID", kind: "text", nullable: true },
      { key: "api_endpoint", label: "API endpoint", kind: "text", nullable: true },
    ],
  },
  {
    label: "Metadata & polling",
    fields: [
      { key: "platform", label: "Platform", kind: "text", nullable: true },
      { key: "model", label: "Model", kind: "text", nullable: true },
      { key: "os_version", label: "OS version", kind: "text", nullable: true },
      { key: "capabilities", label: "Capabilities", kind: "text", nullable: true },
      { key: "is_simulated", label: "Simulated device", kind: "boolean" },
      { key: "lab_provider", label: "Lab provider", kind: "text", nullable: true },
      { key: "bootstrapped", label: "Bootstrapped", kind: "boolean" },
      { key: "snmp_poll_interval_seconds", label: "SNMP poll interval (seconds)", kind: "number", nullable: true },
      { key: "reachability_poll_interval_seconds", label: "Reachability poll interval (seconds)", kind: "number", nullable: true },
      { key: "enabled_health_checks", label: "Health checks", kind: "csv", nullable: true, placeholder: "comma-separated check names" },
    ],
  },
];

function errorText(err: any, fallback: string): string {
  const detail = err?.response?.data?.detail;
  return typeof detail === "string" ? detail : fallback;
}

export default function BulkEditDeviceModal({
  devices,
  onClose,
  onDone,
}: {
  devices: Device[];
  onClose: () => void;
  onDone: (result: BulkEditResult) => void;
}) {
  const [activeGroup, setActiveGroup] = useState(FIELD_GROUPS[0].label);
  const [modes, setModes] = useState<Record<string, FieldMode>>({});
  const [values, setValues] = useState<Record<string, string>>({});
  const [sshUsername, setSshUsername] = useState("");
  const [clearSshUsername, setClearSshUsername] = useState(false);
  const [sshPassword, setSshPassword] = useState("");
  const [snmpCommunity, setSnmpCommunity] = useState("");
  const [snmpV3Auth, setSnmpV3Auth] = useState("");
  const [snmpV3Priv, setSnmpV3Priv] = useState("");
  const [validationErrors, setValidationErrors] = useState<string[]>([]);
  const [pendingPatch, setPendingPatch] = useState<Record<string, unknown>>({});
  const [pendingLabels, setPendingLabels] = useState<string[]>([]);
  const [confirmStep, setConfirmStep] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState<BulkEditResult | null>(null);

  const hasCredentials = Boolean(clearSshUsername || sshUsername.trim() || sshPassword || snmpCommunity || snmpV3Auth || snmpV3Priv);
  const selectedFields = FIELD_GROUPS.flatMap((group) => group.fields)
    .filter((field) => (modes[field.key] ?? "unchanged") !== "unchanged");
  const hasChanges = selectedFields.length > 0 || hasCredentials;

  const preparePatch = () => {
    const patch: Record<string, unknown> = {};
    const labels: string[] = [];
    const errors: string[] = [];

    for (const field of FIELD_GROUPS.flatMap((group) => group.fields)) {
      const mode = modes[field.key] ?? "unchanged";
      if (mode === "unchanged") continue;
      if (mode === "clear") {
        patch[field.key] = null;
        labels.push(`${field.label} (clear)`);
        continue;
      }

      const raw = values[field.key] ?? "";
      if (field.kind === "boolean" || field.kind === "select") {
        if (!raw) {
          errors.push(`${field.label}: choose a value.`);
          continue;
        }
        patch[field.key] = field.kind === "boolean" ? raw === "true" : raw;
      } else if (field.kind === "number") {
        if (!raw.trim()) {
          errors.push(`${field.label}: enter a number or choose Clear.`);
          continue;
        }
        const number = Number(raw);
        if (!Number.isSafeInteger(number) || number < 0) {
          errors.push(`${field.label}: enter a valid non-negative whole number.`);
          continue;
        }
        if (field.key.endsWith("_port") && (number < 1 || number > 65535)) {
          errors.push(`${field.label}: enter a port from 1 to 65535.`);
          continue;
        }
        if (field.key === "rack_position" && number < 1) {
          errors.push("Rack position must be at least 1.");
          continue;
        }
        if (field.key.endsWith("_interval_seconds") && number < 1) {
          errors.push(`${field.label} must be at least 1 second.`);
          continue;
        }
        patch[field.key] = number;
      } else if (field.kind === "csv") {
        const entries = raw.split(",").map((entry) => entry.trim()).filter(Boolean);
        if (!entries.length) {
          errors.push(`${field.label}: enter at least one value or choose Clear.`);
          continue;
        }
        patch[field.key] = entries;
      } else if (field.kind === "json") {
        try {
          const parsed = JSON.parse(raw);
          if (!parsed || typeof parsed !== "object" || Array.isArray(parsed) ||
              Object.values(parsed).some((value) => typeof value !== "string")) {
            errors.push(`${field.label}: enter a JSON object with string values.`);
            continue;
          }
          patch[field.key] = parsed;
        } catch {
          errors.push(`${field.label}: enter valid JSON.`);
          continue;
        }
      } else {
        if (!raw.trim()) {
          errors.push(`${field.label}: enter a value or choose Clear.`);
          continue;
        }
        patch[field.key] = raw.trim();
      }
      labels.push(field.label);
    }

    if (sshUsername.trim() || clearSshUsername) labels.push(clearSshUsername ? "SSH username (clear)" : "SSH username");
    if (sshPassword) labels.push("SSH password");
    if (snmpCommunity) labels.push("SNMP community");
    if (snmpV3Auth) labels.push("SNMPv3 auth passphrase");
    if (snmpV3Priv) labels.push("SNMPv3 privacy passphrase");
    return { patch, labels, errors };
  };

  const continueToConfirm = () => {
    const prepared = preparePatch();
    setValidationErrors(prepared.errors);
    if (prepared.errors.length) return;
    setPendingPatch(prepared.patch);
    setPendingLabels(prepared.labels);
    setConfirmStep(true);
  };

  const submit = async () => {
    setSubmitting(true);
    const updatedSettings: string[] = [];
    const updatedCredentials = new Set<string>();
    const failures: string[] = [];

    if (Object.keys(pendingPatch).length) {
      for (const device of devices) {
        try {
          await api.patch<Device>(`/devices/${device.id}`, pendingPatch);
          updatedSettings.push(device.id);
        } catch (err: any) {
          failures.push(`${device.hostname}: ${errorText(err, "settings update failed")}`);
        }
      }
    }

    if (hasCredentials) {
      const params: Record<string, string> = {};
      if (clearSshUsername) params.ssh_username = "";
      else if (sshUsername.trim()) params.ssh_username = sshUsername.trim();
      if (sshPassword) params.ssh_password = sshPassword;
      if (snmpCommunity) params.snmp_community = snmpCommunity;
      if (snmpV3Auth) params.snmp_v3_auth_key = snmpV3Auth;
      if (snmpV3Priv) params.snmp_v3_priv_key = snmpV3Priv;

      try {
        const response = await api.post<{
          affected_device_ids: string[];
          failed: Record<string, string>;
        }>("/devices/bulk", {
          device_ids: devices.map((device) => device.id),
          action: "rotate_credentials",
          params,
        });
        response.data.affected_device_ids.forEach((id) => updatedCredentials.add(id));
        Object.entries(response.data.failed).forEach(([id, message]) => {
          failures.push(`${devices.find((device) => device.id === id)?.hostname ?? id}: ${message}`);
        });
      } catch (err: any) {
        failures.push(`Credential update: ${errorText(err, "failed for all selected devices")}`);
      }
    }

    const completed: BulkEditResult = {
      settingsUpdated: updatedSettings.length,
      credentialsUpdated: updatedCredentials.size,
      failures,
    };
    setResult(completed);
    setSubmitting(false);
    onDone(completed);
  };

  const renderControl = (field: BulkField) => {
    const mode = modes[field.key] ?? "unchanged";
    const controlClass = "w-full rounded-md border border-slate-300 dark:border-slate-600 bg-white dark:bg-slate-900 px-2 py-1.5 text-xs disabled:opacity-50";
    const options = field.kind === "boolean"
      ? [{ value: "true", label: "Enabled" }, { value: "false", label: "Disabled" }]
      : field.options ?? [];

    return (
      <div key={field.key} className="grid gap-2 border-b border-slate-100 dark:border-slate-700 py-2 sm:grid-cols-[minmax(140px,0.8fr)_110px_minmax(0,1.6fr)] sm:items-center">
        <label htmlFor={`bulk-${field.key}`} className="text-xs font-medium text-slate-600 dark:text-slate-300">
          {field.label}
        </label>
        <select
          aria-label={`${field.label} edit mode`}
          value={mode}
          disabled={submitting}
          onChange={(event) => {
            setModes((current) => ({ ...current, [field.key]: event.target.value as FieldMode }));
            setValidationErrors([]);
          }}
          className={controlClass}
        >
          <option value="unchanged">No change</option>
          <option value="set">Set value</option>
          {field.nullable && <option value="clear">Clear</option>}
        </select>
        {mode === "clear" ? (
          <span className="text-xs text-amber-700 dark:text-amber-300">Will clear this value on selected devices.</span>
        ) : mode === "set" && (field.kind === "select" || field.kind === "boolean") ? (
          <select
            id={`bulk-${field.key}`}
            value={values[field.key] ?? ""}
            disabled={submitting}
            onChange={(event) => setValues((current) => ({ ...current, [field.key]: event.target.value }))}
            className={controlClass}
          >
            <option value="">Choose…</option>
            {options.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
          </select>
        ) : mode === "set" && field.kind === "json" ? (
          <textarea
            id={`bulk-${field.key}`}
            value={values[field.key] ?? ""}
            disabled={submitting}
            onChange={(event) => setValues((current) => ({ ...current, [field.key]: event.target.value }))}
            placeholder={field.placeholder}
            rows={3}
            className={controlClass}
          />
        ) : mode === "set" ? (
          <input
            id={`bulk-${field.key}`}
            type={field.kind === "number" ? "number" : "text"}
            min={field.kind === "number" ? 0 : undefined}
            value={values[field.key] ?? ""}
            disabled={submitting}
            onChange={(event) => setValues((current) => ({ ...current, [field.key]: event.target.value }))}
            placeholder={field.placeholder ?? (field.kind === "csv" ? "comma-separated values" : "")}
            className={controlClass}
          />
        ) : (
          <span className="text-xs text-slate-400">Current value will be retained.</span>
        )}
      </div>
    );
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-navy/60 px-4 py-6">
      <div className="flex max-h-[92vh] w-full max-w-4xl flex-col overflow-hidden rounded-xl bg-white shadow-xl dark:bg-slate-800">
        <div className="flex items-start justify-between gap-4 border-b border-slate-200 p-5 dark:border-slate-700">
          <div>
            <h3 className="font-semibold text-navy dark:text-white">
              Bulk Edit Device Details — {devices.length} device{devices.length === 1 ? "" : "s"}
            </h3>
            <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
              Set the same values on every selected device. Unchanged fields stay as they are; use Clear to remove an optional value.
              Hostname, management IP, serial number, and per-device lab/console identifiers are excluded.
            </p>
          </div>
          {!result && (
            <button onClick={onClose} disabled={submitting} className="text-lg leading-none text-slate-400 hover:text-slate-600 disabled:opacity-50">
              ✕
            </button>
          )}
        </div>

        {result ? (
          <div className="space-y-4 overflow-y-auto p-5">
            <div className="rounded-lg border border-slate-200 bg-slate-50 p-3 text-sm dark:border-slate-700 dark:bg-slate-900">
              Updated settings on {result.settingsUpdated} device{result.settingsUpdated === 1 ? "" : "s"} and credentials on{" "}
              {result.credentialsUpdated} device{result.credentialsUpdated === 1 ? "" : "s"}.
            </div>
            {result.failures.length > 0 && (
              <div className="rounded-lg border border-red-200 bg-red-50 p-3 text-xs text-red-700 dark:border-red-800 dark:bg-red-950/40 dark:text-red-300">
                <p className="font-semibold">Some updates failed:</p>
                <ul className="mt-1 list-inside list-disc space-y-1">
                  {result.failures.map((failure) => <li key={failure}>{failure}</li>)}
                </ul>
              </div>
            )}
            <div className="flex justify-end">
              <button onClick={onClose} className="rounded-lg bg-brandblue px-4 py-2 text-xs font-semibold text-white hover:bg-navy">
                Done
              </button>
            </div>
          </div>
        ) : (
          <>
            <div className="flex gap-1 overflow-x-auto border-b border-slate-200 px-5 pt-3 dark:border-slate-700">
              {FIELD_GROUPS.map((group) => (
                <button
                  key={group.label}
                  onClick={() => setActiveGroup(group.label)}
                  className={`whitespace-nowrap rounded-t-md px-3 py-2 text-xs font-semibold ${
                    activeGroup === group.label
                      ? "bg-blue-50 text-brandblue dark:bg-slate-900"
                      : "text-slate-500 hover:bg-slate-50 dark:hover:bg-slate-700"
                  }`}
                >
                  {group.label}
                </button>
              ))}
            </div>

            <div className="overflow-y-auto p-5">
              <div className="space-y-1">
                {FIELD_GROUPS.find((group) => group.label === activeGroup)?.fields.map(renderControl)}
              </div>

              {activeGroup === "SSH & SNMP" && (
                <section className="mt-5 space-y-3 rounded-lg border border-slate-200 p-3 dark:border-slate-700">
                  <div>
                    <h4 className="text-xs font-bold uppercase tracking-wide text-slate-500">Credential rotation</h4>
                    <p className="mt-1 text-[11px] text-slate-400">
                      Leave secret inputs blank to keep existing credentials. Supplied credentials overwrite the same secret on all selected devices.
                    </p>
                  </div>
                  <input
                    value={sshUsername}
                    onChange={(event) => {
                      setSshUsername(event.target.value);
                      setClearSshUsername(false);
                    }}
                    disabled={submitting}
                    autoComplete="off"
                    placeholder="New SSH username (blank keeps current)"
                    className="w-full rounded-md border border-slate-300 px-2 py-1.5 text-xs dark:border-slate-600 dark:bg-slate-900"
                  />
                  <label className="flex items-center gap-2 text-[11px] text-slate-600 dark:text-slate-300">
                    <input
                      type="checkbox"
                      checked={clearSshUsername}
                      disabled={submitting}
                      onChange={(event) => {
                        setClearSshUsername(event.target.checked);
                        if (event.target.checked) setSshUsername("");
                      }}
                    />
                    Clear SSH username on selected devices
                  </label>
                  <PasswordInput
                    value={sshPassword}
                    onChange={(event) => setSshPassword(event.target.value)}
                    disabled={submitting}
                    autoComplete="new-password"
                    placeholder="New SSH password (blank keeps current)"
                    className="w-full rounded-md border border-slate-300 px-2 py-1.5 text-xs dark:border-slate-600 dark:bg-slate-900"
                  />
                  <PasswordInput
                    value={snmpCommunity}
                    onChange={(event) => setSnmpCommunity(event.target.value)}
                    disabled={submitting}
                    autoComplete="off"
                    placeholder="New SNMP v1/v2c community (blank keeps current)"
                    className="w-full rounded-md border border-slate-300 px-2 py-1.5 text-xs dark:border-slate-600 dark:bg-slate-900"
                  />
                  <PasswordInput
                    value={snmpV3Auth}
                    onChange={(event) => setSnmpV3Auth(event.target.value)}
                    disabled={submitting}
                    autoComplete="new-password"
                    placeholder="New SNMPv3 auth passphrase (blank keeps current)"
                    className="w-full rounded-md border border-slate-300 px-2 py-1.5 text-xs dark:border-slate-600 dark:bg-slate-900"
                  />
                  <PasswordInput
                    value={snmpV3Priv}
                    onChange={(event) => setSnmpV3Priv(event.target.value)}
                    disabled={submitting}
                    autoComplete="new-password"
                    placeholder="New SNMPv3 privacy passphrase (blank keeps current)"
                    className="w-full rounded-md border border-slate-300 px-2 py-1.5 text-xs dark:border-slate-600 dark:bg-slate-900"
                  />
                </section>
              )}

              {validationErrors.length > 0 && (
                <div className="mt-4 rounded-lg border border-red-200 bg-red-50 p-3 text-xs text-red-700 dark:border-red-800 dark:bg-red-950/40 dark:text-red-300">
                  <ul className="list-inside list-disc space-y-1">
                    {validationErrors.map((error) => <li key={error}>{error}</li>)}
                  </ul>
                </div>
              )}

              <div className="mt-5 flex justify-end gap-2">
                <button onClick={onClose} disabled={submitting} className="px-3 py-2 text-xs font-semibold text-slate-500 disabled:opacity-50">
                  Cancel
                </button>
                <button
                  onClick={continueToConfirm}
                  disabled={!hasChanges || submitting}
                  className="rounded-lg bg-brandblue px-4 py-2 text-xs font-semibold text-white hover:bg-navy disabled:opacity-50"
                >
                  Continue
                </button>
              </div>
            </div>
          </>
        )}

        {confirmStep && !result && (
          <div className="absolute inset-0 z-10 flex items-center justify-center bg-navy/60 p-4">
            <div className="w-full max-w-lg space-y-4 rounded-xl bg-white p-5 shadow-xl dark:bg-slate-800">
              <h3 className="font-semibold text-navy dark:text-white">Confirm bulk edit</h3>
              <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300">
                <p className="font-semibold">
                  This will overwrite {pendingLabels.join(", ")} on {devices.length} selected device{devices.length === 1 ? "" : "s"}.
                </p>
                <p className="mt-1">Secret values are not shown here. This action may affect device connectivity and cannot be undone.</p>
              </div>
              <div className="flex justify-end gap-2">
                <button onClick={() => setConfirmStep(false)} disabled={submitting} className="px-3 py-2 text-xs font-semibold text-slate-500 disabled:opacity-50">
                  Back
                </button>
                <button
                  onClick={submit}
                  disabled={submitting}
                  className="rounded-lg bg-riskcrit px-4 py-2 text-xs font-semibold text-white hover:bg-red-700 disabled:opacity-50"
                >
                  {submitting ? "Updating…" : `Apply to ${devices.length} device${devices.length === 1 ? "" : "s"}`}
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
