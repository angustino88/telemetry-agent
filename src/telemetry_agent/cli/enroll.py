"""``enroll`` and ``unenroll``: the gateway's identity with the backend."""

from __future__ import annotations

import argparse
import getpass
import os
import socket
import sys

from telemetry_agent.backend.enrollment import enroll
from telemetry_agent.backend.identity import IDENTITY_FILE, Identity
from telemetry_agent.cli._common import Subcommands
from telemetry_agent.config.gateway import CONFIG_CACHE_FILE
from telemetry_agent.config.settings import Settings
from telemetry_agent.pipeline.outbox import OUTBOX_FILE
from telemetry_agent.runtime.service import STATUS_FILE

GRANT_ENV = "TELEMETRY_AGENT_GRANT"


def register(commands: Subcommands) -> None:
    parser = commands.add_parser("enroll", help="enroll this gateway with a one-time grant")
    parser.add_argument("--url", required=True, help="backend server URL from the setup dialog")
    parser.add_argument("--agent-uid", required=True, help="pending agent created by the operator")
    parser.add_argument("--grant", help=f"one-time grant (eg_...); also ${GRANT_ENV}; else prompted")
    parser.add_argument("--unattended", action="store_true", help="fail instead of prompting")
    parser.set_defaults(handler=run_enroll)

    parser = commands.add_parser("unenroll", help="delete the local identity and queued data")
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    parser.set_defaults(handler=run_unenroll)


def _read_grant(args: argparse.Namespace) -> str | None:
    if args.grant:
        return str(args.grant).strip()
    if os.environ.get(GRANT_ENV):
        return os.environ[GRANT_ENV].strip()
    if args.unattended or not sys.stdin.isatty():
        return None
    return getpass.getpass("Enrollment grant: ").strip() or None


def run_enroll(args: argparse.Namespace, settings: Settings) -> int:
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


def run_unenroll(args: argparse.Namespace, settings: Settings) -> int:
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
        OUTBOX_FILE,
        f"{OUTBOX_FILE}-wal",
        f"{OUTBOX_FILE}-shm",
        CONFIG_CACHE_FILE,
        STATUS_FILE,
    ):
        (settings.state_dir / name).unlink(missing_ok=True)
    print("Local identity removed. Ask an operator to revoke the agent on the backend.")
    return 0
