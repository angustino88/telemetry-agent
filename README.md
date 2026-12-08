# telemetry-agent

An independent telemetry gateway agent (temperature, humidity, power). It runs on a dedicated gateway PC (for
example one per room), polls field devices on an isolated network, and pushes signed readings to a backend. The
backend decides what each reading is about; the agent only reports "source *S*, channel *C*, value *V* at time *T*".

The backend it speaks to today is Lab Mango (its `/agent/...` API and signed-request protocol, proposal
`docs/proposals/environment-telemetry.md` §9). The agent has its own name, package, paths and release cycle;
only the wire protocol is shared. The protocol labels `labmango-agent-request-v1` and `labmango-enroll-v1` stay
as they are, because the server verifies those exact bytes.
Design notes and open points: [docs/design.md](docs/design.md).

```
field devices ──RS485──▶ converter (Modbus TCP) ──▶ gateway PC: telemetry-agent ──signed HTTPS──▶ backend (Lab Mango)
```

## What it does

| Part | Behavior |
|---|---|
| Identity | Ed25519 key generated on enrollment, stored owner-only in the state directory. Every request is signed with `labmango-agent-request-v1` (same bytes the backend verifies). |
| Config | Pulled from `GET /agent/telemetry/config` every 60 s, revalidated with the server's `ETag` (`304` when unchanged), and right after an ingest response reports a newer `config_version`. A local JSON file can stand in (`config_source = "file"`, or automatically on `404` from an older backend). Last good config and its ETag are cached for offline restarts. |
| Discovery | `discover network <cidr>` finds hosts with the Modbus port open and their MAC; `--report` sends them to `POST /agent/telemetry/discoveries` as *discovered* devices for staff to claim. `discover units` finds which RS485 addresses answer behind one converter. With `discovery_networks` set, the service scans and reports every `discovery_interval_s`. When staff press "scan" on a device in Lab Mango, the config lists it under `scans`; the service tries the unit IDs in `scan_units` and answers with `probe: {unit_ids}`. |
| Bench test | `bench` reads a draft device profile from one field device and prints raw words, decoded values and the usual wrong guesses (other word order, other signedness, unscaled), compares with reference values, and writes a JSON record for profile approval. |
| Polling | One task per source, every `poll_interval_s`. `modbus_tcp` sources (MBAP or RTU-over-TCP framing), FC 3/4, decoded with the device profile's read map into metric units. One request in flight per source (half-duplex bus), sources in parallel. Reads of one field device are merged into as few requests as possible (gaps up to `modbus_max_register_gap` registers); a device that refuses a merged read is read register by register from then on. |
| Readings | Channels that do not answer are sent as `no_response`, device/decode errors as `error`, never as `0`. |
| Outbox | Every sample (one per source per cycle, UUIDv7 `sample_id`) is written to SQLite before the first send. Bounded by count and age (23 h; the backend refuses readings older than 24 h). Drops are counted. |
| Upload | `POST /agent/telemetry/samples/bulk`, ≤ 500 operations and ≤ 240 KiB per request. Per-operation results acknowledge samples; network errors, `5xx`, `429`, `401`, `403`, `409` keep them and back off with jitter (`Retry-After` wins); `413`/`400`/`422` split the batch and quarantine a single bad sample. Replays are safe: the backend reports `duplicate`. |
| Heartbeat | `POST /agent/heartbeat` every 60 s ± 10 %, so operators see the gateway as online. |
| Source identity | When a source's `device_uid` is a MAC and the source is on the same layer-2 network, the ARP entry must match; a mismatch stops that source (`address_conflict`). |

## Install (Linux)

Requires Python 3.12+.

```bash
sudo python3 -m venv /opt/telemetry-agent
sudo /opt/telemetry-agent/bin/pip install /path/to/telemetry-agent   # or the built wheel
sudo ln -s /opt/telemetry-agent/bin/telemetry-agent /usr/local/bin/
```

## Set up a gateway

1. In Lab Mango: register the gateway PC as equipment, create an agent and an enrollment grant
   (computing inventory → Agent → Set up), register it as a telemetry gateway and bind its scope (e.g. Room 3).
2. On the gateway PC:

   ```bash
   sudo telemetry-agent enroll --url https://labmango.example --agent-uid <uuid>
   # the grant is prompted (hidden); or --grant eg_… / $TELEMETRY_AGENT_GRANT with --unattended
   sudo telemetry-agent check            # backend identity, clock skew, signed heartbeat
   sudo telemetry-agent service install --start
   telemetry-agent status
   ```

Enroll exit codes: `0` enrolled, `2` invalid or expired grant, `3` key proof rejected, `4` already
enrolled / conflict, `5` backend unreachable. The grant is never written to disk or logs.

The gateway downloads what to poll from Lab Mango (`GET /agent/telemetry/config`, backend slice 3). For a bench
setup without a backend, or a backend older than slice 3, put the same JSON
([examples/gateway-config.json](examples/gateway-config.json)) on the PC:

```toml
# /etc/telemetry-agent/agent.toml
config_source = "file"     # or keep "auto": used only when the backend answers 404
local_config = "/etc/telemetry-agent/gateway-config.json"
```

## Commissioning a new device model and converter

```bash
# 1. Which converters are on the room network? (--report adds them to Lab Mango as "discovered")
telemetry-agent discover network 192.168.50.0/24 --report
# 2. Which RS485 addresses answer behind a converter?
telemetry-agent discover units --host 192.168.50.21 --units 1-16
# 3. Bench-test the draft profile against the device's display or a reference instrument
telemetry-agent bench --host 192.168.50.21 --unit 2 --profile es35_sw.json \
    --expect temperature_c=24.1 --expect humidity_percent=55 --output es35_sw-bench.json
```

Then in Lab Mango: approve the profile (attach the bench record), claim the discovered converter, add channels
from the profile at each unit ID and choose what each measures. The gateway picks the change up within a minute.

All settings and defaults: [examples/agent.toml](examples/agent.toml).

## Commands

```
telemetry-agent enroll --url <server-url> --agent-uid <uuid> [--grant <grant>] [--unattended]
telemetry-agent run                          # foreground; what the service runs
telemetry-agent status [--json]              # exit 0 only when the last heartbeat succeeded
telemetry-agent check                        # backend id, clock skew, signed heartbeat
telemetry-agent config show                  # effective gateway config
telemetry-agent poll [--source UID] [--config FILE]   # poll once and print; sends nothing
telemetry-agent bench --host IP --unit ID --profile FILE [--expect metric=value] [--output FILE]
telemetry-agent discover network CIDR [--port 502] [--report]
telemetry-agent discover units --host IP [--units 1-32] [--framing mbap|rtu_over_tcp]
telemetry-agent service install [--start] | start | stop | uninstall
telemetry-agent unenroll [--yes]
```

Global options: `--settings FILE`, `--state-dir DIR` (default `/var/lib/telemetry-agent`), `--log-level`.

`poll --config` polls a whole gateway config once; `bench` tests one draft profile on one device (proposal §13.7).

## State directory

| File | Content |
|---|---|
| `identity.json` (0600) | agent UID, backend URL and id, private key |
| `outbox.sqlite` (0600) | queued samples and delivery counters |
| `config-cache.json` | last good gateway config and its server ETag |
| `status.json` | non-secret runtime status read by `status` |

## Development

```bash
uv sync
uv run pytest            # unit tests plus end-to-end runs against a fake backend and a fake Modbus converter
uv run ruff check . && uv run ruff format --check .
```

Dependencies: `cryptography` only (Ed25519, same library the backend uses). The Modbus client is a small
built-in implementation of FC 3/4 (MBAP and RTU-over-TCP), so no Modbus library is needed.
