"""The collector service: config sync, one poll task per source, outbox, uploader, heartbeat, status file.

Runs in the foreground under a service manager (systemd). Liveness of this agent (heartbeat) and the health
of its sources are separate: a heartbeat never stands in for readings.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import signal
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from telemetry_agent import __version__
from telemetry_agent.backend.client import BackendClient, TransportError
from telemetry_agent.backend.config_sync import ConfigSync
from telemetry_agent.backend.identity import Identity, write_private_json
from telemetry_agent.backend.uploader import BackoffRequired, Uploader
from telemetry_agent.config.gateway import GatewayConfig, ScanRequest, SourceConfig
from telemetry_agent.config.settings import Settings
from telemetry_agent.discovery.scan import (
    count_new,
    parse_units,
    rejected,
    report_payload,
    scan_network,
    scan_units,
    split_address,
)
from telemetry_agent.discovery.scan import report as report_discoveries
from telemetry_agent.pipeline.outbox import OUTBOX_FILE, Outbox
from telemetry_agent.pipeline.samples import STATUS_OK, build_samples
from telemetry_agent.sources import SourceAdapter, UnsupportedSourceAdapter, create_adapters

log = logging.getLogger(__name__)

STATUS_FILE = "status.json"
HEARTBEAT_PATH = "/agent/heartbeat"
INFO_PATH = "/agent/info"
CLOCK_SKEW_WARN_S = 60.0


class BackendMismatch(RuntimeError):
    pass


@dataclass
class SourceHealth:
    last_poll_at: float | None = None
    ok_channels: int = 0
    failed_channels: int = 0
    last_error: str | None = None


def check_backend(client: BackendClient, identity: Identity) -> float | None:
    """Verify ``/agent/info`` names our backend; return clock skew in seconds (server - local) if known."""
    response = client.get_json(INFO_PATH, signed=False)
    if not response.ok or not isinstance(response.data, dict):
        raise TransportError(f"/agent/info answered HTTP {response.status}")
    backend_key = response.data.get("backend_key")
    if backend_key != identity.backend_id:
        raise BackendMismatch(
            f"Server is backend {backend_key!r}; this gateway is enrolled with {identity.backend_id!r}."
        )
    server_time = response.data.get("server_time")
    if isinstance(server_time, str):
        try:
            moment = datetime.fromisoformat(server_time.replace("Z", "+00:00"))
            return moment.timestamp() - time.time()
        except ValueError:
            return None
    return None


class Service:
    def __init__(self, settings: Settings, identity: Identity) -> None:
        self.settings = settings
        self.identity = identity
        self.client = BackendClient(
            identity.base_url, identity=identity, timeout=settings.http_timeout_s, ca_bundle=settings.ca_bundle
        )
        self.outbox = Outbox(
            settings.state_dir / OUTBOX_FILE,
            max_samples=settings.outbox_max_samples,
            max_age_s=settings.outbox_max_age_s,
        )
        self.config_sync = ConfigSync(settings, self.client)
        self.adapters: dict[str, SourceAdapter] = create_adapters(
            verify_mac=settings.verify_source_mac, max_register_gap=settings.modbus_max_register_gap
        )
        self.uploader = Uploader(
            self.client,
            self.outbox,
            max_operations=settings.max_batch_operations,
            max_bytes=settings.max_batch_bytes,
            on_config_version=self._on_server_config_version,
        )
        self.sources: dict[str, SourceHealth] = {}
        self.heartbeat: dict[str, object] = {}
        self.discovery: dict[str, object] = {}
        self.last_scan: dict[str, object] = {}
        self._scans_done: set[tuple[str, str]] = set()
        self._scan_task: asyncio.Task[None] | None = None
        self.clock_skew_s: float | None = None
        self.started_at = time.time()
        self._stop = asyncio.Event()
        self._upload_now = asyncio.Event()
        self._refresh_now = asyncio.Event()
        self._pollers: dict[str, asyncio.Task[None]] = {}

    # Lifecycle ------------------------------------------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, self.stop)
        log.info(
            "telemetry-agent %s starting: agent %s, backend %s",
            __version__,
            self.identity.agent_uid,
            self.identity.base_url,
        )
        try:
            self.clock_skew_s = await asyncio.to_thread(check_backend, self.client, self.identity)
            if self.clock_skew_s is not None and abs(self.clock_skew_s) > CLOCK_SKEW_WARN_S:
                log.warning(
                    "Clock differs from the server by %.0f s; signed requests fail beyond 300 s. Check NTP.",
                    self.clock_skew_s,
                )
        except TransportError as error:
            log.warning("Backend check skipped: %s", error)
        self.config_sync.load_cached()
        if self.config_sync.current is not None:
            await self._restart_pollers(self.config_sync.current)
        tasks = [
            asyncio.create_task(self._config_loop(), name="config"),
            asyncio.create_task(self._upload_loop(), name="upload"),
            asyncio.create_task(self._heartbeat_loop(), name="heartbeat"),
            asyncio.create_task(self._status_loop(), name="status"),
        ]
        if self.settings.discovery_networks:
            tasks.append(asyncio.create_task(self._discovery_loop(), name="discovery"))
        try:
            await self._stop.wait()
        finally:
            log.info("Stopping")
            if self._scan_task is not None:
                tasks.append(self._scan_task)
            for task in [*tasks, *self._pollers.values()]:
                task.cancel()
            await asyncio.gather(*tasks, *self._pollers.values(), return_exceptions=True)
            for adapter in self.adapters.values():
                await adapter.close()
            self._write_status()
            self.outbox.close()

    async def _sleep(self, seconds: float, event: asyncio.Event | None = None) -> None:
        waiters = [asyncio.ensure_future(self._stop.wait())]
        if event is not None:
            waiters.append(asyncio.ensure_future(event.wait()))
        try:
            await asyncio.wait(waiters, timeout=max(0.0, seconds), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()

    # Config ---------------------------------------------------------------------------------------------

    def _on_server_config_version(self, version: int) -> None:
        current = self.config_sync.current
        if self.config_sync.origin == "server" and (current is None or version > current.config_version):
            self._refresh_now.set()

    async def _config_loop(self) -> None:
        while not self._stop.is_set():
            self._refresh_now.clear()
            if await self.config_sync.refresh() and self.config_sync.current is not None:
                await self._restart_pollers(self.config_sync.current)
            if self.config_sync.current is not None:
                self._schedule_scans(self.config_sync.current)
            await self._sleep(self.settings.config_refresh_s, self._refresh_now)

    async def _restart_pollers(self, config: GatewayConfig) -> None:
        old = list(self._pollers.values())
        for task in old:
            task.cancel()
        await asyncio.gather(*old, return_exceptions=True)
        # Settings of a source may have changed: drop connections, pollers reconnect on their next cycle.
        for adapter in self.adapters.values():
            await adapter.close()
        self._pollers = {
            source.device_uid: asyncio.create_task(self._poll_source(source, config), name=f"poll:{source.device_uid}")
            for source in config.sources
            if source.channels
        }
        self.sources = {uid: self.sources.get(uid, SourceHealth()) for uid in self._pollers}
        self._upload_now.set()  # wake the uploader so it adopts the new push interval

    # Polling --------------------------------------------------------------------------------------------

    async def _poll_source(self, source: SourceConfig, config: GatewayConfig) -> None:
        adapter = self.adapters.get(source.kind) or UnsupportedSourceAdapter(source.kind)
        loop = asyncio.get_running_loop()
        interval = config.poll_interval_s
        next_at = loop.time() + random.uniform(0, min(interval, 2.0))  # spread sources over the interval
        health = self.sources.setdefault(source.device_uid, SourceHealth())
        while not self._stop.is_set():
            await asyncio.sleep(max(0.0, next_at - loop.time()))
            observed_at = datetime.now(UTC)
            try:
                result = await adapter.poll(source, config)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # an adapter bug must not stop the other sources
                log.exception("Poll of %s failed", source.device_uid)
                health.last_error = f"internal error: {error}"
            else:
                if result.readings:
                    samples = build_samples(source.device_uid, observed_at, config.config_version, result.readings)
                    await asyncio.to_thread(self.outbox.put, samples)
                ok = sum(1 for reading in result.readings if reading.status == STATUS_OK)
                health.ok_channels, health.failed_channels = ok, len(result.readings) - ok
                health.last_error = result.error
                if self.outbox.depth() >= self.settings.max_batch_operations:
                    self._upload_now.set()
            health.last_poll_at = time.time()
            next_at += interval
            if next_at < loop.time():  # overran: skip missed cycles instead of bursting
                next_at = loop.time() + interval

    # Upload ---------------------------------------------------------------------------------------------

    async def _upload_loop(self) -> None:
        while not self._stop.is_set():
            push = self.config_sync.current.push_interval_s if self.config_sync.current else 10.0
            await self._sleep(push, self._upload_now)
            self._upload_now.clear()
            if self._stop.is_set():
                return
            try:
                await self.uploader.drain()
            except BackoffRequired as backoff:
                delay = self.uploader.backoff_delay(backoff.retry_after)
                log.warning(
                    "Upload deferred %.0f s: %s (%d samples queued)", delay, backoff.reason, self.outbox.depth()
                )
                await self._sleep(delay)

    # Heartbeat ------------------------------------------------------------------------------------------

    async def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            entry: dict[str, object] = {"at": time.time()}
            try:
                response = await asyncio.to_thread(self.client.request, "POST", HEARTBEAT_PATH, body=b"{}")
                entry.update(ok=response.ok, status=response.status)
                if not response.ok:
                    log.warning("Heartbeat answered HTTP %s %s", response.status, response.error_code or "")
            except TransportError as error:
                entry.update(ok=False, error=str(error))
                log.warning("Heartbeat failed: %s", error)
            self.heartbeat = entry
            interval = self.settings.heartbeat_interval_s
            await self._sleep(interval * random.uniform(0.9, 1.1))

    # Status ---------------------------------------------------------------------------------------------

    # Discovery ------------------------------------------------------------------------------------------

    def _schedule_scans(self, config: GatewayConfig) -> None:
        """Answer staff scan requests once each (the backend drops a request when its probe arrives)."""
        pending = {(scan.device_uid, scan.address) for scan in config.scans}
        self._scans_done &= pending  # a request made again later is scanned again
        todo = [scan for scan in config.scans if (scan.device_uid, scan.address) not in self._scans_done]
        if todo and (self._scan_task is None or self._scan_task.done()):
            self._scan_task = asyncio.create_task(self._run_scans(todo, config), name="scans")

    async def _run_scans(self, scans: list[ScanRequest], config: GatewayConfig) -> None:
        by_uid = {source.device_uid: source for source in config.sources}
        for scan in scans:
            entry: dict[str, object] = {"device_uid": scan.device_uid, "started_at": time.time()}
            if scan.kind != "modbus_tcp":
                log.warning("Scan of %s skipped: kind %r is not supported", scan.device_uid, scan.kind)
                self._scans_done.add((scan.device_uid, scan.address))
                continue
            source = by_uid.get(scan.device_uid)
            settings = source.settings if source is not None else {}
            try:
                host, port = split_address(scan.address, int(settings.get("port", 502)))
                units = parse_units(self.settings.scan_units)
            except ValueError as error:
                log.warning("Scan of %s skipped: %s", scan.device_uid, error)
                self._scans_done.add((scan.device_uid, scan.address))
                continue
            log.info("Scanning %s at %s:%s for unit IDs %s", scan.device_uid, host, port, self.settings.scan_units)
            result = await scan_units(
                host,
                port=port,
                framing=str(settings.get("framing", "mbap")),
                units=units,
                timeout=self.settings.scan_timeout_s,
            )
            probe = {"unit_ids": sorted(result.answered)}
            device = {"kind": scan.kind, "device_uid": scan.device_uid, "address": f"{host}:{port}", "probe": probe}
            try:
                responses = await asyncio.to_thread(report_discoveries, self.client, [device])
            except TransportError as error:
                entry["error"] = str(error)
                log.warning("Scan result for %s not delivered: %s; will retry", scan.device_uid, error)
                self.last_scan = entry
                return  # retried on the next config refresh
            failed = [response.status for response in responses if not response.ok] + rejected(responses)
            entry.update(unit_ids=probe["unit_ids"], failed=failed)
            if failed:
                log.warning("Scan result for %s refused: %s", scan.device_uid, failed)
            else:
                log.info("Scan of %s: unit IDs %s answered", scan.device_uid, probe["unit_ids"])
            self._scans_done.add((scan.device_uid, scan.address))
            self.last_scan = entry
        self._refresh_now.set()  # pick up the cleared requests

    async def _discovery_loop(self) -> None:
        while not self._stop.is_set():
            entry: dict[str, object] = {"at": time.time()}
            try:
                found = []
                for network in self.settings.discovery_networks:
                    found += await scan_network(network, port=self.settings.discovery_port)
                devices = report_payload(found)
                entry.update(found=len(found), reportable=len(devices))
                if devices:
                    responses = await asyncio.to_thread(report_discoveries, self.client, devices)
                    new = count_new(responses)
                    failed = [response.status for response in responses if not response.ok] + rejected(responses)
                    entry.update(new=new, failed_statuses=failed)
                    if failed:
                        log.warning("Discovery report answered HTTP %s", failed)
                    elif new:
                        log.info("Discovery reported %d new device(s) for staff to claim", new)
            except TransportError as error:
                entry["error"] = str(error)
                log.warning("Discovery report failed: %s", error)
            self.discovery = entry
            await self._sleep(self.settings.discovery_interval_s)

    async def _status_loop(self) -> None:
        while not self._stop.is_set():
            snapshot = self.status()  # built on the loop; only the file write runs in a thread
            await asyncio.to_thread(self._write_status, snapshot)
            await self._sleep(5.0)

    def status(self) -> dict[str, object]:
        config = self.config_sync.current
        stats = self.uploader.stats
        return {
            "version": __version__,
            "pid": os.getpid(),
            "agent_uid": self.identity.agent_uid,
            "backend": self.identity.base_url,
            "backend_id": self.identity.backend_id,
            "key_storage": self.identity.key_storage,
            "started_at": self.started_at,
            "updated_at": time.time(),
            "clock_skew_s": self.clock_skew_s,
            "config": {
                "version": config.config_version if config else None,
                "origin": self.config_sync.origin,
                "server_version": stats.server_config_version,
                "sources": len(config.sources) if config else 0,
                "channels": config.channel_count if config else 0,
                "last_error": self.config_sync.last_error,
            },
            "heartbeat": self.heartbeat,
            "upload": {
                "last_attempt_at": stats.last_attempt_at,
                "last_success_at": stats.last_success_at,
                "last_error": stats.last_error,
                "queued": self.outbox.depth(),
                "counters": self.outbox.counters(),
            },
            "sources": {uid: vars(health) for uid, health in self.sources.items()},
            "discovery": self.discovery,
            "last_scan": self.last_scan,
        }

    def _write_status(self, snapshot: dict[str, object] | None = None) -> None:
        try:
            write_private_json(self.settings.state_dir / STATUS_FILE, snapshot or self.status())
        except Exception:  # status is diagnostics only
            log.exception("Cannot write status file")
