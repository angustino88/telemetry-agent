import asyncio
import json

from conftest import EXAMPLES
from fakes import FakeModbusDevice, float_words

from labmango_telemetry.adapters import ModbusTcpAdapter
from labmango_telemetry.config import parse_gateway_config
from labmango_telemetry.netcheck import mac_conflict, normalize_mac


def config_for(port: int, **settings):
    document = json.loads((EXAMPLES / "gateway-config.json").read_text())["data"]
    source = document["sources"][0]
    source["settings"].update(network_host="127.0.0.1", port=port, request_timeout_ms=300, **settings)
    document["sources"] = [source]
    return parse_gateway_config(document)


def poll(device: FakeModbusDevice, **settings):
    async def scenario():
        port = await device.start()
        config = config_for(port, **settings)
        adapter = ModbusTcpAdapter(verify_mac=False)
        try:
            return await adapter.poll(config.sources[0], config)
        finally:
            await adapter.close()
            await device.stop()

    return asyncio.run(scenario())


def as_dict(result):
    return {r.channel_id: (r.status, r.value) for r in result.readings}


def test_reads_meter_and_probe_through_converter():
    device = FakeModbusDevice({1: dict(enumerate(float_words(1830.5))), 2: {0: 241, 1: 552}})
    result = poll(device)
    assert as_dict(result) == {101: ("ok", "1830.5"), 102: ("ok", "24.1"), 103: ("ok", "55.2")}
    assert result.error is None
    assert all(r.profile_version for r in result.readings)


def test_rtu_over_tcp_framing():
    device = FakeModbusDevice({1: dict(enumerate(float_words(5.0))), 2: {0: 0xFFF6, 1: 1000}}, framing="rtu_over_tcp")
    result = poll(device, framing="rtu_over_tcp")
    assert as_dict(result) == {101: ("ok", "5"), 102: ("ok", "-1"), 103: ("ok", "100")}


def test_dead_field_device_reports_no_response_only_for_its_channels():
    device = FakeModbusDevice({1: dict(enumerate(float_words(10.0)))}, silent_units={2})
    result = poll(device)
    assert as_dict(result) == {101: ("ok", "10"), 102: ("no_response", None), 103: ("no_response", None)}
    assert result.error


def test_device_exception_is_error():
    device = FakeModbusDevice({2: {0: 1, 1: 1}}, exception_units={1: 0x02})
    assert as_dict(poll(device))[101] == ("error", None)


def test_unreachable_source_all_no_response():
    async def scenario():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()
        config = config_for(port)
        return await ModbusTcpAdapter(verify_mac=False).poll(config.sources[0], config)

    result = asyncio.run(scenario())
    assert {r.status for r in result.readings} == {"no_response"}


def test_misconfigured_channel_is_error_not_skipped():
    async def scenario():
        device = FakeModbusDevice({2: {0: 1, 1: 1}})
        port = await device.start()
        document = config_for(port).raw
        document["sources"][0]["channels"][0]["profile"] = "missing@1"
        config = parse_gateway_config(document)
        try:
            return await ModbusTcpAdapter(verify_mac=False).poll(config.sources[0], config)
        finally:
            await device.stop()

    assert as_dict(asyncio.run(scenario()))[101] == ("error", None)


def test_identical_register_reads_are_made_once():
    async def scenario():
        device = FakeModbusDevice({2: {0: 1}})
        port = await device.start()
        document = config_for(port).raw
        document["profiles"]["es35_sw@1"]["read_map"]["humidity_percent"]["register"] = 0
        config = parse_gateway_config(document)
        try:
            await ModbusTcpAdapter(verify_mac=False).poll(config.sources[0], config)
        finally:
            await device.stop()
        return device.requests

    # unit 1 (meter) once; unit 2 register 0 once for both temperature and humidity
    assert asyncio.run(scenario()) == 2


def test_mac_conflict(tmp_path):
    table = tmp_path / "arp"
    table.write_text(
        "IP address       HW type     Flags       HW address            Mask     Device\n"
        "192.168.50.21    0x1         0x2         a4:cf:12:9b:00:21     *        eth0\n"
        "192.168.50.22    0x1         0x2         de:ad:be:ef:00:01     *        eth0\n"
    )
    assert normalize_mac("A4-CF-12-9B-00-21") == "a4:cf:12:9b:00:21"
    assert mac_conflict("A4:CF:12:9B:00:21", "192.168.50.21", table) is None
    assert mac_conflict("A4:CF:12:9B:00:35", "192.168.50.22", table) == "de:ad:be:ef:00:01"
    assert mac_conflict("A4:CF:12:9B:00:35", "192.168.50.99", table) is None
    assert mac_conflict("serial-123", "192.168.50.22", table) is None
