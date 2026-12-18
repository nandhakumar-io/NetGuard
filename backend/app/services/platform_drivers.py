"""Unified platform/driver resolution for Netmiko, NAPALM, NETCONF, RESTCONF, gNMI, and Cloud APIs.

Historically NetGuard mapped Device.vendor alone (e.g. "cisco" -> "cisco_ios"),
ignoring Device.platform ("IOS-XE", "NX-OS", "IOS-XR", "ASA", "Junos EVO",
"C9800", "Meraki", "Mist", "AWS"). This module centralizes driver resolution
so protocol_manager, deployment_engine, health_monitor, and netconf_service
all select the right driver and protocol dialect consistently.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PlatformProfile:
    """Resolved automation capabilities and driver names for one device."""

    netmiko_device_type: str
    napalm_driver: str | None
    netconf_device_params: str
    restconf_dialect: str  # "ietf" | "iosxe" | "nxapi" | "junos" | "openconfig" | "cloud_api"
    default_gnmi_port: int
    telnet_device_type: str | None = None
    is_cloud_managed: bool = False


# Canonical profiles keyed by normalized platform alias.
_PLATFORM_PROFILES: dict[str, PlatformProfile] = {
    # --- Modern & Classic Cisco ---
    "cisco_ios": PlatformProfile(
        netmiko_device_type="cisco_ios",
        napalm_driver="ios",
        netconf_device_params="iosxe",
        restconf_dialect="iosxe",
        default_gnmi_port=9339,
        telnet_device_type="cisco_ios_telnet",
    ),
    "cisco_iosxe": PlatformProfile(
        netmiko_device_type="cisco_xe",
        napalm_driver="ios",
        netconf_device_params="iosxe",
        restconf_dialect="iosxe",
        default_gnmi_port=9339,
        telnet_device_type="cisco_ios_telnet",
    ),
    "cisco_c9800": PlatformProfile(
        netmiko_device_type="cisco_xe",
        napalm_driver="ios",
        netconf_device_params="iosxe",
        restconf_dialect="iosxe",
        default_gnmi_port=9339,
    ),
    "cisco_nxos": PlatformProfile(
        netmiko_device_type="cisco_nxos",
        napalm_driver="nxos_ssh",
        netconf_device_params="nexus",
        restconf_dialect="nxapi",
        default_gnmi_port=50051,
    ),
    "cisco_iosxr": PlatformProfile(
        netmiko_device_type="cisco_xr",
        napalm_driver="iosxr",
        netconf_device_params="iosxr",
        restconf_dialect="openconfig",
        default_gnmi_port=57400,
        telnet_device_type="cisco_xr_telnet",
    ),
    "cisco_asa": PlatformProfile(
        netmiko_device_type="cisco_asa",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="ietf",
        default_gnmi_port=9339,
    ),
    "cisco_ftd": PlatformProfile(
        netmiko_device_type="cisco_ftd",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="cloud_api",
        default_gnmi_port=9339,
    ),
    # --- Modern & Classic Juniper ---
    "juniper_junos": PlatformProfile(
        netmiko_device_type="juniper_junos",
        napalm_driver="junos",
        netconf_device_params="junos",
        restconf_dialect="junos",
        default_gnmi_port=32767,
        telnet_device_type="juniper_junos_telnet",
    ),
    "juniper_evo": PlatformProfile(
        netmiko_device_type="juniper_junos",
        napalm_driver="junos",
        netconf_device_params="junos",
        restconf_dialect="openconfig",
        default_gnmi_port=32767,
        telnet_device_type="juniper_junos_telnet",
    ),
    # --- Arista ---
    "arista_eos": PlatformProfile(
        netmiko_device_type="arista_eos",
        napalm_driver="eos",
        netconf_device_params="default",
        restconf_dialect="openconfig",
        default_gnmi_port=6030,
        telnet_device_type="arista_eos_telnet",
    ),
    # --- Wireless / Campus Vendors ---
    "aruba_os": PlatformProfile(
        netmiko_device_type="aruba_os",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="ietf",
        default_gnmi_port=9339,
    ),
    "aruba_aoscx": PlatformProfile(
        netmiko_device_type="aruba_aoscx",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="ietf",
        default_gnmi_port=9339,
    ),
    "ubiquiti_unifi": PlatformProfile(
        netmiko_device_type="ubiquiti_unifiswitch",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="cloud_api",
        default_gnmi_port=9339,
        is_cloud_managed=True,
    ),
    "fortinet_fortios": PlatformProfile(
        netmiko_device_type="fortinet",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="cloud_api",
        default_gnmi_port=9339,
    ),
    "paloalto_panos": PlatformProfile(
        netmiko_device_type="paloalto_panos",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="cloud_api",
        default_gnmi_port=9339,
    ),
    # --- Cloud-Managed & Cloud-Native Network Devices ---
    "meraki_cloud": PlatformProfile(
        netmiko_device_type="linux",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="cloud_api",
        default_gnmi_port=9339,
        is_cloud_managed=True,
    ),
    "mist_cloud": PlatformProfile(
        netmiko_device_type="linux",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="cloud_api",
        default_gnmi_port=9339,
        is_cloud_managed=True,
    ),
    "aws_cloud": PlatformProfile(
        netmiko_device_type="linux",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="cloud_api",
        default_gnmi_port=9339,
        is_cloud_managed=True,
    ),
    "linux": PlatformProfile(
        netmiko_device_type="linux",
        napalm_driver=None,
        netconf_device_params="default",
        restconf_dialect="ietf",
        default_gnmi_port=9339,
    ),
}

# Maps free-text Device.platform strings (lowercased, punctuation collapsed)
# to a canonical profile key above.
_PLATFORM_ALIASES: dict[str, str] = {
    "ios": "cisco_ios",
    "iosv": "cisco_ios",
    "cisco_ios": "cisco_ios",
    "ios-xe": "cisco_iosxe",
    "iosxe": "cisco_iosxe",
    "cisco_xe": "cisco_iosxe",
    "cat9k": "cisco_iosxe",
    "catalyst": "cisco_iosxe",
    "c8000v": "cisco_iosxe",
    "csr1000v": "cisco_iosxe",
    "c9800": "cisco_c9800",
    "ios-xe wlc": "cisco_c9800",
    "catalyst 9800": "cisco_c9800",
    "nx-os": "cisco_nxos",
    "nxos": "cisco_nxos",
    "nexus": "cisco_nxos",
    "cisco_nxos": "cisco_nxos",
    "ios-xr": "cisco_iosxr",
    "iosxr": "cisco_iosxr",
    "cisco_xr": "cisco_iosxr",
    "asa": "cisco_asa",
    "cisco_asa": "cisco_asa",
    "ftd": "cisco_ftd",
    "firepower": "cisco_ftd",
    "meraki": "meraki_cloud",
    "meraki_api": "meraki_cloud",
    "junos": "juniper_junos",
    "juniper_junos": "juniper_junos",
    "vsrx": "juniper_junos",
    "vmx": "juniper_junos",
    "ex": "juniper_junos",
    "qfx": "juniper_junos",
    "junos evo": "juniper_evo",
    "junos-evo": "juniper_evo",
    "junos evolved": "juniper_evo",
    "junos os evolved": "juniper_evo",
    "evo": "juniper_evo",
    "mist": "mist_cloud",
    "mist_api": "mist_cloud",
    "eos": "arista_eos",
    "arista_eos": "arista_eos",
    "arubaos": "aruba_os",
    "aruba_os": "aruba_os",
    "aos-cx": "aruba_aoscx",
    "aoscx": "aruba_aoscx",
    "aruba_aoscx": "aruba_aoscx",
    "unifi": "ubiquiti_unifi",
    "ubiquiti": "ubiquiti_unifi",
    "fortios": "fortinet_fortios",
    "fortigate": "fortinet_fortios",
    "pan-os": "paloalto_panos",
    "panos": "paloalto_panos",
    "aws": "aws_cloud",
    "aws_vpc": "aws_cloud",
    "aws_tgw": "aws_cloud",
    "aws_network_firewall": "aws_cloud",
    "aws_vpn": "aws_cloud",
    "aws_ec2": "aws_cloud",
    "linux": "linux",
}

_VENDOR_DEFAULT_KEY: dict[str, str] = {
    "cisco": "cisco_ios",
    "juniper": "juniper_junos",
    "arista": "arista_eos",
    "linux": "linux",
    "tplink": "linux",
    "meraki": "meraki_cloud",
    "mist": "mist_cloud",
    "aws": "aws_cloud",
    "aruba": "aruba_aoscx",
    "ubiquiti": "ubiquiti_unifi",
    "fortinet": "fortinet_fortios",
    "paloalto": "paloalto_panos",
}

NAPALM_DRIVER_BY_NETMIKO_TYPE: dict[str, str] = {
    "cisco_ios": "ios",
    "cisco_xe": "ios",
    "cisco_nxos": "nxos_ssh",
    "cisco_xr": "iosxr",
    "juniper_junos": "junos",
    "arista_eos": "eos",
}

TELNET_DEVICE_TYPE_BY_NETMIKO: dict[str, str] = {
    "cisco_ios": "cisco_ios_telnet",
    "cisco_xe": "cisco_ios_telnet",
    "cisco_xr": "cisco_xr_telnet",
    "juniper_junos": "juniper_junos_telnet",
    "arista_eos": "arista_eos_telnet",
}


def _normalize(value: str | None) -> str:
    if not value:
        return ""
    if hasattr(value, "value"):
        value = value.value
    return str(value).strip().lower()


_SORTED_PLATFORM_ALIASES: list[tuple[str, str]] = sorted(
    _PLATFORM_ALIASES.items(),
    key=lambda item: len(item[0]),
    reverse=True,
)


def _alias_matches(alias: str, text: str) -> bool:
    if not alias or not text:
        return False
    if len(alias) <= 3:
        import re as _re

        return bool(_re.search(rf"(?<![a-z0-9]){_re.escape(alias)}(?![a-z0-9])", text))
    return alias in text


def resolve_platform_profile(
    vendor: str | None,
    platform: str | None = None,
    model: str | None = None,
) -> PlatformProfile:
    """Resolve the automation profile for a device from vendor + platform + model."""
    p_norm = _normalize(platform)
    v_norm = _normalize(vendor)
    m_norm = _normalize(model)

    if p_norm in _PLATFORM_ALIASES:
        key = _PLATFORM_ALIASES[p_norm]
        # Upgrade generic IOS-XE platform to C9800 profile when model is a 9800 WLC
        if key == "cisco_iosxe" and ("9800" in m_norm):
            return _PLATFORM_PROFILES["cisco_c9800"]
        return _PLATFORM_PROFILES[key]

    # Partial match sorted longest-alias-first so "ios-xe", "ios-xr", and
    # "junos os evolved" always take precedence over "ios" or "junos".
    for alias, key in _SORTED_PLATFORM_ALIASES:
        if _alias_matches(alias, p_norm):
            if key == "cisco_iosxe" and ("9800" in m_norm):
                return _PLATFORM_PROFILES["cisco_c9800"]
            return _PLATFORM_PROFILES[key]

    # Model-based hints when platform wasn't filled in yet
    if v_norm == "cisco":
        if any(tok in m_norm for tok in ("n9k", "n7k", "n5k", "n3k", "nexus")):
            return _PLATFORM_PROFILES["cisco_nxos"]
        if any(tok in m_norm for tok in ("asr9", "ncs", "iosxr", "xrv")):
            return _PLATFORM_PROFILES["cisco_iosxr"]
        if any(tok in m_norm for tok in ("c9800", "9800")):
            return _PLATFORM_PROFILES["cisco_c9800"]
        if any(tok in m_norm for tok in ("c9", "cat9", "c8000", "csr1000", "isr4")):
            return _PLATFORM_PROFILES["cisco_iosxe"]
        if "asa" in m_norm:
            return _PLATFORM_PROFILES["cisco_asa"]

    key = _VENDOR_DEFAULT_KEY.get(v_norm, "cisco_ios")
    return _PLATFORM_PROFILES[key]
