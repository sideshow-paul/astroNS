"""
Tests for time-windowed what-if scenarios: hour_windows.active_window,
NetworkSegment.degrade_windows, SiteGateway.constraint_windows, and their
effect on flow duration, drops and round-trip time.

Drives fresh execute() generators directly (send a flow, inspect the
yielded (delay, processing_time, data_out_list) tuple) so window
behavior is checked deterministically at specific sim clock values.
"""
import sys
import os
import csv
import datetime
import tempfile
import simpy

# Add source directory to path
sys.path.append(os.path.join(os.path.dirname(__file__), 'astroNS'))

from nodes.angler.flow_record_sink import FlowRecordSink
from nodes.angler.hour_windows import active_window
from nodes.angler.network_segment import NetworkSegment
from nodes.angler.site_gateway import SiteGateway


def make_flow(**overrides):
    flow = {
        "ID": "test-flow",
        "src_ip": "10.0.1.10",
        "dst_ip": "52.94.237.74",
        "orig_bytes": 10_000,
        "resp_bytes": 40_000,
        "qos_class": "AF",
    }
    flow.update(overrides)
    return flow


def make_env():
    """SimPy environment with the astroNS decorations log_prefix needs."""
    env = simpy.Environment()
    env.end_simtime = 14400
    env.now_datetime = lambda: datetime.datetime(2026, 1, 6) + datetime.timedelta(
        seconds=env.now
    )
    return env


def drive(node, env, now, flow):
    """Send one flow through a fresh execute() generator at sim time `now`."""
    env._now = now
    gen = node.execute()
    gen.send(None)  # prime: runs to the first yield
    return gen.send(flow)  # (delay, processing_time, data_out_list)


def test_active_window():
    windows = [{"start_hour": 12, "end_hour": 16, "latency_multiplier": 3.0}]
    # start_hour 8, env.now in seconds since sim start
    assert active_window(0, 8, windows) is None                # hour 8
    assert active_window(4 * 3600, 8, windows) is windows[0]   # hour 12
    assert active_window(7 * 3600 + 1800, 8, windows) is windows[0]  # hour 15:30
    assert active_window(8 * 3600, 8, windows) is None         # hour 16 (exclusive)
    assert active_window(0, 12, windows) is windows[0]         # starts inside

    # Midnight wrap: 22 -> 2
    wrap = [{"start_hour": 22, "end_hour": 2}]
    assert active_window(0, 23, wrap) is wrap[0]
    assert active_window(2 * 3600, 23, wrap) is wrap[0]        # hour 1
    assert active_window(3 * 3600, 23, wrap) is None           # hour 2

    assert active_window(0, 0, []) is None


def _make_segment(env, **extra):
    config = {
        "segment_type": "wan",
        "subnet": "WAN",
        "hop_depth": 4,
        "hop_latency_ms": 14.0,
        "jitter_ms": 0.0,
        "loss_rate": 0.0,
        "start_hour": 8,
        "seed": 42,
    }
    config.update(extra)
    return NetworkSegment(env, "WAN_test", config)


def test_network_segment_degrade_window_latency():
    env = make_env()
    seg = _make_segment(env, degrade_windows=[
        {"start_hour": 9, "end_hour": 10, "latency_multiplier": 10.0},
    ])

    # Hour 8 — baseline 14ms
    _, proc, out = drive(seg, env, 0, make_flow())
    assert abs(proc - 0.014) < 1e-9
    assert out[0]["seg_latency_ms"] == 14.0

    # Hour 9 — degraded 140ms
    _, proc, out = drive(seg, env, 3600, make_flow())
    assert abs(proc - 0.140) < 1e-9
    assert out[0]["seg_latency_ms"] == 140.0

    # Hour 10 — recovered
    _, proc, _ = drive(seg, env, 2 * 3600, make_flow())
    assert abs(proc - 0.014) < 1e-9


def test_network_segment_degrade_window_loss():
    env = make_env()
    seg = _make_segment(env, degrade_windows=[
        {"start_hour": 9, "end_hour": 10, "latency_multiplier": 1.0, "loss_rate": 1.0},
    ])

    # Hour 8 — no loss
    _, _, out = drive(seg, env, 0, make_flow())
    assert len(out) == 1

    # Hour 9 — loss_rate 1.0 drops everything
    _, _, out = drive(seg, env, 3600, make_flow())
    assert out == []
    assert seg.total_dropped == 1

    # Hour 10 — no loss again
    _, _, out = drive(seg, env, 2 * 3600, make_flow())
    assert len(out) == 1


def test_network_segment_without_windows_unchanged():
    env = make_env()
    seg = _make_segment(env)
    _, proc, out = drive(seg, env, 3600, make_flow())
    assert abs(proc - 0.014) < 1e-9
    assert len(out) == 1


def test_site_gateway_constraint_window():
    env = make_env()
    gw = SiteGateway(env, "SiteGateway_test", {
        "site_id": "test-site",
        "uplink_capacity_bps": 1_000_000_000,
        "start_hour": 8,
        "constraint_windows": [
            {"start_hour": 10, "end_hour": 11, "capacity_bps": 2_000_000},
        ],
        "provider_prefixes": {"AWS": ["52."]},
    })

    big_flow = make_flow(orig_bytes=500_000, resp_bytes=500_000)  # 8 Mbit

    # Hour 8 — 1 Gbps uplink, 8 Mbit is nowhere near congestion
    _, proc, out = drive(gw, env, 0, big_flow)
    assert proc == 0.0
    assert out[0]["dc_provider"] == "AWS"

    # Hour 10 — 2 Mbps uplink, same flow saturates it (rho >= 1 -> AF max delay)
    _, proc, out = drive(gw, env, 2 * 3600, big_flow)
    assert abs(proc - 0.100) < 1e-9  # AF max_delay_ms = 100
    assert out[0]["uplink_delay_ms"] == 100.0

    # Hour 11 — window over, back to 1 Gbps
    _, proc, _ = drive(gw, env, 3 * 3600, big_flow)
    assert proc == 0.0


def test_wan_latency_is_added_to_the_round_trip():
    env = make_env()
    window = {"start_hour": 9, "end_hour": 10, "latency_multiplier": 10.0}
    seg = _make_segment(env, degrade_windows=[window])
    flow = make_flow(tcp_handshake_ms=20.0)
    assert drive(seg, env, 0, flow)[2][0]["tcp_handshake_ms"] == 20.0
    # 14 ms * 10 = 140 ms, 126 ms extra
    assert drive(seg, env, 3600, flow)[2][0]["tcp_handshake_ms"] == 146.0
    assert drive(seg, env, 2 * 3600, flow)[2][0]["tcp_handshake_ms"] == 20.0
    # The duration contains the handshake
    short = make_flow(tcp_handshake_ms=20.0, duration=0.05)
    assert drive(seg, env, 3600, short)[2][0]["duration"] == 0.176
    # No handshake or not TCP: unchanged
    assert "tcp_handshake_ms" not in drive(seg, env, 3600, make_flow())[2][0]
    udp = make_flow(protocol="udp", tcp_handshake_ms=20.0)
    assert drive(seg, env, 3600, udp)[2][0]["tcp_handshake_ms"] == 20.0

    # Degraded for the whole run, normal latency from the model
    seg = _make_segment(env, hop_latency_ms=42.0, base_latency_ms=14.0)
    assert drive(seg, env, 0, flow)[2][0]["tcp_handshake_ms"] == 48.0


def _make_gateway(env, **extra):
    config = {
        "site_id": "test-site",
        "uplink_capacity_bps": 1_000_000,
        "start_hour": 8,
        "provider_prefixes": {"AWS": ["52."]},
    }
    config.update(extra)
    return SiteGateway(env, "SiteGateway_test", config)


def _duration(gw, env, now, mbit, natural_s):
    """Duration of a flow after the gateway, None when it was dropped."""
    size = int(mbit * 1_000_000 / 8)
    flow = make_flow(orig_bytes=size // 4, resp_bytes=size - size // 4,
                     duration=natural_s)
    out = drive(gw, env, now, flow)[2]
    return out[0]["duration"] if out else None


def test_gateway_serves_first_come_first():
    env = make_env()
    gw = _make_gateway(env)
    # Five flows of 1 Mbit at once share 1 Mbit/s
    assert [_duration(gw, env, 0, 1, 0.5) for _ in range(5)] == [1, 2, 3, 4, 5]
    # Link is idle again
    assert _duration(gw, env, 60, 1, 0.5) == 1.0
    # A flow slower than the link keeps its own duration
    assert _duration(gw, env, 120, 1, 20.0) == 20.0
    # A large flow on an idle link is slow but not dropped
    assert _duration(gw, env, 180, 80, 5.0) == 80.0
    assert gw.total_dropped == 0
    # Dropped while the wait is over 30 s
    assert _duration(gw, env, 181, 1, 0.5) is None
    assert gw.total_dropped == 1
    assert _duration(gw, env, 240, 1, 0.5) == 21.0


def test_gateway_congestion_is_added_to_the_round_trip():
    env = make_env()
    gw = _make_gateway(env)

    def round_trip(now, mbit, seconds):
        size = int(mbit * 1_000_000 / 8)
        out = drive(gw, env, now, make_flow(orig_bytes=size, resp_bytes=0,
                    duration=seconds, tcp_handshake_ms=20.0))[2][0]
        return out["tcp_handshake_ms"], out["duration"]

    # 50% load, no congestion
    assert round_trip(0, 40, 80.0) == (20.0, 80.0)
    # 51% load: AF service_time_ms 0.8 * 0.02 / 0.98
    assert round_trip(1, 0.01, 0.5) == (20.016, 0.500016)
    # Full link: AF max_delay_ms = 100
    assert round_trip(100, 20, 1.0)[0] == 120.0
    assert round_trip(105, 0.01, 0.5)[0] == 120.0
    assert round_trip(130, 0.01, 0.5) == (20.0, 0.5)


def test_gateway_keeps_zero_duration():
    env = make_env()
    for capacity in (1_000_000, 1_000_000_000):
        gw = _make_gateway(env, uplink_capacity_bps=capacity)
        assert _duration(gw, env, 0, 0.008, 0.0) == 0.0


def test_gateway_ignores_elapsed_part_of_second():
    env = make_env()
    gw = _make_gateway(env)
    # Link is full from 0.5 s on
    assert _duration(gw, env, 0.5, 600.5, 1.0) == 600.5
    assert _duration(gw, env, 0.75, 1, 0.5) is None


def test_gateway_holds_its_capacity():
    env = make_env()
    gw = _make_gateway(env)
    delivered = [0.0] * 40  # Mbit per minute, spread over each flow's duration
    for i in range(20 * 60 * 4):  # 4 Mbit/s offered for 20 minutes
        start = i / 4
        duration = _duration(gw, env, start, 1, 0.5)
        if duration is None:
            continue
        for minute in range(int(start // 60), int((start + duration) // 60) + 1):
            overlap = min(start + duration, (minute + 1) * 60) - max(start, minute * 60)
            delivered[minute] += max(0.0, overlap) / duration
    for minute in range(2, 19):
        assert 0.95 * 60 <= delivered[minute] <= 1.05 * 60, (minute, delivered[minute])


def test_gateway_uses_the_capacity_of_each_hour():
    env = make_env()
    window = {"start_hour": 9, "end_hour": 10, "capacity_bps": 1_000_000}
    gw = _make_gateway(env, uplink_capacity_bps=10_000_000,
                       constraint_windows=[window])
    end = 2 * 3600  # back to 10 Mbit/s
    # 1 Mbit in the last window second, then 29 Mbit at 10 Mbit/s
    assert _duration(gw, env, end - 1, 30, 0.5) == 3.9
    assert _duration(gw, env, end + 1, 1, 0.5) == 2.0
    assert _duration(gw, env, end + 10, 1, 0.5) == 0.5

    # 10 Mbit in the last second before the window, then 20 Mbit at 1 Mbit/s
    gw = _make_gateway(env, uplink_capacity_bps=10_000_000,
                       constraint_windows=[window])
    assert _duration(gw, env, 3600 - 1, 30, 0.5) == 21.0
    assert _duration(gw, env, 3600 + 1, 1, 0.5) == 20.0


def test_gateway_leaves_room_beside_a_slow_flow():
    env = make_env()
    gw = _make_gateway(env)
    # 40 Mbit in 80 s uses half the link
    assert _duration(gw, env, 0, 40, 80.0) == 80.0
    assert _duration(gw, env, 1, 0.1, 0.5) == 0.5
    assert _duration(gw, env, 2, 5, 5.0) == 10.0

    # 5 GB over an hour on 1 Gbit/s
    gw = _make_gateway(env, uplink_capacity_bps=1_000_000_000)
    assert _duration(gw, env, 0, 40_000, 3600.0) == 3600.0
    assert _duration(gw, env, 1, 1, 0.5) == 0.5


def test_gateway_flow_longer_than_the_simulation():
    env = make_env()  # ends after 14,400 s
    gw = _make_gateway(env, uplink_capacity_bps=1_000)
    assert abs(_duration(gw, env, 0, 8_000, 1.0) - 8_000_000) < 1
    assert len(gw._used_bits) <= 14_400 + 86_400

    # Two flows that outlast the simulation still share the link
    env = make_env()
    env.end_simtime = 600
    gw = _make_gateway(env)
    assert _duration(gw, env, 0, 600, 1200.0) == 1200.0
    assert abs(_duration(gw, env, 0, 600, 1.0) - 1200) < 0.01

    # Window ends on the hour even if the simulation ends first
    window = {"start_hour": 9, "end_hour": 10, "capacity_bps": 1_000_000}
    for end in (3600 + 59 * 60, 14_400):
        env = make_env()
        env.end_simtime = end
        gw = _make_gateway(env, uplink_capacity_bps=10_000_000,
                           constraint_windows=[window])
        assert abs(_duration(gw, env, 3600 + 58 * 60, 1_200, 120.0) - 228) < 0.01


def test_gateway_without_a_limit_changes_nothing():
    env = make_env()
    for capacity in (0, 1_000_000_000):
        gw = _make_gateway(env, uplink_capacity_bps=capacity)
        for i in range(200):
            assert _duration(gw, env, i, 4, 0.5) == 0.5
        assert gw.total_dropped == 0


def test_flow_records_have_the_round_trip():
    env = make_env()
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "flow_records.csv")
        sink = FlowRecordSink(env, "Sink_test", {"output_file": path, "seed": 1})
        tcp = {"protocol": "tcp", "tcp_handshake_ms": 20.0}
        drive(sink, env, 0, make_flow(**tcp))
        drive(sink, env, 0, make_flow(qos_delay_ms=5.0, **tcp))
        drive(sink, env, 0, make_flow(protocol="udp", tcp_handshake_ms=20.0))
        sink._file.flush()
        with open(path) as f:
            rows = [row["tcp_handshake_ms"] for row in csv.DictReader(f)]
        sink._file.close()
    assert rows == ["20.0", "25.0", ""]


if __name__ == "__main__":
    test_active_window()
    test_network_segment_degrade_window_latency()
    test_network_segment_degrade_window_loss()
    test_network_segment_without_windows_unchanged()
    test_site_gateway_constraint_window()
    test_wan_latency_is_added_to_the_round_trip()
    test_gateway_serves_first_come_first()
    test_gateway_congestion_is_added_to_the_round_trip()
    test_gateway_keeps_zero_duration()
    test_gateway_ignores_elapsed_part_of_second()
    test_gateway_holds_its_capacity()
    test_gateway_uses_the_capacity_of_each_hour()
    test_gateway_leaves_room_beside_a_slow_flow()
    test_gateway_flow_longer_than_the_simulation()
    test_gateway_without_a_limit_changes_nothing()
    test_flow_records_have_the_round_trip()
    print("All hour-window tests passed.")
