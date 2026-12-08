"""Enroll this gateway with a one-time grant (``POST /agent/enrollments``).

Exit codes follow Lab Mango ``docs/agent-platform/agent-cli.md``: 0 enrolled, 2 invalid or expired grant,
3 key proof rejected, 4 already enrolled / conflict, 5 backend unreachable. The grant is never written to
disk or logs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from telemetry_agent import __version__
from telemetry_agent.backend.client import BackendClient, TransportError
from telemetry_agent.backend.identity import KEY_STORAGE_SOFTWARE, Identity, b64url, enrollment_message, public_key_der

EXIT_OK = 0
EXIT_INVALID_GRANT = 2
EXIT_PROOF_REJECTED = 3
EXIT_CONFLICT = 4
EXIT_UNREACHABLE = 5

GRANT_PREFIX = "eg_"


@dataclass
class EnrollmentOutcome:
    code: int
    message: str
    identity: Identity | None = None


def enroll(
    *,
    url: str,
    agent_uid: str,
    grant: str,
    state_dir: Path,
    fingerprint: str = "",
    timeout: float = 15.0,
    ca_bundle: str | None = None,
) -> EnrollmentOutcome:
    existing = Identity.load(state_dir)
    if existing is not None:
        return EnrollmentOutcome(
            EXIT_CONFLICT,
            f"Already enrolled as agent {existing.agent_uid} with {existing.base_url}; run 'unenroll' first.",
        )
    if not grant.startswith(GRANT_PREFIX):
        return EnrollmentOutcome(EXIT_INVALID_GRANT, "The grant must start with 'eg_'.")
    client = BackendClient(url, timeout=timeout, ca_bundle=ca_bundle)
    try:
        info = client.get_json("/agent/info", signed=False)
    except TransportError as error:
        return EnrollmentOutcome(EXIT_UNREACHABLE, f"Backend unreachable: {error}")
    backend_id = info.data.get("backend_key") if isinstance(info.data, dict) else None
    if not info.ok or not isinstance(backend_id, str) or not backend_id:
        return EnrollmentOutcome(EXIT_UNREACHABLE, f"GET /agent/info answered HTTP {info.status}.")

    key = Ed25519PrivateKey.generate()
    der = public_key_der(key)
    proof = key.sign(enrollment_message(backend_id=backend_id, agent_uid=agent_uid, grant=grant, der=der))
    payload = {
        "grant": grant,
        "public_key": b64url(der),
        "key_storage": KEY_STORAGE_SOFTWARE,
        "fingerprint": fingerprint[:128],
        "agent_version": f"telemetry-agent/{__version__}"[:64],
        "proof": b64url(proof),
    }
    try:
        response = client.post_json("/agent/enrollments", payload, signed=False)
    except TransportError as error:
        return EnrollmentOutcome(EXIT_UNREACHABLE, f"Backend unreachable: {error}")
    finally:
        payload["grant"] = ""
    if response.status == 409:
        return EnrollmentOutcome(EXIT_CONFLICT, "Enrollment conflict: the computer already has an agent or key.")
    if response.status == 400:
        if response.error_code == "invalid_proof":
            return EnrollmentOutcome(EXIT_PROOF_REJECTED, "The backend rejected the key proof.")
        return EnrollmentOutcome(EXIT_INVALID_GRANT, "The grant is invalid, used, revoked or expired.")
    if not response.ok:
        return EnrollmentOutcome(EXIT_UNREACHABLE, f"POST /agent/enrollments answered HTTP {response.status}.")
    data = response.data if isinstance(response.data, dict) else {}
    enrolled_uid = str(data.get("agent_uid") or agent_uid)
    if enrolled_uid != agent_uid:
        return EnrollmentOutcome(EXIT_CONFLICT, "The backend enrolled a different agent than requested.")
    identity = Identity(
        base_url=url.rstrip("/"),
        backend_id=backend_id,
        agent_uid=agent_uid,
        key=key,
        enrolled_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    path = identity.save(state_dir)
    return EnrollmentOutcome(EXIT_OK, f"Enrolled agent {agent_uid} with backend {backend_id}; key at {path}.", identity)
