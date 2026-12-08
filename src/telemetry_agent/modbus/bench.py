"""Bench test for a draft device profile (proposal §13.7): read one field device, show raw and decoded values.

Staff compare the decoded values with the device's own display (or a reference meter/thermometer). For
32-bit types the other word order is shown too, and for 16-bit types the other signedness, because those are
the usual mistakes in a vendor register table. The JSON record is the evidence attached to profile approval.

Nothing is sent to the backend.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telemetry_agent.modbus.client import ModbusError, ModbusTcpClient
from telemetry_agent.modbus.decoding import (
    DecodeError,
    ProfileError,
    RegisterRead,
    decode,
    format_value,
    parse_read_entry,
)

_ALTERNATE_TYPE = {"int16": "uint16", "uint16": "int16", "int32": "uint32", "uint32": "int32"}


class BenchError(ValueError):
    pass


@dataclass
class MetricRecord:
    metric: str
    function_code: int
    register: int
    words: int
    type: str
    word_order: str
    scale: float
    offset: float
    raw: list[list[int]] = field(default_factory=list)  # one list of register words per sample
    decoded: list[str | None] = field(default_factory=list)
    alternatives: dict[str, str | None] = field(default_factory=dict)  # from the last sample
    errors: list[str] = field(default_factory=list)
    expected: float | None = None
    deviation_percent: float | None = None
    passed: bool | None = None


def load_draft(path: Path) -> tuple[str, dict[str, Any]]:
    """A draft profile file: the backend's profile create body ``{"key", "read_map", ...}`` or a bare read map."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BenchError(f"{path}: {error}") from error
    if isinstance(document, dict) and isinstance(document.get("read_map"), dict):
        return str(document.get("key", path.stem)), document["read_map"]
    if isinstance(document, dict) and document:
        return path.stem, document
    raise BenchError(f"{path}: expected a profile with read_map, or a read map object.")


def parse_expectations(items: list[str]) -> dict[str, float]:
    expected: dict[str, float] = {}
    for item in items:
        metric, sep, value = item.partition("=")
        if not sep:
            raise BenchError(f"--expect {item!r}: use metric=value, e.g. temperature_c=24.1")
        try:
            expected[metric.strip()] = float(value)
        except ValueError as error:
            raise BenchError(f"--expect {item!r}: {value!r} is not a number") from error
    return expected


def _decoded(spec: RegisterRead, registers: list[int]) -> str | None:
    try:
        return format_value(decode(spec, registers))
    except DecodeError:
        return None


def alternatives(spec: RegisterRead, registers: list[int]) -> dict[str, str | None]:
    """Decodings under the usual wrong guesses: other word order, other signedness, no scale."""
    result: dict[str, str | None] = {}
    if spec.words == 2:
        other = "little" if spec.word_order == "big" else "big"
        result[f"word_order={other}"] = _decoded(
            RegisterRead(spec.function_code, spec.register, spec.type, other, spec.scale, spec.offset), registers
        )
    if spec.type in _ALTERNATE_TYPE:
        other_type = _ALTERNATE_TYPE[spec.type]
        result[f"type={other_type}"] = _decoded(
            RegisterRead(spec.function_code, spec.register, other_type, spec.word_order, spec.scale, spec.offset),
            registers,
        )
    if spec.scale != 1 or spec.offset != 0:
        result["unscaled"] = _decoded(
            RegisterRead(spec.function_code, spec.register, spec.type, spec.word_order), registers
        )
    return result


async def run_bench(
    *,
    host: str,
    port: int,
    framing: str,
    unit_id: int,
    read_map: dict[str, Any],
    samples: int = 3,
    interval_s: float = 1.0,
    timeout_s: float = 1.0,
    expected: dict[str, float] | None = None,
    tolerance_percent: float = 2.0,
) -> list[MetricRecord]:
    specs: dict[str, RegisterRead] = {}
    for metric, entry in read_map.items():
        try:
            specs[metric] = parse_read_entry(entry)
        except ProfileError as error:
            raise BenchError(f"read_map.{metric}: {error}") from error
    unknown = set(expected or {}) - set(specs)
    if unknown:
        raise BenchError(f"--expect names metrics not in the read map: {', '.join(sorted(unknown))}")
    records = {
        metric: MetricRecord(
            metric, spec.function_code, spec.register, spec.words, spec.type, spec.word_order, spec.scale, spec.offset
        )
        for metric, spec in specs.items()
    }
    client = ModbusTcpClient(host, port, framing=framing, timeout=timeout_s)
    try:
        for sample in range(samples):
            if sample:
                await asyncio.sleep(interval_s)
            for metric, spec in specs.items():
                record = records[metric]
                try:
                    registers = await client.read_registers(unit_id, *spec.request_key)
                except ModbusError as error:
                    record.errors.append(str(error))
                    record.decoded.append(None)
                    continue
                record.raw.append(registers)
                record.decoded.append(_decoded(spec, registers))
                record.alternatives = alternatives(spec, registers)
    finally:
        await client.close()

    for metric, value in (expected or {}).items():
        record = records[metric]
        record.expected = value
        values = [float(item) for item in record.decoded if item is not None]
        if not values:
            record.passed = False
            continue
        mean = sum(values) / len(values)
        record.deviation_percent = round(abs(mean - value) / abs(value) * 100, 3) if value else None
        record.passed = abs(mean - value) <= tolerance_percent / 100 * abs(value) if value else abs(mean) < 1e-9
    return list(records.values())


def bench_record(
    *, host: str, port: int, framing: str, unit_id: int, profile_key: str, records: list[MetricRecord]
) -> dict[str, Any]:
    return {
        "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "device": {"host": host, "port": port, "framing": framing, "unit_id": unit_id},
        "profile_key": profile_key,
        "metrics": [asdict(record) for record in records],
        "all_passed": all(record.passed for record in records if record.passed is not None)
        if any(record.passed is not None for record in records)
        else None,
    }


def format_table(records: list[MetricRecord]) -> str:
    lines = [f"{'metric':<20} {'fc':>2} {'reg':>5} {'type':<8} {'raw (hex)':<14} {'decoded':>12}  notes"]
    for record in records:
        raw = " ".join(f"{word:04X}" for word in record.raw[-1]) if record.raw else "-"
        decoded = next((value for value in reversed(record.decoded) if value is not None), None)
        notes = []
        if record.errors:
            notes.append(record.errors[-1])
        if record.expected is not None:
            verdict = "PASS" if record.passed else "FAIL"
            deviation = f" ({record.deviation_percent}%)" if record.deviation_percent is not None else ""
            notes.append(f"expected {record.expected}{deviation} {verdict}")
        if record.alternatives:
            notes.append("alt: " + ", ".join(f"{name} {value}" for name, value in record.alternatives.items()))
        lines.append(
            f"{record.metric:<20} {record.function_code:>2} {record.register:>5} {record.type:<8} {raw:<14} "
            f"{decoded or '-':>12}  {'; '.join(notes)}"
        )
    return "\n".join(lines)
