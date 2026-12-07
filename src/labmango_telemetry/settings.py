"""Local agent settings (how this process runs), separate from the gateway config Lab Mango owns.

Read from a TOML file (``--settings``, ``$LABMANGO_TELEMETRY_SETTINGS`` or
``/etc/labmango-telemetry/agent.toml`` when present). Every key is optional.
"""

from __future__ import annotations

import ipaddress
import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

DEFAULT_SETTINGS_FILE = Path("/etc/labmango-telemetry/agent.toml")
DEFAULT_STATE_DIR = Path("/var/lib/labmango-telemetry")
CONFIG_SOURCES = ("auto", "server", "file")


class SettingsError(ValueError):
    pass


@dataclass
class Settings:
    state_dir: Path = DEFAULT_STATE_DIR
    # auto: server config endpoint, falling back to local_config when the backend does not serve it (404).
    config_source: str = "auto"
    local_config: Path | None = None
    config_refresh_s: float = 60.0
    heartbeat_interval_s: float = 60.0
    # Backend rejects readings older than 24 h (observed_at_out_of_range); drop them locally a bit earlier.
    outbox_max_age_s: float = 23 * 3600.0
    outbox_max_samples: int = 200_000
    max_batch_operations: int = 500
    # Backend body limit is 256 KiB for this endpoint; keep headroom for the envelope.
    max_batch_bytes: int = 240 * 1024
    http_timeout_s: float = 15.0
    ca_bundle: str | None = None
    # Compare a source's MAC device_uid with the ARP table after connecting (proposal §9).
    verify_source_mac: bool = True
    # Merge Modbus reads of one unit across gaps of up to this many registers (one request instead of several).
    # A unit that refuses a merged read falls back to single reads automatically.
    modbus_max_register_gap: int = 8
    # Subnets to scan for Modbus devices (CIDR, e.g. "192.168.50.0/24"); found devices are reported to Lab Mango
    # as "discovered" for staff to claim. Empty: no automatic discovery (use the `discover` command).
    discovery_networks: list[str] = field(default_factory=list)
    discovery_interval_s: float = 3600.0
    discovery_port: int = 502
    # Staff-requested scans (config `scans`): unit IDs to try and seconds to wait for each.
    scan_units: str = "1-247"
    scan_timeout_s: float = 0.3
    log_level: str = "INFO"

    def validate(self) -> Settings:
        if self.config_source not in CONFIG_SOURCES:
            raise SettingsError(f"config_source must be one of {CONFIG_SOURCES}.")
        if self.config_source == "file" and self.local_config is None:
            raise SettingsError("config_source = 'file' needs local_config.")
        if not 1 <= self.max_batch_operations <= 500:
            raise SettingsError("max_batch_operations must be 1-500.")
        if not 4096 <= self.max_batch_bytes <= 256 * 1024:
            raise SettingsError("max_batch_bytes must be 4096-262144.")
        for name in ("config_refresh_s", "heartbeat_interval_s", "outbox_max_age_s", "http_timeout_s"):
            if getattr(self, name) <= 0:
                raise SettingsError(f"{name} must be positive.")
        if not 0 <= self.modbus_max_register_gap <= 100:
            raise SettingsError("modbus_max_register_gap must be 0-100.")
        if self.discovery_interval_s < 60:
            raise SettingsError("discovery_interval_s must be at least 60.")
        if not 1 <= self.discovery_port <= 65535:
            raise SettingsError("discovery_port must be 1-65535.")
        for network in self.discovery_networks:
            try:
                ipaddress.ip_network(network, strict=False)
            except ValueError as error:
                raise SettingsError(f"discovery_networks: {error}") from error
        if not 0.05 <= self.scan_timeout_s <= 5:
            raise SettingsError("scan_timeout_s must be 0.05-5.")
        if self.outbox_max_samples < 1:
            raise SettingsError("outbox_max_samples must be positive.")
        return self


_PATHS = {"state_dir", "local_config"}


def load_settings(path: Path | None = None, *, overrides: dict[str, Any] | None = None) -> Settings:
    if path is None:
        env = os.environ.get("LABMANGO_TELEMETRY_SETTINGS")
        path = Path(env) if env else (DEFAULT_SETTINGS_FILE if DEFAULT_SETTINGS_FILE.exists() else None)
    values: dict[str, Any] = {}
    if path is not None:
        try:
            values = tomllib.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as error:
            raise SettingsError(f"Settings file {path} not found.") from error
        except tomllib.TOMLDecodeError as error:
            raise SettingsError(f"{path}: {error}") from error
    env_state = os.environ.get("LABMANGO_TELEMETRY_STATE_DIR")
    if env_state:
        values["state_dir"] = env_state
    values.update({key: value for key, value in (overrides or {}).items() if value is not None})
    known = {item.name for item in fields(Settings)}
    unknown = sorted(set(values) - known)
    if unknown:
        raise SettingsError(f"Unknown settings: {', '.join(unknown)}.")
    for name in _PATHS & set(values):
        values[name] = Path(values[name]).expanduser()
    return Settings(**values).validate()
