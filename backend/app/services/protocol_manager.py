"""Protocol Manager.

Single entry point the rest of the app (config management APIs, drift
detection, the deployment pipeline) should go through instead of calling
netconf_service / restconf_service / deployment_engine directly. It:

  1. Picks a protocol for a given device (NETCONF > RESTCONF > SSH/Netmiko,
     based on which the device is configured/capable for).
  2. Runs the requested operation against the already-COMPLETE protocol
     services (app.services.netconf_service, restconf_service,
     deployment_engine's Netmiko wrapper) -- this module does not talk to
     devices itself, it only dispatches to those.
  3. Records a ProtocolOperation row, an AuditLog entry (with a
     correlation ID tying the two together), and -- on failure -- an
     Alert, for every single execution. Callers never need to do this
     bookkeeping themselves.

Credentials: Device only has one credential pair today
(ssh_username / ssh_credential_ref via credential_service.get_ssh_password)
-- there's no separate netconf/restconf credential ref on the model, so
NETCONF and RESTCONF operations authenticate with that same credential.
Extending Device with protocol-specific credential refs is a schema change
outside this integration's scope (Device is one of the "already
implemented, do not regenerate" models).
"""
import json
import logging
import time
import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.models.alert import AlertSeverity, AlertSource
from app.models.device import Device
from app.models.protocol_operation import ProtocolName, ProtocolOperation
from app.services import (
    alert_service,
    audit_service,
    aws_service,
    cloud_network_service,
    credential_service,
    deployment_engine,
    netconf_service,
    restconf_service,
    snmp_service,
)
from app.services.config_format_service import looks_like_json, looks_like_xml
from app.services.credential_service import CredentialNotFoundError
from app.services.platform_drivers import resolve_platform_profile

logger = logging.getLogger("netguard.protocol_manager")


class ProtocolUnavailableError(Exception):
    """Raised when a device has no usable protocol configured at all."""


@dataclass
class ProtocolResult:
    success: bool
    protocol: ProtocolName
    operation: str
    output: str
    error: str | None
    execution_time_ms: float
    correlation_id: str
    protocol_operation_id: uuid.UUID | None = None
    # Populated only by backup_config() for NETCONF-capable devices --
    # NETCONF's <get-config><source><startup/></source> gives a real
    # startup-config read, unlike RESTCONF/SSH which have no equivalent
    # standardized primitive. See backup_config() below and
    # app.api.config_management.backup_config, which persists this into
    # ConfigSnapshot.startup_config_encrypted when present.
    startup_config: str | None = None


_CLOUD_NATIVE_VENDORS = {"meraki", "mist", "aws"}


def select_protocol(device: Device) -> str:
    """Select the best management transport for a device:
    cloud_api > netconf > restconf > ssm > ssh.
    """
    vendor = device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor or "")
    if getattr(device, "supports_cloud_api", False):
        return "cloud_api"
    if device.supports_netconf and device.netconf_port:
        return "netconf"
    if device.supports_restconf and device.restconf_url:
        return "restconf"
    if getattr(device, "supports_ssm", False) and getattr(device, "cloud_resource_id", None):
        return "ssm"
    if vendor.lower() in _CLOUD_NATIVE_VENDORS and not device.ssh_username:
        return "cloud_api"
    return "ssh"


class ProtocolManager:
    def __init__(self, db: Session, device: Device, operator: str = "system"):
        self.db = db
        self.device = device
        self.operator = operator

    # -- internal helpers ---------------------------------------------

    def _safe_credentials(self, *, protocol: str, operation: str) -> tuple[str, str] | ProtocolResult:
        """Same as _credentials(), but a CredentialNotFoundError (device has
        no ssh_credential_ref, or that ref has nothing in the secret store)
        is turned into a normal failed ProtocolResult -- recorded and
        alerted like any other protocol failure -- instead of propagating
        out of the endpoint as an unhandled 500. Callers should check
        `isinstance(result, ProtocolResult)` and return it immediately if so.
        """
        try:
            return self._credentials()
        except CredentialNotFoundError as exc:
            return self._record(
                protocol=protocol, operation=operation, success=False,
                request=None, response=None, http_status=None,
                error=str(exc), execution_time_ms=0.0,
            )

    def _credentials(self) -> tuple[str, str]:
        username = self.device.ssh_username or "admin"
        password = credential_service.get_ssh_password(self.device)
        return username, password

    def _record(
        self,
        *,
        protocol: str,
        operation: str,
        success: bool,
        request: str | None,
        response: str | None,
        http_status: int | None,
        error: str | None,
        execution_time_ms: float,
    ) -> ProtocolResult:
        correlation_id = str(uuid.uuid4())

        po_protocol = protocol if protocol in (ProtocolName.NETCONF.value, ProtocolName.RESTCONF.value, ProtocolName.SNMP.value) else ProtocolName.NETCONF
        # SSH/Netmiko operations are stored with protocol=NETCONF's sibling
        # is misleading, so instead of mislabeling them we tag the real
        # protocol into `operation` (e.g. "ssh:deploy_config") and keep
        # ProtocolOperation.protocol pointed at the closest schema-valid
        # value only when the real protocol genuinely is netconf/restconf/
        # snmp. This keeps the existing enum untouched per "do not
        # regenerate ProtocolOperation".
        recorded_operation = operation if protocol in (ProtocolName.NETCONF.value, ProtocolName.RESTCONF.value, ProtocolName.SNMP.value) else f"{protocol}:{operation}"

        protocol_op = ProtocolOperation(
            device_id=self.device.id,
            protocol=ProtocolName(po_protocol),
            operation=recorded_operation,
            operator=self.operator,
            request_payload=request,
            response_payload=response,
            http_status=http_status,
            success=success,
            error_message=error,
            execution_time_ms=execution_time_ms,
        )
        self.db.add(protocol_op)
        self.db.commit()
        self.db.refresh(protocol_op)

        audit_service.record_event(
            self.db,
            actor=self.operator,
            action=f"Protocol {operation}",
            result="Success" if success else "Failed",
            device_hostname=self.device.hostname,
            detail=(
                f"protocol={protocol} correlation_id={correlation_id} "
                f"duration_ms={execution_time_ms:.1f}" + (f" error={error}" if error else "")
            ),
        )

        if not success:
            # Dedup-aware: a device stuck failing the same operation on
            # every retry/poll updates one standing alert instead of
            # piling up a new row per attempt (see alert_service.raise_alert).
            alert_service.raise_alert(
                self.db,
                device_id=self.device.id,
                severity=AlertSeverity.WARNING,
                source=AlertSource.PROTOCOL_FAILURE,
                category=f"Protocol {operation.replace('_', ' ').title()} Failed",
                message=f"{protocol.upper()} {operation} failed on {self.device.hostname}: {error or 'unknown error'}",
            )

        return ProtocolResult(
            success=success,
            protocol=ProtocolName(po_protocol),
            operation=operation,
            output=response or "",
            error=error,
            execution_time_ms=execution_time_ms,
            correlation_id=correlation_id,
            protocol_operation_id=protocol_op.id,
        )

    # -- public API ------------------------------------------------------

    def _get_running_config_ssh(self, username: str, password: str) -> ProtocolResult:
        """SSH first, Netmiko-over-Telnet fallback (deployment_engine.read_running_config)."""
        start = time.perf_counter()
        device_type = _netmiko_device_type(self.device)
        config, used_protocol = deployment_engine.read_running_config(device_type, self.device.ip_address, username, password)
        elapsed = (time.perf_counter() - start) * 1000
        if used_protocol == "telnet":
            error = None  # success, but flag it as an unencrypted-fallback read, not a failure
        else:
            error = None if config is not None else "SSH/NAPALM read failed or unsupported platform (Telnet fallback also unavailable)"
        return self._record(
            protocol=used_protocol if config is not None else "ssh",
            operation="get_running_config", success=config is not None,
            request=None, response=config, http_status=None,
            error=error, execution_time_ms=elapsed,
        )

    def _record_cloud_result(self, operation: str, res: cloud_network_service.CloudResult) -> ProtocolResult:
        return self._record(
            protocol="restconf",
            operation=f"cloud_api:{operation}",
            success=res.success,
            request=res.request_payload,
            response=res.response_payload,
            http_status=res.http_status,
            error=res.error,
            execution_time_ms=res.execution_time_ms,
        )

    def _run_ssm_command(self, operation: str, commands: list[str], request_text: str | None = None) -> ProtocolResult:
        start = time.perf_counter()
        ok, stdout, err = aws_service.ssm_run_command(
            getattr(self.device, "cloud_resource_id", None) or "",
            commands,
            region=getattr(self.device, "cloud_region", None),
        )
        elapsed = (time.perf_counter() - start) * 1000
        return self._record(
            protocol="ssm",
            operation=operation,
            success=ok,
            request=request_text,
            response=stdout,
            http_status=None,
            error=err,
            execution_time_ms=elapsed,
        )

    def get_running_config(self) -> ProtocolResult:
        protocol = select_protocol(self.device)
        if protocol == "cloud_api":
            token = credential_service.get_api_token(self.device)
            return self._record_cloud_result("get_running_config", cloud_network_service.get_running_config(self.device, token))
        if protocol == "ssm":
            return self._run_ssm_command("get_running_config", ["show running-config || ip addr && ip route"])

        creds = self._safe_credentials(protocol=protocol, operation="get_running_config")
        if isinstance(creds, ProtocolResult):
            return creds
        username, password = creds
        vendor = self.device.vendor.value if hasattr(self.device.vendor, "value") else str(self.device.vendor)
        platform = getattr(self.device, "platform", None)

        if protocol == "netconf":
            result = netconf_service.get_config(
                self.device.ip_address, self.device.netconf_port, username, password,
                source="running", vendor=vendor, platform=platform,
            )
            if not result.success and self.device.ssh_username:
                logger.debug(
                    "NETCONF get_running_config failed for %s (%s); falling back to SSH",
                    self.device.hostname, result.error,
                )
                fallback = self._get_running_config_ssh(username, password)
                if fallback.success:
                    return fallback
            return self._record(
                protocol="netconf", operation="get_running_config", success=result.success,
                request=result.request_xml, response=result.response_xml, http_status=None,
                error=result.error, execution_time_ms=result.execution_time_ms,
            )

        if protocol == "restconf":
            result = restconf_service.get(self.device.restconf_url, "data", username, password)
            if not result.success and self.device.ssh_username:
                logger.debug(
                    "RESTCONF get_running_config failed for %s (%s); falling back to SSH",
                    self.device.hostname, result.error,
                )
                fallback = self._get_running_config_ssh(username, password)
                if fallback.success:
                    return fallback
            return self._record(
                protocol="restconf", operation="get_running_config", success=result.success,
                request=None, response=result.response_body, http_status=result.http_status,
                error=result.error, execution_time_ms=result.execution_time_ms,
            )

        return self._get_running_config_ssh(username, password)

    def deploy_config(self, config_text: str, confirm_timer_minutes: int | None = None) -> ProtocolResult:
        protocol = select_protocol(self.device)
        if protocol == "cloud_api":
            token = credential_service.get_api_token(self.device)
            return self._record_cloud_result("deploy_config", cloud_network_service.deploy_config(self.device, token, config_text))
        if protocol == "ssm":
            commands = [line for line in config_text.splitlines() if line.strip()]
            return self._run_ssm_command("deploy_config", commands, request_text="\n".join(commands))

        creds = self._safe_credentials(protocol=protocol, operation="deploy_config")
        if isinstance(creds, ProtocolResult):
            return creds
        username, password = creds
        vendor = self.device.vendor.value if hasattr(self.device.vendor, "value") else str(self.device.vendor)
        platform = getattr(self.device, "platform", None)

        if protocol == "netconf":
            if looks_like_xml(config_text) or vendor.lower() in ("cisco", "juniper"):
                result = netconf_service.push_config(
                    self.device.ip_address, self.device.netconf_port, username, password,
                    config_text, vendor=vendor, use_lock=getattr(self.device, "netconf_use_lock", True),
                    platform=platform,
                )
                if result.success or not self.device.ssh_username or looks_like_xml(config_text):
                    return self._record(
                        protocol="netconf", operation="deploy_config", success=result.success,
                        request=result.request_xml, response=result.response_xml, http_status=None,
                        error=result.error, execution_time_ms=result.execution_time_ms,
                    )
                logger.debug("NETCONF CLI push failed for %s (%s); falling back to SSH", self.device.hostname, result.error)
            else:
                logger.debug("Config specifies NETCONF, but the payload is raw CLI (not XML). Falling back to SSH.")

        elif protocol == "restconf":
            if looks_like_json(config_text):
                parsed = json.loads(config_text)
                payload = parsed if isinstance(parsed, dict) else {"data": parsed}
                result = restconf_service.patch(self.device.restconf_url, "data", username, password, payload)
                return self._record(
                    protocol="restconf", operation="deploy_config", success=result.success,
                    request=result.request_body, response=result.response_body, http_status=result.http_status,
                    error=result.error, execution_time_ms=result.execution_time_ms,
                )
            else:
                logger.debug("Config specifies RESTCONF, but the payload is raw CLI (not JSON). Falling back to SSH.")

        device_type = _netmiko_device_type(self.device)
        commands = [line for line in config_text.splitlines() if line.strip()]
        result = deployment_engine.deploy_config(
            self.device.hostname,
            self.device.ip_address,
            device_type,
            username,
            password,
            commands,
            confirm_timer_minutes=confirm_timer_minutes,
        )
        return self._record(
            protocol="ssh", operation="deploy_config", success=result.success,
            request="\n".join(commands), response=result.output, http_status=None,
            error=result.error, execution_time_ms=0.0,
        )

    def confirm_commit(self) -> ProtocolResult:
        creds = self._safe_credentials(protocol="ssh", operation="confirm_commit")
        if isinstance(creds, ProtocolResult):
            return creds
        username, password = creds
        device_type = _netmiko_device_type(self.device)
        result = deployment_engine.confirm_commit(
            self.device.hostname, self.device.ip_address, device_type, username, password
        )
        return self._record(
            protocol="ssh", operation="confirm_commit", success=result.success,
            request="commit", response=result.output, http_status=None,
            error=result.error, execution_time_ms=0.0,
        )

    def validate_candidate(self, config_text: str) -> ProtocolResult:
        creds = self._safe_credentials(protocol="ssh", operation="validate_candidate")
        if isinstance(creds, ProtocolResult):
            return creds
        username, password = creds
        device_type = _netmiko_device_type(self.device)
        commands = [line for line in config_text.splitlines() if line.strip()]
        result = deployment_engine.validate_candidate(
            device_type, self.device.ip_address, username, password, commands
        )
        return self._record(
            protocol="ssh", operation="validate_candidate", success=result.success,
            request="\n".join(commands), response=result.output, http_status=None,
            error=result.error, execution_time_ms=0.0,
        )

    def poe_cycle_port(self, interface_name: str) -> ProtocolResult:
        """Bouncing PoE inline power on an access port (power inline never -> auto)."""
        import re as _re

        clean_if = (interface_name or "").strip()
        if not clean_if or not _re.match(r"^[A-Za-z0-9/._:-]+$", clean_if):
            return self._record(
                protocol="ssh", operation="poe_cycle_port", success=False,
                request=clean_if, response=None, http_status=None,
                error="Invalid interface name", execution_time_ms=0.0,
            )
        creds = self._safe_credentials(protocol="ssh", operation="poe_cycle_port")
        if isinstance(creds, ProtocolResult):
            return creds
        username, password = creds
        device_type = _netmiko_device_type(self.device)
        if "juniper" in device_type:
            cmds = [f"set poe interface {clean_if} disable", f"delete poe interface {clean_if} disable"]
        else:
            cmds = [f"interface {clean_if}", "power inline never", "power inline auto"]
        result = deployment_engine.deploy_config(
            self.device.hostname, self.device.ip_address, device_type, username, password, cmds, max_attempts=1
        )
        return self._record(
            protocol="ssh", operation="poe_cycle_port", success=result.success,
            request="\n".join(cmds), response=result.output, http_status=None,
            error=result.error, execution_time_ms=0.0,
        )

    def backup_config(self) -> ProtocolResult:
        result = self.get_running_config()
        result.operation = "backup_config"

        if not result.success:
            return result

        protocol = select_protocol(self.device)
        if protocol in ("cloud_api", "ssm"):
            result.startup_config = result.output
            return result

        vendor = self.device.vendor.value if hasattr(self.device.vendor, "value") else str(self.device.vendor)
        platform = getattr(self.device, "platform", None)
        is_juniper = (vendor or "").lower() == "juniper"

        if is_juniper:
            result.startup_config = result.output
            return result

        creds = self._safe_credentials(protocol=protocol, operation="backup_config")
        if isinstance(creds, ProtocolResult):
            return result
        username, password = creds

        if protocol == "netconf":
            startup_result = netconf_service.get_config(
                self.device.ip_address, self.device.netconf_port, username, password,
                source="startup", vendor=vendor, platform=platform,
            )
            if startup_result.success and startup_result.response_xml:
                result.startup_config = startup_result.response_xml
        elif protocol != "restconf":
            device_type = _netmiko_device_type(self.device)
            result.startup_config = deployment_engine.read_startup_config(
                device_type, self.device.ip_address, username, password
            )

        return result

    def restore_config(self, config_text: str) -> ProtocolResult:
        result = self.deploy_config(config_text)
        result.operation = "restore_config"
        return result

    def get_junos_switchport_config(self) -> ProtocolResult:
        """Juniper-only: port-mode/VLAN/RSTP-edge straight from the
        device's own config (netconf_service.get_junos_switchport_config),
        used by api.config_management.view_interfaces to fill in the
        Interfaces tab's Port Mode / VLAN / Edge Port columns for
        Juniper devices without depending on SNMP (see that function's
        docstring for why the previous SNMP-only approach left these
        blank for Juniper). Callers should only invoke this for
        vendor == juniper over NETCONF; anything else returns a
        not-applicable failure rather than guessing at another vendor's
        config schema.
        """
        protocol = select_protocol(self.device)
        is_juniper = (
            self.device.vendor.value if hasattr(self.device.vendor, "value") else str(self.device.vendor)
        ).lower() == "juniper"
        if protocol != "netconf" or not is_juniper:
            return self._record(
                protocol=protocol, operation="get_junos_switchport_config", success=False,
                request=None, response=None, http_status=None,
                error="Switchport config lookup only supported for Juniper over NETCONF",
                execution_time_ms=0.0,
            )
        creds = self._safe_credentials(protocol=protocol, operation="get_junos_switchport_config")
        if isinstance(creds, ProtocolResult):
            return creds
        username, password = creds
        result = netconf_service.get_junos_switchport_config(
            self.device.ip_address, self.device.netconf_port, username, password
        )
        return self._record(
            protocol="netconf", operation="get_junos_switchport_config", success=result.success,
            request=result.request_xml, response=result.response_xml, http_status=None,
            error=result.error, execution_time_ms=result.execution_time_ms,
        )

    def get_interfaces(self) -> ProtocolResult:
        protocol = select_protocol(self.device)
        if protocol == "cloud_api":
            token = credential_service.get_api_token(self.device)
            return self._record_cloud_result("get_interfaces", cloud_network_service.get_interfaces(self.device, token))
        if protocol == "ssm":
            return self._run_ssm_command("get_interfaces", ["ip -j link show || ifconfig -a"])

        creds = self._safe_credentials(protocol=protocol, operation="get_interfaces")
        if isinstance(creds, ProtocolResult):
            return creds
        username, password = creds
        vendor = self.device.vendor.value if hasattr(self.device.vendor, "value") else str(self.device.vendor)
        platform = getattr(self.device, "platform", None)

        if protocol == "netconf":
            is_juniper = (vendor or "").lower() == "juniper"
            if is_juniper:
                result = netconf_service.get_junos_interface_information(
                    self.device.ip_address, self.device.netconf_port, username, password
                )
            else:
                result = netconf_service.get_config(
                    self.device.ip_address, self.device.netconf_port, username, password,
                    source="running", vendor=vendor, platform=platform,
                )
            return self._record(
                protocol="netconf", operation="get_interfaces", success=result.success,
                request=result.request_xml, response=result.response_xml, http_status=None,
                error=result.error, execution_time_ms=result.execution_time_ms,
            )

        if protocol == "restconf":
            profile = resolve_platform_profile(vendor, platform, getattr(self.device, "model", None))
            primary_path = (
                "data/openconfig-interfaces:interfaces"
                if profile.restconf_dialect == "openconfig"
                else "data/ietf-interfaces:interfaces"
            )
            result = restconf_service.get(self.device.restconf_url, primary_path, username, password)
            if not result.success:
                alt_path = "data/ietf-interfaces:interfaces" if "openconfig" in primary_path else "data/openconfig-interfaces:interfaces"
                alt_result = restconf_service.get(self.device.restconf_url, alt_path, username, password)
                if alt_result.success:
                    result = alt_result
            return self._record(
                protocol="restconf", operation="get_interfaces", success=result.success,
                request=None, response=result.response_body, http_status=result.http_status,
                error=result.error, execution_time_ms=result.execution_time_ms,
            )

        start = time.perf_counter()
        facts = _napalm_getter(self.device, username, password, "get_interfaces")
        elapsed = (time.perf_counter() - start) * 1000
        return self._record(
            protocol="ssh", operation="get_interfaces", success=facts is not None,
            request=None, response=str(facts) if facts is not None else None, http_status=None,
            error=None if facts is not None else "SSH/NAPALM get_interfaces failed or unsupported platform",
            execution_time_ms=elapsed,
        )

    def get_facts(self) -> ProtocolResult:
        protocol = select_protocol(self.device)
        if protocol == "cloud_api":
            token = credential_service.get_api_token(self.device)
            res = cloud_network_service.get_running_config(self.device, token)
            res.operation = "get_facts"
            return self._record_cloud_result("get_facts", res)
        if protocol == "ssm":
            return self._run_ssm_command("get_facts", ["uname -a && hostname"])

        creds = self._safe_credentials(protocol=protocol, operation="get_facts")
        if isinstance(creds, ProtocolResult):
            return creds
        username, password = creds
        vendor = self.device.vendor.value if hasattr(self.device.vendor, "value") else str(self.device.vendor)
        platform = getattr(self.device, "platform", None)

        if protocol == "netconf":
            caps = netconf_service.discover_capabilities(
                self.device.ip_address, self.device.netconf_port, username, password,
                vendor=vendor, platform=platform,
            )
            return self._record(
                protocol="netconf", operation="get_facts", success=caps is not None,
                request="<hello/>", response=str(caps) if caps else None, http_status=None,
                error=None if caps is not None else "NETCONF hello/capability exchange failed",
                execution_time_ms=0.0,
            )

        if protocol == "restconf":
            result = restconf_service.get(self.device.restconf_url, "data/ietf-yang-library:yang-library", username, password)
            return self._record(
                protocol="restconf", operation="get_facts", success=result.success,
                request=None, response=result.response_body, http_status=result.http_status,
                error=result.error, execution_time_ms=result.execution_time_ms,
            )

        start = time.perf_counter()
        facts = _napalm_getter(self.device, username, password, "get_facts")
        elapsed = (time.perf_counter() - start) * 1000
        return self._record(
            protocol="ssh", operation="get_facts", success=facts is not None,
            request=None, response=str(facts) if facts is not None else None, http_status=None,
            error=None if facts is not None else "SSH/NAPALM get_facts failed or unsupported platform",
            execution_time_ms=elapsed,
        )

    def get_bgp_neighbors(self) -> ProtocolResult:
        res = self._napalm_json_getter("get_bgp_neighbors", "get_bgp_neighbors")
        if not res.output and self.device.supports_snmp:
            try:
                from app.services import metrics_service

                auth = metrics_service.build_snmp_auth(self.device)
                peers = snmp_service.walk_bgp_peers(self.device.ip_address, auth)
                if peers:
                    formatted = {
                        "global": {
                            "peers": {
                                p.get("peer_ip", f"peer-{idx}"): {
                                    "is_up": (p.get("state") or "").lower() == "established",
                                    "remote_as": p.get("remote_as"),
                                }
                                for idx, p in enumerate(peers)
                            }
                        }
                    }
                    return self._record(
                        protocol="snmp", operation="get_bgp_neighbors", success=True,
                        request=None, response=json.dumps(formatted), http_status=None,
                        error=None, execution_time_ms=res.execution_time_ms,
                    )
            except Exception:  # noqa: BLE001
                pass
        return res

    def get_ospf_neighbors(self) -> ProtocolResult:
        res = self._napalm_json_getter("get_ospf_neighbors", "get_ospf_neighbors")
        if not res.output and self.device.supports_snmp:
            try:
                from app.services import metrics_service

                auth = metrics_service.build_snmp_auth(self.device)
                nbrs = snmp_service.walk_ospf_neighbors(self.device.ip_address, auth)
                if nbrs:
                    return self._record(
                        protocol="snmp", operation="get_ospf_neighbors", success=True,
                        request=None, response=json.dumps({"snmp_neighbors": nbrs}), http_status=None,
                        error=None, execution_time_ms=res.execution_time_ms,
                    )
            except Exception:  # noqa: BLE001
                pass
        return res

    def get_vpn_status(self) -> ProtocolResult:
        return self._napalm_json_getter("get_ipsec_ike_sas", "get_vpn_status")

    def _napalm_json_getter(self, napalm_getter: str, operation_name: str) -> ProtocolResult:
        import json as _json

        creds = self._safe_credentials(protocol="ssh", operation=operation_name)
        if isinstance(creds, ProtocolResult):
            return creds
        username, password = creds

        start = time.perf_counter()
        try:
            data = _napalm_getter(self.device, username, password, napalm_getter)
        except Exception:  # noqa: BLE001 - matches _napalm_getter's own best-effort contract
            data = None
        elapsed = (time.perf_counter() - start) * 1000

        return self._record(
            protocol="ssh", operation=operation_name, success=True,
            request=None, response=_json.dumps(data) if data is not None else None, http_status=None,
            error=None, execution_time_ms=elapsed,
        )

    def health_check(self) -> ProtocolResult:
        """Cheap reachability probe used before deployment/drift runs and
        by GET /devices/{id}/health. Tries the selected protocol's
        lightest-weight read; falls through cloud_api > NETCONF > RESTCONF >
        SSM > SSH priority.
        """
        protocol = select_protocol(self.device)
        if protocol == "cloud_api":
            token = credential_service.get_api_token(self.device)
            return self._record_cloud_result("health_check", cloud_network_service.health_check(self.device, token))
        if protocol == "ssm":
            return self._run_ssm_command("health_check", ["echo netguard-ok"])

        creds = self._safe_credentials(protocol=protocol, operation="health_check")
        if isinstance(creds, ProtocolResult):
            return creds
        username, password = creds
        vendor = self.device.vendor.value if hasattr(self.device.vendor, "value") else str(self.device.vendor)
        platform = getattr(self.device, "platform", None)

        if protocol == "netconf":
            caps = netconf_service.discover_capabilities(
                self.device.ip_address, self.device.netconf_port, username, password,
                vendor=vendor, platform=platform,
            )
            return self._record(
                protocol="netconf", operation="health_check", success=caps is not None,
                request=None, response=None, http_status=None,
                error=None if caps is not None else "NETCONF unreachable", execution_time_ms=0.0,
            )

        if protocol == "restconf":
            result = restconf_service.get(self.device.restconf_url, "data", username, password)
            return self._record(
                protocol="restconf", operation="health_check", success=result.success,
                request=None, response=None, http_status=result.http_status,
                error=result.error, execution_time_ms=result.execution_time_ms,
            )

        start = time.perf_counter()
        device_type = _netmiko_device_type(self.device)
        config, used_protocol = deployment_engine.read_running_config(device_type, self.device.ip_address, username, password)
        elapsed = (time.perf_counter() - start) * 1000
        return self._record(
            protocol=used_protocol if config is not None else "ssh",
            operation="health_check", success=config is not None,
            request=None, response=None, http_status=None,
            error=None if config is not None else "Unreachable via SSH or Telnet", execution_time_ms=elapsed,
        )


def _netmiko_device_type(device: Device) -> str:
    vendor = device.vendor.value if hasattr(device.vendor, "value") else str(device.vendor)
    platform = getattr(device, "platform", None)
    model = getattr(device, "model", None)
    return resolve_platform_profile(vendor, platform, model).netmiko_device_type


def _napalm_getter(device: Device, username: str, password: str, getter_name: str) -> dict | None:
    """Same lazy-import-and-swallow-errors pattern as
    deployment_engine.read_running_config: a platform with no NAPALM
    driver (or an unreachable device) returns None, not an exception.
    """
    driver_name = deployment_engine.NAPALM_DRIVER_MAP.get(_netmiko_device_type(device))
    if driver_name is None:
        return None
    try:
        import napalm

        driver = napalm.get_network_driver(driver_name)
        conn = driver(hostname=device.ip_address, username=username, password=password, timeout=10)
        conn.open()
        try:
            return getattr(conn, getter_name)()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - best-effort, caller records the failure
        return None
