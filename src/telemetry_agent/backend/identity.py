"""Device identity: Ed25519 key, enrollment proof and signed requests (``labmango-agent-request-v1``).

The byte layouts here must match the backend exactly (Lab Mango ``core/agents/application.py``:
``ENROLLMENT_CONTEXT``, ``REQUEST_SIGNATURE_CONTEXT``, ``agent_request_message`` and ``enroll_agent``).
The private key never leaves this process's state directory and is never logged.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

# Wire-protocol labels the backend signs and verifies byte for byte. They name the protocol, not this
# program, and must not change with it.
ENROLLMENT_CONTEXT = b"labmango-enroll-v1"
REQUEST_SIGNATURE_CONTEXT = b"labmango-agent-request-v1"
KEY_STORAGE_SOFTWARE = "software"
IDENTITY_FILE = "identity.json"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def grant_digest(grant: str) -> str:
    return hashlib.sha256(grant.encode("utf-8")).hexdigest()


def public_key_der(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(
        encoding=serialization.Encoding.DER, format=serialization.PublicFormat.SubjectPublicKeyInfo
    )


def enrollment_message(*, backend_id: str, agent_uid: str, grant: str, der: bytes) -> bytes:
    return b"\0".join(
        (
            ENROLLMENT_CONTEXT,
            backend_id.encode("ascii"),
            agent_uid.encode("ascii"),
            grant_digest(grant).encode("ascii"),
            der,
        )
    )


def request_message(
    *, backend_id: str, agent_uid: str, method: str, path: str, timestamp: str, nonce: str, body: bytes
) -> bytes:
    """Bytes signed for one device request: NUL-joined fields and the hex SHA-256 of the raw body."""
    return b"\0".join(
        (
            REQUEST_SIGNATURE_CONTEXT,
            backend_id.encode("ascii"),
            agent_uid.encode("ascii"),
            method.upper().encode("ascii"),
            path.encode("utf-8"),
            timestamp.encode("ascii"),
            nonce.encode("ascii"),
            hashlib.sha256(body).hexdigest().encode("ascii"),
        )
    )


def write_private_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomic write readable by the owner only (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


@dataclass
class Identity:
    """An enrolled gateway: who it is, which backend it belongs to, and its signing key."""

    base_url: str
    backend_id: str
    agent_uid: str
    key: Ed25519PrivateKey
    key_storage: str = KEY_STORAGE_SOFTWARE
    enrolled_at: str | None = None

    @property
    def path_prefix(self) -> str:
        """Path part of the server URL; the backend verifies the full request path it receives."""
        return urlsplit(self.base_url).path.rstrip("/")

    def signed_headers(
        self, method: str, path: str, body: bytes, *, now: float | None = None, nonce: str | None = None
    ) -> dict[str, str]:
        timestamp = str(int(time.time() if now is None else now))
        nonce = nonce or b64url(secrets.token_bytes(16))
        message = request_message(
            backend_id=self.backend_id,
            agent_uid=self.agent_uid,
            method=method,
            path=self.path_prefix + path,
            timestamp=timestamp,
            nonce=nonce,
            body=body,
        )
        return {
            "X-Agent-Id": self.agent_uid,
            "X-Agent-Timestamp": timestamp,
            "X-Agent-Nonce": nonce,
            "X-Agent-Signature": b64url(self.key.sign(message)),
        }

    # Persistence ------------------------------------------------------------------------------------------

    def save(self, state_dir: Path) -> Path:
        raw = self.key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
        path = state_dir / IDENTITY_FILE
        write_private_json(
            path,
            {
                "base_url": self.base_url,
                "backend_id": self.backend_id,
                "agent_uid": self.agent_uid,
                "key_storage": self.key_storage,
                "enrolled_at": self.enrolled_at,
                "private_key": b64url(raw),
            },
        )
        return path

    @classmethod
    def load(cls, state_dir: Path) -> Identity | None:
        path = state_dir / IDENTITY_FILE
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        return cls(
            base_url=state["base_url"],
            backend_id=state["backend_id"],
            agent_uid=state["agent_uid"],
            key=Ed25519PrivateKey.from_private_bytes(b64url_decode(state["private_key"])),
            key_storage=state.get("key_storage", KEY_STORAGE_SOFTWARE),
            enrolled_at=state.get("enrolled_at"),
        )
