"""Keep the gateway config current: server endpoint with ETag, local file fallback, on-disk cache."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from telemetry_agent.backend.client import BackendClient, TransportError
from telemetry_agent.config.gateway import (
    ConfigError,
    GatewayConfig,
    load_config_cache_entry,
    load_config_file,
    parse_gateway_config,
    save_config_cache,
)
from telemetry_agent.config.settings import Settings

log = logging.getLogger(__name__)

CONFIG_PATH = "/agent/telemetry/config"
ORIGIN_SERVER = "server"
ORIGIN_FILE = "file"


class ConfigSync:
    def __init__(self, settings: Settings, client: BackendClient | None) -> None:
        self.settings = settings
        self.client = client
        self.current: GatewayConfig | None = None
        self.origin: str | None = None
        self.last_error: str | None = None
        self.server_endpoint_missing = False
        self.etag: str | None = None  # opaque server validator of the active server config
        self._file_mtime: float | None = None

    def load_cached(self) -> None:
        cached = load_config_cache_entry(self.settings.state_dir)
        if cached is not None:
            self.current, self.origin, self.etag = cached
            log.info("Loaded cached config version %s (%s)", self.current.config_version, self.origin)

    def _set(self, config: GatewayConfig, origin: str, etag: str | None = None) -> bool:
        changed = self.current is None or config.raw != self.current.raw or origin != self.origin
        etag_changed = etag != self.etag
        self.current, self.origin, self.etag = config, origin, etag
        self.last_error = None
        if changed or etag_changed:
            save_config_cache(self.settings.state_dir, config, origin, etag)
        if changed:
            log.info(
                "Config version %s from %s: %d sources, %d channels, poll %ss, push %ss",
                config.config_version,
                origin,
                len(config.sources),
                config.channel_count,
                config.poll_interval_s,
                config.push_interval_s,
            )
        return changed

    def _from_file(self, path: Path) -> bool:
        try:
            mtime = path.stat().st_mtime
            if self.origin == ORIGIN_FILE and mtime == self._file_mtime:
                return False
            config = load_config_file(path)
        except (OSError, ConfigError) as error:
            self.last_error = f"local config: {error}"
            log.error("Cannot load local config %s: %s", path, error)
            return False
        self._file_mtime = mtime
        return self._set(config, ORIGIN_FILE)

    async def refresh(self) -> bool:
        """Fetch the newest config. Returns True when the active config changed."""
        mode = self.settings.config_source
        local = self.settings.local_config
        if mode == "file" or self.client is None:
            return self._from_file(local) if local else False
        headers = {}
        if self.current is not None and self.origin == ORIGIN_SERVER and self.etag:
            headers["If-None-Match"] = self.etag
        try:
            response = await asyncio.to_thread(self.client.get_json, CONFIG_PATH, headers=headers)
        except TransportError as error:
            self.last_error = f"config fetch: {error}"
            log.warning("Config fetch failed (%s); keeping config version %s", error, self._version())
            return False
        if response.status == 304:
            self.server_endpoint_missing = False
            return False
        if response.status == 200:
            self.server_endpoint_missing = False
            try:
                config = parse_gateway_config(response.json())
                return self._set(config, ORIGIN_SERVER, response.headers.get("etag"))
            except ConfigError as error:
                self.last_error = f"server config invalid: {error}"
                log.error("Server config rejected: %s", error)
                return False
        if response.status in (404, 405):
            if not self.server_endpoint_missing:
                log.warning("Backend does not serve %s yet", CONFIG_PATH)
            self.server_endpoint_missing = True
            if mode == "auto" and local:
                return self._from_file(local)
            self.last_error = "backend has no config endpoint and no local_config is set"
            return False
        self.last_error = f"config fetch: HTTP {response.status} {response.error_code or ''}".strip()
        log.warning("%s; keeping config version %s", self.last_error, self._version())
        return False

    def _version(self) -> int | None:
        return self.current.config_version if self.current else None
