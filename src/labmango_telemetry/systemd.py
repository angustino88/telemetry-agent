"""Install the collector as a systemd service (Linux)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

UNIT_NAME = "labmango-telemetry.service"
UNIT_PATH = Path("/etc/systemd/system") / UNIT_NAME

UNIT_TEMPLATE = """\
[Unit]
Description=Lab Mango telemetry gateway collector
Documentation=https://github.com/angustino88/telemetry-agent
Wants=network-online.target time-sync.target
After=network-online.target time-sync.target

[Service]
Type=simple
ExecStart={exec_start} run
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1
DynamicUser=yes
StateDirectory=labmango-telemetry
StateDirectoryMode=0700
ConfigurationDirectory=labmango-telemetry
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallArchitectures=native

[Install]
WantedBy=multi-user.target
"""


class ServiceError(RuntimeError):
    pass


def executable() -> str:
    found = shutil.which("labmango-telemetry")
    if found:
        return str(Path(found).resolve())
    return f"{Path(sys.executable).resolve()} -m labmango_telemetry"


def render_unit(exec_start: str | None = None) -> str:
    return UNIT_TEMPLATE.format(exec_start=exec_start or executable())


def _systemctl(*args: str) -> None:
    if shutil.which("systemctl") is None:
        raise ServiceError("systemctl not found; this command supports systemd on Linux only.")
    result = subprocess.run(["systemctl", *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise ServiceError(f"systemctl {' '.join(args)} failed: {result.stderr.strip()}")


def install(*, start: bool) -> str:
    UNIT_PATH.write_text(render_unit(), encoding="utf-8")
    _systemctl("daemon-reload")
    _systemctl("enable", UNIT_NAME)
    if start:
        _systemctl("restart", UNIT_NAME)
    return str(UNIT_PATH)


def control(action: str) -> None:
    if action == "uninstall":
        _systemctl("disable", "--now", UNIT_NAME)
        UNIT_PATH.unlink(missing_ok=True)
        _systemctl("daemon-reload")
        return
    _systemctl(action, UNIT_NAME)
