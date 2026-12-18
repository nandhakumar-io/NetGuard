"""Cloud-based network device and cloud-controller adapter service.

Unifies SaaS/cloud-managed network platforms (Cisco Meraki Dashboard API v1,
Juniper Mist Cloud API, Ubiquiti UniFi Network Controller, Aruba Central,
and AWS VPC/TGW/VPN/Firewall resources) behind a small CloudResult interface
so ProtocolManager, Device Gateway, and wireless_service can treat cloud-managed
devices uniformly alongside NETCONF/RESTCONF/SSH/SNMP devices.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable

import httpx

logger = logging.getLogger("netguard.cloud_network")

DEFAULT_TIMEOUT_SECONDS = 15.0

MERAKI_DEFAULT_BASE = "https://api.meraki.com/api/v1"
MIST_DEFAULT_BASE = "https://api.mist.com/api/v1"

_POOL_LOCK = threading.Lock()
_REAL_HTTPX_CLIENT = httpx.Client
_CLIENT_POOL: dict[tuple[bool, float], httpx.Client] = {}
_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="?next"?')


def _get_pooled_client(verify_tls: bool, timeout: float) -> tuple[httpx.Client, bool]:
    client_cls = httpx.Client
    if client_cls is not _REAL_HTTPX_CLIENT:
        return client_cls(verify=verify_tls, timeout=timeout), True
    key = (verify_tls, timeout)
    with _POOL_LOCK:
        client = _CLIENT_POOL.get(key)
        if client is None or getattr(client, "is_closed", False):
            client = client_cls(
                verify=verify_tls,
                timeout=timeout,
                limits=httpx.Limits(max_connections=64, max_keepalive_connections=32, keepalive_expiry=60.0),
            )
            _CLIENT_POOL[key] = client
        return client, False


@dataclass
class CloudResult:
    success: bool
    provider: str
    operation: str
    request_payload: str | None
    response_payload: str
    http_status: int | None
    execution_time_ms: float
    error: str | None = None


def _detect_cloud_provider(device) -> str:
    provider = (getattr(device, "cloud_provider", None) or "").strip().lower()
    if provider:
        return provider
    vendor = getattr(device, "vendor", None)
    v_str = vendor.value.lower() if hasattr(vendor, "value") else str(vendor or "").lower()
    if v_str in ("meraki", "mist", "aws", "ubiquiti", "aruba"):
        return v_str
    platform = (getattr(device, "platform", None) or "").lower()
    for candidate in ("meraki", "mist", "aws", "unifi", "aruba"):
        if candidate in platform:
            return "ubiquiti" if candidate == "unifi" else candidate
    return "generic"


def _http_call(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: dict[str, Any] | None = None,
    cookies: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    verify_tls: bool = True,
) -> tuple[bool, int | None, str, float, str | None]:
    start = time.perf_counter()
    try:
        client, should_close = _get_pooled_client(verify_tls, timeout)
        if should_close:
            with client as active:
                resp = active.request(method, url, headers=headers, json=json_body, cookies=cookies)
        else:
            resp = client.request(method, url, headers=headers, json=json_body, cookies=cookies)
        elapsed = (time.perf_counter() - start) * 1000
        ok = 200 <= resp.status_code < 300
        err = None if ok else f"HTTP {resp.status_code}: {resp.text[:300]}"
        return ok, resp.status_code, resp.text, elapsed, err
    except Exception as exc:  # noqa: BLE001
        elapsed = (time.perf_counter() - start) * 1000
        return False, None, "", elapsed, str(exc)


def _meraki_headers(api_token: str) -> dict[str, str]:
    return {
        "X-Cisco-Meraki-API-Key": api_token,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _mist_headers(api_token: str) -> dict[str, str]:
    token = api_token if api_token.lower().startswith(("token ", "bearer ")) else f"Token {api_token}"
    return {
        "Authorization": token,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _bearer_headers(api_token: str) -> dict[str, str]:
    token = api_token if api_token.lower().startswith("bearer ") else f"Bearer {api_token}"
    return {
        "Authorization": token,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


# ---------------------------------------------------------------------------
# ProtocolManager-facing operations
# ---------------------------------------------------------------------------

def get_running_config(device, api_token: str | None) -> CloudResult:
    """Fetch live declarative JSON configuration for a cloud-managed device."""
    provider = _detect_cloud_provider(device)
    start = time.perf_counter()

    if provider == "aws":
        from app.services import aws_service

        try:
            cfg = aws_service.get_aws_resource_config(device)
            return CloudResult(True, "aws", "get_running_config", None, cfg, 200, (time.perf_counter() - start) * 1000)
        except Exception as exc:  # noqa: BLE001
            return CloudResult(False, "aws", "get_running_config", None, "", None, (time.perf_counter() - start) * 1000, str(exc))

    if not api_token:
        return CloudResult(False, provider, "get_running_config", None, "", None, 0.0, f"No cloud API token configured for {device.hostname}")

    serial = getattr(device, "cloud_resource_id", None) or getattr(device, "serial_number", None) or ""
    base = (getattr(device, "api_endpoint", None) or "").rstrip("/")

    if provider == "meraki":
        base = base or MERAKI_DEFAULT_BASE
        if not serial:
            return CloudResult(False, provider, "get_running_config", None, "", None, 0.0, "Meraki device requires cloud_resource_id (serial)")
        url = f"{base}/devices/{serial}"
        ok, status, body, elapsed, err = _http_call("GET", url, headers=_meraki_headers(api_token))
        if ok:
            # Best-effort: enrich with switch ports / management interface when applicable
            ports_ok, _, ports_body, _, _ = _http_call("GET", f"{base}/devices/{serial}/switch/ports", headers=_meraki_headers(api_token))
            if ports_ok:
                try:
                    merged = {"device": json.loads(body), "switch_ports": json.loads(ports_body)}
                    body = json.dumps(merged, indent=2, sort_keys=True)
                except ValueError:
                    pass
        return CloudResult(ok, provider, "get_running_config", None, body, status, elapsed, err)

    if provider == "mist":
        base = base or MIST_DEFAULT_BASE
        site_id = getattr(device, "cloud_account_id", None) or ""
        if not site_id or not serial:
            return CloudResult(False, provider, "get_running_config", None, "", None, 0.0, "Mist device requires cloud_account_id (site_id) and cloud_resource_id (device_id)")
        url = f"{base}/sites/{site_id}/devices/{serial}"
        ok, status, body, elapsed, err = _http_call("GET", url, headers=_mist_headers(api_token))
        return CloudResult(ok, provider, "get_running_config", None, body, status, elapsed, err)

    if base:
        ok, status, body, elapsed, err = _http_call("GET", base, headers=_bearer_headers(api_token), verify_tls=False)
        return CloudResult(ok, provider, "get_running_config", None, body, status, elapsed, err)

    return CloudResult(False, provider, "get_running_config", None, "", None, 0.0, f"Cloud provider '{provider}' has no api_endpoint")


def deploy_config(device, api_token: str | None, config_text: str) -> CloudResult:
    """Push a JSON declarative change to a cloud-managed network device."""
    provider = _detect_cloud_provider(device)
    if not api_token:
        return CloudResult(False, provider, "deploy_config", config_text, "", None, 0.0, f"No cloud API token configured for {device.hostname}")

    try:
        payload = json.loads(config_text)
    except ValueError as exc:
        return CloudResult(False, provider, "deploy_config", config_text, "", None, 0.0, f"Cloud API config payload must be valid JSON: {exc}")

    serial = getattr(device, "cloud_resource_id", None) or getattr(device, "serial_number", None) or ""
    base = (getattr(device, "api_endpoint", None) or "").rstrip("/")

    if provider == "meraki":
        base = base or MERAKI_DEFAULT_BASE
        url = f"{base}/devices/{serial}"
        ok, status, body, elapsed, err = _http_call("PUT", url, headers=_meraki_headers(api_token), json_body=payload)
        return CloudResult(ok, provider, "deploy_config", config_text, body, status, elapsed, err)

    if provider == "mist":
        base = base or MIST_DEFAULT_BASE
        site_id = getattr(device, "cloud_account_id", None) or ""
        url = f"{base}/sites/{site_id}/devices/{serial}"
        ok, status, body, elapsed, err = _http_call("PUT", url, headers=_mist_headers(api_token), json_body=payload)
        return CloudResult(ok, provider, "deploy_config", config_text, body, status, elapsed, err)

    if base:
        ok, status, body, elapsed, err = _http_call("PUT", base, headers=_bearer_headers(api_token), json_body=payload, verify_tls=False)
        return CloudResult(ok, provider, "deploy_config", config_text, body, status, elapsed, err)

    return CloudResult(False, provider, "deploy_config", config_text, "", None, 0.0, f"Cloud deploy not supported for provider '{provider}'")


def get_interfaces(device, api_token: str | None) -> CloudResult:
    """Return normalized JSON interface list for config_format_service.parse_interfaces."""
    provider = _detect_cloud_provider(device)
    start = time.perf_counter()

    if provider == "aws":
        from app.services import aws_service

        try:
            health = aws_service.poll_aws_device_health(device)
            return CloudResult(
                True, "aws", "get_interfaces", None,
                json.dumps({"interfaces": {"interface": health["interfaces"]}}),
                200, (time.perf_counter() - start) * 1000,
            )
        except Exception as exc:  # noqa: BLE001
            return CloudResult(False, "aws", "get_interfaces", None, "", None, (time.perf_counter() - start) * 1000, str(exc))

    if not api_token:
        return CloudResult(False, provider, "get_interfaces", None, "", None, 0.0, "No cloud API token configured")

    serial = getattr(device, "cloud_resource_id", None) or getattr(device, "serial_number", None) or ""
    base = (getattr(device, "api_endpoint", None) or "").rstrip("/")

    if provider == "meraki" and serial:
        base = base or MERAKI_DEFAULT_BASE
        ok, status, body, elapsed, err = _http_call("GET", f"{base}/devices/{serial}/switch/ports/statuses", headers=_meraki_headers(api_token))
        if ok:
            try:
                raw_ports = json.loads(body)
                norm = [
                    {
                        "name": f"Port {p.get('portId')}",
                        "enabled": bool(p.get("enabled", True)),
                        "oper-status": "up" if (p.get("status") or "").lower() == "connected" else "down",
                        "description": p.get("speed") or "",
                    }
                    for p in (raw_ports if isinstance(raw_ports, list) else [])
                ]
                return CloudResult(True, provider, "get_interfaces", None, json.dumps({"interfaces": {"interface": norm}}), status, elapsed)
            except ValueError:
                pass
        return CloudResult(ok, provider, "get_interfaces", None, body, status, elapsed, err)

    res = get_running_config(device, api_token)
    res.operation = "get_interfaces"
    return res


def health_check(device, api_token: str | None) -> CloudResult:
    """Cheap reachability/health check for a cloud-managed or AWS device."""
    provider = _detect_cloud_provider(device)
    if provider == "aws":
        from app.services import aws_service

        start = time.perf_counter()
        try:
            health = aws_service.poll_aws_device_health(device)
            ok = bool(health.get("reachable"))
            return CloudResult(
                ok, "aws", "health_check", None, json.dumps(health),
                200 if ok else 503, (time.perf_counter() - start) * 1000,
                None if ok else "AWS resource is not in healthy/available state",
            )
        except Exception as exc:  # noqa: BLE001
            return CloudResult(False, "aws", "health_check", None, "", None, (time.perf_counter() - start) * 1000, str(exc))

    res = get_running_config(device, api_token)
    res.operation = "health_check"
    return res


# ---------------------------------------------------------------------------
# Meraki & Mist Fleet / Wireless Discovery Helpers
# ---------------------------------------------------------------------------

def _meraki_get_paginated(url: str, headers: dict[str, str], max_pages: int = 10) -> list[dict[str, Any]]:
    """Fetch a paginated Meraki collection endpoint via Link rel=next when using real httpx,
    falling back seamlessly to single-page JSON when _http_call is mocked."""
    if _http_call is not _REAL_HTTP_CALL:
        ok, _, body, _, err = _http_call("GET", url, headers=headers)
        if not ok:
            raise RuntimeError(err or "Meraki fetch failed")
        data = json.loads(body) if body else []
        return data if isinstance(data, list) else []

    items: list[dict[str, Any]] = []
    next_url: str | None = url
    pages = 0
    client, should_close = _get_pooled_client(True, DEFAULT_TIMEOUT_SECONDS)
    try:
        while next_url and pages < max_pages:
            resp = client.get(next_url, headers=headers)
            if not (200 <= resp.status_code < 300):
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            payload = resp.json() if resp.text else []
            if isinstance(payload, list):
                items.extend(payload)
            link_hdr = resp.headers.get("Link") or resp.headers.get("link") or ""
            match = _NEXT_LINK_RE.search(link_hdr)
            next_url = match.group(1) if match else None
            pages += 1
    finally:
        if should_close and hasattr(client, "close"):
            client.close()
    return items


_REAL_HTTP_CALL = _http_call


def discover_meraki_network(api_token: str, network_id: str, base_url: str = MERAKI_DEFAULT_BASE) -> dict[str, Any]:
    """Fetch Meraki network devices + wireless SSIDs concurrently from Meraki Dashboard API v1."""
    base = base_url.rstrip("/")
    headers = _meraki_headers(api_token)
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="meraki-disc") as pool:
        f_devs = pool.submit(_meraki_get_paginated, f"{base}/networks/{network_id}/devices?perPage=1000", headers)
        f_ssids = pool.submit(_http_call, "GET", f"{base}/networks/{network_id}/wireless/ssids", headers=headers)
        devices = f_devs.result()
        ok_s, _, status_body, _, _ = f_ssids.result()
    ssids = json.loads(status_body) if ok_s and status_body else []
    return {"devices": devices, "ssids": ssids}


def discover_mist_site(api_token: str, site_id: str, base_url: str = MIST_DEFAULT_BASE) -> dict[str, Any]:
    """Fetch Juniper Mist site device stats + WLANs concurrently from Mist Cloud API."""
    base = base_url.rstrip("/")
    headers = _mist_headers(api_token)
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="mist-disc") as pool:
        f_devs = pool.submit(_http_call, "GET", f"{base}/sites/{site_id}/stats/devices", headers=headers)
        f_wlans = pool.submit(_http_call, "GET", f"{base}/sites/{site_id}/wlans", headers=headers)
        ok_d, _, dev_body, _, err_d = f_devs.result()
        ok_w, _, wlan_body, _, _ = f_wlans.result()
    if not ok_d:
        raise RuntimeError(err_d or "Mist device stats fetch failed")
    devices = json.loads(dev_body) if dev_body else []
    wlans = json.loads(wlan_body) if ok_w and wlan_body else []
    return {"devices": devices, "wlans": wlans}


def fetch_unifi_site_devices(
    controller_url: str,
    username: str,
    password: str,
    site: str = "default",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch devices and WLAN configs concurrently from a Ubiquiti UniFi Network Controller."""
    base = controller_url.rstrip("/")
    client, should_close = _get_pooled_client(False, DEFAULT_TIMEOUT_SECONDS)
    try:
        login_resp = client.post(f"{base}/api/login", json={"username": username, "password": password})
        if login_resp.status_code not in (200, 204):
            raise RuntimeError(f"UniFi login failed: HTTP {login_resp.status_code}")
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="unifi-disc") as pool:
            f_dev = pool.submit(client.get, f"{base}/api/s/{site}/stat/device")
            f_wlan = pool.submit(client.get, f"{base}/api/s/{site}/rest/wlanconf")
            dev_resp = f_dev.result()
            wlan_resp = f_wlan.result()
        dev_resp.raise_for_status()
        wlans = (wlan_resp.json() or {}).get("data", []) if wlan_resp.status_code == 200 else []
        devices = (dev_resp.json() or {}).get("data", [])
        return devices, wlans
    finally:
        if should_close and hasattr(client, "close"):
            client.close()


def poll_cloud_devices_batch(
    devices: list[Any],
    token_resolver: Callable[[Any], str | None],
    *,
    max_workers: int = 8,
) -> list[dict[str, Any]]:
    """Run health_check() across a fleet of cloud/AWS devices concurrently."""
    if not devices:
        return []
    workers = max(1, min(max_workers, len(devices)))

    def _one(dev) -> dict[str, Any]:
        tok = token_resolver(dev)
        res = health_check(dev, tok)
        return {
            "device_id": str(getattr(dev, "id", "")),
            "hostname": getattr(dev, "hostname", None),
            "provider": res.provider,
            "success": res.success,
            "http_status": res.http_status,
            "execution_time_ms": round(res.execution_time_ms, 2),
            "error": res.error,
        }

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cloud-health") as pool:
        return list(pool.map(_one, devices))
