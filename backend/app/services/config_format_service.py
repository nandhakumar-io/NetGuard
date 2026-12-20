"""Human-readable formatting for raw protocol output.

Two problems this solves:

1. NETCONF's <get-config> reply is raw, unindented XML (Cisco IOS-XE
   native/YANG models nest 6-8 levels deep) -- readable to a parser, not
   to a person. `pretty_xml` re-indents it without changing a single tag
   or value, so the Configuration tab can show something a human can
   actually scan instead of one long line-wrapped blob.

2. `ProtocolManager.get_interfaces()` (protocol_manager.py) already
   fetches real per-interface data -- it was just never parsed into
   anything a UI could render, and never wired to an endpoint. Three
   protocols, three different wire formats:
     - NETCONF  -> XML (ietf-interfaces or Cisco native <interface> list)
     - RESTCONF -> JSON string (ietf-interfaces:interfaces)
     - SSH      -> Python repr() of NAPALM's get_interfaces() dict
   `parse_interfaces` normalizes all three into one common shape so the
   Interfaces tab can show real admin/oper status + IP addresses instead
   of only fleet-aggregate SNMP counters.
"""
from __future__ import annotations

import ast
import json
import logging
import re
import xml.dom.minidom
from dataclasses import dataclass, field
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as _xml_escape

logger = logging.getLogger("netguard.config_format")


def looks_like_xml(raw: str | None) -> bool:
    return bool(raw and raw.strip().startswith("<"))


def looks_like_json(raw: str | None) -> bool:
    if not str(raw).strip().startswith(("{", "[")):
        return False
    try:
        json.loads(raw)
        return True
    except (ValueError, TypeError):
        return False

def strip_rpc_envelope(raw: str | None) -> str | None:
    """Strips the outer <rpc-reply>/<data> NETCONF envelope from a
    <get-config> reply, returning just the actual config content (e.g.
    the <native>...</native> subtree) serialized back to XML.

    ncclient sets the <rpc-reply> `message-id` attribute to a fresh
    random `urn:uuid:...` value on *every single RPC call* -- storing the
    full envelope (as ConfigSnapshot/GoldenConfig baselines and the live
    read used for drift comparison all did) meant two reads of the exact
    same, completely unchanged device config always differed by at least
    that one line. In practice this showed up as every drift scan / CR
    diff rendering the *entire* config as "added"/"removed" around
    whatever the real one- or two-line change was (see the Drift page's
    "756 line(s) added, 2 line(s) removed" for a single assigned IP), and
    it also meant the risk/drift LLM prompts got a needlessly huge, mostly
    boilerplate blob to reason over -- a real contributor to the local
    Ollama pass timing out.

    Returns the original text unchanged if it doesn't look like an
    rpc-reply/data envelope (nothing to strip -- e.g. this is already
    inner content, or non-XML CLI text) or fails to parse for any reason;
    callers should never depend on stripping actually happening.
    """
    if not looks_like_xml(raw):
        return raw
    try:
        from lxml import etree as _lxml_etree

        root = _lxml_etree.fromstring(raw.encode("utf-8"))
    except Exception:
        return raw
    if _local(root.tag) != "rpc-reply":
        return raw
    data = next((child for child in root if _local(child.tag) == "data"), None)
    if data is None:
        return raw
    children = list(data)
    if not children:
        return raw
    try:
        return "".join(
            _lxml_etree.tostring(child, encoding="unicode") for child in children
        )
    except Exception:
        return raw


def parse_junos_switchport_config(raw: str | None) -> dict[str, dict]:
    """Parses the `<configuration>` blob returned by
    netconf_service.get_junos_switchport_config (interfaces + protocols/
    rstp subtree) into `{ifname: {"port_mode", "vlan", "trunk_vlans",
    "edge_port"}}`, keyed by the interface's *unit* name (e.g.
    "ge-0/0/0.0") to match how Junos operational interface names are
    reported elsewhere in this app.

    Reads straight from Junos's own configuration rather than SNMP:
    - <family><ethernet-switching> under each interface unit carries
      port-mode ("trunk"/"access") and the configured VLAN member(s).
      Junos's default port-mode when unset but ethernet-switching is
      configured is "access".
    - <protocols><rstp><interface> carries the RSTP edge-port setting
      (an <edge/> child element) per interface.

    Any parse failure just returns {} -- callers fall back to leaving
    these columns unpopulated, same as a failed SNMP walk would.
    """
    if not looks_like_xml(raw):
        return {}
    try:
        from lxml import etree as _lxml_etree

        root = _lxml_etree.fromstring(raw.encode("utf-8")) if isinstance(raw, str) else raw
    except Exception:
        return {}

    def _find(el, name):
        return el.find(name) if el is not None else None

    def _children_local(el, name):
        return [c for c in el if _local(c.tag) == name] if el is not None else []

    def _text_of(el, name):
        for c in _children_local(el, name):
            if c.text:
                return c.text.strip()
        return None

    # Keyed by *physical* interface name (e.g. "ge-0/0/0"), not
    # "physical.unit" -- that's what api.config_management.view_interfaces
    # looks these up by (i.name, from the physical-interface rows Junos's
    # operational <get-interface-information> reply returns; see
    # config_format_service._parse_interfaces_junos_opstate_xml). Most
    # switchports only ever have a single unit 0, so collapsing to the
    # physical name loses nothing in the common case; when a port has
    # multiple units configured, unit 0's switchport settings win (it's
    # the one actually carrying access/trunk config in virtually every
    # real switchport deployment) rather than being overwritten
    # unpredictably by whichever unit iterates last.
    result: dict[str, dict] = {}

    def _expand_member_range(start_name: str, end_name: str) -> list[str]:
        import re as _re

        m1 = _re.match(r"^(.*?)(\d+)$", start_name.strip())
        m2 = _re.match(r"^(.*?)(\d+)$", end_name.strip())
        if not m1 or not m2 or m1.group(1) != m2.group(1):
            return [start_name.strip(), end_name.strip()]
        prefix = m1.group(1)
        lo, hi = int(m1.group(2)), int(m2.group(2))
        if hi < lo or (hi - lo) > 256:
            return [start_name.strip()]
        return [f"{prefix}{idx}" for idx in range(lo, hi + 1)]

    def _extract_switchport(el) -> dict | None:
        units = _children_local(el, "unit")
        target_units = units or [None]
        for unit in target_units:
            unit_name = _text_of(unit, "name") if unit is not None else None
            if unit_name not in (None, "0") and len(target_units) > 1:
                continue
            family = next((c for c in (unit if unit is not None else el) if _local(c.tag) == "family"), None)
            eth_sw = next((c for c in family if _local(c.tag) == "ethernet-switching"), None) if family is not None else None
            if eth_sw is None:
                continue
            # Junos ELS (EX2300/EX3400/EX4300/QFX) uses <interface-mode>; legacy Junos uses <port-mode>
            port_mode = (
                _text_of(eth_sw, "interface-mode")
                or _text_of(eth_sw, "port-mode")
                or "access"
            ).lower()
            vlan_el = next((c for c in eth_sw if _local(c.tag) == "vlan"), None)
            members = [c.text.strip() for c in _children_local(vlan_el, "members") if c.text] if vlan_el is not None else []
            is_trunk = port_mode == "trunk" or len(members) > 1
            return {
                "vlan": members[0] if members and not is_trunk else None,
                "mode": "trunk" if is_trunk else port_mode,
                "trunk_vlans": members if is_trunk and members else None,
            }
        return None

    interfaces_el = next((el for el in root.iter() if _local(el.tag) == "interfaces"), None)
    range_members: dict[str, list[str]] = {}

    # First expand <interface-range> blocks (common on Juniper EX/QFX switches)
    for irange in _children_local(interfaces_el, "interface-range"):
        range_name = _text_of(irange, "name")
        names: list[str] = []
        for mr in _children_local(irange, "member-range"):
            s_name = _text_of(mr, "name")
            e_name = _text_of(mr, "end-range")
            if s_name and e_name:
                names.extend(_expand_member_range(s_name, e_name))
        for mem in _children_local(irange, "member"):
            m_name = _text_of(mem, "name")
            if m_name:
                names.append(m_name)
        if range_name and names:
            range_members[range_name] = names
        sp = _extract_switchport(irange)
        if not sp:
            continue
        for n in names:
            result[n] = dict(sp)

    # Then parse individual <interface> blocks so explicit per-port config overrides range defaults
    for iface in _children_local(interfaces_el, "interface"):
        base_name = _text_of(iface, "name")
        if not base_name:
            continue
        sp = _extract_switchport(iface)
        if sp:
            result[base_name] = sp

    protocols_el = next((el for el in root.iter() if _local(el.tag) == "protocols"), None)
    rstp_el = next((c for c in _children_local(protocols_el, "rstp")), None) if protocols_el is not None else None
    for rstp_if in _children_local(rstp_el, "interface"):
        name = _text_of(rstp_if, "name")
        if not name:
            continue
        # RSTP interface names are logical ("ge-0/0/0.0") or occasionally
        # "all" -- strip the unit suffix to key by physical name, same as
        # the ethernet-switching entries above. "all" (a wildcard meaning
        # every interface) isn't a real port name and is skipped here;
        # its effect isn't reflected per-port to avoid implying an
        # explicit edge setting that isn't actually present on any one
        # interface's own config stanza.
        if name == "all":
            continue
        physical_name = name.split(".", 1)[0]
        has_edge = any(_local(c.tag) == "edge" for c in rstp_if)
        targets = range_members.get(physical_name, [physical_name])
        for target in targets:
            entry = result.setdefault(target, {"vlan": None, "mode": None, "trunk_vlans": None})
            entry["edge_port"] = has_edge

    return result


def strip_junos_readonly_attrs(raw: str | None) -> str | None:
    """Strips Junos's read-only `junos:*` commit-metadata attributes
    (junos:changed-seconds, junos:changed-localtime, junos:commit-seconds,
    junos:commit-localtime, junos:commit-user, ...) from the top-level
    <configuration> element.

    Junos stamps these onto every <configuration> it hands back from
    <get-config> (they're how "show | compare" / commit history work),
    but they are NOT part of the writable configuration schema. Handing
    the same blob straight back to <edit-config> -- which is exactly
    what config restore/rollback does, feeding a prior snapshot's
    running-config text back to push_config -- makes Junos's schema
    validator reject the whole payload with:

        Element [{http://xml.juniper.net/xnm/1.1/xnm}configuration]
        does not meet requirement

    which is a schema-validation error on the <configuration> element
    itself, not on anything inside it. Without this, every Juniper
    restore/rollback push failed at edit-config even though the
    underlying config content was perfectly valid.

    Only strips attributes in the recognized `junos:` (xnm) namespace on
    the root <configuration> element -- leaves everything else (actual
    config content, any other vendor's XML) untouched. Returns the input
    unchanged if it doesn't parse as XML or isn't a <configuration>
    document, so this is safe to call unconditionally on any push_config
    payload.
    """
    if not looks_like_xml(raw):
        return raw
    try:
        from lxml import etree as _lxml_etree

        root = _lxml_etree.fromstring(raw.encode("utf-8"))
    except Exception:
        return raw
    if _local(root.tag) != "configuration":
        return raw
    # Match by local attribute name rather than a hard-coded namespace
    # URI -- real Junos <get-config> output binds these to the
    # "http://xml.juniper.net/junos/1.1/junos" namespace (conventionally
    # prefixed "junos:"), but relying on that exact URI string is
    # fragile across Junos releases/platforms. Every attribute Junos
    # attaches to the <configuration> root for commit/change bookkeeping
    # is one of this fixed, well-known set -- strip any attribute whose
    # local name matches one of these, regardless of which namespace
    # it's actually bound to.
    readonly_local_names = {
        "changed-seconds",
        "changed-localtime",
        "commit-seconds",
        "commit-localtime",
        "commit-user",
    }
    for attr in list(root.attrib):
        # attr is either a plain name or Clark notation "{uri}local"
        local_name = attr.rsplit("}", 1)[-1] if attr.startswith("{") else attr
        if local_name in readonly_local_names:
            del root.attrib[attr]
    try:
        return _lxml_etree.tostring(root, encoding="unicode")
    except Exception:
        return raw


def pretty_xml(raw: str | None) -> str | None:
    """Re-indents raw XML for display. Returns None (not an error string)
    if `raw` isn't parseable XML, so callers can fall back to showing the
    original text rather than an ugly traceback-derived message."""
    if not looks_like_xml(raw):
        return None
    try:
        parsed = xml.dom.minidom.parseString(raw)
    except Exception:
        # Might be multiple root elements because of strip_rpc_envelope.
        try:
            parsed = xml.dom.minidom.parseString(f"<config_data>\n{raw}\n</config_data>")
        except Exception:
            return None

    # minidom.toprettyxml() litters blank lines between every element;
    # strip them so the output isn't twice as tall as it needs to be.
    pretty = parsed.toprettyxml(indent="  ")
    lines = [line for line in pretty.splitlines() if line.strip()]
    return "\n".join(lines)


def cli_to_netconf_config(cli_text: str) -> str:
    """Wraps plain IOS-style CLI lines (the format every change request in
    this app is authored, validated (validation_engine), diffed
    (diff_engine), and risk-scored (risk_engine) in -- there is no
    separate "XML mode") as a NETCONF <config> payload IOS-XE will
    actually accept.

    Without this, `proposed_config` (plain CLI text, e.g. "interface
    GigabitEthernet0/3\\nshutdown") was being handed directly to
    ncclient's edit_config() as the NETCONF `config` payload, which
    ncclient/lxml tries to parse as XML and rejects immediately with
    "Start tag expected, '<' not found" -- CLI text was never going to
    parse as XML, this isn't a formatting bug, the payload was simply
    the wrong shape for the protocol.

    Rather than hand-translating every supported CLI command
    (validation_engine's allow-list alone covers ~50 first-word verbs)
    into per-leaf Cisco-IOS-XE-native YANG XML -- a large, fragile
    surface that would silently drift out of sync with that allow-list --
    this uses IOS-XE's documented `cli-config-data` NETCONF extension
    (namespace `http://cisco.com/yang/cisco-ia`), which takes a list of
    literal CLI lines and applies them exactly as if typed at the
    terminal, sub-mode context (e.g. `shutdown` after `interface
    GigabitEthernet0/3`) included. This is Cisco-specific -- callers
    should only use this for vendor="cisco" devices; other NETCONF
    vendors need their own equivalent (Junos: `load-configuration
    format text`) rather than silently sending this and failing anyway.
    """
    cmds = [
        line.strip() for line in cli_text.splitlines()
        if line.strip() and not line.strip().startswith(("!", "#"))
    ]
    cmd_xml = "".join(f"<cmd>{_xml_escape(c)}</cmd>" for c in cmds)
    return f'<cli-config-data xmlns="http://cisco.com/yang/cisco-ia">{cmd_xml}</cli-config-data>'


@dataclass
class InterfaceStatus:
    name: str
    description: str | None = None
    admin_status: str | None = None  # "up" | "down" | None (unknown)
    oper_status: str | None = None
    ip_addresses: list[str] = field(default_factory=list)
    mtu: int | None = None
    speed: str | None = None
    mac_address: str | None = None


# Namespaces seen in practice on IOS-XE / Junos / EOS <get-config> replies.
# Both ietf-interfaces (standard YANG) and Cisco's native model are tried;
# whichever one actually matches the document wins.
_NS_STRIP = re.compile(r"\{[^}]*\}")


def _local(tag: str) -> str:
    """Strips the XML namespace off a tag, e.g. '{urn:...}interface' -> 'interface'."""
    return _NS_STRIP.sub("", tag)


def _safe_int(raw: str | None) -> int | None:
    """Best-effort int parse for fields that are *usually* numeric but not
    always -- MTU in particular. Junos reports `<mtu>Unlimited</mtu>` on
    loopback (lo0) and some tunnel interfaces instead of a number, which
    is completely normal, expected output on every real Juniper device
    (not an edge case -- lo0 is always present). A bare `int(...)` on
    that value raises ValueError; previously that exception propagated
    out of the per-interface loop and was caught by parse_interfaces()'s
    top-level `except Exception: return []`, which discarded *every*
    interface on the device (not just lo0) the moment the walk reached
    the one with a non-numeric MTU. Returns None (rendered as "--" by
    the UI) for anything that isn't a clean integer, instead of raising.
    """
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _text(elem: ET.Element | None) -> str | None:
    return elem.text.strip() if elem is not None and elem.text else None


def _find_local(elem: ET.Element, name: str) -> ET.Element | None:
    for child in elem:
        if _local(child.tag) == name:
            return child
    return None


def _findall_local(elem: ET.Element, name: str):
    return [child for child in elem if _local(child.tag) == name]


def _parse_interfaces_xml(raw: str) -> list[InterfaceStatus]:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        # strip_rpc_envelope() might return multiple root elements (e.g. <native> and <interfaces>)
        # which isn't valid XML as a single string. Wrap them cleanly.
        try:
            root = ET.fromstring(f"<data>{raw}</data>")
        except ET.ParseError:
            return []
    results: list[InterfaceStatus] = []

    # ietf-interfaces: /rpc-reply/data/interfaces/interface[name,description,
    # enabled,oper-status,ipv4/address/ip]
    for interfaces_container in root.iter():
        if _local(interfaces_container.tag) != "interfaces":
            continue
        for iface in _findall_local(interfaces_container, "interface"):
            # Each interface is parsed independently -- one row with an
            # unexpected field (e.g. a non-numeric MTU) should be skipped,
            # not blow up parsing for every other interface on the device.
            try:
                name = _text(_find_local(iface, "name"))
                if not name:
                    continue
                enabled_elem = _find_local(iface, "enabled")
                oper_elem = _find_local(iface, "oper-status")
                status = InterfaceStatus(
                    name=name,
                    description=_text(_find_local(iface, "description")),
                    admin_status=(
                        {"true": "up", "false": "down"}.get(_text(enabled_elem) or "")
                        if enabled_elem is not None
                        else None
                    ),
                    oper_status=_text(oper_elem),
                    mtu=_safe_int(_text(_find_local(iface, "mtu"))),
                )
                for proto_name in ("ipv4", "ipv6"):
                    proto_elem = _find_local(iface, proto_name)
                    if proto_elem is None:
                        continue
                    for addr in _findall_local(proto_elem, "address"):
                        ip = _text(_find_local(addr, "ip"))
                        prefix = _text(_find_local(addr, "prefix-length"))
                        if ip:
                            status.ip_addresses.append(f"{ip}/{prefix}" if prefix else ip)
                results.append(status)
            except Exception:
                logger.debug("Skipping one unparsable ietf-interfaces row", exc_info=True)
                continue
        if results:
            return results

    # Cisco native: .../native/interface/<Type>/[name, description,
    # shutdown, ip/address/primary/address+mask]
    for native in root.iter():
        if _local(native.tag) != "interface":
            continue
        for type_elem in native:
            type_name = _local(type_elem.tag)
            if type_name in ("name", "description"):  # not an interface-type container
                continue
            for iface in list(type_elem) if _find_local(type_elem, "name") is None else [type_elem]:
                num = _text(_find_local(iface, "name"))
                if not num:
                    continue
                shutdown = _find_local(iface, "shutdown") is not None
                status = InterfaceStatus(
                    name=f"{type_name}{num}",
                    description=_text(_find_local(iface, "description")),
                    admin_status="down" if shutdown else "up",
                )
                ip_elem = _find_local(iface, "ip")
                addr_elem = _find_local(ip_elem, "address") if ip_elem is not None else None
                primary = _find_local(addr_elem, "primary") if addr_elem is not None else None
                if primary is not None:
                    ip = _text(_find_local(primary, "address"))
                    mask = _text(_find_local(primary, "mask"))
                    if ip:
                        status.ip_addresses.append(f"{ip}/{mask}" if mask else ip)
                results.append(status)

    return results


def _parse_interfaces_junos_opstate_xml(raw: str) -> list[InterfaceStatus]:
    """Parses <get-interface-information> operational XML from a real
    Junos device (see netconf_service.get_junos_interface_information).

    Junos's operational schema is physical-interface/logical-interface
    (not the config-shaped ietf-interfaces one): each <physical-interface>
    has <name>, <admin-status>, <oper-status>, <mtu>, <speed>,
    <hardware-physical-address>, and nested <logical-interface> entries
    that carry the actual IPv4/IPv6 addresses under
    address-family/interface-address/ifa-local. Physical- and
    logical-level status/IPs are merged into one InterfaceStatus per
    physical port (matching how the rest of the app treats one row per
    port), with the logical interface's addresses attached to it.
    """
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        try:
            root = ET.fromstring(f"<data>{raw}</data>")
        except ET.ParseError:
            return []

    results: list[InterfaceStatus] = []
    for phys in root.iter():
        if _local(phys.tag) != "physical-interface":
            continue
        # Each physical interface is parsed independently. This matters a
        # lot here specifically: Junos's own loopback interface (lo0) --
        # which is present in *every* get-interface-information reply --
        # reports "<mtu>Unlimited</mtu>" instead of a number. That used
        # to raise inside int(...), which propagated out of this loop and
        # was swallowed by parse_interfaces()'s top-level `except
        # Exception: return []`, silently discarding every interface on
        # the device (not just lo0) -- i.e. every real Juniper switch hit
        # this on every poll. See _safe_int().
        try:
            name = _text(_find_local(phys, "name"))
            if not name:
                continue
            status = InterfaceStatus(
                name=name,
                description=_text(_find_local(phys, "description")),
                admin_status=_text(_find_local(phys, "admin-status")),
                oper_status=_text(_find_local(phys, "oper-status")),
                mtu=_safe_int(_text(_find_local(phys, "mtu"))),
                speed=_text(_find_local(phys, "speed")),
                mac_address=_text(_find_local(phys, "hardware-physical-address")),
            )
            for logical in _findall_local(phys, "logical-interface"):
                for af in logical.iter():
                    if _local(af.tag) != "address-family":
                        continue
                    for iface_addr in af.iter():
                        if _local(iface_addr.tag) != "interface-address":
                            continue
                        ip = _text(_find_local(iface_addr, "ifa-local"))
                        if ip:
                            status.ip_addresses.append(ip)
            results.append(status)
        except Exception:
            logger.debug("Skipping one unparsable physical-interface row", exc_info=True)
            continue
    return results


def _parse_interfaces_json(raw: str) -> list[InterfaceStatus]:
    data = json.loads(raw)
    container = (
        data.get("ietf-interfaces:interfaces")
        or data.get("openconfig-interfaces:interfaces")
        or data.get("interfaces")
        or data
    )
    entries = container.get("interface", []) if isinstance(container, dict) else []
    results = []
    for iface in entries:
        state = iface.get("state") if isinstance(iface.get("state"), dict) else {}
        cfg = iface.get("config") if isinstance(iface.get("config"), dict) else {}
        enabled = state.get("enabled", cfg.get("enabled", iface.get("enabled", True)))
        oper = state.get("oper-status") or iface.get("oper-status")
        admin = state.get("admin-status") or iface.get("admin-status") or ("up" if enabled else "down")
        mtu = state.get("mtu") or cfg.get("mtu") or iface.get("mtu")

        status = InterfaceStatus(
            name=iface.get("name") or state.get("name") or "?",
            description=state.get("description") or cfg.get("description") or iface.get("description"),
            admin_status=str(admin).lower() if admin else None,
            oper_status=str(oper).lower() if oper else None,
            mtu=_safe_int(str(mtu)) if mtu is not None else None,
        )
        # IETF ipv4/ipv6 addresses
        for addr in (iface.get("ietf-ip:ipv4", {}) or {}).get("address", []):
            ip = addr.get("ip")
            prefix = addr.get("prefix-length")
            if ip:
                status.ip_addresses.append(f"{ip}/{prefix}" if prefix else ip)
        # OpenConfig subinterfaces -> ipv4/ipv6 addresses
        subifs = ((iface.get("subinterfaces") or {}).get("subinterface")) or []
        for sub in subifs:
            for proto_key in ("openconfig-if-ip:ipv4", "ipv4", "openconfig-if-ip:ipv6", "ipv6"):
                addrs = ((sub.get(proto_key) or {}).get("addresses") or {}).get("address") or []
                for addr in addrs:
                    state_a = addr.get("state") or {}
                    cfg_a = addr.get("config") or {}
                    ip = state_a.get("ip") or cfg_a.get("ip") or addr.get("ip")
                    prefix = (
                        state_a.get("prefix-length")
                        or cfg_a.get("prefix-length")
                        or addr.get("prefix-length")
                    )
                    if ip:
                        status.ip_addresses.append(f"{ip}/{prefix}" if prefix is not None else ip)
        results.append(status)
    return results


def _parse_interfaces_napalm_repr(raw: str) -> list[InterfaceStatus]:
    """NAPALM's get_interfaces() dict, currently stored via str(facts) --
    valid Python literal syntax, so ast.literal_eval (not eval) is safe
    and exact, unlike a JSON parse which would fail on the single-quoted
    Python repr."""
    data = ast.literal_eval(raw)
    if not isinstance(data, dict):
        return []
    results = []
    for name, info in data.items():
        if not isinstance(info, dict):
            continue
        results.append(
            InterfaceStatus(
                name=name,
                description=info.get("description") or None,
                admin_status="up" if info.get("is_enabled") else "down",
                oper_status="up" if info.get("is_up") else "down",
                mtu=info.get("mtu"),
                speed=f"{info['speed']} Mbps" if info.get("speed") else None,
                mac_address=info.get("mac_address") or None,
            )
        )
    return results


def parse_interfaces(raw: str | None, protocol: str) -> list[InterfaceStatus]:
    """Best-effort normalization; returns [] (never raises) on anything
    that doesn't parse cleanly -- a malformed/unexpected payload should
    degrade to 'no interfaces parsed', not a 500 on the Interfaces tab."""
    if not raw:
        return []
    try:
        if protocol == "netconf-junos-opstate":
            return _parse_interfaces_junos_opstate_xml(raw)
        if protocol == "netconf":
            return _parse_interfaces_xml(raw)
        if protocol == "restconf":
            return _parse_interfaces_json(raw)
        return _parse_interfaces_napalm_repr(raw)
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Structural XML diff + CLI-command / human-readable translation
# ---------------------------------------------------------------------------
# These three functions are called by:
#   - app.api.change_requests._score_change  (CR submission / rescore)
#   - app.services.risk_engine.analyze_drift  (drift scan AI summary)
#   - app.services.drift_service.detect_drift (cli_diff column on ConfigDrift)
# They convert NETCONF-style XML configs into structured diffs, then into
# either IOS CLI-equivalent commands or plain-English summaries so the Drift
# page and Change Requests page can show human-readable diffs instead of raw
# XML lines.

@dataclass
class StructuralChange:
    """One atomic difference between two XML configs."""
    path: list[str]          # element ancestry, e.g. ["native", "interface", "GigabitEthernet", "0/1"]
    action: str              # "added" | "removed" | "modified"
    element: str             # leaf tag name, e.g. "shutdown", "address", "name"
    old_value: str | None = None
    new_value: str | None = None


def _xml_to_dict(elem: ET.Element, depth: int = 0, max_depth: int = 15) -> dict:
    """Recursively converts an XML element into a nested dict.
    Leaf elements (text content, no children) become {tag: text}.
    Container elements become {tag: {child_tag: ...}}.
    Repeated tags at the same level are collected into lists."""
    if depth > max_depth:
        return {}
    result: dict = {}
    for child in elem:
        tag = _local(child.tag)
        children_of_child = list(child)
        if children_of_child:
            value = _xml_to_dict(child, depth + 1, max_depth)
        else:
            value = (child.text or "").strip()
        if tag in result:
            existing = result[tag]
            if isinstance(existing, list):
                existing.append(value)
            else:
                result[tag] = [existing, value]
        else:
            result[tag] = value
    return result


def _diff_dicts(
    old: dict | str | list,
    new: dict | str | list,
    path: list[str],
    changes: list[StructuralChange],
) -> None:
    """Recursively diffs two nested dicts produced by _xml_to_dict."""
    if isinstance(old, str) and isinstance(new, str):
        if old != new:
            elem_name = path[-1] if path else "value"
            changes.append(StructuralChange(
                path=path[:-1], action="modified", element=elem_name,
                old_value=old, new_value=new,
            ))
        return
    if isinstance(old, str) or isinstance(new, str):
        # Type mismatch (leaf vs container) -- treat as replaced
        elem_name = path[-1] if path else "value"
        changes.append(StructuralChange(
            path=path[:-1], action="modified", element=elem_name,
            old_value=str(old) if not isinstance(old, dict) else None,
            new_value=str(new) if not isinstance(new, dict) else None,
        ))
        return
    if isinstance(old, list) or isinstance(new, list):
        old_list = old if isinstance(old, list) else ([old] if old else [])
        new_list = new if isinstance(new, list) else ([new] if new else [])

        def _canonical(item) -> str:
            # Stable string form of a list item for value-based matching.
            # dict order doesn't matter for equality here -- sort keys so
            # {"a": "1", "b": "2"} and {"b": "2", "a": "1"} (same entry,
            # keys emitted in a different order by a different device
            # poll) compare equal.
            if isinstance(item, dict):
                return repr(sorted(item.items()))
            if isinstance(item, list):
                return repr(sorted(_canonical(i) for i in item))
            return repr(item)

        # Multiset match by value: entries present (the same number of
        # times) in both lists are genuinely unchanged and shouldn't
        # appear as a change at all, regardless of what position they're
        # in either list. Only leftover, unmatched entries are real
        # adds/removes. Bucketing by canonical value (rather than a plain
        # set) preserves multiplicity, so legitimate duplicate entries
        # don't collapse into one.
        old_counts: dict[str, list] = {}
        for item in old_list:
            old_counts.setdefault(_canonical(item), []).append(item)
        new_counts: dict[str, list] = {}
        for item in new_list:
            new_counts.setdefault(_canonical(item), []).append(item)

        unmatched_old: list = []
        unmatched_new: list = []
        for key, new_items in new_counts.items():
            old_items = old_counts.get(key, [])
            matched = min(len(old_items), len(new_items))
            unmatched_new.extend(new_items[matched:])
        for key, old_items in old_counts.items():
            new_items = new_counts.get(key, [])
            matched = min(len(old_items), len(new_items))
            unmatched_old.extend(old_items[matched:])

        # Whatever's left over after value-matching, pair up positionally
        # (an unmatched old entry and an unmatched new entry at the same
        # spot are most often the same logical slot with an actual field
        # changed -- e.g. an interface's IP literally changing -- so this
        # still reports it as "modified" rather than "removed X" +
        # "added Y" for what's really one edit) and diff those normally.
        for i, item in enumerate(unmatched_new):
            if i < len(unmatched_old):
                _diff_dicts(unmatched_old[i], item, path, changes)
            else:
                _collect_added(item, path, changes)
        for i in range(len(unmatched_new), len(unmatched_old)):
            _collect_removed(unmatched_old[i], path, changes)
        return

    # Both are dicts
    old_d = old if isinstance(old, dict) else {}
    new_d = new if isinstance(new, dict) else {}
    all_keys = dict.fromkeys(list(old_d.keys()) + list(new_d.keys()))
    for key in all_keys:
        if key in old_d and key in new_d:
            _diff_dicts(old_d[key], new_d[key], path + [key], changes)
        elif key in new_d:
            _collect_added(new_d[key], path + [key], changes)
        else:
            _collect_removed(old_d[key], path + [key], changes)


def _collect_added(value: dict | str | list, path: list[str], changes: list[StructuralChange]) -> None:
    elem_name = path[-1] if path else "element"
    if isinstance(value, str):
        changes.append(StructuralChange(
            path=path[:-1], action="added", element=elem_name, new_value=value,
        ))
    elif isinstance(value, dict):
        # An entire container was added -- emit one change per leaf inside it
        has_leaves = False
        for k, v in value.items():
            if isinstance(v, str):
                changes.append(StructuralChange(
                    path=path, action="added", element=k, new_value=v,
                ))
                has_leaves = True
            elif isinstance(v, dict) or isinstance(v, list):
                _collect_added(v, path + [k], changes)
                has_leaves = True
        if not has_leaves:
            # Empty container / flag element (like <shutdown/>)
            changes.append(StructuralChange(
                path=path[:-1], action="added", element=elem_name,
            ))
    elif isinstance(value, list):
        for item in value:
            _collect_added(item, path, changes)


def _collect_removed(value: dict | str | list, path: list[str], changes: list[StructuralChange]) -> None:
    elem_name = path[-1] if path else "element"
    if isinstance(value, str):
        changes.append(StructuralChange(
            path=path[:-1], action="removed", element=elem_name, old_value=value,
        ))
    elif isinstance(value, dict):
        has_leaves = False
        for k, v in value.items():
            if isinstance(v, str):
                changes.append(StructuralChange(
                    path=path, action="removed", element=k, old_value=v,
                ))
                has_leaves = True
            elif isinstance(v, dict) or isinstance(v, list):
                _collect_removed(v, path + [k], changes)
                has_leaves = True
        if not has_leaves:
            changes.append(StructuralChange(
                path=path[:-1], action="removed", element=elem_name,
            ))
    elif isinstance(value, list):
        for item in value:
            _collect_removed(item, path, changes)


def xml_structural_diff(
    config_a: str | None, config_b: str | None,
) -> list[StructuralChange] | None:
    """Computes a structural diff between two XML configs. Returns None
    (not an empty list) if either side isn't XML -- callers use this to
    decide whether to fall back to the raw unified-diff display."""
    if not looks_like_xml(config_a) or not looks_like_xml(config_b):
        return None
    try:
        root_a = ET.fromstring(config_a)
        root_b = ET.fromstring(config_b)
    except ET.ParseError:
        return None

    dict_a = _xml_to_dict(root_a)
    dict_b = _xml_to_dict(root_b)
    changes: list[StructuralChange] = []
    _diff_dicts(dict_a, dict_b, [], changes)
    return changes


# --- CLI command translation -----------------------------------------------
# Maps structural XML paths to Cisco IOS CLI command patterns. The mapping
# covers the common Cisco IOS-XE native YANG model paths that show up in
# NETCONF <get-config> replies; anything not specifically mapped gets a
# generic "path > element: value" fallback that's still more readable than
# raw XML tags.

_INTERFACE_TYPES = {
    "GigabitEthernet", "FastEthernet", "Loopback", "Vlan",
    "TenGigabitEthernet", "Port-channel", "Tunnel",
}


def _path_contains_interface(path: list[str]) -> tuple[str, str] | None:
    """Detects if the path walks through an interface container.

    Cisco IOS-XE NETCONF XML has interface paths like:
      ['interface', 'GigabitEthernet', ...]  (type is a path segment)
      ['native', 'interface', 'GigabitEthernet', '0/1', ...]
    The interface number/name may be the next path segment or may only
    exist as a leaf 'name' element inside the dict. We return
    (type, number) when found, or (type, '') when the number isn't in
    the path."""
    for i, segment in enumerate(path):
        if segment in _INTERFACE_TYPES:
            # Next path segment might be the interface number (e.g. "0/1")
            if i + 1 < len(path) and path[i + 1] not in _INTERFACE_TYPES:
                num = path[i + 1]
                # Skip non-number-like segments (e.g. "ip", "shutdown")
                if num and (num[0].isdigit() or "/" in num):
                    return segment, num
            return segment, ""
    return None


def to_cli_commands(changes: list[StructuralChange] | None) -> list[str]:
    """Converts structural changes into IOS CLI-equivalent command lines."""
    if not changes:
        return []
    lines: list[str] = []
    # Group changes by interface context for cleaner output
    iface_changes: dict[str, list[StructuralChange]] = {}
    global_changes: list[StructuralChange] = []

    for ch in changes:
        iface = _path_contains_interface(ch.path)
        if iface:
            key = f"{iface[0]}{iface[1]}"
            iface_changes.setdefault(key, []).append(ch)
        else:
            global_changes.append(ch)

    # Emit interface-grouped commands
    for iface_name, iface_chs in iface_changes.items():
        lines.append(f"interface {iface_name}")
        for ch in iface_chs:
            cmd = _change_to_cli_subcommand(ch)
            if cmd:
                lines.append(f"  {cmd}")

    # Emit global commands
    for ch in global_changes:
        cmd = _change_to_cli_global(ch)
        if cmd:
            lines.append(cmd)

    return lines


def _change_to_cli_subcommand(ch: StructuralChange) -> str | None:
    """Translates one structural change under an interface context to an
    IOS CLI sub-command string."""
    el = ch.element.lower()
    prefix = "no " if ch.action == "removed" else ""

    if el == "shutdown":
        if ch.action == "added":
            return "shutdown"
        elif ch.action == "removed":
            return "no shutdown"
        return None
    elif el == "address" and "ip" in [p.lower() for p in ch.path]:
        val = ch.new_value or ch.old_value or ""
        # Try to find mask in sibling changes (simplified)
        return f"{prefix}ip address {val}" if val else None
    elif el == "mask":
        return None  # handled alongside address
    elif el == "description":
        if ch.action == "removed":
            return "no description"
        return f"description {ch.new_value}" if ch.new_value else None
    elif el == "name":
        return None  # interface name itself, not a command
    elif el in ("mtu",):
        if ch.action == "removed":
            return "no mtu"
        return f"mtu {ch.new_value}" if ch.new_value else None
    elif el == "negotiation" or el == "auto":
        return None  # noise
    else:
        val = ch.new_value or ch.old_value or ""
        readable_el = el.replace("-", " ").replace("_", " ")
        if ch.action == "removed":
            return f"no {readable_el}" + (f" {val}" if val else "")
        return f"{readable_el} {val}".strip() if val else readable_el


def _change_to_cli_global(ch: StructuralChange) -> str | None:
    """Translates a non-interface structural change to a global CLI command."""
    el = ch.element.lower()
    prefix = "no " if ch.action == "removed" else ""
    val = ch.new_value or ch.old_value or ""

    if el == "hostname":
        if ch.action == "removed":
            return None  # can't remove hostname
        return f"hostname {val}" if val else None
    elif el == "domain-name" or el == "domain" and "name" in el:
        return f"{prefix}ip domain-name {val}" if val else None
    elif "cdp" in el or "cdp" in " ".join(ch.path).lower():
        if el == "run" or el == "cdp":
            if ch.action == "removed":
                return "no cdp run"
            return "cdp run"
        return f"{prefix}cdp {el} {val}".strip()
    elif el == "secret" or el == "password":
        return f"{prefix}enable {el} ****" if val else None
    elif "vlan" in " ".join(ch.path).lower():
        if el == "name":
            return None  # VLAN name under a vlan context
        vlan_id = val or ""
        return f"{prefix}vlan {vlan_id}".strip() if vlan_id else None
    elif "route" in " ".join(ch.path).lower():
        return f"{prefix}ip route {val}".strip() if val else None
    elif "access-list" in el or "acl" in el:
        return f"{prefix}access-list {val}".strip() if val else None
    else:
        # Generic fallback: path > element: value
        path_str = " > ".join(p for p in ch.path if p not in ("native", "config"))
        readable_el = el.replace("-", " ").replace("_", " ")
        if path_str:
            base = f"{path_str} > {readable_el}"
        else:
            base = readable_el

        if ch.action == "removed":
            return f"no {base}" + (f" {val}" if val else "")
        elif ch.action == "modified":
            return f"{base}: {ch.old_value} → {ch.new_value}"
        return f"{base} {val}".strip() if val else base


def humanize_structural_diff(
    changes: list[StructuralChange] | None,
) -> list[str]:
    """Produces plain-English descriptions of each structural change."""
    if not changes:
        return []
    bullets: list[str] = []
    seen: set[str] = set()  # dedup

    for ch in changes:
        desc = _humanize_one_change(ch)
        if desc and desc not in seen:
            seen.add(desc)
            bullets.append(desc)
        if len(bullets) >= 30:
            bullets.append(f"...and {len(changes) - 30} more changes")
            break
    return bullets


def _humanize_one_change(ch: StructuralChange) -> str | None:
    """Plain-English description of one structural change."""
    el = ch.element.lower()
    iface = _path_contains_interface(ch.path)
    prefix = f"Interface {iface[0]}{iface[1]}" if iface else None
    action = ch.action

    if el == "shutdown":
        if prefix:
            if action == "added":
                return f"{prefix} was administratively shut down"
            return f"{prefix} was brought back up (no shutdown)"
        return "A shutdown command was " + ("added" if action == "added" else "removed")

    if el == "address" and "ip" in [p.lower() for p in ch.path]:
        if prefix:
            if action == "added":
                return f"{prefix} was assigned IP address {ch.new_value}"
            elif action == "removed":
                return f"{prefix} had IP address {ch.old_value} removed"
            return f"{prefix} IP address changed from {ch.old_value} to {ch.new_value}"
        val = ch.new_value or ch.old_value or "unknown"
        return f"IP address {val} was {'assigned' if action != 'removed' else 'removed'}"

    if el == "description":
        if prefix:
            if action == "removed":
                return f"{prefix} description was removed"
            return f"{prefix} description set to \"{ch.new_value}\""
        return None

    if el == "hostname":
        if action == "modified":
            return f"Hostname changed from '{ch.old_value}' to '{ch.new_value}'"
        elif action == "added":
            return f"Hostname set to '{ch.new_value}'"
        return f"Hostname '{ch.old_value}' was removed"

    if "cdp" in el or "cdp" in " ".join(ch.path).lower():
        if action == "removed":
            return "CDP (Cisco Discovery Protocol) was disabled"
        return "CDP (Cisco Discovery Protocol) was enabled"

    if el == "name" and iface:
        return None  # interface name, not interesting

    if el == "mask":
        return None  # shown alongside address

    # Generic fallback
    readable = el.replace("-", " ").replace("_", " ")
    context = prefix or (" > ".join(p for p in ch.path if p not in ("native", "config")) or "device")
    val = ch.new_value or ch.old_value or ""

    if action == "added":
        return f"{context}: '{readable}' set to {val}" if val else f"{context}: '{readable}' was enabled"
    elif action == "removed":
        return f"{context}: '{readable}' was removed" + (f" (was {val})" if val else "")
    return f"{context}: '{readable}' changed from {ch.old_value} to {ch.new_value}"
