"""``run``, ``status`` and ``check``: the long-running agent and its health."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time

from telemetry_agent.backend.client import TransportError
from telemetry_agent.backend.enrollment import EXIT_CONFLICT, EXIT_UNREACHABLE
from telemetry_agent.backend.identity import Identity
from telemetry_agent.cli._common import Subcommands, ago, backend_client, require_identity
from telemetry_agent.config.settings import Settings
from telemetry_agent.runtime.service import HEARTBEAT_PATH, STATUS_FILE, BackendMismatch, Service, check_backend

log = logging.getLogger(__name__)
STATUS_STALE_S = 120


def register(commands: Subcommands) -> None:
    commands.add_parser("run", help="run the agent in the foreground (used by the service)").set_defaults(
        handler=run_agent
    )
    parser = commands.add_parser("status", help="show the service's last known state")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(handler=run_status)
    commands.add_parser("check", help="check backend identity, clock and a signed heartbeat").set_defaults(
        handler=run_check
    )


def run_agent(args: argparse.Namespace, settings: Settings) -> int:
    identity = require_identity(settings)
    try:
        asyncio.run(Service(settings, identity).run())
    except BackendMismatch as error:
        log.error("%s", error)
        return EXIT_CONFLICT
    return 0


def run_status(args: argparse.Namespace, settings: Settings) -> int:
    identity = Identity.load(settings.state_dir)
    try:
        status = json.loads((settings.state_dir / STATUS_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        status = {}
    heartbeat = status.get("heartbeat") or {}
    healthy = bool(heartbeat.get("ok")) and time.time() - float(status.get("updated_at") or 0) < STATUS_STALE_S
    if args.json:
        print(json.dumps({"enrolled": identity is not None, "healthy": healthy, **status}, indent=2))
        return 0 if healthy else 1
    if identity is None:
        print("Not enrolled.")
        return 1
    upload = status.get("upload") or {}
    config = status.get("config") or {}
    print(f"Agent UID     {identity.agent_uid}")
    print(f"Backend       {identity.base_url} ({identity.backend_id})")
    print(f"Key storage   {identity.key_storage}")
    print(
        f"Service       {'running' if healthy else 'not running or unhealthy'} (status {ago(status.get('updated_at'))})"
    )
    print(
        f"Heartbeat     {'ok' if heartbeat.get('ok') else 'FAILED'} {ago(heartbeat.get('at'))}"
        f" {heartbeat.get('status') or heartbeat.get('error') or ''}".rstrip()
    )
    print(
        f"Config        version {config.get('version')} from {config.get('origin')}: "
        f"{config.get('sources', 0)} sources, {config.get('channels', 0)} channels"
        + (f" ({config['last_error']})" if config.get("last_error") else "")
    )
    print(
        f"Upload        last success {ago(upload.get('last_success_at'))}, {upload.get('queued', 0)} queued"
        + (f" ({upload['last_error']})" if upload.get("last_error") else "")
    )
    counters = upload.get("counters") or {}
    if counters:
        print("Counters      " + ", ".join(f"{name}={value}" for name, value in counters.items()))
    for uid, health in sorted((status.get("sources") or {}).items()):
        line = f"Source {uid:<20} ok={health.get('ok_channels')} failed={health.get('failed_channels')}"
        line += f" polled {ago(health.get('last_poll_at'))}"
        if health.get("last_error"):
            line += f" ({health['last_error']})"
        print(line)
    return 0 if healthy else 1


def run_check(args: argparse.Namespace, settings: Settings) -> int:
    identity = require_identity(settings)
    client = backend_client(settings, identity)
    try:
        skew = check_backend(client, identity)
        print(f"Backend       {identity.backend_id} at {identity.base_url}: ok")
        print(f"Clock skew    {'unknown' if skew is None else f'{skew:+.1f} s'}")
        response = client.request("POST", HEARTBEAT_PATH, body=b"{}")
    except BackendMismatch as error:
        print(error, file=sys.stderr)
        return EXIT_CONFLICT
    except TransportError as error:
        print(f"Backend unreachable: {error}", file=sys.stderr)
        return EXIT_UNREACHABLE
    print(f"Heartbeat     HTTP {response.status} {response.error_code or ''}".rstrip())
    return 0 if response.ok else 1
