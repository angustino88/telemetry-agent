"""Helpers shared by command modules."""

from __future__ import annotations

import argparse
import json
import time
from typing import TYPE_CHECKING

from telemetry_agent.backend.client import BackendClient
from telemetry_agent.backend.identity import IDENTITY_FILE, Identity
from telemetry_agent.config.settings import Settings

# What `add_subparsers()` returns; each command module registers itself on it. Only subscriptable for type
# checkers (argparse does not support `[...]` at runtime on Python 3.12).
if TYPE_CHECKING:
    Subcommands = argparse._SubParsersAction[argparse.ArgumentParser]
else:
    Subcommands = argparse._SubParsersAction


def require_identity(settings: Settings) -> Identity:
    identity = Identity.load(settings.state_dir)
    if identity is None:
        raise SystemExit(f"Not enrolled: no {IDENTITY_FILE} in {settings.state_dir}. Run 'telemetry-agent enroll'.")
    return identity


def backend_client(settings: Settings, identity: Identity) -> BackendClient:
    return BackendClient(
        identity.base_url, identity=identity, timeout=settings.http_timeout_s, ca_bundle=settings.ca_bundle
    )


def print_json(payload: object) -> None:
    print(json.dumps(payload, indent=2))


def ago(timestamp: object) -> str:
    if not isinstance(timestamp, int | float):
        return "never"
    return f"{max(0, int(time.time() - timestamp))}s ago"
