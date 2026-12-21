import datetime
from types import SimpleNamespace

from app.services.gnmi_service import (
    _as_int,
    _counter_rate,
    build_subscriptions,
    parse_interface_path,
    parse_speed_bps,
)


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


def test_interface_override_only_changes_target_bandwidth_sampling():
    subscriptions = build_subscriptions(
        1000,
        {"xe-0/0/1": 30_000},
        {"xe-0/0/1", "xe-0/0/2"},
    )
    by_path = {subscription["path"]: subscription["sample_interval"] for subscription in subscriptions}

    assert by_path["/interfaces/interface[name=xe-0/0/1]/state/counters/in-octets"] == 30_000_000_000
    assert by_path["/interfaces/interface[name=xe-0/0/2]/state/counters/in-octets"] == 1_000_000_000
    assert by_path["/interfaces/interface/state/counters/in-errors"] == 1_000_000_000
    assert "/interfaces/interface/state/counters/in-octets" not in by_path


def test_counter_rate_uses_counter_update_timestamps_not_flush_timestamps():
    start = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc)
    rate, baseline = _counter_rate(None, 1000, True, start)
    assert rate is None

    rate, unchanged_baseline = _counter_rate(baseline, 1000, False, start + datetime.timedelta(seconds=5))
    assert rate is None
    assert unchanged_baseline == baseline

    rate, _ = _counter_rate(baseline, 4000, True, start + datetime.timedelta(seconds=30))
    assert rate == 800
