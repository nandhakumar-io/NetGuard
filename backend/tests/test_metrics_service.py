import datetime

from app.services.metrics_service import _compute_interface_utilization
from app.services.snmp_service import SnmpMetrics, compute_health_score


def _metric(octets_total, polled_at):
    # previous is the dict returned by vm_client.latest_device_metrics
    # (was a DeviceMetric ORM row before the VictoriaMetrics cutover).
    return {"interface_octets_total": octets_total, "polled_at": polled_at}


def test_interface_utilization_none_without_previous_sample():
    metrics = SnmpMetrics(reachable=True, interface_octets_total=1000, interface_speed_bps=1_000_000_000)
    assert _compute_interface_utilization(metrics, previous=None, interval_seconds=60) is None


def test_interface_utilization_computes_delta_over_interval():
    now = datetime.datetime.now(datetime.timezone.utc)
    previous = _metric(octets_total=0, polled_at=now - datetime.timedelta(seconds=60))
    # 60s window, 1 Gbps link, transferred 60,000,000 bytes in+out combined.
    # octets_total is ifHCInOctets + ifHCOutOctets -- combined bidirectional.
    # Speed is the single-direction nominal speed. For a full-duplex link the
    # combined capacity is speed * 2, so:
    #   bps = 60_000_000 * 8 / 60 = 8_000_000 bps
    #   utilization = 8_000_000 / (1_000_000_000 * 2) * 100 = 0.4%
    metrics = SnmpMetrics(reachable=True, interface_octets_total=60_000_000, interface_speed_bps=1_000_000_000)
    pct = _compute_interface_utilization(metrics, previous, interval_seconds=60)
    assert pct == 0.4


def test_interface_utilization_none_on_counter_reset():
    now = datetime.datetime.now(datetime.timezone.utc)
    previous = _metric(octets_total=500_000, polled_at=now - datetime.timedelta(seconds=60))
    metrics = SnmpMetrics(reachable=True, interface_octets_total=100, interface_speed_bps=1_000_000_000)
    assert _compute_interface_utilization(metrics, previous, interval_seconds=60) is None


def test_health_score_unreachable_is_red():
    score, color = compute_health_score(SnmpMetrics(reachable=False))
    assert score == 0
    assert color == "red"


def test_health_score_excludes_missing_readings():
    metrics = SnmpMetrics(reachable=True, cpu_utilization_pct=10.0)
    score, color = compute_health_score(metrics)
    assert score == 90
    assert color == "green"


def test_interface_errors_do_not_change_health_color():
    metrics = SnmpMetrics(reachable=True, interface_errors=500)

    score, color = compute_health_score(metrics)

    assert score == 100
    assert color == "green"


def test_metric_history_custom_time_window_is_downsampled(monkeypatch):
    from app.services import metrics_service

    device_id = _uuid.uuid4()
    start = datetime.datetime(2026, 12, 20, 9, tzinfo=datetime.timezone.utc)
    end = datetime.datetime(2026, 12, 20, 13, tzinfo=datetime.timezone.utc)
    rows = [{"polled_at": start + datetime.timedelta(minutes=i)} for i in range(10)]
    calls = []

    def fake_history(requested_device_id, requested_start, requested_end, step_seconds):
        calls.append((requested_device_id, requested_start, requested_end, step_seconds))
        return rows

    monkeypatch.setattr(metrics_service.vm_client, "device_metric_history", fake_history)

    result = metrics_service.metric_history(
        None,
        device_id,
        limit=4,
        start_at=start,
        end_at=end,
    )

    assert calls == [(device_id, start, end, 3600)]
    assert result == rows[-4:]


# ---- per-interface Rx/Tx traffic -------------------------------------------

import datetime as _dt
import uuid as _uuid

from app.services import metrics_service as _ms


def _ts(seconds: int) -> _dt.datetime:
    return _dt.datetime(2026, 1, 1, tzinfo=_dt.timezone.utc) + _dt.timedelta(seconds=seconds)


def test_directional_rates_none_without_previous():
    assert _ms._directional_rates(None, 100, 100, 1_000_000_000, _ts(60), 60) == (None, None, None, None)


def test_directional_rates_use_real_elapsed_time_and_one_way_speed():
    previous = {"in_octets": 0, "out_octets": 0, "polled_at": _ts(0)}
    # 7.5MB in 60s = 1 Mbps in; 15MB = 2 Mbps out, on a 1 Gbps link.
    in_bps, out_bps, in_util, out_util = _ms._directional_rates(
        previous, 7_500_000, 15_000_000, 1_000_000_000, _ts(60), fallback_interval_seconds=999
    )
    assert in_bps == 1_000_000
    assert out_bps == 2_000_000
    assert in_util == 0.1
    assert out_util == 0.2


def test_directional_rates_counter_reset_gives_none_not_zero():
    previous = {"in_octets": 1_000_000, "out_octets": 0, "polled_at": _ts(0)}
    in_bps, out_bps, _, _ = _ms._directional_rates(previous, 10, 7_500_000, 1_000_000_000, _ts(60), 60)
    assert in_bps is None
    assert out_bps == 1_000_000


def test_directional_rates_unknown_speed_keeps_rate_drops_util():
    previous = {"in_octets": 0, "out_octets": 0, "polled_at": _ts(0)}
    in_bps, _, in_util, _ = _ms._directional_rates(previous, 7_500_000, 0, None, _ts(60), 60)
    assert in_bps == 1_000_000
    assert in_util is None


def test_interface_traffic_aggregates(monkeypatch):
    dev = _uuid.uuid4()
    rows = [
        {"polled_at": _ts(0), "in_octets": 0, "out_octets": 0, "speed_bps": 1_000_000_000},
        {"polled_at": _ts(60), "in_octets": 7_500_000, "out_octets": 15_000_000, "in_bps": 1_000_000,
         "out_bps": 2_000_000, "in_utilization_pct": 0.1, "out_utilization_pct": 0.2, "error_delta": 1},
        # counter reset between these two samples must not add a negative/garbage total
        {"polled_at": _ts(120), "in_octets": 100, "out_octets": 200, "in_bps": 3_000_000,
         "out_bps": 1_000_000, "error_delta": 2},
    ]
    monkeypatch.setattr(_ms.vm_client, "interface_metric_history", lambda *a, **k: rows)
    monkeypatch.setattr(
        _ms.vm_client,
        "latest_interface_metrics",
        lambda _d: [{"if_index": "7", "if_descr": "Gi0/1", "speed_bps": 1_000_000_000, "polled_at": _ts(120)}],
    )

    out = _ms.interface_traffic(None, dev, "Gi0/1", hours=1, limit=500)

    assert out["if_index"] == "7"
    assert out["speed_bps"] == 1_000_000_000
    assert len(out["points"]) == 2  # the first row has no rate, so it is not a point
    st = out["stats"]
    assert st["peak_in_bps"] == 3_000_000
    assert st["peak_out_bps"] == 2_000_000
    assert st["avg_in_bps"] == 2_000_000
    assert st["p95_in_bps"] == 3_000_000
    assert st["total_in_bytes"] == 7_500_000  # reset delta skipped
    assert st["total_out_bytes"] == 15_000_000
    assert st["total_errors"] == 3
    # utilization derived from link speed when the row didn't store it
    assert out["points"][1]["in_utilization_pct"] == 0.3
    assert st["peak_utilization_pct"] == 0.3


def test_interface_traffic_empty_when_no_data(monkeypatch):
    monkeypatch.setattr(_ms.vm_client, "interface_metric_history", lambda *a, **k: [])
    monkeypatch.setattr(_ms.vm_client, "latest_interface_metrics", lambda _d: [])
    out = _ms.interface_traffic(None, _uuid.uuid4(), "nope", hours=1)
    assert out["points"] == []
    assert out["current"] is None
    assert out["stats"]["samples"] == 0


# ---- sample timestamps and sparse SNMP walks --------------------------------


def test_latest_series_uses_sample_time_not_query_time(monkeypatch):
    def fake(promql):
        value = "1000.5" if promql.startswith("tlast_over_time") else "42"
        return [{"metric": {"__name__": "m", "if_index": "1"}, "value": [9999, value]}]

    monkeypatch.setattr(_ms.vm_client, "_instant_query", fake)
    assert _ms.vm_client._latest_series("m")[0]["value"] == [1000.5, "42"]


def test_walk_missing_counter_is_unknown_not_zero(monkeypatch):
    from app.services import snmp_service as sn

    tables = {"ifOperStatus": {"1": "1"}, "ifDescr": {"1": "Gi0/1"}, "ifSpeed": {"1": "100000000"},
              "ifHCInOctets": {"1": "10"}}
    names = {oid: name for name, oid in sn.IFTABLE_OIDS.items()}
    monkeypatch.setattr(sn, "_walk", lambda ip, auth, oid, timeout: tables.get(names[oid], {}))
    port = sn.walk_interface_stats("10.0.0.1", None)["per_interface"][0]
    assert port["in_octets"] == 10 and port["out_octets"] is None and port["octets_total"] is None
    assert port["speed_bps"] == 100_000_000  # ifSpeed fallback
    assert port["errors"] is None and port["in_discards"] is None


def test_directional_rates_skip_long_gaps():
    previous = {"in_octets": 0, "out_octets": 0, "polled_at": _ts(0)}
    assert _ms._directional_rates(previous, 100, 100, 10**9, _ts(7200), 60) == (None, None, None, None)