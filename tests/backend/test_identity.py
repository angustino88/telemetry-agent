import hashlib

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from telemetry_agent.backend.identity import (
    Identity,
    b64url_decode,
    enrollment_message,
    public_key_der,
    request_message,
)


def make_identity(base_url="https://lab.example") -> Identity:
    return Identity(
        base_url=base_url,
        backend_id="dept_a",
        agent_uid="6f1c2d4e-1111-4222-8333-944455556666",
        key=Ed25519PrivateKey.generate(),
    )


def test_request_message_matches_backend_layout():
    body = b'{"a":1}'
    message = request_message(
        backend_id="dept_a",
        agent_uid="uid",
        method="post",
        path="/agent/heartbeat",
        timestamp="1700000000",
        nonce="nonce",
        body=body,
    )
    expected = b"\0".join(
        [
            b"labmango-agent-request-v1",
            b"dept_a",
            b"uid",
            b"POST",
            b"/agent/heartbeat",
            b"1700000000",
            b"nonce",
            hashlib.sha256(body).hexdigest().encode(),
        ]
    )
    assert message == expected


def test_signed_headers_verify_with_public_key():
    identity = make_identity()
    headers = identity.signed_headers("POST", "/agent/heartbeat", b"{}", now=1700000000, nonce="n" * 22)
    assert headers["X-Agent-Timestamp"] == "1700000000"
    assert len(b64url_decode(headers["X-Agent-Nonce"])) >= 16
    message = request_message(
        backend_id="dept_a",
        agent_uid=identity.agent_uid,
        method="POST",
        path="/agent/heartbeat",
        timestamp="1700000000",
        nonce="n" * 22,
        body=b"{}",
    )
    identity.key.public_key().verify(b64url_decode(headers["X-Agent-Signature"]), message)


def test_signed_path_includes_server_url_prefix():
    identity = make_identity("https://lab.example/dept-a/")
    headers = identity.signed_headers("GET", "/agent/telemetry/config", b"", now=1, nonce="x" * 22)
    message = request_message(
        backend_id="dept_a",
        agent_uid=identity.agent_uid,
        method="GET",
        path="/dept-a/agent/telemetry/config",
        timestamp="1",
        nonce="x" * 22,
        body=b"",
    )
    identity.key.public_key().verify(b64url_decode(headers["X-Agent-Signature"]), message)


def test_fresh_nonce_per_request():
    identity = make_identity()
    first = identity.signed_headers("POST", "/p", b"")
    second = identity.signed_headers("POST", "/p", b"")
    assert first["X-Agent-Nonce"] != second["X-Agent-Nonce"]


def test_enrollment_message_binds_grant_digest_not_grant():
    key = Ed25519PrivateKey.generate()
    der = public_key_der(key)
    message = enrollment_message(backend_id="dept_a", agent_uid="uid", grant="eg_secret", der=der)
    assert b"eg_secret" not in message
    assert hashlib.sha256(b"eg_secret").hexdigest().encode() in message
    assert message.startswith(b"labmango-enroll-v1\0dept_a\0uid\0")


def test_identity_roundtrip_is_owner_only(tmp_path):
    identity = make_identity()
    path = identity.save(tmp_path)
    assert path.stat().st_mode & 0o777 == 0o600
    loaded = Identity.load(tmp_path)
    assert loaded.agent_uid == identity.agent_uid
    assert public_key_der(loaded.key) == public_key_der(identity.key)
    assert Identity.load(tmp_path / "missing") is None
