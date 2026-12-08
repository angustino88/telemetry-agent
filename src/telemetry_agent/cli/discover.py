"""``discover network`` and ``discover units``: find converters and the field devices behind them."""

from __future__ import annotations

import argparse
import asyncio
import sys

from telemetry_agent.backend.client import TransportError
from telemetry_agent.backend.enrollment import EXIT_UNREACHABLE
from telemetry_agent.cli._common import Subcommands, backend_client, print_json, require_identity
from telemetry_agent.config.settings import Settings
from telemetry_agent.discovery.scan import parse_units, report, report_payload, scan_network, scan_units


def register(commands: Subcommands) -> None:
    parser = commands.add_parser("discover", help="find Modbus devices (prints; --report sends to the backend)")
    actions = parser.add_subparsers(dest="discover_action", required=True, metavar="<action>")

    network = actions.add_parser("network", help="scan a subnet for hosts with the Modbus port open")
    network.add_argument("cidr", help="e.g. 192.168.50.0/24")
    network.add_argument("--port", type=int, default=502)
    network.add_argument("--timeout", type=float, default=0.5, help="seconds per connect attempt")
    network.add_argument("--report", action="store_true", help="report devices with a MAC as discovered")
    network.set_defaults(handler=run_network)

    units = actions.add_parser("units", help="find which unit IDs answer behind one converter")
    units.add_argument("--host", required=True)
    units.add_argument("--port", type=int, default=502)
    units.add_argument("--framing", choices=("mbap", "rtu_over_tcp"), default="mbap")
    units.add_argument("--units", default="1-32", help="IDs to try, e.g. 1-32,100 (default 1-32)")
    units.add_argument("--register", type=int, default=0, help="register to read (any reply counts)")
    units.add_argument("--function", type=int, choices=(3, 4), default=3)
    units.add_argument("--timeout", type=float, default=0.3, help="seconds per unit ID")
    units.set_defaults(handler=run_units)


def run_units(args: argparse.Namespace, settings: Settings) -> int:
    try:
        unit_ids = parse_units(args.units)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    scan = asyncio.run(
        scan_units(
            args.host,
            port=args.port,
            framing=args.framing,
            units=unit_ids,
            register=args.register,
            function_code=args.function,
            timeout=args.timeout,
        )
    )
    print_json({"host": scan.host, "port": scan.port, "answered": scan.answered, "silent": scan.silent})
    return 0


def run_network(args: argparse.Namespace, settings: Settings) -> int:
    try:
        found = asyncio.run(scan_network(args.cidr, port=args.port, timeout=args.timeout))
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    print_json([{"address": item.address, "mac": item.mac} for item in found])
    if not args.report:
        return 0
    devices = report_payload(found)
    skipped = len(found) - len(devices)
    if skipped:
        print(
            f"{skipped} host(s) without a MAC in the ARP table are not reported (not on this network).", file=sys.stderr
        )
    if not devices:
        return 0
    identity = require_identity(settings)
    try:
        responses = report(backend_client(settings, identity), devices)
    except TransportError as error:
        print(f"Backend unreachable: {error}", file=sys.stderr)
        return EXIT_UNREACHABLE
    for response in responses:
        if not response.ok:
            print(f"Report answered HTTP {response.status} {response.error_code or ''}".rstrip(), file=sys.stderr)
            return 1
        print_json(response.data)
    return 0
