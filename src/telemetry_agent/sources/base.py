"""Source adapter interface: one adapter per source kind; scheduling, outbox and upload are shared."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from telemetry_agent.config.gateway import GatewayConfig, SourceConfig
from telemetry_agent.pipeline.samples import STATUS_ERROR, Reading


@dataclass
class PollResult:
    readings: list[Reading]
    # Source-level problem to show in status (e.g. "connect timed out", "address_conflict").
    error: str | None = None
    notes: list[str] = field(default_factory=list)


class SourceAdapter(Protocol):
    kind: str

    async def poll(self, source: SourceConfig, config: GatewayConfig) -> PollResult: ...

    async def close(self) -> None: ...


class UnsupportedSourceAdapter:
    """For a kind this gateway version does not know: every channel reports ``error`` so staff can see it."""

    def __init__(self, kind: str) -> None:
        self.kind = kind

    async def poll(self, source: SourceConfig, config: GatewayConfig) -> PollResult:
        readings = [Reading(channel.channel_id, STATUS_ERROR) for channel in source.channels]
        return PollResult(readings, error=f"unsupported source kind {self.kind!r}")

    async def close(self) -> None:
        return None
