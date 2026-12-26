"""
SiteGateway — site-level traffic aggregator with provider classification
and ISP uplink bandwidth constraint.

Receives flows from SubnetAggregators, classifies each destination IP
into a cloud provider, enriches the flow with ``dc_provider``, and
forwards to per-provider WAN links via predicate routing on that field.

The uplink is a shared ISP link. Both directions count against
``uplink_capacity_bps``. Capacity is reserved per second, first come
first served. A flow that doesn't fit at its own rate takes longer. A
flow that can't start within ``max_queue_seconds`` (default 30) is
dropped. Sinks spread bytes evenly over the duration, so short
intervals in the records can exceed the limit.

Provider classification uses IP prefix matching against the same
prefix lists used by ``sim-fleet/rtt_histogram.py``.

Time-windowed capacity constraints enable what-if uplink scenarios
(e.g. ISP reroute through a backup path): inside a constraint window
the window's ``capacity_bps`` replaces ``uplink_capacity_bps``.

YAML usage:
    SiteGateway_TX:
      type: SiteGateway
      site_id: angler-tx
      uplink_capacity_bps: 1000000000
      constraint_windows:
        - start_hour: 13
          end_hour: 16
          capacity_bps: 100000000
      provider_prefixes:
        AWS: ["3.", "13.", "15.", "34.", "52.", "54."]
        Google: ["8.8.", "64.233", "142.250", "172.217"]
        Azure: ["20.", "40.", "51.", "104.40"]
        CDN: ["104.16", "104.17", "23.2"]
      WAN_to_AWS: "dc_provider == AWS"
      WAN_to_Google: "dc_provider == Google"
      WAN_to_Other: "dc_provider == Other"
"""
from simpy.core import Environment
from nodes.core.base import BaseNode
from nodes.angler.hour_windows import active_window
from nodes.angler.round_trip import add_round_trip
from typing import Dict, Any, List, Optional
from collections import defaultdict


class SiteGateway(BaseNode):
    """Site-level gateway: classifies traffic by cloud provider,
    enforces ISP uplink bandwidth, and fans out to per-provider
    WAN links."""

    def __init__(self, env: Environment, name: str, configuration: Dict[str, Any]):
        super().__init__(env, name, configuration, self.execute())

        self.site_id: str = configuration.get("site_id", "unknown")
        self.uplink_capacity_bps: float = float(
            configuration.get("uplink_capacity_bps", 1_000_000_000)
        )

        # What-if constraint windows: [{start_hour, end_hour,
        # capacity_bps}, ...]. Empty = constant capacity.
        self.constraint_windows: List[Dict] = (
            configuration.get("constraint_windows") or []
        )

        # Build provider prefix lookup from configuration.
        # provider_prefixes: {provider_name: [prefix_str, ...]}
        raw_prefixes = configuration.get("provider_prefixes") or {}
        # Build a flat list of (prefix, provider) sorted longest-first
        # for correct matching (e.g., "104.16" before "104.").
        self._prefix_table: List[tuple] = []
        for provider, prefixes in raw_prefixes.items():
            for prefix in prefixes:
                self._prefix_table.append((prefix, provider))
        self._prefix_table.sort(key=lambda x: -len(x[0]))

        self.default_provider: str = configuration.get("default_provider", "Other")

        # Bandwidth tracking
        self.total_bytes: int = 0
        self.total_flows: int = 0

        # Reserved bits per simulation second
        self.max_queue_seconds: float = float(
            configuration.get("max_queue_seconds", 30.0)
        )
        self._used_bits: Dict[int, float] = {}
        self._used_from: int = 0
        # Unused bits of the current second that have already passed
        self._idle_bits: float = 0.0
        self.total_dropped: int = 0

        # Provider statistics
        self.provider_flows: Dict[str, int] = defaultdict(int)
        self.provider_bytes: Dict[str, int] = defaultdict(int)

        # QoS parameters (same as SubnetAggregator)
        self.day_type: str = configuration.get("day_type", "BIZ")
        self.start_hour: int = int(configuration.get("start_hour", 0))

        self.env.process(self.run())

    def _classify_provider(self, ip: str) -> str:
        """Classify a destination IP into a cloud provider by prefix match."""
        for prefix, provider in self._prefix_table:
            if ip.startswith(prefix):
                return provider
        return self.default_provider

    # QoS delay parameters — lighter than SubnetAggregator since the
    # gateway is a single choke point, not a per-subnet enforcer.
    _QOS_PARAMS = {
        "EF": {"service_time_ms": 0.3,  "max_delay_ms": 5.0,   "onset": 0.85},
        "AF": {"service_time_ms": 0.8,  "max_delay_ms": 100.0,  "onset": 0.50},
        "BE": {"service_time_ms": 1.5,  "max_delay_ms": 500.0, "onset": 0.30},
    }

    def _capacity_bps_at(self, sim_seconds: float) -> float:
        """Uplink capacity at a simulation time, including constraint windows."""
        if self.constraint_windows:
            window = active_window(
                sim_seconds, self.start_hour, self.constraint_windows
            )
            if window is not None:
                return float(window.get("capacity_bps", self.uplink_capacity_bps))
        return self.uplink_capacity_bps

    def _send_over_uplink(self, bits: float, duration: float) -> Optional[float]:
        """Reserve uplink capacity for a flow. Returns its new duration, or
        None if it can't start within max_queue_seconds."""
        now = self.env.now
        while self._used_from < int(now):  # drop past seconds
            self._used_bits.pop(self._used_from, None)
            self._used_from += 1
            self._idle_bits = 0.0

        speed = bits / duration if duration > 0 else float("inf")
        taken: Dict[int, float] = {}
        held_back = False
        left = bits
        at = now
        while left > 0:
            second = int(at)
            capacity = self._capacity_bps_at(second) or float("inf")  # 0: no limit
            rate = min(speed, capacity)
            if rate < speed:
                held_back = True
            if taken and second >= self.env.end_simtime + 86400:
                # Stop reserving a day after the simulation ends to bound
                # memory. Step by hour, since capacity can change there.
                hour_ends = (second // 3600 + 1) * 3600
                if left <= rate * (hour_ends - at) or not self.constraint_windows:
                    at += left / rate
                    break
                left -= rate * (hour_ends - at)
                at = hour_ends
                continue
            used = self._used_bits.get(second, 0.0)
            if at == now and capacity != float("inf"):
                self._idle_bits = max(
                    self._idle_bits, (now - second) * capacity - used
                )
                used += self._idle_bits
            wanted = min(left, rate * (second + 1 - at))
            part = min(wanted, max(0.0, capacity - used))
            # Ignore slivers below 0.1% of capacity
            if part < min(wanted, capacity * 0.001):
                part = 0.0
            if part < wanted * (1 - 1e-9):
                held_back = True
            if part > 0:
                taken[second] = part
                left -= part
                if left <= bits * 1e-9:
                    if held_back:
                        # Queue behind earlier flows in this second
                        begin = max(at, second + used / capacity)
                        at = min(second + 1, begin + part / rate)
                    break
            elif not taken and second + 1 - now > self.max_queue_seconds:
                return None
            at = second + 1

        for second, part in taken.items():
            self._used_bits[second] = self._used_bits.get(second, 0.0) + part
        # Zero-duration flows (single packets, failed attempts) stay at zero
        return max(duration, at - now) if held_back and duration > 0 else duration

    def _calculate_uplink_delay(self, qos_class: str) -> float:
        """ISP uplink queuing delay (M/M/1 approximation), based on the
        reserved share of the current second."""
        capacity_bps = self._capacity_bps_at(self.env.now)
        if capacity_bps <= 0:
            return 0.0

        params = self._QOS_PARAMS.get(qos_class, self._QOS_PARAMS["BE"])
        rho = self._used_bits.get(int(self.env.now), 0.0) / capacity_bps

        if rho < params["onset"]:
            return 0.0
        if rho >= 1.0 - 1e-9:
            return params["max_delay_ms"]

        effective_rho = (rho - params["onset"]) / (1.0 - params["onset"])
        delay = params["service_time_ms"] * effective_rho / (1.0 - effective_rho)
        return min(delay, params["max_delay_ms"])

    def execute(self):
        """Receive flows, classify provider, enforce uplink bandwidth,
        forward with dc_provider tag for predicate routing."""
        processing_time: float = 0.0
        data_out_list: List[Dict] = []

        while True:
            data_in = yield (0, processing_time, data_out_list)

            if data_in:
                data_out = data_in.copy()

                if data_in.get("_skip"):
                    data_out_list = [data_out]
                    processing_time = 0.0
                    continue

                self.total_flows += 1
                flow_bytes = (
                    data_in.get("orig_bytes", 0) + data_in.get("resp_bytes", 0)
                )
                self.total_bytes += flow_bytes

                # Classify destination into a cloud provider
                dst_ip = data_in.get("dst_ip", "")
                provider = self._classify_provider(dst_ip)
                data_out["dc_provider"] = provider

                self.provider_flows[provider] += 1
                self.provider_bytes[provider] += flow_bytes

                # ISP uplink bandwidth constraint
                duration = data_in.get("duration", 0.0) or 0.0
                needed_s = self._send_over_uplink(flow_bytes * 8, duration)
                if needed_s is None:
                    self.total_dropped += 1
                    data_out_list = []  # dropped: empty output
                    processing_time = 0.0
                    print(
                        self.log_prefix(data_in["ID"])
                        + f"DROPPED at gateway {self.site_id}: uplink full "
                        + f"for {self.max_queue_seconds:.0f}s"
                    )
                    continue
                if needed_s > duration:
                    data_out["duration"] = round(needed_s, 6)

                qos_class = data_in.get("qos_class", "BE")
                if qos_class not in ("EF", "AF", "BE"):
                    qos_class = "BE"

                uplink_delay_ms = self._calculate_uplink_delay(qos_class)
                data_out["uplink_delay_ms"] = round(uplink_delay_ms, 2)
                add_round_trip(data_out, uplink_delay_ms)

                processing_time = uplink_delay_ms / 1000.0
                data_out_list = [data_out]

                if uplink_delay_ms > 1.0:
                    print(
                        self.log_prefix(data_in["ID"])
                        + f"Gateway {self.site_id}: uplink congestion "
                        + f"delay={uplink_delay_ms:.1f}ms "
                        + f"provider={provider} qos={qos_class}"
                    )
            else:
                data_out_list = []
                processing_time = 0.0
