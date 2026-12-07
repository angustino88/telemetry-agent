"""One source's poll cycle (a *sample*) and its wire form for ``POST /agent/telemetry/samples/bulk``."""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

STATUS_OK = "ok"
STATUS_NO_RESPONSE = "no_response"
STATUS_ERROR = "error"
MAX_READINGS_PER_OPERATION = 200


def uuid7(now_ms: int | None = None) -> uuid.UUID:
    """RFC 9562 UUIDv7: time-ordered, so outbox order and server ids sort by poll time."""
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    rand = int.from_bytes(os.urandom(10), "big")
    value = (ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76
    value |= ((rand >> 62) & 0xFFF) << 64
    value |= 0b10 << 62
    value |= rand & ((1 << 62) - 1)
    return uuid.UUID(int=value)


def isoformat_z(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class Reading:
    channel_id: int
    status: str = STATUS_OK
    value: str | None = None
    profile_version: str = ""

    def to_wire(self) -> dict[str, Any]:
        item: dict[str, Any] = {"channel_id": self.channel_id}
        if self.status == STATUS_OK:
            item["value"] = self.value
        else:
            item["status"] = self.status  # never send 0 for a channel that did not answer
        if self.profile_version:
            item["profile_version"] = self.profile_version[:64]
        return item


@dataclass(frozen=True, slots=True)
class Sample:
    device_uid: str
    sample_id: uuid.UUID
    observed_at: datetime
    config_version: int
    readings: tuple[Reading, ...]

    def to_wire(self) -> dict[str, Any]:
        return {
            "device_uid": self.device_uid,
            "sample_id": str(self.sample_id),
            "observed_at": isoformat_z(self.observed_at),
            "config_version": self.config_version,
            "readings": [reading.to_wire() for reading in self.readings],
        }


def build_samples(device_uid: str, observed_at: datetime, config_version: int, readings: list[Reading]) -> list[Sample]:
    """One sample per source per cycle; split only if a source has more channels than one operation allows."""
    stamp = int(observed_at.timestamp() * 1000)
    return [
        Sample(
            device_uid=device_uid,
            sample_id=uuid7(stamp),
            observed_at=observed_at,
            config_version=config_version,
            readings=tuple(readings[start : start + MAX_READINGS_PER_OPERATION]),
        )
        for start in range(0, len(readings), MAX_READINGS_PER_OPERATION)
    ]
