"""``bench``: test a draft device profile against one field device."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from telemetry_agent.cli._common import Subcommands
from telemetry_agent.config.settings import Settings
from telemetry_agent.modbus.bench import (
    BenchError,
    bench_record,
    format_table,
    load_draft,
    parse_expectations,
    run_bench,
)


def register(commands: Subcommands) -> None:
    parser = commands.add_parser("bench", help="bench-test a draft device profile against one field device")
    parser.add_argument("--host", required=True, help="converter or device IP")
    parser.add_argument("--port", type=int, default=502)
    parser.add_argument("--framing", choices=("mbap", "rtu_over_tcp"), default="mbap")
    parser.add_argument("--unit", type=int, required=True, help="unit ID (RS485 address) of the field device")
    parser.add_argument("--profile", type=Path, required=True, help="draft profile JSON (profile body or read map)")
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between samples")
    parser.add_argument("--timeout", type=float, default=1.0)
    parser.add_argument("--expect", action="append", default=[], help="reference value, e.g. temperature_c=24.1")
    parser.add_argument("--tolerance", type=float, default=2.0, help="allowed deviation in percent (default 2)")
    parser.add_argument("--output", type=Path, help="write the JSON bench record here")
    parser.set_defaults(handler=run)


def run(args: argparse.Namespace, settings: Settings) -> int:
    try:
        if not 1 <= args.unit <= 247 or args.samples < 1:
            raise BenchError("--unit must be 1-247 and --samples at least 1.")
        key, read_map = load_draft(args.profile)
        records = asyncio.run(
            run_bench(
                host=args.host,
                port=args.port,
                framing=args.framing,
                unit_id=args.unit,
                read_map=read_map,
                samples=args.samples,
                interval_s=args.interval,
                timeout_s=args.timeout,
                expected=parse_expectations(args.expect),
                tolerance_percent=args.tolerance,
            )
        )
    except BenchError as error:
        print(error, file=sys.stderr)
        return 2
    print(format_table(records))
    record = bench_record(
        host=args.host, port=args.port, framing=args.framing, unit_id=args.unit, profile_key=key, records=records
    )
    if args.output:
        args.output.write_text(json.dumps(record, indent=2), encoding="utf-8")
        print(f"Bench record written to {args.output}")
    if any(item.errors and not item.raw for item in records):
        return 1
    return 0 if record["all_passed"] in (True, None) else 1
