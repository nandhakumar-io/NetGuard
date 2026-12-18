"""AWS Services integration for NetGuard.

Provides unified, optional boto3-backed integrations across AWS:
  1. AWS Secrets Manager & KMS -- enterprise secret retrieval and envelope encryption.
  2. Cloud Network Discovery -- VPCs, Transit Gateways, Site-to-Site VPNs,
     AWS Network Firewalls, and EC2 virtual appliances (C8000v, vSRX, vMX, etc.).
  3. CloudWatch & Operational Telemetry -- live tunnel/TGW/EC2/Firewall health.
  4. AWS Systems Manager (SSM) -- agent-based command execution on EC2 network
     appliances without exposing SSH port 22.
  5. Amazon Bedrock -- VPC-private LLM risk & drift analysis via `converse()`.
  6. Amazon EventBridge & SNS -- decoupled alert & compliance event fan-out.
  7. Amazon S3 -- partitioned gzipped JSONL archival of NetFlow/Syslog for Athena.

All boto3 calls degrade gracefully if boto3 is unavailable or AWS credentials
are not configured in the environment.
"""
from __future__ import annotations

import base64
import datetime
import gzip
import io
import json
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from app.core.config import settings

logger = logging.getLogger("netguard.aws")

try:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError:  # pragma: no cover - optional runtime dependency
    boto3 = None
    BotoCoreError = ClientError = Exception


class AwsServiceError(Exception):
    """Raised when an explicit AWS operation fails or is misconfigured."""


_CACHE_LOCK = threading.Lock()
_CLIENT_CACHE: dict[tuple[str, str, str | None, str | None], Any] = {}
# Cache entries: (client_factory_id, region, secret_id) -> (expires_monotonic, value)
_SECRET_CACHE: dict[tuple[int, str, str], tuple[float, dict[str, Any] | str | None]] = {}


def is_available() -> bool:
    return boto3 is not None


def _boto_client(service_name: str, region: str | None = None):
    if boto3 is None:
        raise AwsServiceError("boto3 is not installed; install boto3 to enable AWS integrations.")
    resolved_region = region or settings.AWS_REGION or "us-east-1"
    cache_key = (
        service_name,
        resolved_region,
        settings.AWS_ENDPOINT_URL,
        settings.AWS_ACCESS_KEY_ID,
    )
    with _CACHE_LOCK:
        cached = _CLIENT_CACHE.get(cache_key)
    if cached is not None:
        return cached

    kwargs: dict[str, Any] = {"region_name": resolved_region}
    if settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY:
        kwargs["aws_access_key_id"] = settings.AWS_ACCESS_KEY_ID
        kwargs["aws_secret_access_key"] = settings.AWS_SECRET_ACCESS_KEY
        if settings.AWS_SESSION_TOKEN:
            kwargs["aws_session_token"] = settings.AWS_SESSION_TOKEN
    if settings.AWS_ENDPOINT_URL:
        kwargs["endpoint_url"] = settings.AWS_ENDPOINT_URL
    client = boto3.client(service_name, **kwargs)
    with _CACHE_LOCK:
        _CLIENT_CACHE[cache_key] = client
    return client


# ---------------------------------------------------------------------------
# 1. Secrets Manager & KMS
# ---------------------------------------------------------------------------

def invalidate_secret_cache(secret_id: str | None = None) -> None:
    """Clear cached Secrets Manager entries (all entries if secret_id is None)."""
    with _CACHE_LOCK:
        if secret_id is None:
            _SECRET_CACHE.clear()
        else:
            for k in [key for key in _SECRET_CACHE if key[2] == secret_id]:
                _SECRET_CACHE.pop(k, None)


def get_secret_value(secret_id: str, region: str | None = None) -> dict[str, Any] | str | None:
    """Read a secret from AWS Secrets Manager with in-memory TTL caching.
    Returns parsed JSON dict when the payload is JSON, plain string otherwise,
    or None if not found."""
    if not is_available():
        return None
    resolved_region = region or settings.AWS_REGION or "us-east-1"
    ttl = max(0, int(getattr(settings, "AWS_SECRETS_CACHE_TTL_SECONDS", 60)))
    cache_key = (id(_boto_client), resolved_region, secret_id)
    now = time.monotonic()
    if ttl > 0:
        with _CACHE_LOCK:
            entry = _SECRET_CACHE.get(cache_key)
            if entry is not None and entry[0] > now:
                return entry[1]

    result: dict[str, Any] | str | None = None
    try:
        client = _boto_client("secretsmanager", region=region)
        resp = client.get_secret_value(SecretId=secret_id)
        secret_str = resp.get("SecretString")
        if secret_str:
            try:
                parsed = json.loads(secret_str)
                result = parsed if isinstance(parsed, dict) else secret_str
            except ValueError:
                result = secret_str
    except ClientError as exc:
        code = (exc.response or {}).get("Error", {}).get("Code", "")
        if code not in ("ResourceNotFoundException", "DecryptionFailure"):
            logger.warning("aws_service: Secrets Manager read failed for %s: %s", secret_id, exc)
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("aws_service: Secrets Manager error for %s: %s", secret_id, exc)
        return None

    if ttl > 0 and result is not None:
        with _CACHE_LOCK:
            _SECRET_CACHE[cache_key] = (now + ttl, result)
    return result


def put_secret_value(secret_id: str, payload: dict[str, Any], region: str | None = None) -> bool:
    """Create or update a JSON secret in AWS Secrets Manager and invalidate cache."""
    client = _boto_client("secretsmanager", region=region)
    secret_str = json.dumps(payload)
    try:
        client.put_secret_value(SecretId=secret_id, SecretString=secret_str)
        invalidate_secret_cache(secret_id)
        return True
    except ClientError as exc:
        code = (exc.response or {}).get("Error", {}).get("Code", "")
        if code == "ResourceNotFoundException":
            client.create_secret(Name=secret_id, SecretString=secret_str)
            invalidate_secret_cache(secret_id)
            return True
        raise AwsServiceError(f"Failed to store secret '{secret_id}': {exc}") from exc


def kms_encrypt(plaintext: str, key_id: str | None = None, region: str | None = None) -> str:
    """Encrypt plaintext via AWS KMS and return base64 ciphertext."""
    resolved_key = key_id or settings.AWS_KMS_KEY_ID
    if not resolved_key:
        raise AwsServiceError("AWS_KMS_KEY_ID is not configured.")
    client = _boto_client("kms", region=region)
    resp = client.encrypt(KeyId=resolved_key, Plaintext=plaintext.encode("utf-8"))
    return base64.b64encode(resp["CiphertextBlob"]).decode("ascii")


def kms_decrypt(ciphertext_b64: str, region: str | None = None) -> str:
    """Decrypt base64 ciphertext produced by kms_encrypt."""
    client = _boto_client("kms", region=region)
    raw = base64.b64decode(ciphertext_b64.encode("ascii"))
    resp = client.decrypt(CiphertextBlob=raw)
    return resp["Plaintext"].decode("utf-8")


# ---------------------------------------------------------------------------
# 2. Cloud Network Discovery (VPC, TGW, VPN, Network Firewall, EC2 Appliances)
# ---------------------------------------------------------------------------

def _tag_name(tags: list[dict[str, str]] | None, fallback: str) -> str:
    for tag in tags or []:
        if tag.get("Key") == "Name" and tag.get("Value"):
            return tag["Value"]
    return fallback


def _guess_ec2_appliance_vendor(tags: list[dict[str, str]] | None, name: str) -> tuple[str, str]:
    """Infer (vendor, platform) for EC2-hosted virtual network appliances."""
    haystack = " ".join(
        [name] + [f"{t.get('Key', '')}={t.get('Value', '')}" for t in (tags or [])]
    ).lower()
    if any(k in haystack for k in ("c8000", "csr1000", "ios-xe", "iosxe", "cisco")):
        return "cisco", "IOS-XE"
    if any(k in haystack for k in ("vsrx", "vmx", "junos", "juniper")):
        return "juniper", "Junos"
    if any(k in haystack for k in ("veos", "arista")):
        return "arista", "EOS"
    if any(k in haystack for k in ("fortigate", "fortinet")):
        return "fortinet", "FortiOS"
    if any(k in haystack for k in ("palo", "pan-os", "vm-series")):
        return "paloalto", "PAN-OS"
    return "aws", "aws_ec2"


def discover_network_resources(
    region: str | None = None,
    *,
    include_ec2_appliances: bool = True,
) -> list[dict[str, Any]]:
    """Discover AWS network infrastructure and virtual appliances concurrently in a region."""
    resolved_region = region or settings.AWS_REGION or "us-east-1"
    ec2 = _boto_client("ec2", region=resolved_region)

    def _get_account() -> str | None:
        try:
            return _boto_client("sts", region=resolved_region).get_caller_identity().get("Account")
        except Exception:  # noqa: BLE001
            return None

    def _get_vpcs() -> list[dict[str, Any]]:
        try:
            return ec2.describe_vpcs().get("Vpcs", [])
        except (BotoCoreError, ClientError) as exc:
            logger.warning("aws_service: describe_vpcs failed: %s", exc)
            return []

    def _get_tgws() -> list[dict[str, Any]]:
        try:
            return ec2.describe_transit_gateways().get("TransitGateways", [])
        except (BotoCoreError, ClientError) as exc:
            logger.warning("aws_service: describe_transit_gateways failed: %s", exc)
            return []

    def _get_vpns() -> list[dict[str, Any]]:
        try:
            return ec2.describe_vpn_connections().get("VpnConnections", [])
        except (BotoCoreError, ClientError) as exc:
            logger.warning("aws_service: describe_vpn_connections failed: %s", exc)
            return []

    def _get_firewalls() -> list[dict[str, Any]]:
        try:
            nfw = _boto_client("network-firewall", region=resolved_region)
            return nfw.list_firewalls().get("Firewalls", [])
        except (BotoCoreError, ClientError) as exc:
            logger.debug("aws_service: network-firewall list failed: %s", exc)
            return []

    def _get_instances() -> list[dict[str, Any]]:
        if not include_ec2_appliances:
            return []
        try:
            return ec2.describe_instances(
                Filters=[{"Name": "instance-state-name", "Values": ["running", "stopped"]}]
            ).get("Reservations", [])
        except (BotoCoreError, ClientError) as exc:
            logger.warning("aws_service: describe_instances failed: %s", exc)
            return []

    workers = max(2, min(6, int(getattr(settings, "CLOUD_DISCOVERY_MAX_WORKERS", 6))))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="aws-disc") as pool:
        f_acct = pool.submit(_get_account)
        f_vpcs = pool.submit(_get_vpcs)
        f_tgws = pool.submit(_get_tgws)
        f_vpns = pool.submit(_get_vpns)
        f_fws = pool.submit(_get_firewalls)
        f_insts = pool.submit(_get_instances)

        account_id = f_acct.result()
        vpcs = f_vpcs.result()
        tgws = f_tgws.result()
        vpns = f_vpns.result()
        firewalls = f_fws.result()
        reservations = f_insts.result()

    discovered: list[dict[str, Any]] = []

    for vpc in vpcs:
        vpc_id = vpc["VpcId"]
        name = _tag_name(vpc.get("Tags"), vpc_id)
        discovered.append({
            "hostname": f"aws-{name}-{vpc_id}".replace(" ", "-").lower(),
            "ip_address": vpc.get("CidrBlock", "0.0.0.0").split("/")[0],
            "vendor": "aws",
            "platform": "aws_vpc",
            "device_type": "cloud-vpc",
            "model": "AWS VPC",
            "cloud_provider": "aws",
            "cloud_region": resolved_region,
            "cloud_account_id": account_id,
            "cloud_resource_id": vpc_id,
            "metadata": {
                "cidr_block": vpc.get("CidrBlock"),
                "state": vpc.get("State"),
                "is_default": vpc.get("IsDefault", False),
            },
        })

    for tgw in tgws:
        tgw_id = tgw["TransitGatewayId"]
        name = _tag_name(tgw.get("Tags"), tgw_id)
        discovered.append({
            "hostname": f"aws-{name}-{tgw_id}".replace(" ", "-").lower(),
            "ip_address": "169.254.0.1",
            "vendor": "aws",
            "platform": "aws_tgw",
            "device_type": "cloud-router",
            "model": "AWS Transit Gateway",
            "cloud_provider": "aws",
            "cloud_region": resolved_region,
            "cloud_account_id": account_id or tgw.get("OwnerId"),
            "cloud_resource_id": tgw_id,
            "metadata": {
                "state": tgw.get("State"),
                "amazon_side_asn": (tgw.get("Options") or {}).get("AmazonSideAsn"),
            },
        })

    for vpn in vpns:
        vpn_id = vpn["VpnConnectionId"]
        name = _tag_name(vpn.get("Tags"), vpn_id)
        tunnels = vpn.get("VgwTelemetry") or []
        outside_ip = tunnels[0].get("OutsideIpAddress") if tunnels else "169.254.0.2"
        discovered.append({
            "hostname": f"aws-{name}-{vpn_id}".replace(" ", "-").lower(),
            "ip_address": outside_ip or "169.254.0.2",
            "vendor": "aws",
            "platform": "aws_vpn",
            "device_type": "vpn-gateway",
            "model": "AWS Site-to-Site VPN",
            "cloud_provider": "aws",
            "cloud_region": resolved_region,
            "cloud_account_id": account_id,
            "cloud_resource_id": vpn_id,
            "metadata": {
                "state": vpn.get("State"),
                "type": vpn.get("Type"),
                "tunnels": [
                    {"ip": t.get("OutsideIpAddress"), "status": t.get("Status"), "routes": t.get("AcceptedRouteCount")}
                    for t in tunnels
                ],
            },
        })

    for fw in firewalls:
        fw_name = fw["FirewallName"]
        fw_arn = fw["FirewallArn"]
        discovered.append({
            "hostname": f"aws-nfw-{fw_name}".replace(" ", "-").lower(),
            "ip_address": "169.254.0.3",
            "vendor": "aws",
            "platform": "aws_network_firewall",
            "device_type": "firewall",
            "model": "AWS Network Firewall",
            "cloud_provider": "aws",
            "cloud_region": resolved_region,
            "cloud_account_id": account_id,
            "cloud_resource_id": fw_arn,
            "metadata": {"firewall_name": fw_name},
        })

    for reservation in reservations:
        for inst in reservation.get("Instances", []):
            tags = inst.get("Tags") or []
            name = _tag_name(tags, inst["InstanceId"])
            tag_map = {t.get("Key", "").lower(): (t.get("Value") or "").lower() for t in tags}
            is_net_appliance = (
                tag_map.get("netguard:managed") == "true"
                or tag_map.get("role") in ("router", "firewall", "switch", "gateway", "vpn", "sdwan")
                or any(k in name.lower() for k in ("router", "c8000", "csr", "vsrx", "vmx", "fw", "firewall", "gw"))
            )
            if not is_net_appliance:
                continue
            mgmt_ip = inst.get("PrivateIpAddress") or inst.get("PublicIpAddress") or "0.0.0.0"
            vendor, platform = _guess_ec2_appliance_vendor(tags, name)
            discovered.append({
                "hostname": name.replace(" ", "-").lower(),
                "ip_address": mgmt_ip,
                "vendor": vendor,
                "platform": platform,
                "device_type": "router" if vendor != "fortinet" else "firewall",
                "model": inst.get("InstanceType"),
                "cloud_provider": "aws",
                "cloud_region": resolved_region,
                "cloud_account_id": account_id,
                "cloud_resource_id": inst["InstanceId"],
                "supports_ssm": True,
                "metadata": {
                    "vpc_id": inst.get("VpcId"),
                    "subnet_id": inst.get("SubnetId"),
                    "state": (inst.get("State") or {}).get("Name"),
                    "public_ip": inst.get("PublicIpAddress"),
                },
            })

    return discovered


def discover_network_resources_multi_region(
    regions: list[str] | None = None,
    *,
    include_ec2_appliances: bool = True,
) -> list[dict[str, Any]]:
    """Concurrently discover AWS network resources across multiple AWS regions."""
    target_regions = [r for r in (regions or []) if r]
    if not target_regions:
        ec2 = _boto_client("ec2", region=settings.AWS_REGION or "us-east-1")
        try:
            target_regions = [
                r["RegionName"]
                for r in ec2.describe_regions(AllRegions=False).get("Regions", [])
                if r.get("RegionName")
            ]
        except Exception:  # noqa: BLE001
            target_regions = [settings.AWS_REGION or "us-east-1"]
    if not target_regions:
        return []

    workers = max(1, min(len(target_regions), int(getattr(settings, "CLOUD_DISCOVERY_MAX_WORKERS", 6))))
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="aws-multi") as pool:
        for batch in pool.map(
            lambda reg: discover_network_resources(region=reg, include_ec2_appliances=include_ec2_appliances),
            target_regions,
        ):
            results.extend(batch)
    return results


# ---------------------------------------------------------------------------
# 3. CloudWatch & AWS Resource Telemetry / Config Reads
# ---------------------------------------------------------------------------

def _cloudwatch_sum(
    cw,
    *,
    namespace: str,
    metric_name: str,
    dimensions: list[dict[str, str]],
    stat: str = "Sum",
    minutes: int = 10,
) -> float | None:
    end = datetime.datetime.now(datetime.timezone.utc)
    start = end - datetime.timedelta(minutes=minutes)
    try:
        resp = cw.get_metric_statistics(
            Namespace=namespace,
            MetricName=metric_name,
            Dimensions=dimensions,
            StartTime=start,
            EndTime=end,
            Period=300,
            Statistics=[stat],
        )
        points = resp.get("Datapoints") or []
        if not points:
            return None
        latest = max(points, key=lambda p: p["Timestamp"])
        return float(latest[stat])
    except Exception:  # noqa: BLE001
        return None


def _cloudwatch_batch(
    cw,
    specs: list[tuple[str, str, str, list[dict[str, str]], str]],
    *,
    minutes: int = 10,
) -> dict[str, float | None]:
    """Fetch multiple CloudWatch metrics in one GetMetricData API round-trip,
    falling back to parallel _cloudwatch_sum calls if GetMetricData is unavailable."""
    if not specs:
        return {}
    end = datetime.datetime.now(datetime.timezone.utc)
    start = end - datetime.timedelta(minutes=minutes)
    queries = [
        {
            "Id": q_id,
            "MetricStat": {
                "Metric": {
                    "Namespace": ns,
                    "MetricName": metric_name,
                    "Dimensions": dims,
                },
                "Period": 300,
                "Stat": stat,
            },
            "ReturnData": True,
        }
        for q_id, ns, metric_name, dims, stat in specs
    ]
    try:
        resp = cw.get_metric_data(MetricDataQueries=queries, StartTime=start, EndTime=end)
        results = resp.get("MetricDataResults") if isinstance(resp, dict) else None
        if isinstance(results, list):
            out: dict[str, float | None] = {s[0]: None for s in specs}
            for item in results:
                vals = item.get("Values") or []
                if vals:
                    out[item["Id"]] = float(vals[0])
            return out
    except Exception:  # noqa: BLE001
        pass

    with ThreadPoolExecutor(max_workers=min(4, len(specs)), thread_name_prefix="cw-stat") as pool:
        futs = {
            q_id: pool.submit(
                _cloudwatch_sum,
                cw,
                namespace=ns,
                metric_name=metric_name,
                dimensions=dims,
                stat=stat,
                minutes=minutes,
            )
            for q_id, ns, metric_name, dims, stat in specs
        }
        return {q_id: fut.result() for q_id, fut in futs.items()}


def get_aws_resource_config(device) -> str:
    """Return a deterministic JSON representation of an AWS network resource's
    live configuration (for NetGuard config backups, snapshots, and drift detection)."""
    region = getattr(device, "cloud_region", None) or settings.AWS_REGION
    res_id = getattr(device, "cloud_resource_id", None) or ""
    ec2 = _boto_client("ec2", region=region)

    if res_id.startswith("vpc-"):
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="aws-vpc-cfg") as pool:
            f_vpc = pool.submit(lambda: ec2.describe_vpcs(VpcIds=[res_id]).get("Vpcs", []))
            f_rtb = pool.submit(lambda: ec2.describe_route_tables(Filters=[{"Name": "vpc-id", "Values": [res_id]}]).get("RouteTables", []))
            f_sg = pool.submit(lambda: ec2.describe_security_groups(Filters=[{"Name": "vpc-id", "Values": [res_id]}]).get("SecurityGroups", []))
            f_nacl = pool.submit(lambda: ec2.describe_network_acls(Filters=[{"Name": "vpc-id", "Values": [res_id]}]).get("NetworkAcls", []))
            vpcs, rtbs, sgs, nacls = f_vpc.result(), f_rtb.result(), f_sg.result(), f_nacl.result()
        payload = {"vpc": vpcs[0] if vpcs else {}, "route_tables": rtbs, "security_groups": sgs, "network_acls": nacls}
    elif res_id.startswith("tgw-"):
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="aws-tgw-cfg") as pool:
            f_tgw = pool.submit(lambda: ec2.describe_transit_gateways(TransitGatewayIds=[res_id]).get("TransitGateways", []))
            f_att = pool.submit(lambda: ec2.describe_transit_gateway_attachments(Filters=[{"Name": "transit-gateway-id", "Values": [res_id]}]).get("TransitGatewayAttachments", []))
            f_rtb = pool.submit(lambda: ec2.describe_transit_gateway_route_tables(Filters=[{"Name": "transit-gateway-id", "Values": [res_id]}]).get("TransitGatewayRouteTables", []))
            tgws, atts, rtbs = f_tgw.result(), f_att.result(), f_rtb.result()
        payload = {"transit_gateway": tgws[0] if tgws else {}, "attachments": atts, "route_tables": rtbs}
    elif res_id.startswith("vpn-"):
        vpns = ec2.describe_vpn_connections(VpnConnectionIds=[res_id]).get("VpnConnections", [])
        payload = {"vpn_connection": vpns[0] if vpns else {}}
    elif ":network-firewall:" in res_id:
        nfw = _boto_client("network-firewall", region=region)
        payload = nfw.describe_firewall(FirewallArn=res_id)
    elif res_id.startswith("i-"):
        res = ec2.describe_instances(InstanceIds=[res_id]).get("Reservations", [])
        inst = res[0]["Instances"][0] if res and res[0].get("Instances") else {}
        payload = {"instance": inst}
    else:
        raise AwsServiceError(f"Unsupported AWS cloud_resource_id '{res_id}'")

    return json.dumps(payload, indent=2, sort_keys=True, default=str)


def poll_aws_device_health(device) -> dict[str, Any]:
    """Poll operational state + batched CloudWatch metrics concurrently for an AWS network resource."""
    region = getattr(device, "cloud_region", None) or settings.AWS_REGION
    res_id = getattr(device, "cloud_resource_id", None) or ""
    ec2 = _boto_client("ec2", region=region)
    cw = _boto_client("cloudwatch", region=region)

    reachable = False
    cpu_pct: float | None = None
    in_octets: int | None = None
    out_octets: int | None = None
    errors: int = 0
    interfaces: list[dict[str, Any]] = []

    if res_id.startswith("tgw-"):
        dims = [{"Name": "TransitGateway", "Value": res_id}]
        specs = [
            ("b_in", "AWS/TransitGateway", "BytesIn", dims, "Sum"),
            ("b_out", "AWS/TransitGateway", "BytesOut", dims, "Sum"),
            ("drop_bh", "AWS/TransitGateway", "PacketDropCountBlackhole", dims, "Sum"),
            ("drop_nr", "AWS/TransitGateway", "PacketDropCountNoRoute", dims, "Sum"),
        ]
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="aws-tgw-hlth") as pool:
            f_tgw = pool.submit(lambda: ec2.describe_transit_gateways(TransitGatewayIds=[res_id]).get("TransitGateways", []))
            f_cw = pool.submit(_cloudwatch_batch, cw, specs)
            tgws, metrics_map = f_tgw.result(), f_cw.result()
        state = tgws[0].get("State") if tgws else "unknown"
        reachable = state == "available"
        b_in = metrics_map.get("b_in")
        b_out = metrics_map.get("b_out")
        drop_bh = metrics_map.get("drop_bh") or 0.0
        drop_nr = metrics_map.get("drop_nr") or 0.0
        in_octets = int(b_in) if b_in is not None else None
        out_octets = int(b_out) if b_out is not None else None
        errors = int(drop_bh + drop_nr)
        interfaces.append({"name": res_id, "admin_status": "up", "oper_status": "up" if reachable else "down"})

    elif res_id.startswith("vpn-"):
        dims = [{"Name": "VpnId", "Value": res_id}]
        specs = [
            ("b_in", "AWS/VPN", "TunnelDataIn", dims, "Sum"),
            ("b_out", "AWS/VPN", "TunnelDataOut", dims, "Sum"),
        ]
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="aws-vpn-hlth") as pool:
            f_vpn = pool.submit(lambda: ec2.describe_vpn_connections(VpnConnectionIds=[res_id]).get("VpnConnections", []))
            f_cw = pool.submit(_cloudwatch_batch, cw, specs)
            vpns, metrics_map = f_vpn.result(), f_cw.result()
        tunnels = vpns[0].get("VgwTelemetry", []) if vpns else []
        up_tunnels = sum(1 for t in tunnels if (t.get("Status") or "").upper() == "UP")
        reachable = up_tunnels > 0
        b_in = metrics_map.get("b_in")
        b_out = metrics_map.get("b_out")
        in_octets = int(b_in) if b_in is not None else None
        out_octets = int(b_out) if b_out is not None else None
        for idx, t in enumerate(tunnels):
            t_up = (t.get("Status") or "").upper() == "UP"
            interfaces.append({
                "name": f"tunnel-{idx + 1}",
                "description": t.get("StatusMessage") or "",
                "admin_status": "up",
                "oper_status": "up" if t_up else "down",
                "ip_addresses": [t["OutsideIpAddress"]] if t.get("OutsideIpAddress") else [],
            })

    elif res_id.startswith("i-"):
        dims = [{"Name": "InstanceId", "Value": res_id}]
        specs = [
            ("cpu", "AWS/EC2", "CPUUtilization", dims, "Average"),
            ("b_in", "AWS/EC2", "NetworkIn", dims, "Sum"),
            ("b_out", "AWS/EC2", "NetworkOut", dims, "Sum"),
        ]
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="aws-ec2-hlth") as pool:
            f_ec2 = pool.submit(lambda: ec2.describe_instances(InstanceIds=[res_id]).get("Reservations", []))
            f_cw = pool.submit(_cloudwatch_batch, cw, specs)
            res, metrics_map = f_ec2.result(), f_cw.result()
        inst = res[0]["Instances"][0] if res and res[0].get("Instances") else {}
        reachable = (inst.get("State") or {}).get("Name") == "running"
        cpu_pct = metrics_map.get("cpu")
        b_in = metrics_map.get("b_in")
        b_out = metrics_map.get("b_out")
        in_octets = int(b_in) if b_in is not None else None
        out_octets = int(b_out) if b_out is not None else None
        for eni in inst.get("NetworkInterfaces", []):
            interfaces.append({
                "name": eni.get("NetworkInterfaceId", "eth0"),
                "description": eni.get("Description") or "",
                "admin_status": "up",
                "oper_status": "up" if eni.get("Status") == "in-use" else "down",
                "mac_address": eni.get("MacAddress"),
                "ip_addresses": [eni["PrivateIpAddress"]] if eni.get("PrivateIpAddress") else [],
            })

    elif res_id.startswith("vpc-"):
        vpcs = ec2.describe_vpcs(VpcIds=[res_id]).get("Vpcs", [])
        reachable = bool(vpcs and vpcs[0].get("State") == "available")
        interfaces.append({
            "name": res_id,
            "admin_status": "up",
            "oper_status": "up" if reachable else "down",
            "ip_addresses": [vpcs[0]["CidrBlock"]] if vpcs and vpcs[0].get("CidrBlock") else [],
        })

    elif ":network-firewall:" in res_id:
        nfw = _boto_client("network-firewall", region=region)
        desc = nfw.describe_firewall(FirewallArn=res_id)
        status = (desc.get("FirewallStatus") or {}).get("Status")
        reachable = status == "READY"
        interfaces.append({"name": (desc.get("Firewall") or {}).get("FirewallName", "nfw"), "admin_status": "up", "oper_status": "up" if reachable else "down"})

    return {
        "reachable": reachable,
        "cpu_utilization_pct": round(cpu_pct, 1) if cpu_pct is not None else None,
        "in_octets": in_octets,
        "out_octets": out_octets,
        "interface_errors": errors,
        "interfaces": interfaces,
    }


# ---------------------------------------------------------------------------
# 4. AWS SSM Session Manager Command Execution (Zero-Port-22 Management)
# ---------------------------------------------------------------------------

def ssm_run_command(
    instance_id: str,
    commands: list[str],
    *,
    region: str | None = None,
    timeout_seconds: int = 30,
) -> tuple[bool, str, str | None]:
    """Execute shell/CLI commands on an EC2 instance via AWS Systems Manager."""
    if not instance_id:
        return False, "", "Device has no EC2 cloud_resource_id for SSM execution"
    try:
        ssm = _boto_client("ssm", region=region)
        resp = ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": commands},
            TimeoutSeconds=max(30, timeout_seconds),
        )
        command_id = resp["Command"]["CommandId"]
        deadline = time.monotonic() + timeout_seconds
        poll_delay = 0.15
        while time.monotonic() < deadline:
            time.sleep(poll_delay)
            inv = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
            status = inv.get("Status", "")
            if status in ("Success", "Cancelled", "TimedOut", "Failed", "Cancelling"):
                stdout = inv.get("StandardOutputContent") or ""
                stderr = inv.get("StandardErrorContent") or ""
                return status == "Success", stdout, (stderr or None if status != "Success" else None)
            poll_delay = min(1.0, poll_delay * 1.8)
        return False, "", f"SSM command {command_id} timed out after {timeout_seconds}s"
    except Exception as exc:  # noqa: BLE001
        return False, "", str(exc)


# ---------------------------------------------------------------------------
# 5. Amazon Bedrock LLM Inference (for risk_engine.LLMScorer)
# ---------------------------------------------------------------------------

def invoke_bedrock_json(prompt: str, *, model_id: str | None = None, max_tokens: int | None = None) -> dict[str, Any]:
    """Invoke an Amazon Bedrock foundation model via Converse API and parse JSON."""
    client = _boto_client("bedrock-runtime")
    resolved_model = model_id or settings.AWS_BEDROCK_MODEL_ID
    resolved_tokens = max_tokens or settings.AWS_BEDROCK_MAX_TOKENS

    response = client.converse(
        modelId=resolved_model,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": resolved_tokens, "temperature": 0.1},
    )
    blocks = (((response.get("output") or {}).get("message") or {}).get("content")) or []
    raw_text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict)).strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`").lstrip("json").strip()
    return json.loads(raw_text)


# ---------------------------------------------------------------------------
# 6. Amazon EventBridge & SNS Alerting
# ---------------------------------------------------------------------------

def publish_eventbridge_alert(detail_type: str, detail: dict[str, Any]) -> bool:
    """Publish a NetGuard alert/compliance event to Amazon EventBridge."""
    bus = settings.AWS_EVENTBRIDGE_BUS_NAME
    if not bus or not is_available():
        return False
    try:
        client = _boto_client("events")
        client.put_events(
            Entries=[
                {
                    "Source": "netguard.platform",
                    "DetailType": detail_type,
                    "Detail": json.dumps(detail, default=str),
                    "EventBusName": bus,
                }
            ]
        )
        return True
    except Exception:  # noqa: BLE001
        logger.debug("aws_service: EventBridge publish failed", exc_info=True)
        return False


def publish_sns_alert(subject: str, message: str) -> bool:
    """Publish a NetGuard notification to an Amazon SNS topic."""
    topic_arn = settings.AWS_SNS_TOPIC_ARN
    if not topic_arn or not is_available():
        return False
    try:
        client = _boto_client("sns")
        client.publish(TopicArn=topic_arn, Subject=subject[:100], Message=message)
        return True
    except Exception:  # noqa: BLE001
        logger.debug("aws_service: SNS publish failed", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# 7. Amazon S3 Telemetry Cold Archival (Athena/Glue partitioned JSONL.gz)
# ---------------------------------------------------------------------------

def archive_records_to_s3(
    records: list[dict[str, Any]],
    category: str,
    *,
    bucket: str | None = None,
    prefix: str | None = None,
) -> str | None:
    """Write a batch of flow or syslog records to S3 as gzipped JSONL."""
    target_bucket = bucket or settings.AWS_TELEMETRY_S3_BUCKET
    if not target_bucket or not records:
        return None
    now = datetime.datetime.now(datetime.timezone.utc)
    base_prefix = (prefix if prefix is not None else settings.AWS_TELEMETRY_S3_PREFIX).strip("/")
    key = (
        f"{base_prefix}/{category}/year={now.year:04d}/month={now.month:02d}/day={now.day:02d}/"
        f"{uuid.uuid4().hex}.jsonl.gz"
    ).lstrip("/")

    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        for row in records:
            gz.write((json.dumps(row, default=str) + "\n").encode("utf-8"))
    buf.seek(0)

    client = _boto_client("s3")
    client.put_object(
        Bucket=target_bucket,
        Key=key,
        Body=buf.getvalue(),
        ContentType="application/x-ndjson",
        ContentEncoding="gzip",
    )
    return f"s3://{target_bucket}/{key}"
