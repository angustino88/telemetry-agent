# Design notes

Source of truth for the contract: Lab Mango `docs/proposals/environment-telemetry.md` (§7.1 gateway
endpoints, §9 collector, §13 worked example) and `docs/agent-platform/` (enrollment, signing, CLI).
This document records how the collector implements them and what is still open.

## Backend contract status (2026-12-07)

| Endpoint | Backend | Collector |
|---|---|---|
| `GET /agent/info` | implemented | backend id check, clock skew warning |
| `POST /agent/enrollments` | implemented | `enroll` |
| `POST /agent/heartbeat` | implemented | every 60 s |
| `POST /agent/telemetry/samples/bulk` | implemented (`core/agents/api/telemetry.py`) | uploader |
| `GET /agent/telemetry/config` | implemented on lab-mango `main` (#86) | config sync with server `ETag`; answers `scans`; `404` falls back to `local_config` |
| `POST /agent/telemetry/discoveries` | implemented on `main` (#86) | `discover network --report`, periodic scan, `probe` answers to `scans` |

Verified end to end on 2026-12-07 against lab-mango `main` at `600c097` (PostgreSQL 16, Redis) with a simulated
converter: enrollment, signed heartbeat, config download, polling, ingest (values in `TelemetryLatest`),
`config_version_applied`, a staff scan request answered with `probe` (stored, request cleared), and delivery of
samples queued while ingest was failing (the failure was a test-setup mistake: `CELERY_BROKER_URL=memory://`
is not a valid Celery result backend, and #86's level-evaluation task runs inline under the test settings).
With a `redis://` broker URL, ingest answers `200` even while Redis is stopped (rechecked 2026-12-08). Not
verified: in production, where tasks go to the broker, a Redis outage could make `delay()` raise after the
readings are committed; the gateway would then retry and get `duplicate`.

Contract details taken from `main`: source settings name the address `host` (the proposal said `network_host`;
both are read) and the shared-bus flag `has_shared_bus` (the collector always sends one request at a time per
source, so it is not needed); discovery answers `results[].status` = discovered | refreshed | known | rejected.

Wire limits taken from the backend source: ≤ 500 operations per batch, ≤ 200 readings per operation, body
≤ 256 KiB (`ObservationSignatureAuthentication`), value `DecimalField(max_digits=14, decimal_places=4)`,
`observed_at` within 24 h past / 2 min future, reading status `ok | no_response | error`.

## Components

```
config_sync ──▶ service (pollers per source) ──▶ adapters/modbus_tcp ──▶ modbus (asyncio client)
                     │
                     ▼
                  outbox (SQLite) ──▶ uploader ──▶ http (signed, urllib)
                     ▲
heartbeat, status ───┘
```

- `identity.py` — key, enrollment proof, request signing. Byte layouts mirror `core/agents/application.py`.
- `config.py`, `config_sync.py` — config document, ETag refresh, file fallback, cache.
- `discovery.py` — subnet scan (port + ARP MAC), unit-ID scan, report. `bench.py` — profile bench test.
- `adapters/` — one adapter per source kind (`poll(source, config) -> readings`). Unknown kinds report
  `error` on every channel so staff can see the gateway needs an update.
- `profiles.py` — read map validation and decoding, mirroring the backend's `validate_modbus_read_map`.
- `outbox.py`, `uploader.py` — at-least-once delivery; the backend deduplicates by `sample_id`.
- `service.py` — orchestration, heartbeat, status file. `cli.py` — commands from `agent-cli.md`.

## Decisions

| Decision | Why | Alternative considered |
|---|---|---|
| Built-in Modbus FC 3/4 client | Telemetry needs two read functions; avoids `pymodbus` API churn and a dependency; easy to test against a fake converter | `pymodbus` (proposal §13.8 candidate): revisit if writes, serial or more functions are needed |
| `urllib` HTTP client | One request at a time, no pooling needed; no dependency | `httpx` |
| SQLite outbox, `synchronous=FULL` | Durable before first send; standard library; bounded | append-only segment files |
| UUIDv7 `sample_id` | Time-ordered ids; proposal §9 | UUIDv4 |
| Software key store | Only tier implemented; TPM/OS keystore are later | — |
| Signed path = server URL path + endpoint | Django verifies `request.path`, which includes any deployment prefix | — |
| systemd `DynamicUser=yes` with `StateDirectory` | Least privilege without creating a system user | dedicated `User=` |

## Open points

- A staff scan tries `scan_units` (default 1-247) at `scan_timeout_s` (0.3 s) each, about 75 s on a quiet bus,
  on its own connection while that source's poller keeps running; the converter serializes the two.
- Read coalescing assumes devices tolerate reading unmapped registers inside a gap; one that refuses gets an
  exception, and the adapter then reads that unit register by register for the life of the process.
- `discover units` treats any Modbus reply as "a device answers here". Some converters answer for every unit ID
  themselves; check suspicious results against the wiring.
- The example config's register maps are placeholders until the bench test (proposal §13.7). The ES35-SW
  humidity register in `examples/gateway-config.json` is set to 1 (the proposal's placeholder reused 0).
- `Idempotency-Key` batch replay (§7.1) is not sent; per-sample `sample_id` deduplication already makes
  retries safe.
- Not verified on real hardware (USR-W630, DDSU666, ES35-SW) or on a production backend.
- Windows service and TPM/OS keystore storage are not implemented.
