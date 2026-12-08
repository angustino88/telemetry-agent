"""Blocking HTTP client for the backend agent API. Signed requests use the enrolled identity.

Standard library only (``urllib``). Calls never raise on HTTP status codes; network failures raise
``TransportError`` so callers can treat them as "outcome unknown, retry later".
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any

from telemetry_agent import __version__
from telemetry_agent.backend.identity import Identity

USER_AGENT = f"telemetry-agent/{__version__}"


class TransportError(Exception):
    """The request did not produce an HTTP response (DNS, TCP, TLS, timeout)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never forward signed requests to another location (device design §2: no credentials on redirects).
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


@dataclass
class Response:
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Any:
        try:
            return json.loads(self.body or b"null")
        except ValueError:
            return None

    @property
    def data(self) -> Any:
        payload = self.json()
        return payload.get("data") if isinstance(payload, dict) else None

    @property
    def error_code(self) -> str | None:
        payload = self.json()
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            code = payload["error"].get("code")
            return str(code) if code is not None else None
        return None

    def retry_after(self) -> float | None:
        value = self.headers.get("retry-after")
        if not value:
            return None
        try:
            return max(0.0, float(value))
        except ValueError:
            pass
        try:
            from datetime import UTC, datetime

            return max(0.0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError):
            return None


class BackendClient:
    def __init__(
        self,
        base_url: str,
        *,
        identity: Identity | None = None,
        timeout: float = 15.0,
        ca_bundle: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.identity = identity
        self.timeout = timeout
        context = ssl.create_default_context(cafile=ca_bundle) if ca_bundle else ssl.create_default_context()
        self._opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), _NoRedirect())

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        signed: bool = True,
    ) -> Response:
        method = method.upper()
        payload = body if body is not None else b""
        all_headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if body is not None:
            all_headers["Content-Type"] = "application/json"
        all_headers.update(headers or {})
        if signed:
            if self.identity is None:
                raise RuntimeError("Signed request without an enrolled identity.")
            all_headers.update(self.identity.signed_headers(method, path, payload))
        request = urllib.request.Request(
            self.base_url + path, data=body if body is not None else None, headers=all_headers, method=method
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                return Response(response.status, response.read(), _lower(response.headers))
        except urllib.error.HTTPError as error:
            return Response(error.code, error.read() or b"", _lower(error.headers))
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise TransportError(str(getattr(error, "reason", error))) from error

    def get_json(self, path: str, *, signed: bool = True, headers: dict[str, str] | None = None) -> Response:
        return self.request("GET", path, headers=headers, signed=signed)

    def post_json(self, path: str, payload: Any, *, signed: bool = True) -> Response:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return self.request("POST", path, body=body, signed=signed)


def _lower(headers: Any) -> dict[str, str]:
    return {key.lower(): value for key, value in (headers.items() if headers else [])}
