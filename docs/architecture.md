# Architecture

## Data flow

```
                    ┌──────────────── backend ────────────────┐
                    │ config (ETag)   heartbeat   samples/bulk │
                    └──────▲──────────────▲────────────▲───────┘
                           │              │            │
 backend/config_sync ──────┘   runtime/service ─────────┤
        │                         │  heartbeat, status   │
        ▼                         ▼                      │
 config/gateway ──▶ runtime/service: one poller per source
                          │
                          ▼
             sources/modbus_tcp ──▶ modbus/client ──▶ converter ──▶ field devices
                          │
                          ▼
             pipeline/samples ──▶ pipeline/outbox (SQLite) ──▶ backend/uploader
```

1. **Config.** `backend.config_sync` pulls the gateway config every `config_refresh_s`, and at once when an
   ingest response reports a newer `config_version`. It revalidates with the server's `ETag`, falls back to a
   local file when the backend has no config endpoint, and caches the last good document for offline starts.
2. **Polling.** `runtime.service` runs one task per source. The source's adapter (`sources/`) reads every channel
   and returns readings in metric units; a channel that does not answer is `no_response`, never `0`.
3. **Durability.** Each poll cycle becomes a sample with a UUIDv7 `sample_id`, written to the SQLite outbox
   before the first send.
4. **Upload.** `backend.uploader` sends batches, removes acknowledged samples, and backs off on transient errors.
   A resent sample is reported `duplicate` by the backend, so delivery is at-least-once without duplicates.

## Package layout

| Package | Responsibility |
|---|---|
| `telemetry_agent.backend` | HTTP client, device identity and request signing, enrollment, config sync, uploader |
| `telemetry_agent.config` | local agent settings (`settings`) and the backend-owned gateway config (`gateway`) |
| `telemetry_agent.sources` | one adapter per source kind; `modbus_tcp` today |
| `telemetry_agent.modbus` | asyncio Modbus client (FC 3/4), register decoding, profile bench test |
| `telemetry_agent.pipeline` | samples and the durable outbox |
| `telemetry_agent.discovery` | subnet and unit-ID scans, ARP lookups, reporting |
| `telemetry_agent.runtime` | the long-running service and systemd integration |
| `telemetry_agent.cli` | one module per command group |

Dependencies point inward: `cli` and `runtime` use everything else; `sources` uses `modbus`; `backend`,
`config`, `modbus` and `pipeline` do not depend on each other's internals beyond their public functions.

## Adding a source kind

1. Implement the `SourceAdapter` protocol in `sources/<kind>.py`: `poll(source, config) -> PollResult` and
   `close()`.
2. Register it in `sources.create_adapters()`.
3. Add tests under `tests/sources/`.

Scheduling, the outbox, uploads and health are shared. A kind the agent does not know reports `error` on every
channel, so operators can see the gateway needs an update.

## Decisions

| Decision | Why | Alternative considered |
|---|---|---|
| Built-in Modbus client (FC 3/4 only) | Two read functions are all telemetry needs; no dependency, easy to test | `pymodbus`, if writes or serial ports are ever needed |
| `urllib` HTTP client | One request at a time, no pooling needed | `httpx` |
| SQLite outbox, `synchronous=FULL` | Durable before first send; standard library; bounded by count and age | append-only segment files |
| UUIDv7 `sample_id` | Time-ordered ids | UUIDv4 |
| Read coalescing with automatic fallback | Fewer requests on slow RS485 buses | one request per channel |
| Software key store | The only tier implemented | TPM or OS keystore later |
| systemd `DynamicUser=yes` + `StateDirectory` | Least privilege without creating a system user | a dedicated `User=` |
| Strict typing (`mypy --strict`), absolute imports | Predictable refactoring of a long-running service | — |

## Limitations

- Not verified on real hardware (USR-W630, CHINT DDSU666, ES35-SW). Register maps in `examples/` are placeholders
  until a bench test.
- Read coalescing assumes devices tolerate reads of unmapped registers inside a gap. A device that refuses is read
  one range at a time from then on (until the process restarts).
- `discover units` counts any Modbus reply as a device. Some converters answer for every address themselves.
- A staff-requested scan of 1-247 takes about 75 s on a quiet bus, on its own connection while that source keeps
  being polled; the converter serializes the two.
- Linux only (systemd, `/proc/net/arp`). No Windows service, TPM or OS keystore storage yet.
