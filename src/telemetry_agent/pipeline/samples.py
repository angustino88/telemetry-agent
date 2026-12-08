"""One source's poll cycle (a *sample*) and its wire form for ``POST /agent/telemetry/samples/bulk``."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

STATUS_OK = "ok"
STATUS_NO_RESPONSE = "no_response"
STATUS_ERROR = "error"
MAX_READINGS_PER_OPERATION = 200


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
    return [
        Sample(
            device_uid=device_uid,
            sample_id=uuid.uuid7(),  # time-ordered (RFC 9562), so outbox and server ids sort by poll time
            observed_at=observed_at,
            config_version=config_version,
            readings=tuple(readings[start : start + MAX_READINGS_PER_OPERATION]),
        )
        for start in range(0, len(readings), MAX_READINGS_PER_OPERATION)
    ]
