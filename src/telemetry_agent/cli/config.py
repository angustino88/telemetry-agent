"""``config show``: the effective gateway configuration."""

from __future__ import annotations

import argparse
import asyncio
import sys

from telemetry_agent.backend.config_sync import ConfigSync
from telemetry_agent.backend.identity import Identity
from telemetry_agent.cli._common import Subcommands, backend_client, print_json
from telemetry_agent.config.gateway import load_config_cache
from telemetry_agent.config.settings import Settings


def register(commands: Subcommands) -> None:
    parser = commands.add_parser("config", help="gateway configuration")
    actions = parser.add_subparsers(dest="config_action", required=True, metavar="<action>")
    actions.add_parser("show", help="fetch and print the effective gateway config").set_defaults(handler=run_show)


def run_show(args: argparse.Namespace, settings: Settings) -> int:
    identity = Identity.load(settings.state_dir)
    client = backend_client(settings, identity) if identity is not None and settings.config_source != "file" else None
    sync = ConfigSync(settings, client)
    asyncio.run(sync.refresh())
    if sync.current is None:
        cached = load_config_cache(settings.state_dir)
        if cached is None:
            print(sync.last_error or "No gateway config available.", file=sys.stderr)
            return 1
        sync.current, sync.origin = cached
    print(f"# config version {sync.current.config_version} from {sync.origin}", file=sys.stderr)
    print_json({"data": sync.current.raw})
    return 0
