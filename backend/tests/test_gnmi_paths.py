from types import SimpleNamespace

from app.services.gnmi_service import _as_int, parse_interface_path, parse_speed_bps


def test_string_path_with_slashes_in_interface_name():
    p = "interfaces/interface[name=ge-0/0/0]/state/counters/in-octets"
    assert parse_interface_path(p) == ("ge-0/0/0", "in-octets")


def test_leading_slash_and_ethernet_state_leaf():
    p = "/interfaces/interface[name=xe-0/0/1]/ethernet/state/port-speed"
    assert parse_interface_path(p) == ("xe-0/0/1", "port-speed")


def test_subinterface_counters_do_not_alias_parent_port():
    p = "interfaces/interface[name=ge-0/0/0]/subinterfaces/subinterface[index=0]/state/counters/in-octets"
    assert parse_interface_path(p) == (None, None)


def test_non_interface_path_ignored():
    assert parse_interface_path("system/cpus/cpu/state/total/avg") == (None, None)


def test_protobuf_style_path():
    elems = [
        SimpleNamespace(name="interfaces", key={}),
        SimpleNamespace(name="interface", key={"name": "Ethernet1"}),
        SimpleNamespace(name="state", key={}),
        SimpleNamespace(name="counters", key={}),
        SimpleNamespace(name="out-octets", key={}),
    ]
    assert parse_interface_path(SimpleNamespace(elem=elems)) == ("Ethernet1", "out-octets")


def test_speed_parsing():
    assert parse_speed_bps("high-speed", 10000) == 10_000_000_000
    assert parse_speed_bps("port-speed", "openconfig-if-ethernet:SPEED_10GB") == 10_000_000_000
    assert parse_speed_bps("port-speed", "SPEED_100MB") == 100_000_000
    assert parse_speed_bps("port-speed", "SPEED_UNKNOWN") is None
    assert parse_speed_bps("high-speed", 0) is None


def test_json_ietf_uint64_strings_and_non_scalars():
    assert _as_int("18446744073709551") == 18446744073709551
    assert _as_int({"a": 1}) is None
    assert _as_int(True) is None