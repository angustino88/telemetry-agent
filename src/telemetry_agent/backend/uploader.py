"""Push outbox samples to ``POST /agent/telemetry/samples/bulk`` (partial mode, per-operation results).

Acknowledgment: on ``200`` every operation has a final outcome (accepted, duplicate, partially_accepted,
rejected) and is removed from the outbox; rejected readings are logged with their codes, never retried.
Transient failures (network, ``5xx``, ``429``, ``401``, ``403``, ``409``) keep everything and back off with
jitter; ``Retry-After`` wins. ``413`` and request validation errors (``400``/``422``) split the batch to
isolate the offending sample, which is then quarantined (dropped and counted).
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from telemetry_agent.backend.client import BackendClient, Response, TransportError
from telemetry_agent.pipeline.outbox import Outbox, OutboxItem

log = logging.getLogger(__name__)

SAMPLES_PATH = "/agent/telemetry/samples/bulk"
_ENVELOPE = len('{"mode":"partial","operations":[]}')
_PER_ITEM = len('{"data":},')
FINAL_STATUSES = {"accepted", "duplicate", "partially_accepted", "rejected"}
SPLIT_STATUSES = {400, 413, 422}


class BackoffRequired(Exception):
    def __init__(self, reason: str, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


@dataclass
class UploadStats:
    last_attempt_at: float | None = None
    last_success_at: float | None = None
    last_error: str | None = None
    server_config_version: int | None = None


def batch_items(items: list[OutboxItem], *, max_operations: int, max_bytes: int) -> list[OutboxItem]:
    """Longest prefix of ``items`` that fits the operation and byte limits (at least one item)."""
    batch: list[OutboxItem] = []
    size = _ENVELOPE
    for item in items[:max_operations]:
        cost = item.size + _PER_ITEM
        if batch and size + cost > max_bytes:
            break
        batch.append(item)
        size += cost
    return batch


def encode_batch(items: list[OutboxItem]) -> bytes:
    operations = ",".join(f'{{"data":{item.payload}}}' for item in items)
    return f'{{"mode":"partial","operations":[{operations}]}}'.encode()


class Uploader:
    def __init__(
        self,
        client: BackendClient,
        outbox: Outbox,
        *,
        max_operations: int = 500,
        max_bytes: int = 240 * 1024,
        on_config_version: Callable[[int], None] | None = None,
    ) -> None:
        self.client = client
        self.outbox = outbox
        self.max_operations = max_operations
        self.max_bytes = max_bytes
        self.on_config_version = on_config_version
        self.stats = UploadStats()
        self._failures = 0

    def backoff_delay(self, retry_after: float | None) -> float:
        self._failures += 1
        delay = min(300.0, 2.0 ** min(self._failures, 9)) * random.uniform(0.5, 1.0)
        return max(delay, retry_after or 0.0)

    async def drain(self) -> int:
        """Send until the outbox is empty. Returns the number of samples settled. Raises BackoffRequired."""
        self.outbox.expire()
        settled = 0
        while True:
            items = self.outbox.peek(self.max_operations)
            if not items:
                return settled
            batch = batch_items(items, max_operations=self.max_operations, max_bytes=self.max_bytes)
            settled += await self._send(batch)

    async def _post(self, items: list[OutboxItem]) -> Response:
        self.stats.last_attempt_at = time.time()
        body = encode_batch(items)
        try:
            return await asyncio.to_thread(self.client.request, "POST", SAMPLES_PATH, body=body)
        except TransportError as error:
            self.stats.last_error = f"transport: {error}"
            raise BackoffRequired(f"backend unreachable: {error}") from error

    async def _send(self, items: list[OutboxItem]) -> int:
        response = await self._post(items)
        if response.status == 200:
            return self._settle(items, response)
        if response.status in SPLIT_STATUSES:
            if len(items) > 1:
                middle = len(items) // 2
                return await self._send(items[:middle]) + await self._send(items[middle:])
            log.error("Quarantined sample seq=%s: HTTP %s %s", items[0].seq, response.status, response.error_code or "")
            self.outbox.ack({items[0].seq: "quarantined"})
            return 1
        reason = f"HTTP {response.status} {response.error_code or ''}".strip()
        if response.status == 401:
            reason += " (identity revoked, wrong key, or clock skew > 300 s)"
        elif response.status in (403, 409):
            reason += " (gateway not registered or has no scope on the backend)"
        self.stats.last_error = reason
        raise BackoffRequired(reason, response.retry_after())

    def _settle(self, items: list[OutboxItem], response: Response) -> int:
        data = response.data if isinstance(response.data, dict) else {}
        results = data.get("results")
        if not isinstance(results, list) or len(results) != len(items):
            self.stats.last_error = "malformed ingest response"
            raise BackoffRequired("malformed ingest response")
        outcomes: dict[int, str] = {}
        for item, result in zip(items, results, strict=True):
            status = result.get("status") if isinstance(result, dict) else None
            if status not in FINAL_STATUSES:
                status = "rejected"
            outcomes[item.seq] = status
            errors = result.get("errors") if isinstance(result, dict) else None
            if errors:
                log.warning("Sample seq=%s %s: %s", item.seq, status, _codes(errors))
        self.outbox.ack(outcomes)
        self._failures = 0
        self.stats.last_success_at = time.time()
        self.stats.last_error = None
        version = data.get("config_version")
        if isinstance(version, int) and not isinstance(version, bool):
            self.stats.server_config_version = version
            if self.on_config_version is not None:
                self.on_config_version(version)
        return len(items)


def _codes(errors: list[Any]) -> str:
    parts = []
    for error in errors[:20]:
        if isinstance(error, dict):
            where = f"[{error['reading']}]" if "reading" in error else ""
            parts.append(f"{error.get('code', '?')}{where}")
    return ", ".join(parts)
