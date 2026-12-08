"""Entry point: global options, command registration and dispatch."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from telemetry_agent import __version__
from telemetry_agent.cli import agent, bench, config, discover, enroll, poll, service
from telemetry_agent.config.settings import SettingsError, load_settings

COMMAND_GROUPS = (enroll, agent, config, poll, bench, discover, service)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="telemetry-agent", description="Telemetry gateway agent.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--settings", type=Path, help="TOML settings file (default /etc/telemetry-agent/agent.toml)")
    parser.add_argument("--state-dir", type=Path, help="identity, outbox and caches (default /var/lib/telemetry-agent)")
    parser.add_argument("--log-level", help="DEBUG, INFO, WARNING, ERROR")
    commands = parser.add_subparsers(dest="command", required=True, metavar="<command>")
    for group in COMMAND_GROUPS:
        group.register(commands)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings(args.settings, overrides={"state_dir": args.state_dir, "log_level": args.log_level})
    except SettingsError as error:
        print(f"Settings: {error}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return int(args.handler(args, settings))


if __name__ == "__main__":
    sys.exit(main())
