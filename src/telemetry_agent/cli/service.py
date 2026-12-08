"""``service``: install and control the systemd unit (Linux)."""

from __future__ import annotations

import argparse
import sys

from telemetry_agent.cli._common import Subcommands
from telemetry_agent.config.settings import Settings


def register(commands: Subcommands) -> None:
    parser = commands.add_parser("service", help="manage the systemd service")
    actions = parser.add_subparsers(dest="service_action", required=True, metavar="<action>")
    install = actions.add_parser("install", help="write the unit, enable it")
    install.add_argument("--start", action="store_true", help="also start it")
    for action in ("start", "stop", "uninstall"):
        actions.add_parser(action)
    parser.set_defaults(handler=run)


def run(args: argparse.Namespace, settings: Settings) -> int:
    from telemetry_agent.runtime.systemd import ServiceError, control, install

    try:
        if args.service_action == "install":
            print(f"Installed {install(start=args.start)}")
        else:
            control(args.service_action)
    except (ServiceError, PermissionError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0
