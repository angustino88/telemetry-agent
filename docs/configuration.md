# Configuration

There are two kinds of configuration:

- **Agent settings** (this page, first part): how the process runs. A TOML file on the gateway PC.
- **Gateway config** (second part): what to poll. Owned by the backend and downloaded; a local JSON file can
  stand in for bench setups.

## Agent settings

Read from `--settings FILE`, `$TELEMETRY_AGENT_SETTINGS`, or `/etc/telemetry-agent/agent.toml` when it exists.
Every key is optional. `$TELEMETRY_AGENT_STATE_DIR` and `--state-dir` override `state_dir`. A commented template
is in [examples/agent.toml](../examples/agent.toml).

| Setting | Default | Meaning |
|---|---|---|
| `state_dir` | `/var/lib/telemetry-agent` | identity, outbox, config cache, status |
| `config_source` | `auto` | `auto`: backend, falling back to `local_config` on `404`; `server`; `file` |
| `local_config` | — | gateway config JSON used by `file` and as the `auto` fallback |
| `config_refresh_s` | `60` | how often to revalidate the gateway config |
| `heartbeat_interval_s` | `60` | heartbeat period (± 10 % jitter) |
| `outbox_max_age_s` | `82800` (23 h) | samples older than this are dropped and counted (the backend refuses > 24 h) |
| `outbox_max_samples` | `200000` | oldest samples beyond this are dropped and counted |
| `max_batch_operations` | `500` | samples per upload request (1-500) |
| `max_batch_bytes` | `245760` | bytes per upload request (backend limit 256 KiB) |
| `http_timeout_s` | `15` | per request |
| `ca_bundle` | system store | PEM file to trust for the backend's TLS certificate |
| `verify_source_mac` | `true` | stop polling a source whose IP answers with another MAC (`address_conflict`) |
| `modbus_max_register_gap` | `8` | merge reads of one device across gaps of up to N registers (0: contiguous only) |
| `discovery_networks` | `[]` | subnets to scan and report periodically; empty disables automatic discovery |
| `discovery_interval_s` | `3600` | period of automatic discovery (≥ 60) |
| `discovery_port` | `502` | Modbus TCP port to look for |
| `scan_units` | `"1-247"` | unit IDs tried when staff request a scan of a device |
| `scan_timeout_s` | `0.3` | wait per unit ID during a scan |
| `log_level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

Environment variables: `TELEMETRY_AGENT_SETTINGS`, `TELEMETRY_AGENT_STATE_DIR`, and `TELEMETRY_AGENT_GRANT`
(enrollment only; never stored).

## Gateway config

The document the backend serves at `GET /agent/telemetry/config` (and the format of `local_config`). Example:
[examples/gateway-config.json](../examples/gateway-config.json).

```json
{"data": {
  "config_version": 17,
  "scope": {"id": 3, "name": "Room 3", "type": "room"},
  "poll_interval_s": 10, "push_interval_s": 10,
  "sources": [
    {"device_uid": "A4:CF:12:9B:00:21", "kind": "modbus_tcp",
     "settings": {"host": "192.168.50.21", "port": 502, "framing": "mbap", "request_timeout_ms": 800},
     "channels": [{"channel_id": 101, "metric": "power_w", "address": {"unit_id": 1}, "profile": "meter@1"}]}
  ],
  "profiles": {"meter@1": {"protocol": "modbus", "read_map": {
    "power_w": {"function_code": 3, "register": 0, "type": "float32", "word_order": "big", "scale": 1}}}},
  "scans": []
}}
```

| Field | Meaning |
|---|---|
| `sources[].settings` | `host`, `port`, `framing` (`mbap` or `rtu_over_tcp`), `request_timeout_ms` |
| `channels[].address.unit_id` | RS485 address of the field device behind the converter |
| `profiles[...].read_map` | per metric: `function_code` (3/4), `register`, `type` (`int16`, `uint16`, `int32`, `uint32`, `float32`), `word_order` (`big`/`little`), `scale`, `offset` |
| `scans` | devices staff asked this gateway to probe; answered with the unit IDs that reply |

Targets (what a channel measures) are never part of the config: the backend attributes readings itself.

## State directory

| File | Content |
|---|---|
| `identity.json` (0600) | agent UID, backend URL and id, private key |
| `outbox.sqlite` (0600) | queued samples and delivery counters |
| `config-cache.json` (0600) | last good gateway config and its `ETag` |
| `status.json` (0600) | non-secret runtime status read by `telemetry-agent status` |
