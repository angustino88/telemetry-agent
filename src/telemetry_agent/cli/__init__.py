"""Command line interface: ``telemetry-agent <command>``. One module per command group."""

from telemetry_agent.cli.main import build_parser, main

__all__ = ["build_parser", "main"]
