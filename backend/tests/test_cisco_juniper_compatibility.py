"""End-to-end compatibility test suite for Cisco & Juniper platforms.

Exercises every major NetGuard subsystem across Cisco (IOS, IOS-XE, C9800,
NX-OS, IOS-XR, ASA) and Juniper (Junos, Junos EVO, EX, QFX, SRX, MX/PTX)
to verify driver selection, NETCONF/SSH/Telnet config push & read,
validation, risk analysis, section rollback, SNMP polling/discovery, FHRP/PoE,
health monitoring, syslog correlation, command guard, secret scanning, and
EOL checks work seamlessly together.
"""
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import uuid

import pytest

from app.models.device import Device, DeviceVendor
from app.services import (
    command_guard,
    config_format_service,
    config_intent_service,
    config_section_service,
    deployment_engine,
    eol_service,
    fhrp_poe_service,
    health_monitor,
    netconf_service,
    network_discovery_service,
    platform_drivers,
    protocol_manager,
    risk_engine,
    rollback_service,
    secret_scan_service,
    snmp_service,
    syslog_service,
    validation_engine,
)
from app.services.snmp_service import SnmpAuthConfig


# ---------------------------------------------------------------------------
# 1. Platform driver & rollback resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "vendor,platform,model,expected_netmiko,expected_napalm,expected_netconf",
    [
        ("cisco", "IOS", "C2960X", "cisco_ios", "ios", "iosxe"),
        ("cisco", "IOS-XE", "C9300-48P", "cisco_xe", "ios", "iosxe"),
        ("cisco", "IOS-XE", "C9800-40-K9", "cisco_xe", "ios", "iosxe"),
        ("cisco", "NX-OS", "N9K-C93180YC-FX3", "cisco_nxos", "nxos_ssh", "nexus"),
        ("cisco", "IOS-XR", "ASR9902", "cisco_xr", "iosxr", "iosxr"),
        ("cisco", "ASA", "ASA5516-X", "cisco_asa", None, "default"),
        ("cisco", None, "N9K-C9336C-FX2", "cisco_nxos", "nxos_ssh", "nexus"),
        ("cisco", None, "C9200L-24P", "cisco_xe", "ios", "iosxe"),
        ("juniper", "Junos", "EX3400-48P", "juniper_junos", "junos", "junos"),
        ("juniper", "Junos", "QFX5120-48Y", "juniper_junos", "junos", "junos"),
        ("juniper", "Junos", "SRX345", "juniper_junos", "junos", "junos"),
        ("juniper", "Junos OS Evolved", "PTX10004", "juniper_junos", "junos", "junos"),
    ],
)
def test_cisco_juniper_driver_and_rollback_resolution(
    vendor, platform, model, expected_netmiko, expected_napalm, expected_netconf
):
    profile = platform_drivers.resolve_platform_profile(vendor, platform, model)
    assert profile.netmiko_device_type == expected_netmiko
    assert profile.napalm_driver == expected_napalm
    assert profile.netconf_device_params == expected_netconf

    dev = SimpleNamespace(vendor=DeviceVendor(vendor), platform=platform, model=model)
    assert protocol_manager._netmiko_device_type(dev) == expected_netmiko
    assert rollback_service._netmiko_type(dev) == expected_netmiko


# ---------------------------------------------------------------------------
# 2. Deployment Engine (commit vs save_config + telnet command)
# ---------------------------------------------------------------------------


def test_deployment_engine_uses_commit_on_junos_and_iosxr_and_save_on_ios():
    calls = []

    class FakeConn:
        def __init__(self, device_type):
            self.device_type = device_type

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def send_config_set(self, commands):
            calls.append((self.device_type, "send_config_set", list(commands)))
            return "applied"

        def save_config(self):
            if self.device_type in ("juniper_junos", "cisco_xr"):
                raise NotImplementedError("use commit()")
            calls.append((self.device_type, "save_config"))
            return "saved"

        def commit(self, **kwargs):
            calls.append((self.device_type, "commit", kwargs))
            return "commit complete"

        def exit_config_mode(self):
            calls.append((self.device_type, "exit_config_mode"))

    with patch(
        "netmiko.ConnectHandler",
        side_effect=lambda **kw: FakeConn(kw["device_type"]),
    ):
        res_ios = deployment_engine.deploy_config(
            "sw-cisco", "10.0.0.1", "cisco_ios", "admin", "pw", ["interface Gi0/1", "no shutdown"], max_attempts=1
        )
        res_junos = deployment_engine.deploy_config(
            "sw-junos", "10.0.0.2", "juniper_junos", "admin", "pw", ["set interfaces ge-0/0/1 disable"], max_attempts=1
        )
        res_xr = deployment_engine.deploy_config(
            "rtr-xr", "10.0.0.3", "cisco_xr", "admin", "pw", ["interface GigabitEthernet0/0/0/1", "no shutdown"], max_attempts=1
        )

    assert res_ios.success is True
    assert res_junos.success is True
    assert "commit complete" in res_junos.output
    assert res_xr.success is True
    assert ("cisco_ios", "save_config") in calls
    assert ("juniper_junos", "commit", {"and_quit": True}) in calls
    assert ("cisco_xr", "commit", {}) in calls
    assert ("cisco_xr", "exit_config_mode") in calls


def test_telnet_running_config_fallback_uses_vendor_specific_command():
    seen_commands = {}

    class FakeTelnetConn:
        def __init__(self, device_type):
            self.device_type = device_type

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def send_command(self, cmd):
            seen_commands[self.device_type] = cmd
            return "config-output"

    fake_napalm = SimpleNamespace(get_network_driver=MagicMock(side_effect=OSError("no ssh")))
    with patch.dict("sys.modules", {"napalm": fake_napalm}), patch(
        "netmiko.ConnectHandler",
        side_effect=lambda **kw: FakeTelnetConn(kw["device_type"]),
    ):
        cfg_cisco, proto_cisco = deployment_engine.read_running_config("cisco_ios", "10.0.0.1", "u", "p")
        cfg_junos, proto_junos = deployment_engine.read_running_config("juniper_junos", "10.0.0.2", "u", "p")

    assert proto_cisco == "telnet" and cfg_cisco == "config-output"
    assert proto_junos == "telnet" and cfg_junos == "config-output"
    assert seen_commands["cisco_ios_telnet"] == "show running-config"
    assert seen_commands["juniper_junos_telnet"] == "show configuration"


# ---------------------------------------------------------------------------
# 3. NETCONF & Config Formatting (IOS-XE XML & Junos XML/set/opstate)
# ---------------------------------------------------------------------------


def test_cisco_and_juniper_netconf_formatting_and_interface_parsing():
    # Cisco CLI -> cli-config-data NETCONF payload
    wrapped = config_format_service.cli_to_netconf_config("interface Gi0/1\n description uplink\n no shutdown\n")
    assert '<cli-config-data xmlns="http://cisco.com/yang/cisco-ia">' in wrapped
    assert "<cmd>interface Gi0/1</cmd>" in wrapped

    # Cisco IOS-XE native XML interface parsing
    iosxe_xml = """<native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native">
      <interface>
        <GigabitEthernet>
          <name>0/1</name>
          <description>uplink-to-core</description>
          <ip><address><primary><address>10.1.1.1</address><mask>255.255.255.252</mask></primary></address></ip>
        </GigabitEthernet>
      </interface>
    </native>"""
    cisco_ifaces = config_format_service.parse_interfaces(iosxe_xml, "netconf")
    assert len(cisco_ifaces) == 1
    assert cisco_ifaces[0].name == "GigabitEthernet0/1"
    assert cisco_ifaces[0].admin_status == "up"
    assert "10.1.1.1/255.255.255.252" in cisco_ifaces[0].ip_addresses

    # Junos <get-config> read-only attribute stripping for safe restore
    junos_ro_xml = (
        '<configuration xmlns:junos="http://xml.juniper.net/junos/1.1/junos" '
        'junos:changed-seconds="1700000000" junos:commit-user="admin">'
        "<system><host-name>ex3400-1</host-name></system>"
        "</configuration>"
    )
    cleaned = config_format_service.strip_junos_readonly_attrs(junos_ro_xml)
    assert cleaned is not None
    assert "changed-seconds" not in cleaned
    assert "commit-user" not in cleaned
    assert "<host-name>ex3400-1</host-name>" in cleaned

    # Junos operational <get-interface-information> parsing (including lo0 with Unlimited MTU)
    junos_opstate = """<interface-information>
      <physical-interface>
        <name>ge-0/0/0</name>
        <admin-status>up</admin-status>
        <oper-status>up</oper-status>
        <mtu>1514</mtu>
        <speed>1000mbps</speed>
        <logical-interface>
          <name>ge-0/0/0.0</name>
          <address-family><address-family-name>inet</address-family-name>
            <interface-address><ifa-local>10.0.12.1</ifa-local></interface-address>
          </address-family>
        </logical-interface>
      </physical-interface>
      <physical-interface>
        <name>lo0</name>
        <admin-status>up</admin-status>
        <oper-status>up</oper-status>
        <mtu>Unlimited</mtu>
      </physical-interface>
    </interface-information>"""
    junos_ifaces = config_format_service.parse_interfaces(junos_opstate, "netconf-junos-opstate")
    assert [i.name for i in junos_ifaces] == ["ge-0/0/0", "lo0"]
    assert junos_ifaces[0].ip_addresses == ["10.0.12.1"]
    assert junos_ifaces[1].mtu is None

    # Junos switchport & RSTP edge parsing
    junos_sw_xml = """<configuration>
      <interfaces>
        <interface>
          <name>ge-0/0/10</name>
          <unit><name>0</name><family><ethernet-switching><port-mode>trunk</port-mode>
            <vlan><members>vlan10</members><members>vlan20</members></vlan>
          </ethernet-switching></family></unit>
        </interface>
      </interfaces>
      <protocols><rstp><interface><name>ge-0/0/10.0</name><edge/></interface></rstp></protocols>
    </configuration>"""
    sw_parsed = config_format_service.parse_junos_switchport_config(junos_sw_xml)
    assert sw_parsed["ge-0/0/10"]["mode"] == "trunk"
    assert sw_parsed["ge-0/0/10"]["trunk_vlans"] == ["vlan10", "vlan20"]
    assert sw_parsed["ge-0/0/10"]["edge_port"] is True


# ---------------------------------------------------------------------------
# 4. Validation, Config Intents, Secret Scan, Command Guard
# ---------------------------------------------------------------------------


def test_validation_intents_secrets_and_command_guard_cisco_and_juniper():
    # Syntax validation
    assert validation_engine.validate_syntax(
        "vlan 20\ninterface GigabitEthernet0/1\n switchport access vlan 20\n no shutdown",
        vendor="cisco",
    ).passed is True
    assert validation_engine.validate_syntax(
        "set interfaces ge-0/0/1 unit 0 family inet address 10.0.12.1/30\ncommit",
        vendor="juniper",
    ).passed is True
    assert validation_engine.validate_syntax(
        "interfaces {\n  ge-0/0/1 {\n    unit 0;\n  }\n}",
        vendor="juniper",
    ).passed is True

    # Config intents across Cisco IOS/NX-OS/IOS-XR and Juniper Junos
    for intent in [
        config_intent_service.ConfigIntent(
            kind=config_intent_service.IntentKind.SET_INTERFACE_DESCRIPTION,
            params={"interface": "et-0/0/0", "description": "Uplink"},
        ),
        config_intent_service.ConfigIntent(
            kind=config_intent_service.IntentKind.ADD_STATIC_ROUTE,
            params={"prefix": "10.99.0.0", "mask": "255.255.0.0", "next_hop": "10.0.0.1"},
        ),
        config_intent_service.ConfigIntent(
            kind=config_intent_service.IntentKind.SET_NTP_SERVER,
            params={"server_ip": "10.0.0.10"},
        ),
        config_intent_service.ConfigIntent(kind=config_intent_service.IntentKind.CLEAR_ARP_CACHE, params={}),
        config_intent_service.ConfigIntent(kind=config_intent_service.IntentKind.CLEAR_MAC_TABLE, params={}),
    ]:
        rendered = config_intent_service.render_intent_for_all_vendors(intent)
        assert rendered["cisco_ios"]
        assert rendered["cisco_nxos"]
        assert rendered["juniper_junos"]

    # Secret scan detects Cisco Type 7 / plaintext AND Juniper plaintext secret
    cisco_secret_findings = secret_scan_service.scan_text("username admin password 7 0822455D0A16\nsnmp-server community public RO")
    assert {f.rule for f in cisco_secret_findings} >= {"cisco_type7_password", "snmp_community"}
    junos_secret_findings = secret_scan_service.scan_text('set system root-authentication plain-text-password\nset system login user netops authentication secret "ClearPass123"')
    assert any(f.rule == "junos_secret_plaintext" for f in junos_secret_findings)
    # Already-hashed Junos $9$ secret is allowed
    assert secret_scan_service.scan_text('set system login user netops authentication encrypted-password "$9$xyz"') == []

    # Command guard blocks Cisco reload/write erase AND Juniper request system reboot/halt
    for destructive in ["reload\n", "write erase\n", "request system reboot\n", "request system halt\n"]:
        st = command_guard.LineGuardState(device_id="d1", username="admin")
        _, forwarded, blocked = command_guard.feed_keystroke(st, destructive)
        assert blocked is not None
        assert "\n" not in (forwarded or "")


# ---------------------------------------------------------------------------
# 5. Risk Engine (CIDR/Junos/NX-OS/XR) & Section-Level Rollback
# ---------------------------------------------------------------------------


def test_risk_engine_parses_cisco_and_juniper_cidr_bgp_evpn_and_routes():
    junos_cur = """
    set routing-options autonomous-system 65100
    set protocols bgp group EBGP neighbor 192.0.2.2 peer-as 65200
    set interfaces ge-0/0/0 unit 0 family inet address 10.0.12.1/30
    set protocols evpn vni-options vni 10100
    """
    junos_prop = """
    set routing-options autonomous-system 65100
    delete protocols bgp group EBGP neighbor 192.0.2.2 peer-as 65200
    set interfaces ge-0/0/0 unit 0 family inet address 10.0.12.1/30
    set routing-options static route 0.0.0.0/0 next-hop 10.0.12.2
    """
    parsed_junos = risk_engine.parse_config(junos_cur)
    assert ("10.0.12.1", "255.255.255.252") in parsed_junos.ip_addresses
    assert parsed_junos.bgp_asn == "65100"
    assert parsed_junos.bgp_neighbors["192.0.2.2"] == "65200"

    res = risk_engine.analyze(junos_prop, junos_cur)
    assert res.risk_score >= 30
    assert any("192.0.2.2" in f for f in res.findings)

    # Cisco IOS-XR / NX-OS CIDR parsing
    xr_cfg = "interface GigabitEthernet0/0/0/0\n ipv4 address 10.10.20.1/29\n"
    parsed_xr = risk_engine.parse_config(xr_cfg)
    assert ("10.10.20.1", "255.255.255.248") in parsed_xr.ip_addresses


def test_partial_section_rollback_works_for_cisco_junos_set_and_junos_curly():
    cisco_cur = "vlan 10\n name USERS\n!\ninterface Gi0/1\n description new\n shutdown\n!\n"
    cisco_snap = "vlan 10\n name USERS\n!\ninterface Gi0/1\n description old\n no shutdown\n!\n"
    cisco_new, _ = config_section_service.build_partial_config(cisco_cur, cisco_snap, "Interface:Gi0/1")
    assert "description old" in cisco_new and "no shutdown" in cisco_new

    junos_set_cur = "set vlans v10 vlan-id 10\nset interfaces ge-0/0/1 disable\n"
    junos_set_snap = "set vlans v10 vlan-id 10\nset interfaces ge-0/0/1 description restored\n"
    junos_set_new, _ = config_section_service.build_partial_config(junos_set_cur, junos_set_snap, "Interface:ge-0/0/1")
    assert "description restored" in junos_set_new and "disable" not in junos_set_new

    junos_curly_cur = "interfaces {\n    ge-0/0/1 {\n        disable;\n    }\n}\nfirewall {\n    filter FOO {}\n}\n"
    junos_curly_snap = "interfaces {\n    ge-0/0/1 {\n        description ok;\n    }\n}\nfirewall {\n    filter FOO {}\n}\n"
    curly_sections = config_section_service.list_sections(junos_curly_cur)
    assert {s.key for s in curly_sections} == {"Interface:ge-0/0/1" if False else "Interface:interfaces", "ACL:firewall"}
    junos_curly_new, _ = config_section_service.build_partial_config(
        junos_curly_cur, junos_curly_snap, "Interface:interfaces"
    )
    assert "description ok;" in junos_curly_new and "disable;" not in junos_curly_new


# ---------------------------------------------------------------------------
# 6. Health Monitor, SNMP Polling, Discovery, FHRP/PoE, Syslog, EOL
# ---------------------------------------------------------------------------


def test_health_monitor_handles_not_implemented_and_snmp_ospf_fallback():
    # SNMP fallback shape produced by ProtocolManager.get_ospf_neighbors()
    ok = health_monitor.check_ospf_neighbors_from_raw(
        {"snmp_neighbors": [{"neighbor_ip": "10.0.0.2", "state": "full"}]}
    )
    assert ok.passed is True
    assert "1/1" in ok.detail

    bad = health_monitor.check_ospf_neighbors_from_raw(
        {"snmp_neighbors": [{"neighbor_ip": "10.0.0.2", "state": "init"}]}
    )
    assert bad.passed is False
    assert "0/1" in bad.detail

    # Real NAPALM drivers (ios, junos, nxos_ssh, iosxr) do not implement get_ospf_neighbors
    fake_dev = MagicMock()
    fake_dev.get_ospf_neighbors.side_effect = NotImplementedError()
    fake_napalm = SimpleNamespace(get_network_driver=MagicMock(return_value=MagicMock(return_value=fake_dev)))
    with patch.dict("sys.modules", {"napalm": fake_napalm}):
        for dt in ("cisco_ios", "cisco_xe", "cisco_nxos", "cisco_xr", "juniper_junos"):
            out = health_monitor.check_ospf_neighbors(dt, "10.0.0.1", "admin", "pw")
            assert out.passed is True
            assert "Not applicable" in out.detail


def test_snmp_discovery_inventory_cisco_cdp_and_juniper_lldp_jnxbox(monkeypatch):
    def fake_get(ip, auth, oid, timeout=3.0):
        return {
            snmp_service.OIDS["sysName"]: "junos-ex3400-1",
            snmp_service.OIDS["sysDescr"]: "Juniper Networks, Inc. ex3400-48p Ethernet Switch, kernel JUNOS 21.4R3.15",
            snmp_service.JUNIPER_BOX_OIDS["jnxBoxDescr"]: "EX3400-48P",
            snmp_service.JUNIPER_BOX_OIDS["jnxBoxSerialNo"]: "JNX12345678",
        }.get(oid)

    def fake_walk(ip, auth, oid, timeout=3.0):
        return {
            snmp_service.LLDP_OIDS["lldpRemChassisId"]: {"0.535.1": "aa:bb:cc:dd:ee:ff"},
            snmp_service.LLDP_OIDS["lldpRemSysName"]: {"0.535.1": "core-cisco-9300"},
            snmp_service.LLDP_OIDS["lldpRemPortId"]: {"0.535.1": "TenGigabitEthernet1/1/1"},
            snmp_service.LLDP_OIDS["lldpRemPortIdSubtype"]: {"0.535.1": "5"},
            snmp_service.LLDP_OIDS["lldpRemChassisIdSubtype"]: {"0.535.1": "4"},
            snmp_service.LLDP_OIDS["lldpRemSysDesc"]: {"0.535.1": "Cisco IOS Software, C9300"},
            snmp_service.LLDP_OIDS["lldpLocPortIdSubtype"]: {"535": "5"},
            snmp_service.LLDP_OIDS["lldpLocPortId"]: {"535": "ge-0/0/47"},
            snmp_service.CDP_OIDS["cdpCacheDeviceId"]: {"10": "dist-nxos-1"},
            snmp_service.CDP_OIDS["cdpCacheDevicePort"]: {"10": "Ethernet1/49"},
            snmp_service.CDP_OIDS["cdpCachePlatform"]: {"10": "N9K-C93180YC"},
            snmp_service.IFTABLE_OIDS["ifDescr"]: {"10": "GigabitEthernet0/1"},
        }.get(oid, {})

    monkeypatch.setattr(snmp_service, "_get_via_pysnmp", fake_get)
    monkeypatch.setattr(snmp_service, "_walk", fake_walk)

    inv = snmp_service.discover_inventory("10.0.0.20", SnmpAuthConfig(version="v2c", community="public"), vendor="juniper")
    assert inv["detected_platform"] == "Junos"
    assert inv["detected_model"] == "EX3400-48P"
    assert inv["detected_serial_number"] == "JNX12345678"
    assert inv["detected_os_version"] == "21.4R3.15"
    assert inv["lldp_neighbors"][0]["local_port"] == "ge-0/0/47"
    assert inv["lldp_neighbors"][0]["neighbor_name"] == "core-cisco-9300"
    assert inv["cdp_neighbors"][0]["local_port"] == "GigabitEthernet0/1"


def test_fhrp_poe_syslog_and_eol_for_cisco_and_juniper(monkeypatch):
    # FHRP (Cisco HSRP + Juniper VRRP) & PoE (RFC 3621)
    walks = {
        fhrp_poe_service._OID_HSRP_STATE: {"1.1": "6", "2.2": "5"},  # group 1 active, group 2 standby
        fhrp_poe_service._OID_HSRP_VIP: {"1.1": "10.0.10.1", "2.2": "10.0.20.1"},
        fhrp_poe_service._OID_VRRP_STATE: {"10.10": "3"},  # master on Juniper
        fhrp_poe_service._OID_VRRP_VIP: {"10.10": "10.0.30.1"},
        fhrp_poe_service._OID_GLBP_STATE: {},
        fhrp_poe_service._OID_GLBP_VIP: {},
        fhrp_poe_service._OID_PSE_POWER: {"1": "185000"},
        fhrp_poe_service._OID_PSE_USAGE_THRESHOLD: {"1": "80"},
        fhrp_poe_service._OID_PORT_DETECTION: {"1.1": "3", "1.2": "3", "1.3": "2"},
    }
    monkeypatch.setattr(fhrp_poe_service, "_walk", lambda ip, auth, oid, timeout=3.0: walks.get(oid, {}))

    data = fhrp_poe_service.poll_fhrp_and_poe("10.0.0.5", SnmpAuthConfig(version="v2c", community="public"))
    assert len(data["fhrp_groups"]) == 3
    assert data["poe"]["powered_port_count"] == 2
    assert any(i["issue"] == "no_active" and i["group"] == "2" for i in data["fhrp_issues"])

    # Syslog parsing & correlation (Cisco IOS + Juniper Junos)
    cisco_log = syslog_service.parse_syslog_line("<187>Dec 17 12:00:01 cisco-sw %LINK-3-UPDOWN: Interface Gi0/1, changed state to down")
    junos_log = syslog_service.parse_syslog_line("<189>Dec 17 12:00:02 junos-ex mgd[1234]: UI_COMMIT: User 'admin' requested 'commit' operation")
    assert cisco_log.hostname == "cisco-sw"
    assert junos_log.hostname == "junos-ex"
    assert any(r[0] == "Interface Down" and r[2].search(f"{cisco_log.tag}: {cisco_log.message}") for r in syslog_service.CORRELATION_RULES)
    assert any(r[0] == "Config Changed" and r[2].search(f"{junos_log.tag}: {junos_log.message}") for r in syslog_service.CORRELATION_RULES)

    # EOL check for Cisco & Juniper
    cisco_eol = eol_service.check_device_eol("cisco", "WS-C2960X-48FPS-L", "15.2(7)E", today=date(2026, 12, 17))
    junos_eol = eol_service.check_device_eol("juniper", "EX2200-48P-4G", "12.3R12", today=date(2026, 12, 17))
    assert cisco_eol.matched is True and cisco_eol.is_eos is True
    assert junos_eol.matched is True and junos_eol.is_eos is True
