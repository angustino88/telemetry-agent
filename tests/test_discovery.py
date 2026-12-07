import asyncio
import json

import pytest
from fakes import FakeBackend, FakeModbusDevice

from labmango_telemetry import netcheck
from labmango_telemetry.cli import main
from labmango_telemetry.discovery import FoundHost, parse_units, report_payload, scan_network, scan_units


def test_parse_units():
    assert parse_units("1-3, 10") == [1, 2, 3, 10]
    for bad in ("0-3", "1-248", "5-2", ""):
        with pytest.raises(ValueError):
            parse_units(bad)


def test_scan_units_finds_answering_devices():
    async def scenario():
        device = FakeModbusDevice({1: {0: 1}, 2: {0: 2}}, silent_units={3}, exception_units={4: 0x02, 5: 0x0B})
        port = await device.start()
        try:
            return await scan_units("127.0.0.1", port=port, units=[1, 2, 3, 4, 5], timeout=0.2)
        finally:
            await device.stop()

    scan = asyncio.run(scenario())
    # 3 never answers; 5's converter reports "target failed to respond"; 4 exists but lacks register 0.
    assert scan.answered == {1: "registers", 2: "registers", 4: "exception 0x02"}
    assert scan.silent == 2


def test_scan_network_finds_open_port_and_mac(tmp_path):
    table = tmp_path / "arp"
    table.write_text("IP address HW type Flags HW address Mask Device\n127.0.0.1 0x1 0x2 a4:cf:12:9b:00:21 * lo\n")

    async def scenario():
        device = FakeModbusDevice({})
        port = await device.start()
        try:
            found = await scan_network("127.0.0.1/32", port=port, arp_table=table)
            closed = await scan_network("127.0.0.1/32", port=1, arp_table=table)
            return port, found, closed
        finally:
            await device.stop()

    port, found, closed = asyncio.run(scenario())
    assert found == [FoundHost("127.0.0.1", port, "A4:CF:12:9B:00:21")] and closed == []
    with pytest.raises(ValueError):
        asyncio.run(scan_network("10.0.0.0/8"))


def test_report_payload_needs_a_mac_and_deduplicates():
    found = [
        FoundHost("192.168.50.21", 502, "A4:CF:12:9B:00:21"),
        FoundHost("192.168.50.22", 502, None),
        FoundHost("192.168.50.23", 502, "A4:CF:12:9B:00:21"),
    ]
    assert report_payload(found) == [
        {"kind": "modbus_tcp", "device_uid": "A4:CF:12:9B:00:21", "address": "192.168.50.23:502"}
    ]


def test_cli_discover_network_reports_to_backend(tmp_path, monkeypatch, capsys):
    table = tmp_path / "arp"
    table.write_text("IP address HW type Flags HW address Mask Device\n127.0.0.1 0x1 0x2 a4:cf:12:9b:00:77 * lo\n")
    monkeypatch.setattr(netcheck, "ARP_TABLE", table)
    backend = FakeBackend()
    url = backend.start()
    holder = {}

    async def serve():
        device = FakeModbusDevice({})
        holder["port"] = await device.start()
        holder["event"] = asyncio.Event()
        await holder["event"].wait()
        await device.stop()

    import threading

    loop = asyncio.new_event_loop()
    threading.Thread(target=lambda: loop.run_until_complete(serve()), daemon=True).start()
    while "event" not in holder:
        pass
    try:
        state = str(tmp_path / "state")
        assert (
            main(
                [
                    "--state-dir",
                    state,
                    "enroll",
                    "--url",
                    url,
                    "--agent-uid",
                    backend.agent_uid,
                    "--grant",
                    backend.grant,
                    "--unattended",
                ]
            )
            == 0
        )
        capsys.readouterr()
        code = main(
            ["--state-dir", state, "discover", "network", "127.0.0.1/32", "--port", str(holder["port"]), "--report"]
        )
        assert code == 0
        assert backend.discovered["A4:CF:12:9B:00:77"]["address"] == f"127.0.0.1:{holder['port']}"
        assert '"status": "discovered"' in capsys.readouterr().out
    finally:
        loop.call_soon_threadsafe(holder["event"].set)
        backend.stop()


def test_cli_discover_units(capsys):
    holder = {}

    async def serve():
        device = FakeModbusDevice({7: {0: 1}})
        holder["port"] = await device.start()
        holder["event"] = asyncio.Event()
        await holder["event"].wait()
        await device.stop()

    import threading

    loop = asyncio.new_event_loop()
    threading.Thread(target=lambda: loop.run_until_complete(serve()), daemon=True).start()
    while "event" not in holder:
        pass
    try:
        # Unanswered units in the fake return zeros, so every ID "answers"; restrict to one ID.
        assert main(["discover", "units", "--host", "127.0.0.1", "--port", str(holder["port"]), "--units", "7"]) == 0
        assert json.loads(capsys.readouterr().out)["answered"] == {"7": "registers"}
    finally:
        loop.call_soon_threadsafe(holder["event"].set)


def test_split_address_and_reply_counting():
    from labmango_telemetry.discovery import count_new, rejected, split_address
    from labmango_telemetry.http import Response

    assert split_address("192.168.50.21") == ("192.168.50.21", 502)
    assert split_address("192.168.50.21:1502") == ("192.168.50.21", 1502)
    assert split_address("[fe80::1]:502") == ("fe80::1", 502)
    reply = {
        "data": {
            "results": [
                {"device_uid": "A", "status": "discovered", "errors": []},
                {"device_uid": "B", "status": "known", "errors": []},
                {"device_uid": "C", "status": "rejected", "errors": [{"code": "probe_too_large"}]},
            ]
        }
    }
    responses = [Response(200, json.dumps(reply).encode())]
    assert count_new(responses) == 1
    assert rejected(responses) == ["C: probe_too_large"]
    older = Response(200, b'{"data": {"devices": [{"device_uid": "A", "is_new": true}]}}')
    assert count_new([older]) == 1
