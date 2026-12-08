"""A fake Modbus device (MBAP or RTU-over-TCP), and a way to serve it from a background thread."""

from __future__ import annotations

import asyncio
import struct
import threading
from dataclasses import dataclass, field

from telemetry_agent.modbus.client import crc16


@dataclass
class FakeModbusDevice:
    """Serves FC 3/4 from per-unit register maps over MBAP or RTU-over-TCP."""

    registers: dict[int, dict[int, int]]  # unit_id -> {address: value}
    framing: str = "mbap"
    silent_units: set[int] = field(default_factory=set)  # never answer (dead field device)
    exception_units: dict[int, int] = field(default_factory=dict)  # unit -> exception code
    # unit -> highest register count accepted in one request (simulates devices refusing merged reads)
    max_count: dict[int, int] = field(default_factory=dict)
    requests: int = 0
    request_log: list[tuple[int, int, int, int]] = field(default_factory=list)  # (unit, function, address, count)
    _writers: set = field(default_factory=set)

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.server.close()
        for writer in list(self._writers):
            writer.close()  # wait_closed() waits for open connections (Python 3.12+)
        await asyncio.wait_for(self.server.wait_closed(), timeout=5)

    def _answer(self, unit: int, function: int, address: int, count: int) -> bytes | None:
        self.requests += 1
        self.request_log.append((unit, function, address, count))
        if unit in self.silent_units:
            return None
        if unit in self.exception_units:
            return bytes([function | 0x80, self.exception_units[unit]])
        if count > self.max_count.get(unit, 125):
            return bytes([function | 0x80, 0x02])  # illegal data address
        table = self.registers.get(unit, {})
        values = [table.get(address + offset, 0) for offset in range(count)]
        return bytes([function, 2 * count]) + struct.pack(f">{count}H", *values)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            while True:
                if self.framing == "mbap":
                    header = await reader.readexactly(7)
                    transaction, _, length, unit = struct.unpack(">HHHB", header)
                    pdu = await reader.readexactly(length - 1)
                    function, address, count = struct.unpack(">BHH", pdu)
                    answer = self._answer(unit, function, address, count)
                    if answer is not None:
                        writer.write(struct.pack(">HHHB", transaction, 0, len(answer) + 1, unit) + answer)
                else:
                    frame = await reader.readexactly(8)
                    assert struct.unpack("<H", frame[-2:])[0] == crc16(frame[:-2])
                    unit, function, address, count = struct.unpack(">BBHH", frame[:6])
                    answer = self._answer(unit, function, address, count)
                    if answer is not None:
                        out = bytes([unit]) + answer
                        writer.write(out + struct.pack("<H", crc16(out)))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()


def float_words(value: float) -> tuple[int, int]:
    """The two big-endian registers of a float32."""
    return struct.unpack(">HH", struct.pack(">f", value))


class BackgroundDevice:
    """Serves a fake device on its own event loop in a daemon thread, for code under test that runs its own loop."""

    def __init__(self, device: FakeModbusDevice) -> None:
        self.device = device
        self.port = 0
        self._ready = threading.Event()
        self._loop = asyncio.new_event_loop()
        self._stopped: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> BackgroundDevice:
        self._thread.start()
        if not self._ready.wait(timeout=5):
            raise RuntimeError("Fake Modbus device did not start.")
        return self

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._serve())

    async def _serve(self) -> None:
        self._stopped = asyncio.Event()
        self.port = await self.device.start()
        self._ready.set()
        await self._stopped.wait()
        await self.device.stop()

    def stop(self) -> None:
        if self._stopped is not None:
            self._loop.call_soon_threadsafe(self._stopped.set)
        self._thread.join(timeout=5)
