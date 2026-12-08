"""Find Modbus devices: converters on the lab network, and the field devices (unit IDs) behind one.

Two scans (proposal §7.1 Discovery, §13.5):

* ``scan_network``: TCP connect to the Modbus port on every address of a subnet; for each that accepts, the
  MAC from the ARP table becomes its ``device_uid``. Only hosts on the gateway's own layer-2 network have one;
  others are listed but cannot be reported (a UID must be stable, and an IP address is not).
* ``scan_units``: ask each unit ID behind one converter for one register. Any reply, including a Modbus
  exception such as "illegal data address", means a device answers at that address; silence or "gateway
  target failed to respond" means none does. On a 9600-baud bus, scan a small range: each silent ID costs a
  full timeout.

Discovery only reports; staff claim devices on the backend. Nothing is polled until they do.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telemetry_agent.backend.client import BackendClient, Response
from telemetry_agent.discovery import arp
from telemetry_agent.discovery.arp import arp_lookup
from telemetry_agent.modbus.client import ModbusError, ModbusExceptionResponse, ModbusTcpClient

log = logging.getLogger(__name__)

DISCOVERIES_PATH = "/agent/telemetry/discoveries"
MAX_REPORT_DEVICES = 200
MAX_SCAN_HOSTS = 4096


@dataclass(frozen=True, slots=True)
class FoundHost:
    host: str
    port: int
    mac: str | None  # "AA:BB:CC:DD:EE:FF" when the ARP table knows it

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass
class UnitScan:
    host: str
    port: int
    answered: dict[int, str] = field(default_factory=dict)  # unit id -> "registers" or "exception 0x02"
    silent: int = 0


def parse_units(text: str) -> list[int]:
    """``"1-32,100"`` → unit IDs; Modbus addresses on a bus are 1-247."""
    units: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        low, _, high = part.partition("-")
        first, last = int(low), int(high or low)
        if not 1 <= first <= last <= 247:
            raise ValueError(f"Unit range {part!r} must be within 1-247.")
        units.update(range(first, last + 1))
    if not units:
        raise ValueError("No unit IDs given.")
    return sorted(units)


async def _port_open(host: str, port: int, timeout: float) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


async def scan_network(
    network: str,
    *,
    port: int = 502,
    timeout: float = 0.5,
    concurrency: int = 64,
    arp_table: Path | None = None,
) -> list[FoundHost]:
    """Hosts in ``network`` (CIDR) that accept TCP on ``port``, with their MAC when known."""
    subnet = ipaddress.ip_network(network, strict=False)
    hosts = [str(address) for address in (subnet.hosts() if subnet.num_addresses > 2 else subnet)]
    if len(hosts) > MAX_SCAN_HOSTS:
        raise ValueError(f"{network} has {len(hosts)} addresses; scan at most {MAX_SCAN_HOSTS} (e.g. a /20).")
    limit = asyncio.Semaphore(concurrency)

    async def probe(host: str) -> FoundHost | None:
        async with limit:
            if not await _port_open(host, port, timeout):
                return None
        mac = arp_lookup(host, arp_table or arp.ARP_TABLE)
        return FoundHost(host, port, mac.upper() if mac else None)

    found = await asyncio.gather(*(probe(host) for host in hosts))
    return [item for item in found if item is not None]


async def scan_units(
    host: str,
    *,
    port: int = 502,
    framing: str = "mbap",
    units: list[int],
    register: int = 0,
    function_code: int = 3,
    timeout: float = 0.3,
) -> UnitScan:
    """Which unit IDs answer behind one converter. One request at a time (half-duplex bus)."""
    result = UnitScan(host, port)
    client = ModbusTcpClient(host, port, framing=framing, timeout=timeout)
    try:
        for unit in units:
            try:
                await client.read_registers(unit, function_code, register, 1)
                result.answered[unit] = "registers"
            except ModbusExceptionResponse as error:
                if error.no_response:
                    result.silent += 1
                else:
                    result.answered[unit] = f"exception {error.exception_code:#04x}"
            except ModbusError:
                result.silent += 1
    finally:
        await client.close()
    return result


def report_payload(found: list[FoundHost]) -> list[dict[str, Any]]:
    """Discovery entries for hosts with a MAC; at most one per MAC."""
    devices: dict[str, dict[str, Any]] = {}
    for item in found:
        if item.mac:
            devices[item.mac] = {"kind": "modbus_tcp", "device_uid": item.mac, "address": item.address}
    return list(devices.values())


def report(client: BackendClient, devices: list[dict[str, Any]]) -> list[Response]:
    """POST the devices in chunks the backend accepts. Blocking; raises TransportError when unreachable."""
    responses = []
    for start in range(0, len(devices), MAX_REPORT_DEVICES):
        chunk = devices[start : start + MAX_REPORT_DEVICES]
        responses.append(client.post_json(DISCOVERIES_PATH, {"devices": chunk}))
    return responses


def split_address(address: str, default_port: int = 502) -> tuple[str, int]:
    """``"192.168.50.21"`` or ``"192.168.50.21:502"`` (IPv6 as ``[::1]:502``) → host and port."""
    text = address.strip()
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        return host, int(rest.removeprefix(":") or default_port)
    if text.count(":") == 1:
        host, _, port = text.partition(":")
        return host, int(port)
    return text, default_port


def count_new(responses: list[Response]) -> int:
    """Devices a discovery report created. Accepts the backend's `results[].status` and the older
    `devices[].is_new` reply."""
    new = 0
    for response in responses:
        data = response.data if response.ok and isinstance(response.data, dict) else {}
        for item in data.get("results") or []:
            new += isinstance(item, dict) and item.get("status") == "discovered"
        for item in data.get("devices") or []:
            new += isinstance(item, dict) and bool(item.get("is_new"))
    return new


def rejected(responses: list[Response]) -> list[str]:
    """`device_uid: codes` for every device the backend rejected."""
    out = []
    for response in responses:
        data = response.data if response.ok and isinstance(response.data, dict) else {}
        for item in data.get("results") or []:
            if isinstance(item, dict) and item.get("status") == "rejected":
                codes = ",".join(
                    str(error.get("code")) for error in item.get("errors") or [] if isinstance(error, dict)
                )
                out.append(f"{item.get('device_uid')}: {codes or 'rejected'}")
    return out
