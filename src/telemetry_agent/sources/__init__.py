"""Source adapters by kind. Adding a source kind (SNMP, IPMI, ...) adds an adapter here."""

from __future__ import annotations

from telemetry_agent.sources.base import PollResult, SourceAdapter, UnsupportedSourceAdapter
from telemetry_agent.sources.modbus_tcp import ModbusTcpAdapter


def create_adapters(*, verify_mac: bool = True, max_register_gap: int = 8) -> dict[str, SourceAdapter]:
    return {ModbusTcpAdapter.kind: ModbusTcpAdapter(verify_mac=verify_mac, max_register_gap=max_register_gap)}


__all__ = ["ModbusTcpAdapter", "PollResult", "SourceAdapter", "UnsupportedSourceAdapter", "create_adapters"]
