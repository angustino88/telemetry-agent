"""Source identity check: a source's MAC ``device_uid`` against the kernel ARP table (Linux).

Modbus TCP has no authentication, so a changed DHCP lease could silently point an IP at another device.
When the gateway and source share a layer-2 network, the ARP entry for the IP must carry the registered MAC.
No entry (routed network, other OS) means "cannot verify", not a conflict.
"""

from __future__ import annotations

import re
from pathlib import Path

ARP_TABLE = Path("/proc/net/arp")
_MAC = re.compile(r"^[0-9a-f]{2}([:-]?)[0-9a-f]{2}(\1[0-9a-f]{2}){4}$", re.IGNORECASE)


def normalize_mac(value: str) -> str | None:
    text = value.strip()
    if not _MAC.match(text):
        return None
    digits = re.sub(r"[^0-9a-fA-F]", "", text).lower()
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def arp_lookup(ip: str, table: Path = ARP_TABLE) -> str | None:
    try:
        lines = table.read_text(encoding="ascii").splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) >= 4 and parts[0] == ip:
            mac = normalize_mac(parts[3])
            if mac and mac != "00:00:00:00:00:00":
                return mac
    return None


def mac_conflict(device_uid: str, ip: str, table: Path = ARP_TABLE) -> str | None:
    """The MAC seen at ``ip`` when it differs from ``device_uid``; None when it matches or is unknown."""
    expected = normalize_mac(device_uid)
    if expected is None:
        return None
    seen = arp_lookup(ip, table)
    return seen if seen is not None and seen != expected else None
