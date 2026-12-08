"""``modbus_tcp`` sources: Modbus TCP devices and serial-to-network converters with RS485 field devices.

One persistent connection per source; requests to a source run one at a time (a half-duplex bus sits behind
a converter), sources run in parallel. Each channel is read with its profile's read map at its unit id;
identical register reads within one cycle are made once.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telemetry_agent.config.gateway import ChannelConfig, GatewayConfig, SourceConfig
from telemetry_agent.discovery.arp import ARP_TABLE, mac_conflict
from telemetry_agent.modbus.client import (
    MAX_REGISTERS,
    ModbusConnectionError,
    ModbusError,
    ModbusExceptionResponse,
    ModbusTcpClient,
)
from telemetry_agent.modbus.decoding import (
    DecodeError,
    ProfileError,
    RegisterRead,
    decode,
    format_value,
    parse_read_entry,
)
from telemetry_agent.pipeline.samples import STATUS_ERROR, STATUS_NO_RESPONSE, STATUS_OK, Reading
from telemetry_agent.sources.base import PollResult

log = logging.getLogger(__name__)
KIND = "modbus_tcp"


@dataclass(frozen=True, slots=True)
class ChannelPlan:
    channel: ChannelConfig
    unit_id: int | None = None
    spec: RegisterRead | None = None
    problem: str | None = None

    @property
    def words(self) -> int:
        assert self.spec is not None
        return self.spec.words

    def offset_in(self, block: ReadBlock) -> int:
        assert self.spec is not None
        return self.spec.register - block.start


def plan_channel(channel: ChannelConfig, config: GatewayConfig) -> ChannelPlan:
    unit_id = channel.address.get("unit_id")
    if not isinstance(unit_id, int) or isinstance(unit_id, bool) or not 0 <= unit_id <= 255:
        return ChannelPlan(channel, problem="address.unit_id must be an integer 0-255")
    profile = config.profiles.get(channel.profile)
    if profile is None:
        return ChannelPlan(channel, problem=f"unknown profile {channel.profile!r}")
    if profile.protocol != "modbus":
        return ChannelPlan(channel, problem=f"profile {channel.profile!r} is not a Modbus profile")
    entry = profile.read_map.get(channel.metric)
    if entry is None:
        return ChannelPlan(channel, problem=f"profile {channel.profile!r} has no {channel.metric!r}")
    try:
        return ChannelPlan(channel, unit_id=unit_id, spec=parse_read_entry(entry))
    except ProfileError as error:
        return ChannelPlan(channel, problem=f"profile {channel.profile!r} {channel.metric}: {error}")


@dataclass
class ReadBlock:
    """One request: a register range of one unit and function code covering one or more channels."""

    unit_id: int
    function_code: int
    start: int
    end: int  # exclusive
    members: list[ChannelPlan] = field(default_factory=list)

    @property
    def count(self) -> int:
        return self.end - self.start


def plan_blocks(
    plans: list[ChannelPlan], *, max_gap: int, no_merge: set[tuple[int, int]] | None = None
) -> list[ReadBlock]:
    """Group channel reads into as few requests as possible.

    Reads of one unit and function code merge when the gap between them is at most `max_gap` registers and the
    whole range stays within one request (125 registers). Overlapping reads always share a request. Groups in
    `no_merge` (units that refused a merged read) only share overlapping reads, never a gap.
    """
    groups: dict[tuple[int, int], list[ChannelPlan]] = {}
    for plan in plans:
        if plan.spec is None or plan.unit_id is None:
            continue
        groups.setdefault((plan.unit_id, plan.spec.function_code), []).append(plan)
    blocks: list[ReadBlock] = []
    for (unit_id, function_code), members in groups.items():
        gap = -1 if (unit_id, function_code) in (no_merge or set()) else max_gap
        current: ReadBlock | None = None
        for plan in sorted(members, key=lambda item: (item.spec.register, item.spec.words)):  # type: ignore[union-attr]
            assert plan.spec is not None
            start, end = plan.spec.register, plan.spec.register + plan.spec.words
            if (
                current is not None
                and start <= current.end + gap
                and max(end, current.end) - current.start <= MAX_REGISTERS
            ):
                current.end = max(current.end, end)
                current.members.append(plan)
            else:
                current = ReadBlock(unit_id, function_code, start, end, [plan])
                blocks.append(current)
    return blocks


def source_host(settings: dict[str, Any]) -> str:
    """The source's address. Lab Mango sends `host`; `network_host` (the proposal's name) is still read."""
    return str(settings.get("host") or settings.get("network_host") or "")


class ModbusTcpAdapter:
    kind = KIND

    def __init__(self, *, verify_mac: bool = True, arp_table: Path = ARP_TABLE, max_register_gap: int = 8) -> None:
        self.verify_mac = verify_mac
        self.arp_table = arp_table
        self.max_register_gap = max_register_gap
        self._no_merge: set[tuple[str, int, int]] = set()  # (device_uid, unit_id, function_code)
        self._clients: dict[str, ModbusTcpClient] = {}
        self._reported_problems: set[tuple[str, int, str]] = set()

    def _client(self, source: SourceConfig) -> ModbusTcpClient:
        settings = source.settings
        host = source_host(settings)
        port = int(settings.get("port", 502))
        framing = str(settings.get("framing", "mbap"))
        timeout = max(0.05, min(30.0, float(settings.get("request_timeout_ms", 800)) / 1000))
        client = self._clients.get(source.device_uid)
        if client is None or (client.host, client.port, client.framing, client.timeout) != (
            host,
            port,
            framing,
            timeout,
        ):
            client = ModbusTcpClient(host, port, framing=framing, timeout=timeout)
            self._clients[source.device_uid] = client
        return client

    async def poll(self, source: SourceConfig, config: GatewayConfig) -> PollResult:
        if not source_host(source.settings):
            return PollResult(
                [Reading(c.channel_id, STATUS_ERROR) for c in source.channels], error="settings.host missing"
            )
        try:
            client = self._client(source)
        except (ValueError, TypeError) as error:
            return PollResult([Reading(c.channel_id, STATUS_ERROR) for c in source.channels], error=str(error))

        plans = [plan_channel(channel, config) for channel in source.channels]
        for plan in plans:
            if plan.problem:
                key = (source.device_uid, plan.channel.channel_id, plan.problem)
                if key not in self._reported_problems:
                    self._reported_problems.add(key)
                    log.warning("source=%s channel=%s %s", source.device_uid, plan.channel.channel_id, plan.problem)

        blocks = plan_blocks(
            [plan for plan in plans if plan.problem is None],
            max_gap=self.max_register_gap,
            no_merge={(unit, fc) for uid, unit, fc in self._no_merge if uid == source.device_uid},
        )
        results: dict[int, list[int] | ModbusError | str] = {}
        source_error: str | None = None
        conflict_checked = False
        unreachable: ModbusError | None = None  # source down: skip the remaining reads this cycle
        for block in blocks:
            if source_error == "address_conflict":
                results.update({member.channel.channel_id: "address_conflict" for member in block.members})
                continue
            if unreachable is not None:
                results.update({member.channel.channel_id: unreachable for member in block.members})
                continue
            outcome = await self._read_block(source.device_uid, client, block)
            results.update(outcome)
            for value in outcome.values():
                if isinstance(value, ModbusError):
                    source_error = source_error or str(value)
                    if isinstance(value, ModbusConnectionError):
                        unreachable = value
            if self.verify_mac and not conflict_checked and client.connected:
                conflict_checked = True
                seen = mac_conflict(source.device_uid, client.host, self.arp_table)
                if seen is not None:
                    log.error(
                        "address_conflict: source=%s host=%s answers with MAC %s; polling stopped",
                        source.device_uid,
                        client.host,
                        seen,
                    )
                    await client.close()
                    source_error = "address_conflict"
                    results.update({member.channel.channel_id: "address_conflict" for member in block.members})

        readings: list[Reading] = []
        for plan in plans:
            channel = plan.channel
            result = results.get(channel.channel_id)
            if plan.spec is None or result is None or isinstance(result, str):
                readings.append(Reading(channel.channel_id, STATUS_ERROR, profile_version=channel.profile))
                continue
            if isinstance(result, ModbusError):
                status = STATUS_NO_RESPONSE if result.no_response else STATUS_ERROR
                readings.append(Reading(channel.channel_id, status, profile_version=channel.profile))
                continue
            try:
                text = format_value(decode(plan.spec, result))
            except DecodeError as error:
                source_error = source_error or f"channel {channel.channel_id}: {error}"
                readings.append(Reading(channel.channel_id, STATUS_ERROR, profile_version=channel.profile))
                continue
            readings.append(Reading(channel.channel_id, STATUS_OK, text, profile_version=channel.profile))
        return PollResult(readings, error=source_error)

    async def _read_block(
        self, device_uid: str, client: ModbusTcpClient, block: ReadBlock
    ) -> dict[int, list[int] | ModbusError]:
        """Registers for each member channel, or the error that stopped them."""
        try:
            registers = await client.read_registers(block.unit_id, block.function_code, block.start, block.count)
        except ModbusExceptionResponse as error:
            ranges = sorted({member.spec.request_key for member in block.members if member.spec is not None})
            if error.no_response or len(ranges) < 2:
                return {member.channel.channel_id: error for member in block.members}
            # The device refused the merged range (e.g. unmapped registers in a gap): read each range alone
            # and stop merging for this unit, so later cycles go straight to single reads.
            self._no_merge.add((device_uid, block.unit_id, block.function_code))
            log.info("source=%s unit=%s refused a merged read; reading ranges one by one", device_uid, block.unit_id)
            single: dict[int, list[int] | ModbusError] = {}
            for function_code, register, words in ranges:
                try:
                    value: list[int] | ModbusError = await client.read_registers(
                        block.unit_id, function_code, register, words
                    )
                except ModbusError as single_error:
                    value = single_error
                for member in block.members:
                    if member.spec is not None and member.spec.request_key == (function_code, register, words):
                        single[member.channel.channel_id] = value
            return single
        except ModbusError as error:
            return {member.channel.channel_id: error for member in block.members}
        return {
            member.channel.channel_id: registers[member.offset_in(block) : member.offset_in(block) + member.words]
            for member in block.members
        }

    async def close(self) -> None:
        clients, self._clients = self._clients, {}
        for client in clients.values():
            await client.close()
