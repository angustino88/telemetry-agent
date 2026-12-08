"""``poll``: read every source once and print the readings; nothing is sent."""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telemetry_agent.cli._common import Subcommands, print_json
from telemetry_agent.config.gateway import ConfigError, GatewayConfig, load_config_cache, load_config_file
from telemetry_agent.config.settings import Settings
from telemetry_agent.sources import UnsupportedSourceAdapter, create_adapters


def register(commands: Subcommands) -> None:
    parser = commands.add_parser("poll", help="poll sources once and print readings (nothing is sent)")
    parser.add_argument("--source", help="only this device_uid")
    parser.add_argument("--config", type=Path, help="gateway config JSON (default: cached config)")
    parser.set_defaults(handler=run_poll)


async def poll_once(config: GatewayConfig, settings: Settings, only: str | None = None) -> list[dict[str, Any]]:
    adapters = create_adapters(verify_mac=settings.verify_source_mac, max_register_gap=settings.modbus_max_register_gap)
    output = []
    try:
        for source in config.sources:
            if only and source.device_uid != only:
                continue
            adapter = adapters.get(source.kind) or UnsupportedSourceAdapter(source.kind)
            observed_at = datetime.now(UTC)
            started = time.monotonic()
            result = await adapter.poll(source, config)
            metrics = {channel.channel_id: channel.metric for channel in source.channels}
            output.append(
                {
                    "device_uid": source.device_uid,
                    "observed_at": observed_at.isoformat(timespec="milliseconds"),
                    "duration_ms": round((time.monotonic() - started) * 1000),
                    "error": result.error,
                    "readings": [{"metric": metrics.get(r.channel_id), **r.to_wire()} for r in result.readings],
                }
            )
    finally:
        for adapter in adapters.values():
            await adapter.close()
    return output


def run_poll(args: argparse.Namespace, settings: Settings) -> int:
    try:
        if args.config:
            config = load_config_file(args.config)
        elif settings.local_config and settings.config_source == "file":
            config = load_config_file(settings.local_config)
        else:
            cached = load_config_cache(settings.state_dir)
            if cached is None:
                print("No cached config; pass --config <file> or run 'config show' first.", file=sys.stderr)
                return 1
            config = cached[0]
    except (OSError, ConfigError) as error:
        print(error, file=sys.stderr)
        return 1
    results = asyncio.run(poll_once(config, settings, args.source))
    print_json(results)
    if args.source and not results:
        print(f"No source {args.source!r} in config version {config.config_version}.", file=sys.stderr)
        return 1
    return 0
