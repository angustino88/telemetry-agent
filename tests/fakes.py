"""Test doubles: a fake Lab Mango backend (verifies signatures like the server) and a fake Modbus device."""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_der_public_key

from labmango_telemetry.identity import b64url_decode, enrollment_message, request_message
from labmango_telemetry.modbus import crc16

# Fake backend ---------------------------------------------------------------------------------------------


@dataclass
class FakeBackend:
    backend_id: str = "dept_test"
    agent_uid: str = "6f1c2d4e-1111-4222-8333-944455556666"
    grant: str = "eg_test-grant"
    config: dict[str, Any] | None = None
    serve_config: bool = True
    ingest_status: list[int] = field(default_factory=list)  # scripted statuses before 200
    config_version: int = 1
    public_key: Ed25519PublicKey | None = None
    seen_nonces: set[str] = field(default_factory=set)
    requests: list[tuple[str, str, int]] = field(default_factory=list)
    operations: list[dict[str, Any]] = field(default_factory=list)
    heartbeats: int = 0
    discovered: dict[str, dict[str, Any]] = field(default_factory=dict)

    def start(self) -> str:
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return None

            def _reply(self, status: int, payload: Any = None, headers: dict[str, str] | None = None) -> None:
                body = b"" if payload is None else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)
                backend.requests.append((self.command, self.path, status))

            def _body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def _verify(self, body: bytes) -> bool:
                if backend.public_key is None:
                    return False
                try:
                    timestamp = self.headers["X-Agent-Timestamp"]
                    nonce = self.headers["X-Agent-Nonce"]
                    message = request_message(
                        backend_id=backend.backend_id,
                        agent_uid=self.headers["X-Agent-Id"],
                        method=self.command,
                        path=self.path.split("?")[0],
                        timestamp=timestamp,
                        nonce=nonce,
                        body=body,
                    )
                    backend.public_key.verify(b64url_decode(self.headers["X-Agent-Signature"]), message)
                except (KeyError, InvalidSignature, ValueError):
                    return False
                if abs(time.time() - int(timestamp)) > 300 or nonce in backend.seen_nonces:
                    return False
                backend.seen_nonces.add(nonce)
                return self.headers["X-Agent-Id"] == backend.agent_uid

            def do_GET(self):
                if self.path == "/agent/info":
                    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    return self._reply(
                        200,
                        {
                            "data": {
                                "backend_key": backend.backend_id,
                                "server_time": now,
                                "capabilities": [],
                                "endpoints": {},
                            }
                        },
                    )
                if self.path == "/agent/telemetry/config":
                    if not backend.serve_config:
                        return self._reply(404, {"error": {"code": "not_found"}})
                    if not self._verify(b""):
                        return self._reply(401, {"error": {"code": "unauthenticated"}})
                    # Like the backend: the ETag is a hash of the whole document, not the version.
                    etag = '"' + sha256_hex(json.dumps(backend.config, sort_keys=True).encode()) + '"'
                    if self.headers.get("If-None-Match") == etag:
                        return self._reply(304, None, {"ETag": etag})
                    return self._reply(200, {"data": backend.config}, {"ETag": etag})
                return self._reply(404, {"error": {"code": "not_found"}})

            def do_POST(self):
                body = self._body()
                if self.path == "/agent/enrollments":
                    payload = json.loads(body)
                    if payload["grant"] != backend.grant:
                        return self._reply(400, {"error": {"code": "invalid_grant"}})
                    der = b64url_decode(payload["public_key"])
                    key = load_der_public_key(der)
                    message = enrollment_message(
                        backend_id=backend.backend_id, agent_uid=backend.agent_uid, grant=payload["grant"], der=der
                    )
                    try:
                        key.verify(b64url_decode(payload["proof"]), message)
                    except InvalidSignature:
                        return self._reply(400, {"error": {"code": "invalid_proof"}})
                    backend.public_key = key
                    return self._reply(201, {"data": {"agent_uid": backend.agent_uid, "state": "active"}})
                if not self._verify(body):
                    return self._reply(401, {"error": {"code": "unauthenticated"}})
                if self.path == "/agent/heartbeat":
                    backend.heartbeats += 1
                    return self._reply(200, {"data": {"status": "ok", "last_seen_at": "2026-01-01T00:00:00Z"}})
                if self.path == "/agent/telemetry/discoveries":
                    # Shape of lab-mango main: results[] with discovered | refreshed | known | rejected.
                    payload = json.loads(body)
                    results = []
                    for device in payload["devices"]:
                        known = device["device_uid"] in backend.discovered
                        backend.discovered[device["device_uid"]] = device
                        if device.get("probe") is not None and backend.config:
                            backend.config["scans"] = [
                                scan
                                for scan in backend.config.get("scans", [])
                                if scan["device_uid"] != device["device_uid"]
                            ]
                        status = "refreshed" if known else "discovered"
                        results.append({"device_uid": device["device_uid"], "status": status, "errors": []})
                    return self._reply(200, {"data": {"results": results}})
                if self.path == "/agent/telemetry/samples/bulk":
                    if backend.ingest_status:
                        return self._reply(
                            backend.ingest_status.pop(0), {"error": {"code": "scripted"}}, {"Retry-After": "0"}
                        )
                    payload = json.loads(body)
                    results = []
                    for operation in payload["operations"]:
                        data = operation["data"]
                        duplicate = any(op["sample_id"] == data["sample_id"] for op in backend.operations)
                        backend.operations.append(data)
                        results.append({"status": "duplicate" if duplicate else "accepted", "errors": []})
                    return self._reply(200, {"data": {"results": results, "config_version": backend.config_version}})
                return self._reply(404, {"error": {"code": "not_found"}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# Fake Modbus device ---------------------------------------------------------------------------------------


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
    return struct.unpack(">HH", struct.pack(">f", value))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
