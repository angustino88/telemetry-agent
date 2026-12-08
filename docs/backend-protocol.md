# Backend protocol

The agent speaks the Lab Mango agent API. The protocol is defined by the backend: Lab Mango
`docs/proposals/environment-telemetry.md` (§7.1 gateway endpoints, §9 collector) and `docs/agent-platform/`
(enrollment, signing, CLI). This page records what the agent relies on.

## Endpoints

| Endpoint | Used for |
|---|---|
| `GET /agent/info` | backend identity (`backend_key`) and server time; unsigned |
| `POST /agent/enrollments` | redeem a one-time grant with a key proof; unsigned |
| `POST /agent/heartbeat` | liveness every 60 s ± 10 % |
| `GET /agent/telemetry/config` | gateway config; `If-None-Match` with the last `ETag`, `304` when unchanged |
| `POST /agent/telemetry/samples/bulk` | readings, partial mode, per-operation results |
| `POST /agent/telemetry/discoveries` | devices found by scans, and `probe` answers to staff scan requests |

All requests except the first two are signed.

## Signing

Every signed request carries `X-Agent-Id`, `X-Agent-Timestamp` (unix seconds), `X-Agent-Nonce` (16 random bytes,
base64url) and `X-Agent-Signature`: an Ed25519 signature over the NUL-joined fields

```
labmango-agent-request-v1, backend_id, agent_uid, METHOD, path, timestamp, nonce, hex(sha256(body))
```

The path includes any prefix in the server URL. The enrollment proof signs
`labmango-enroll-v1, backend_id, agent_uid, hex(sha256(grant)), public key DER`. The two `labmango-…` labels
name the protocol and are verified byte for byte; they do not change with the agent's name. The server rejects
timestamps more than 300 s off, so the gateway clock must be synchronized (NTP).

## Wire limits

| Limit | Value |
|---|---|
| Operations per batch | ≤ 500 |
| Readings per operation | ≤ 200 |
| Request body | ≤ 256 KiB (the agent keeps batches ≤ 240 KiB) |
| Reading value | decimal, ≤ 10 integer digits, ≤ 4 decimals |
| `observed_at` | at most 24 h old, at most 2 min in the future |
| Reading status | `ok`, `no_response`, `error` |
| Discovery report | ≤ 200 devices |

## Responses the agent handles

| Response | Agent behaviour |
|---|---|
| `200` with per-operation `accepted` / `duplicate` / `partially_accepted` / `rejected` | removes the samples; logs rejection codes |
| `5xx`, `429`, `401`, `403`, `409`, network error | keeps the samples, backs off with jitter (`Retry-After` wins) |
| `400`, `413`, `422` | splits the batch to isolate the bad sample, then quarantines it (dropped and counted) |
| config `404` | backend without the config endpoint: uses `local_config` when `config_source = "auto"` |

## Compatibility notes

- Source settings name the address `host`; the proposal's `network_host` is still read.
- Discovery replies are read as `results[].status` (`discovered`, `refreshed`, `known`, `rejected`); the older
  `devices[].is_new` shape is still understood.
- `Idempotency-Key` batch replay is not used; per-sample `sample_id` deduplication already makes retries safe.

## Verification

Checked end to end on 2026-12-07 and 2026-12-08 against Lab Mango `main` (PostgreSQL 16) with a simulated
converter: enrollment, signed heartbeat, config download and `304`, polling, ingest, `config_version_applied`, a
staff scan answered with `probe`, and delivery of samples queued while uploads were failing.
