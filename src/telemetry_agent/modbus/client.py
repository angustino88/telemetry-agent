"""Minimal asyncio Modbus client: read holding (FC 3) and input (FC 4) registers over TCP.

Two framings (Lab Mango ``ModbusSourceSettings.framing``):

* ``mbap``: standard Modbus TCP (MBAP header), e.g. a serial converter in "Modbus TCP gateway" mode.
* ``rtu_over_tcp``: raw RTU frames with CRC over a TCP socket (converter in transparent mode).

Only the two read functions telemetry needs are implemented, so no third-party Modbus library is required.
One request is in flight per connection; callers serialize access (half-duplex RS485 behind a converter).
After a timeout or framing error the connection is dropped, because a late reply would desynchronize it.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct

READ_FUNCTIONS = frozenset({3, 4})
MAX_REGISTERS = 125

# Exception codes that mean "the device behind the gateway did not answer" rather than a device error.
GATEWAY_NO_RESPONSE_CODES = frozenset({0x0A, 0x0B})


class ModbusError(Exception):
    """Base class. ``no_response`` tells the collector which reading status to report."""

    no_response = False


class ModbusTimeout(ModbusError):
    no_response = True


class ModbusConnectionError(ModbusError):
    no_response = True


class ModbusProtocolError(ModbusError):
    """Malformed, mismatched or CRC-failed reply."""


class ModbusExceptionResponse(ModbusError):
    def __init__(self, function_code: int, exception_code: int) -> None:
        super().__init__(f"Modbus exception {exception_code:#04x} for function {function_code}")
        self.function_code = function_code
        self.exception_code = exception_code
        self.no_response = exception_code in GATEWAY_NO_RESPONSE_CODES


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def _check_request(unit_id: int, function_code: int, address: int, count: int) -> None:
    if function_code not in READ_FUNCTIONS:
        raise ValueError("Only function codes 3 and 4 are supported.")
    if not 0 <= unit_id <= 255:
        raise ValueError("Unit id must be 0-255.")
    if not 0 <= address <= 0xFFFF or not 1 <= count <= MAX_REGISTERS or address + count > 0x10000:
        raise ValueError("Register range out of bounds.")


def _registers(payload: bytes, count: int) -> list[int]:
    if len(payload) != 2 * count:
        raise ModbusProtocolError(f"Expected {2 * count} data bytes, got {len(payload)}.")
    return list(struct.unpack(f">{count}H", payload))


class ModbusTcpClient:
    def __init__(self, host: str, port: int = 502, *, framing: str = "mbap", timeout: float = 0.8) -> None:
        if framing not in {"mbap", "rtu_over_tcp"}:
            raise ValueError(f"Unsupported framing {framing!r}.")
        self.host = host
        self.port = port
        self.framing = framing
        self.timeout = timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._transaction = 0
        self._lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> None:
        if self.connected:
            return
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout=self.timeout
            )
        except TimeoutError as error:
            raise ModbusConnectionError(f"Connect to {self.host}:{self.port} timed out.") from error
        except OSError as error:
            raise ModbusConnectionError(f"Connect to {self.host}:{self.port} failed: {error}") from error

    async def close(self) -> None:
        writer, self._reader, self._writer = self._writer, None, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def read_registers(self, unit_id: int, function_code: int, address: int, count: int) -> list[int]:
        _check_request(unit_id, function_code, address, count)
        async with self._lock:
            await self.connect()
            try:
                return await asyncio.wait_for(self._exchange(unit_id, function_code, address, count), self.timeout)
            except TimeoutError as error:
                await self.close()
                raise ModbusTimeout(f"No reply from unit {unit_id} at {self.host}:{self.port}.") from error
            except (asyncio.IncompleteReadError, ConnectionError, OSError) as error:
                await self.close()
                raise ModbusConnectionError(f"Connection to {self.host}:{self.port} lost: {error}") from error
            except ModbusProtocolError:
                await self.close()
                raise

    async def _exchange(self, unit_id: int, function_code: int, address: int, count: int) -> list[int]:
        pdu = struct.pack(">BHH", function_code, address, count)
        if self.framing == "mbap":
            return await self._exchange_mbap(unit_id, function_code, pdu, count)
        return await self._exchange_rtu(unit_id, function_code, pdu, count)

    async def _exchange_mbap(self, unit_id: int, function_code: int, pdu: bytes, count: int) -> list[int]:
        assert self._reader is not None
        assert self._writer is not None
        self._transaction = (self._transaction + 1) & 0xFFFF
        transaction = self._transaction
        self._writer.write(struct.pack(">HHHB", transaction, 0, len(pdu) + 1, unit_id) + pdu)
        await self._writer.drain()
        while True:
            header = await self._reader.readexactly(7)
            rx_transaction, protocol, length, rx_unit = struct.unpack(">HHHB", header)
            if protocol != 0 or not 2 <= length <= 254:
                raise ModbusProtocolError("Invalid MBAP header.")
            body = await self._reader.readexactly(length - 1)
            if rx_transaction != transaction:
                continue  # a late reply to an earlier request; skip it
            if rx_unit != unit_id:
                raise ModbusProtocolError("Reply from an unexpected unit id.")
            return self._parse_pdu(body, function_code, count)

    async def _exchange_rtu(self, unit_id: int, function_code: int, pdu: bytes, count: int) -> list[int]:
        assert self._reader is not None
        assert self._writer is not None
        frame = bytes([unit_id]) + pdu
        self._writer.write(frame + struct.pack("<H", crc16(frame)))
        await self._writer.drain()
        head = await self._reader.readexactly(3)
        rx_unit, rx_function, third = head
        if rx_function & 0x80:
            rest = await self._reader.readexactly(2)
        else:
            rest = await self._reader.readexactly(third + 2)
        frame = head + rest
        if struct.unpack("<H", frame[-2:])[0] != crc16(frame[:-2]):
            raise ModbusProtocolError("CRC mismatch.")
        if rx_unit != unit_id:
            raise ModbusProtocolError("Reply from an unexpected unit id.")
        return self._parse_pdu(frame[1:-2], function_code, count)

    @staticmethod
    def _parse_pdu(pdu: bytes, function_code: int, count: int) -> list[int]:
        if not pdu:
            raise ModbusProtocolError("Empty reply.")
        if pdu[0] == function_code | 0x80:
            if len(pdu) < 2:
                raise ModbusProtocolError("Truncated exception reply.")
            raise ModbusExceptionResponse(function_code, pdu[1])
        if pdu[0] != function_code:
            raise ModbusProtocolError("Reply for an unexpected function code.")
        if len(pdu) < 2 or pdu[1] != len(pdu) - 2:
            raise ModbusProtocolError("Byte count does not match the reply length.")
        return _registers(pdu[2:], count)
