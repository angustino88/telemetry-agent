"""A fake backend speaking the agent API; verifies request signatures the way the real server does."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_der_public_key

from telemetry_agent.backend.identity import b64url_decode, enrollment_message, request_message


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
