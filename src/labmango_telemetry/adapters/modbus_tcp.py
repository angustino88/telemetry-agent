"""``modbus_tcp`` sources: Modbus TCP devices and serial-to-network converters with RS485 field devices.

One persistent connection per source; requests to a source run one at a time (a half-duplex bus sits behind
a converter), sources run in parallel. Each channel is read with its profile's read map at its unit id;
identical register reads within one cycle are made once.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from ..config import ChannelConfig, GatewayConfig, SourceConfig
from ..modbus import ModbusConnectionError, ModbusError, ModbusTcpClient
from ..netcheck import ARP_TABLE, mac_conflict
from ..profiles import DecodeError, ProfileError, RegisterRead, decode, format_value, parse_read_entry
from ..samples import STATUS_ERROR, STATUS_NO_RESPONSE, STATUS_OK, Reading
from .base import PollResult

log = logging.getLogger(__name__)
KIND = "modbus_tcp"


@dataclass(frozen=True, slots=True)
class ChannelPlan:
    channel: ChannelConfig
    unit_id: int | None = None
    spec: RegisterRead | None = None
    problem: str | None = None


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


class ModbusTcpAdapter:
    kind = KIND

    def __init__(self, *, verify_mac: bool = True, arp_table: Path = ARP_TABLE) -> None:
        self.verify_mac = verify_mac
        self.arp_table = arp_table
        self._clients: dict[str, ModbusTcpClient] = {}
        self._reported_problems: set[tuple[str, int, str]] = set()

    def _client(self, source: SourceConfig) -> ModbusTcpClient:
        settings = source.settings
        host = str(settings.get("network_host", ""))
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
        if not source.settings.get("network_host"):
            return PollResult(
                [Reading(c.channel_id, STATUS_ERROR) for c in source.channels], error="settings.network_host missing"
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

        source_error: str | None = None
        cache: dict[tuple[int, int, int, int], list[int] | ModbusError] = {}
        readings: list[Reading] = []
        conflict_checked = False
        unreachable: ModbusError | None = None  # source down: skip the remaining reads this cycle
        for plan in plans:
            channel = plan.channel
            if plan.problem or plan.spec is None or plan.unit_id is None:
                readings.append(Reading(channel.channel_id, STATUS_ERROR, profile_version=channel.profile))
                continue
            if source_error == "address_conflict":
                readings.append(Reading(channel.channel_id, STATUS_ERROR, profile_version=channel.profile))
                continue
            key = (plan.unit_id, *plan.spec.request_key)
            if key not in cache and unreachable is not None:
                cache[key] = unreachable
            if key not in cache:
                try:
                    cache[key] = await client.read_registers(plan.unit_id, *plan.spec.request_key)
                except ModbusError as error:
                    cache[key] = error
                    source_error = source_error or str(error)
                    if isinstance(error, ModbusConnectionError):
                        unreachable = error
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
                        readings.append(Reading(channel.channel_id, STATUS_ERROR, profile_version=channel.profile))
                        continue
            result = cache[key]
            if isinstance(result, ModbusError):
                status = STATUS_NO_RESPONSE if result.no_response else STATUS_ERROR
                readings.append(Reading(channel.channel_id, status, profile_version=channel.profile))
                continue
            try:
                value = format_value(decode(plan.spec, result))
            except DecodeError as error:
                source_error = source_error or f"channel {channel.channel_id}: {error}"
                readings.append(Reading(channel.channel_id, STATUS_ERROR, profile_version=channel.profile))
                continue
            readings.append(Reading(channel.channel_id, STATUS_OK, value, profile_version=channel.profile))
        return PollResult(readings, error=source_error)

    async def close(self) -> None:
        clients, self._clients = self._clients, {}
        for client in clients.values():
            await client.close()
