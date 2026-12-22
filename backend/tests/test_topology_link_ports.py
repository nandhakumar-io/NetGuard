from types import SimpleNamespace

from app.services.topology_service import _merge_reciprocal_port_names, _orient_neighbor_ports


def test_reciprocal_lldp_reports_merge_each_switches_local_port_name():
    row_a = SimpleNamespace(
        local_port="xe-0/1/1",
        neighbor_port="600",
    )
    row_b = SimpleNamespace(
        local_port="GigabitEthernet1/0/1",
        neighbor_port="xe-0/1/1",
    )

    assert _merge_reciprocal_port_names("switch-a", "switch-a", row_a, row_b) == (
        "xe-0/1/1",
        "GigabitEthernet1/0/1",
    )
    assert _merge_reciprocal_port_names("switch-b", "switch-a", row_a, row_b) == (
        "GigabitEthernet1/0/1",
        "xe-0/1/1",
    )


def test_reciprocal_named_port_wins_over_numeric_peer_port():
    row_a = SimpleNamespace(local_port="xe-0/0/5", neighbor_port="ge-0/0/5")
    row_b = SimpleNamespace(local_port="601", neighbor_port="xe-0/0/5")

    assert _merge_reciprocal_port_names("switch-a", "switch-a", row_a, row_b) == (
        "xe-0/0/5",
        "ge-0/0/5",
    )


def test_unmatched_reverse_lldp_row_is_oriented_to_edge_source():
    row = SimpleNamespace(device_id="switch-b", local_port="GigabitEthernet1/0/1", neighbor_port="xe-0/1/1")

    assert _orient_neighbor_ports("switch-a", row) == ("xe-0/1/1", "GigabitEthernet1/0/1")
