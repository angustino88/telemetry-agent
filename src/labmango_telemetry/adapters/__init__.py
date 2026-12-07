"""Source adapters by kind. Adding a source kind (SNMP, IPMI, ...) adds an adapter here."""

from __future__ import annotations

from .base import PollResult, SourceAdapter, UnsupportedSourceAdapter
from .modbus_tcp import ModbusTcpAdapter


def create_adapters(*, verify_mac: bool = True) -> dict[str, SourceAdapter]:
    return {ModbusTcpAdapter.kind: ModbusTcpAdapter(verify_mac=verify_mac)}


__all__ = ["ModbusTcpAdapter", "PollResult", "SourceAdapter", "UnsupportedSourceAdapter", "create_adapters"]
