"""Durable outbox: every sample is on disk (with its ``sample_id``) before the first send.

SQLite in WAL mode with ``synchronous=FULL``. Bounded by count and age; whatever is dropped is counted,
never silently lost. Retrying a sample after a crash reuses its ``sample_id``, so the backend reports
``duplicate`` instead of storing it twice.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from telemetry_agent.pipeline.samples import Sample

OUTBOX_FILE = "outbox.sqlite"

COUNTERS = (
    "enqueued",
    "accepted",
    "duplicate",
    "partially_accepted",
    "rejected",
    "quarantined",
    "dropped_overflow",
    "dropped_expired",
)


@dataclass(frozen=True, slots=True)
class OutboxItem:
    seq: int
    payload: str  # JSON of the operation's "data" object

    @property
    def size(self) -> int:
        return len(self.payload.encode("utf-8"))


class Outbox:
    def __init__(self, path: Path, *, max_samples: int = 200_000, max_age_s: float = 23 * 3600.0) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.max_samples = max_samples
        self.max_age_s = max_age_s
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS samples (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                sample_id TEXT NOT NULL UNIQUE,
                observed_at REAL NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS samples_observed_at ON samples (observed_at);
            CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
            """
        )
        path.chmod(0o600)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _bump(self, name: str, amount: int) -> None:
        if amount:
            self._db.execute(
                "INSERT INTO counters (name, value) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value",
                (name, amount),
            )

    def put(self, samples: list[Sample]) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for sample in samples:
                    self._db.execute(
                        "INSERT OR IGNORE INTO samples (sample_id, observed_at, payload) VALUES (?, ?, ?)",
                        (
                            str(sample.sample_id),
                            sample.observed_at.timestamp(),
                            json.dumps(sample.to_wire(), separators=(",", ":")),
                        ),
                    )
                self._bump("enqueued", len(samples))
                (depth,) = self._db.execute("SELECT COUNT(*) FROM samples").fetchone()
                excess = depth - self.max_samples
                if excess > 0:
                    self._db.execute(
                        "DELETE FROM samples WHERE seq IN (SELECT seq FROM samples ORDER BY seq LIMIT ?)", (excess,)
                    )
                    self._bump("dropped_overflow", excess)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def expire(self, now: float | None = None) -> int:
        cutoff = (time.time() if now is None else now) - self.max_age_s
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            removed = self._db.execute("DELETE FROM samples WHERE observed_at < ?", (cutoff,)).rowcount
            self._bump("dropped_expired", removed)
            self._db.execute("COMMIT")
        return removed

    def peek(self, limit: int) -> list[OutboxItem]:
        with self._lock:
            rows = self._db.execute("SELECT seq, payload FROM samples ORDER BY seq LIMIT ?", (limit,)).fetchall()
        return [OutboxItem(seq, payload) for seq, payload in rows]

    def ack(self, outcomes: dict[int, str]) -> None:
        """Remove acknowledged items; ``outcomes`` maps seq to a counter name (accepted, duplicate, ...)."""
        if not outcomes:
            return
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            self._db.executemany("DELETE FROM samples WHERE seq = ?", [(seq,) for seq in outcomes])
            tally: dict[str, int] = {}
            for name in outcomes.values():
                tally[name] = tally.get(name, 0) + 1
            for name, amount in tally.items():
                self._bump(name, amount)
            self._db.execute("COMMIT")

    def depth(self) -> int:
        with self._lock:
            (depth,) = self._db.execute("SELECT COUNT(*) FROM samples").fetchone()
        return int(depth)

    def counters(self) -> dict[str, int]:
        with self._lock:
            rows = dict(self._db.execute("SELECT name, value FROM counters").fetchall())
        return {name: int(rows.get(name, 0)) for name in COUNTERS}
