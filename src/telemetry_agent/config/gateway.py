"""Gateway configuration: what to poll and how (Lab Mango telemetry proposal §7.1 / §13.4).

The backend owns this configuration (design principle P1). The gateway pulls it from
``GET /agent/telemetry/config`` with ``If-None-Match``; until the backend serves that endpoint, the same
document can be supplied as a local JSON file. Targets are never part of it (P2): the gateway reports
channel ids and the backend attributes them.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telemetry_agent.backend.identity import write_private_json

log = logging.getLogger(__name__)

CONFIG_CACHE_FILE = "config-cache.json"
DEFAULT_POLL_INTERVAL_S = 10.0
DEFAULT_PUSH_INTERVAL_S = 10.0
MIN_INTERVAL_S = 1.0


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ChannelConfig:
    channel_id: int
    metric: str
    address: dict[str, Any]
    profile: str


@dataclass(frozen=True, slots=True)
class SourceConfig:
    device_uid: str
    kind: str
    settings: dict[str, Any]
    channels: tuple[ChannelConfig, ...]


@dataclass(frozen=True, slots=True)
class ProfileConfig:
    key: str
    protocol: str
    read_map: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ScanRequest:
    """Staff asked this gateway to probe a source (backend `scans`); answered through discovery with `probe`."""

    device_uid: str
    kind: str
    address: str  # a host, or "host:port" as last seen


@dataclass(frozen=True)
class GatewayConfig:
    config_version: int
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    push_interval_s: float = DEFAULT_PUSH_INTERVAL_S
    scope: dict[str, Any] | None = None
    sources: tuple[SourceConfig, ...] = ()
    profiles: dict[str, ProfileConfig] = field(default_factory=dict)
    scans: tuple[ScanRequest, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def channel_count(self) -> int:
        return sum(len(source.channels) for source in self.sources)


def _int(value: Any, name: str, *, minimum: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ConfigError(f"{name} must be an integer >= {minimum}.")
    return value


def _interval(value: Any, name: str, default: float) -> float:
    if value is None:
        return default
    if not isinstance(value, int | float) or isinstance(value, bool) or value < MIN_INTERVAL_S:
        raise ConfigError(f"{name} must be a number >= {MIN_INTERVAL_S}.")
    return float(value)


def parse_gateway_config(document: Any) -> GatewayConfig:
    """Parse the config document (``{"data": {...}}`` or the bare object). Unknown fields are ignored."""
    if isinstance(document, dict) and isinstance(document.get("data"), dict):
        document = document["data"]
    if not isinstance(document, dict):
        raise ConfigError("Config must be a JSON object.")
    version = _int(document.get("config_version"), "config_version")

    profiles: dict[str, ProfileConfig] = {}
    raw_profiles = document.get("profiles") or {}
    if not isinstance(raw_profiles, dict):
        raise ConfigError("profiles must be an object keyed by '<key>@<version>'.")
    for key, item in raw_profiles.items():
        if not isinstance(item, dict) or not isinstance(item.get("read_map"), dict):
            raise ConfigError(f"profiles.{key} needs a read_map object.")
        profiles[key] = ProfileConfig(key=key, protocol=str(item.get("protocol", "")), read_map=item["read_map"])

    sources: list[SourceConfig] = []
    seen_uids: set[str] = set()
    seen_channels: set[int] = set()
    raw_sources = document.get("sources") or []
    if not isinstance(raw_sources, list):
        raise ConfigError("sources must be a list.")
    for index, item in enumerate(raw_sources):
        where = f"sources[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{where} must be an object.")
        uid = item.get("device_uid")
        if not isinstance(uid, str) or not uid or len(uid) > 64:
            raise ConfigError(f"{where}.device_uid must be a string of 1-64 characters.")
        if uid in seen_uids:
            raise ConfigError(f"{where}.device_uid {uid!r} appears twice.")
        seen_uids.add(uid)
        channels: list[ChannelConfig] = []
        for c_index, channel in enumerate(item.get("channels") or []):
            c_where = f"{where}.channels[{c_index}]"
            if not isinstance(channel, dict):
                raise ConfigError(f"{c_where} must be an object.")
            channel_id = _int(channel.get("channel_id"), f"{c_where}.channel_id", minimum=1)
            if channel_id in seen_channels:
                raise ConfigError(f"{c_where}.channel_id {channel_id} appears twice.")
            seen_channels.add(channel_id)
            address = channel.get("address") or {}
            if not isinstance(address, dict):
                raise ConfigError(f"{c_where}.address must be an object.")
            channels.append(
                ChannelConfig(
                    channel_id=channel_id,
                    metric=str(channel.get("metric", "")),
                    address=address,
                    profile=str(channel.get("profile", "")),
                )
            )
        settings = item.get("settings") or {}
        if not isinstance(settings, dict):
            raise ConfigError(f"{where}.settings must be an object.")
        sources.append(
            SourceConfig(device_uid=uid, kind=str(item.get("kind", "")), settings=settings, channels=tuple(channels))
        )

    scans: list[ScanRequest] = []
    raw_scans = document.get("scans") or []
    if not isinstance(raw_scans, list):
        raise ConfigError("scans must be a list.")
    for index, item in enumerate(raw_scans):
        if not isinstance(item, dict) or not isinstance(item.get("device_uid"), str) or not item["device_uid"]:
            raise ConfigError(f"scans[{index}] needs a device_uid.")
        scans.append(
            ScanRequest(
                device_uid=item["device_uid"], kind=str(item.get("kind", "")), address=str(item.get("address", ""))
            )
        )

    scope = document.get("scope")
    return GatewayConfig(
        config_version=version,
        poll_interval_s=_interval(document.get("poll_interval_s"), "poll_interval_s", DEFAULT_POLL_INTERVAL_S),
        push_interval_s=_interval(document.get("push_interval_s"), "push_interval_s", DEFAULT_PUSH_INTERVAL_S),
        scope=scope if isinstance(scope, dict) else None,
        sources=tuple(sources),
        profiles=profiles,
        scans=tuple(scans),
        raw=document,
    )


def load_config_file(path: Path) -> GatewayConfig:
    try:
        return parse_gateway_config(json.loads(path.read_text(encoding="utf-8")))
    except json.JSONDecodeError as error:
        raise ConfigError(f"{path}: invalid JSON ({error}).") from error


def save_config_cache(state_dir: Path, config: GatewayConfig, origin: str, etag: str | None = None) -> None:
    write_private_json(state_dir / CONFIG_CACHE_FILE, {"origin": origin, "etag": etag, "data": config.raw})


def load_config_cache(state_dir: Path) -> tuple[GatewayConfig, str] | None:
    cached = load_config_cache_entry(state_dir)
    return (cached[0], cached[1]) if cached else None


def load_config_cache_entry(state_dir: Path) -> tuple[GatewayConfig, str, str | None] | None:
    """Cached config, its origin and the server ETag it came with."""
    path = state_dir / CONFIG_CACHE_FILE
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        etag = document.get("etag")
        return (
            parse_gateway_config(document["data"]),
            str(document.get("origin", "cache")),
            etag if isinstance(etag, str) else None,
        )
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError) as error:
        log.warning("Ignoring unreadable config cache %s: %s", path, error)
        return None
