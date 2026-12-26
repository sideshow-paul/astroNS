"""TCP round-trip helpers."""
from typing import Any, Dict


def is_tcp(flow: Dict[str, Any]) -> bool:
    return str(flow.get("protocol") or "tcp").lower() in ("tcp", "6")


def add_round_trip(flow: Dict[str, Any], extra_ms: float):
    """Add ``extra_ms`` to a TCP flow's handshake time and duration."""
    if extra_ms <= 0 or not flow.get("tcp_handshake_ms") or not is_tcp(flow):
        return
    flow["tcp_handshake_ms"] = round(flow["tcp_handshake_ms"] + extra_ms, 3)
    if flow.get("duration"):
        flow["duration"] = round(flow["duration"] + extra_ms / 1000.0, 6)
