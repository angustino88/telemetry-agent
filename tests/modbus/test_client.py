import asyncio

import pytest

from telemetry_agent.modbus.client import (
    ModbusConnectionError,
    ModbusExceptionResponse,
    ModbusTcpClient,
    ModbusTimeout,
    crc16,
)
from tests.support.fake_modbus import FakeModbusDevice


def test_crc16_known_vector():
    # 01 03 00 00 00 0A -> CRC C5 CD (sent low byte first)
    assert crc16(bytes.fromhex("01030000000A")) == 0xCDC5


@pytest.mark.parametrize("framing", ["mbap", "rtu_over_tcp"])
def test_read_registers(framing):
    async def scenario():
        device = FakeModbusDevice({1: {10: 0x1234, 11: 0xABCD}}, framing=framing)
        port = await device.start()
        client = ModbusTcpClient("127.0.0.1", port, framing=framing, timeout=1)
        try:
            assert await client.read_registers(1, 3, 10, 2) == [0x1234, 0xABCD]
            assert await client.read_registers(1, 4, 11, 1) == [0xABCD]
        finally:
            await client.close()
            await device.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("framing", ["mbap", "rtu_over_tcp"])
def test_exception_response(framing):
    async def scenario():
        device = FakeModbusDevice({}, framing=framing, exception_units={3: 0x02, 4: 0x0B})
        port = await device.start()
        client = ModbusTcpClient("127.0.0.1", port, framing=framing, timeout=1)
        try:
            with pytest.raises(ModbusExceptionResponse) as raised:
                await client.read_registers(3, 3, 0, 1)
            assert raised.value.exception_code == 2
            assert not raised.value.no_response
            with pytest.raises(ModbusExceptionResponse) as raised:
                await client.read_registers(4, 3, 0, 1)
            assert raised.value.no_response  # gateway target failed to respond
        finally:
            await client.close()
            await device.stop()

    asyncio.run(scenario())


def test_timeout_drops_connection_and_recovers():
    async def scenario():
        device = FakeModbusDevice({1: {0: 7}}, silent_units={2})
        port = await device.start()
        client = ModbusTcpClient("127.0.0.1", port, timeout=0.2)
        try:
            with pytest.raises(ModbusTimeout):
                await client.read_registers(2, 3, 0, 1)
            assert not client.connected
            assert await client.read_registers(1, 3, 0, 1) == [7]
        finally:
            await client.close()
            await device.stop()

    asyncio.run(scenario())


def test_connection_refused():
    async def scenario():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()
        with pytest.raises(ModbusConnectionError):
            await ModbusTcpClient("127.0.0.1", port, timeout=0.5).read_registers(1, 3, 0, 1)

    asyncio.run(scenario())


def test_rejects_unsupported_requests():
    client = ModbusTcpClient("127.0.0.1")
    with pytest.raises(ValueError, match="function codes 3 and 4"):
        asyncio.run(client.read_registers(1, 6, 0, 1))
    with pytest.raises(ValueError, match="out of bounds"):
        asyncio.run(client.read_registers(1, 3, 0, 126))
