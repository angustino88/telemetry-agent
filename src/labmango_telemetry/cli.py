"""Command line: ``labmango-telemetry <command>``.

labmango-telemetry enroll --url <server-url> --agent-uid <uuid> [--grant <grant>] [--unattended]
labmango-telemetry run
labmango-telemetry status [--json]
labmango-telemetry check
labmango-telemetry config show
labmango-telemetry poll [--source <device_uid>] [--config <file>]
labmango-telemetry service install [--start] | start | stop | uninstall
labmango-telemetry unenroll [--yes]
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import socket
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from . import __version__
from .adapters import UnsupportedSourceAdapter, create_adapters
from .config import ConfigError, GatewayConfig, load_config_cache, load_config_file
from .config_sync import ConfigSync
from .enrollment import EXIT_CONFLICT, EXIT_UNREACHABLE, enroll
from .http import BackendClient, TransportError
from .identity import IDENTITY_FILE, Identity
from .service import HEARTBEAT_PATH, STATUS_FILE, BackendMismatch, Service, check_backend
from .settings import Settings, SettingsError, load_settings

GRANT_ENV = "LABMANGO_AGENT_GRANT"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="labmango-telemetry", description="Lab Mango telemetry gateway collector.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--settings", type=Path, help="TOML settings file (default /etc/labmango-telemetry/agent.toml)")
    parser.add_argument(
        "--state-dir", type=Path, help="identity, outbox and caches (default /var/lib/labmango-telemetry)"
    )
    parser.add_argument("--log-level", help="DEBUG, INFO, WARNING, ERROR")
    commands = parser.add_subparsers(dest="command", required=True)

    enroll_parser = commands.add_parser("enroll", help="enroll this gateway with a one-time grant")
    enroll_parser.add_argument("--url", required=True, help="Lab Mango server URL from the setup dialog")
    enroll_parser.add_argument("--agent-uid", required=True, help="pending agent created by the operator")
    enroll_parser.add_argument("--grant", help=f"one-time grant (eg_...); also ${GRANT_ENV}; else prompted")
    enroll_parser.add_argument("--unattended", action="store_true", help="fail instead of prompting")

    commands.add_parser("run", help="run the collector in the foreground (used by the service)")
    status = commands.add_parser("status", help="show the service's last known state")
    status.add_argument("--json", action="store_true")
    commands.add_parser("check", help="check backend identity, clock and a signed heartbeat")

    config = commands.add_parser("config", help="gateway configuration")
    config_commands = config.add_subparsers(dest="config_action", required=True)
    config_commands.add_parser("show", help="fetch and print the effective gateway config")

    poll = commands.add_parser("poll", help="poll sources once and print readings (nothing is sent)")
    poll.add_argument("--source", help="only this device_uid")
    poll.add_argument("--config", type=Path, help="gateway config JSON (default: cached config)")

    service = commands.add_parser("service", help="manage the systemd service")
    service_commands = service.add_subparsers(dest="service_action", required=True)
    install = service_commands.add_parser("install")
    install.add_argument("--start", action="store_true")
    for action in ("start", "stop", "uninstall"):
        service_commands.add_parser(action)

    bench = commands.add_parser("bench", help="bench-test a draft device profile against one field device")
    bench.add_argument("--host", required=True, help="converter or device IP")
    bench.add_argument("--port", type=int, default=502)
    bench.add_argument("--framing", choices=("mbap", "rtu_over_tcp"), default="mbap")
    bench.add_argument("--unit", type=int, required=True, help="unit ID (RS485 address) of the field device")
    bench.add_argument("--profile", type=Path, required=True, help="draft profile JSON (Lab Mango body or read map)")
    bench.add_argument("--samples", type=int, default=3)
    bench.add_argument("--interval", type=float, default=1.0, help="seconds between samples")
    bench.add_argument("--timeout", type=float, default=1.0)
    bench.add_argument("--expect", action="append", default=[], help="reference value, e.g. temperature_c=24.1")
    bench.add_argument("--tolerance", type=float, default=2.0, help="allowed deviation in percent (default 2)")
    bench.add_argument("--output", type=Path, help="write the JSON bench record here")

    discover = commands.add_parser("discover", help="find Modbus devices (prints; --report sends to Lab Mango)")
    discover_commands = discover.add_subparsers(dest="discover_action", required=True)
    network = discover_commands.add_parser("network", help="scan a subnet for hosts with the Modbus port open")
    network.add_argument("cidr", help="e.g. 192.168.50.0/24")
    network.add_argument("--port", type=int, default=502)
    network.add_argument("--timeout", type=float, default=0.5, help="seconds per connect attempt")
    network.add_argument("--report", action="store_true", help="report devices with a MAC as discovered")
    units = discover_commands.add_parser("units", help="find which unit IDs answer behind one converter")
    units.add_argument("--host", required=True)
    units.add_argument("--port", type=int, default=502)
    units.add_argument("--framing", choices=("mbap", "rtu_over_tcp"), default="mbap")
    units.add_argument("--units", default="1-32", help="IDs to try, e.g. 1-32,100 (default 1-32)")
    units.add_argument("--register", type=int, default=0, help="register to read (any reply counts)")
    units.add_argument("--function", type=int, choices=(3, 4), default=3)
    units.add_argument("--timeout", type=float, default=0.3, help="seconds per unit ID")

    unenroll = commands.add_parser("unenroll", help="delete the local identity and queued data")
    unenroll.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    return parser


def _settings(args: argparse.Namespace) -> Settings:
    return load_settings(args.settings, overrides={"state_dir": args.state_dir, "log_level": args.log_level})


def _identity_or_exit(settings: Settings) -> Identity:
    identity = Identity.load(settings.state_dir)
    if identity is None:
        raise SystemExit(f"Not enrolled: no {IDENTITY_FILE} in {settings.state_dir}. Run 'labmango-telemetry enroll'.")
    return identity


def _read_grant(args: argparse.Namespace) -> str | None:
    if args.grant:
        return args.grant.strip()
    if os.environ.get(GRANT_ENV):
        return os.environ[GRANT_ENV].strip()
    if args.unattended or not sys.stdin.isatty():
        return None
    return getpass.getpass("Enrollment grant: ").strip() or None


def cmd_enroll(args: argparse.Namespace, settings: Settings) -> int:
    grant = _read_grant(args)
    if not grant:
        print(f"No grant given (use --grant, ${GRANT_ENV} or an interactive terminal).", file=sys.stderr)
        return 2
    outcome = enroll(
        url=args.url,
        agent_uid=args.agent_uid,
        grant=grant,
        state_dir=settings.state_dir,
        fingerprint=socket.gethostname(),
        timeout=settings.http_timeout_s,
        ca_bundle=settings.ca_bundle,
    )
    del grant
    print(outcome.message, file=sys.stdout if outcome.code == 0 else sys.stderr)
    return outcome.code


def cmd_run(settings: Settings) -> int:
    identity = _identity_or_exit(settings)
    try:
        asyncio.run(Service(settings, identity).run())
    except BackendMismatch as error:
        logging.getLogger(__name__).error("%s", error)
        return EXIT_CONFLICT
    return 0


def _ago(timestamp: object) -> str:
    if not isinstance(timestamp, int | float):
        return "never"
    seconds = max(0, int(time.time() - timestamp))
    return f"{seconds}s ago"


def cmd_status(args: argparse.Namespace, settings: Settings) -> int:
    identity = Identity.load(settings.state_dir)
    try:
        status = json.loads((settings.state_dir / STATUS_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        status = {}
    heartbeat = status.get("heartbeat") or {}
    healthy = bool(heartbeat.get("ok")) and time.time() - float(status.get("updated_at") or 0) < 120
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
        f"Service       {'running' if healthy else 'not running or unhealthy'}"
        f" (status {_ago(status.get('updated_at'))})"
    )
    print(
        f"Heartbeat     {'ok' if heartbeat.get('ok') else 'FAILED'} {_ago(heartbeat.get('at'))}"
        f" {heartbeat.get('status') or heartbeat.get('error') or ''}".rstrip()
    )
    print(
        f"Config        version {config.get('version')} from {config.get('origin')}: "
        f"{config.get('sources', 0)} sources, {config.get('channels', 0)} channels"
        + (f" ({config['last_error']})" if config.get("last_error") else "")
    )
    print(
        f"Upload        last success {_ago(upload.get('last_success_at'))}, {upload.get('queued', 0)} queued"
        + (f" ({upload['last_error']})" if upload.get("last_error") else "")
    )
    counters = upload.get("counters") or {}
    if counters:
        print("Counters      " + ", ".join(f"{name}={value}" for name, value in counters.items()))
    for uid, health in sorted((status.get("sources") or {}).items()):
        line = f"Source {uid:<20} ok={health.get('ok_channels')} failed={health.get('failed_channels')}"
        line += f" polled {_ago(health.get('last_poll_at'))}"
        if health.get("last_error"):
            line += f" ({health['last_error']})"
        print(line)
    return 0 if healthy else 1


def cmd_check(settings: Settings) -> int:
    identity = _identity_or_exit(settings)
    client = BackendClient(
        identity.base_url, identity=identity, timeout=settings.http_timeout_s, ca_bundle=settings.ca_bundle
    )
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


def _print_json(payload: object) -> None:
    print(json.dumps(payload, indent=2, sort_keys=False))


def cmd_config_show(settings: Settings) -> int:
    identity = Identity.load(settings.state_dir)
    client = None
    if identity is not None and settings.config_source != "file":
        client = BackendClient(
            identity.base_url, identity=identity, timeout=settings.http_timeout_s, ca_bundle=settings.ca_bundle
        )
    sync = ConfigSync(settings, client)
    asyncio.run(sync.refresh())
    if sync.current is None:
        cached = load_config_cache(settings.state_dir)
        if cached is None:
            print(sync.last_error or "No gateway config available.", file=sys.stderr)
            return 1
        sync.current, sync.origin = cached
    print(f"# config version {sync.current.config_version} from {sync.origin}", file=sys.stderr)
    _print_json({"data": sync.current.raw})
    return 0


async def _poll_once(config: GatewayConfig, settings: Settings, only: str | None) -> list[dict]:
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


def cmd_poll(args: argparse.Namespace, settings: Settings) -> int:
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
    results = asyncio.run(_poll_once(config, settings, args.source))
    _print_json(results)
    if args.source and not results:
        print(f"No source {args.source!r} in config version {config.config_version}.", file=sys.stderr)
        return 1
    return 0


def cmd_service(args: argparse.Namespace) -> int:
    from .systemd import ServiceError, control, install

    try:
        if args.service_action == "install":
            print(f"Installed {install(start=args.start)}")
        else:
            control(args.service_action)
    except (ServiceError, PermissionError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    from .bench import BenchError, bench_record, format_table, load_draft, parse_expectations, run_bench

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


def cmd_discover(args: argparse.Namespace, settings: Settings) -> int:
    from .discovery import parse_units, report, report_payload, scan_network, scan_units

    if args.discover_action == "units":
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
        _print_json({"host": scan.host, "port": scan.port, "answered": scan.answered, "silent": scan.silent})
        return 0
    try:
        found = asyncio.run(scan_network(args.cidr, port=args.port, timeout=args.timeout))
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    _print_json([{"address": item.address, "mac": item.mac} for item in found])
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
    identity = _identity_or_exit(settings)
    client = BackendClient(
        identity.base_url, identity=identity, timeout=settings.http_timeout_s, ca_bundle=settings.ca_bundle
    )
    try:
        responses = report(client, devices)
    except TransportError as error:
        print(f"Backend unreachable: {error}", file=sys.stderr)
        return EXIT_UNREACHABLE
    for response in responses:
        if not response.ok:
            print(f"Report answered HTTP {response.status} {response.error_code or ''}".rstrip(), file=sys.stderr)
            return 1
        _print_json(response.data)
    return 0


def cmd_unenroll(args: argparse.Namespace, settings: Settings) -> int:
    identity = Identity.load(settings.state_dir)
    if identity is None:
        print("Not enrolled.")
        return 0
    if not args.yes:
        answer = input(f"Delete the identity of agent {identity.agent_uid} and all queued readings? [y/N] ")
        if answer.strip().lower() not in {"y", "yes"}:
            return 1
    for name in (
        IDENTITY_FILE,
        "outbox.sqlite",
        "outbox.sqlite-wal",
        "outbox.sqlite-shm",
        "config-cache.json",
        STATUS_FILE,
    ):
        (settings.state_dir / name).unlink(missing_ok=True)
    print("Local identity removed. Ask an operator to revoke the agent in Lab Mango.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = _settings(args)
    except SettingsError as error:
        print(f"Settings: {error}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.command == "enroll":
        return cmd_enroll(args, settings)
    if args.command == "run":
        return cmd_run(settings)
    if args.command == "status":
        return cmd_status(args, settings)
    if args.command == "check":
        return cmd_check(settings)
    if args.command == "config":
        return cmd_config_show(settings)
    if args.command == "poll":
        return cmd_poll(args, settings)
    if args.command == "service":
        return cmd_service(args)
    if args.command == "bench":
        return cmd_bench(args)
    if args.command == "discover":
        return cmd_discover(args, settings)
    if args.command == "unenroll":
        return cmd_unenroll(args, settings)
    return 2


if __name__ == "__main__":
    sys.exit(main())
