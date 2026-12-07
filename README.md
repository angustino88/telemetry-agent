# labmango-telemetry

Gateway collector for Lab Mango environment telemetry (temperature, humidity, power). It runs on a dedicated
gateway PC (for example one per room), polls field devices on the isolated lab network, and pushes signed
readings to Lab Mango. Lab Mango decides what each reading is about; the gateway only reports
"source *S*, channel *C*, value *V* at time *T*".

This is slice 6 of the Lab Mango proposal `docs/proposals/environment-telemetry.md` (§9 gateway collector).
Design notes and open points: [docs/design.md](docs/design.md).

```
field devices ──RS485──▶ converter (Modbus TCP) ──▶ gateway PC: labmango-telemetry ──signed HTTPS──▶ Lab Mango
```

## What it does

| Part | Behavior |
|---|---|
| Identity | Ed25519 key generated on enrollment, stored owner-only in the state directory. Every request is signed with `labmango-agent-request-v1` (same bytes the backend verifies). |
| Config | Pulled from `GET /agent/telemetry/config` every 60 s with `If-None-Match`, and right after an ingest response reports a newer `config_version`. Falls back to a local JSON file while the backend does not serve that endpoint. Last good config is cached for offline restarts. |
| Polling | One task per source, every `poll_interval_s`. `modbus_tcp` sources (MBAP or RTU-over-TCP framing), FC 3/4, decoded with the device profile's read map into metric units. One request in flight per source (half-duplex bus), sources in parallel. |
| Readings | Channels that do not answer are sent as `no_response`, device/decode errors as `error`, never as `0`. |
| Outbox | Every sample (one per source per cycle, UUIDv7 `sample_id`) is written to SQLite before the first send. Bounded by count and age (23 h; the backend refuses readings older than 24 h). Drops are counted. |
| Upload | `POST /agent/telemetry/samples/bulk`, ≤ 500 operations and ≤ 240 KiB per request. Per-operation results acknowledge samples; network errors, `5xx`, `429`, `401`, `403`, `409` keep them and back off with jitter (`Retry-After` wins); `413`/`400`/`422` split the batch and quarantine a single bad sample. Replays are safe: the backend reports `duplicate`. |
| Heartbeat | `POST /agent/heartbeat` every 60 s ± 10 %, so operators see the gateway as online. |
| Source identity | When a source's `device_uid` is a MAC and the source is on the same layer-2 network, the ARP entry must match; a mismatch stops that source (`address_conflict`). |

## Install (Linux)

Requires Python 3.12+.

```bash
sudo python3 -m venv /opt/labmango-telemetry
sudo /opt/labmango-telemetry/bin/pip install /path/to/labmango-telemetry   # or the built wheel
sudo ln -s /opt/labmango-telemetry/bin/labmango-telemetry /usr/local/bin/
```

## Set up a gateway

1. In Lab Mango: register the gateway PC as equipment, create an agent and an enrollment grant
   (computing inventory → Agent → Set up), register it as a telemetry gateway and bind its scope (e.g. Room 3).
2. On the gateway PC:

   ```bash
   sudo labmango-telemetry enroll --url https://labmango.example --agent-uid <uuid>
   # the grant is prompted (hidden); or --grant eg_… / $LABMANGO_AGENT_GRANT with --unattended
   sudo labmango-telemetry check            # backend identity, clock skew, signed heartbeat
   sudo labmango-telemetry service install --start
   labmango-telemetry status
   ```

Enroll exit codes: `0` enrolled, `2` invalid or expired grant, `3` key proof rejected, `4` already
enrolled / conflict, `5` backend unreachable. The grant is never written to disk or logs.

Until the backend serves `GET /agent/telemetry/config`, put the gateway config (same JSON the endpoint will
return, see [examples/gateway-config.json](examples/gateway-config.json)) on the PC and point the settings at it:

```toml
# /etc/labmango-telemetry/agent.toml
local_config = "/etc/labmango-telemetry/gateway-config.json"
```

All settings and defaults: [examples/agent.toml](examples/agent.toml).

## Commands

```
labmango-telemetry enroll --url <server-url> --agent-uid <uuid> [--grant <grant>] [--unattended]
labmango-telemetry run                          # foreground; what the service runs
labmango-telemetry status [--json]              # exit 0 only when the last heartbeat succeeded
labmango-telemetry check                        # backend id, clock skew, signed heartbeat
labmango-telemetry config show                  # effective gateway config
labmango-telemetry poll [--source UID] [--config FILE]   # poll once and print; sends nothing
labmango-telemetry service install [--start] | start | stop | uninstall
labmango-telemetry unenroll [--yes]
```

Global options: `--settings FILE`, `--state-dir DIR` (default `/var/lib/labmango-telemetry`), `--log-level`.

`poll --config` is the bench-test tool (proposal §13.7): point it at a draft config with the profile's
registers and compare the printed values with the device display before the profile is approved.

## State directory

| File | Content |
|---|---|
| `identity.json` (0600) | agent UID, backend URL and id, private key |
| `outbox.sqlite` (0600) | queued samples and delivery counters |
| `config-cache.json` | last good gateway config |
| `status.json` | non-secret runtime status read by `status` |

## Development

```bash
uv sync
uv run pytest            # unit tests plus end-to-end runs against a fake backend and a fake Modbus converter
uv run ruff check . && uv run ruff format --check .
```

Dependencies: `cryptography` only (Ed25519, same library the backend uses). The Modbus client is a small
built-in implementation of FC 3/4 (MBAP and RTU-over-TCP), so no Modbus library is needed.
