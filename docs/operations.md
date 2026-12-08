# Operations

## Requirements

- Linux with systemd, Python 3.14 or newer.
- Network: TCP to each converter (usually port 502) on the isolated device network; HTTPS to the backend.
- A synchronized clock (NTP): the backend rejects signed requests more than 300 s off.

## Install

Most distributions do not ship Python 3.14 yet. [uv](https://docs.astral.sh/uv/) installs it alongside the system
Python without replacing it:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh
sudo UV_PYTHON_INSTALL_DIR=/opt/python uv venv --python 3.14 /opt/telemetry-agent
sudo VIRTUAL_ENV=/opt/telemetry-agent uv pip install telemetry-agent-*.whl    # built with `make build`
sudo ln -s /opt/telemetry-agent/bin/telemetry-agent /usr/local/bin/
```

If the distribution already provides Python 3.14, `python3.14 -m venv /opt/telemetry-agent` works as well.

## Enroll

1. On the backend: register the gateway PC, create an agent and a one-time enrollment grant, register the agent as
   a telemetry gateway and set its scope (e.g. a room).
2. On the gateway PC:

   ```bash
   sudo telemetry-agent enroll --url https://backend.example --agent-uid <uuid>
   ```

   The grant is prompted with hidden input. For automation pass `--grant` or `$TELEMETRY_AGENT_GRANT` with
   `--unattended`. The grant is never written to disk or logs.

| Exit code | Meaning |
|---|---|
| `0` | enrolled |
| `2` | grant invalid, used, revoked or expired |
| `3` | key proof rejected |
| `4` | already enrolled, or conflict on the backend |
| `5` | backend unreachable |

## Run as a service

```bash
sudo telemetry-agent check                    # backend identity, clock skew, a signed heartbeat
sudo telemetry-agent service install --start  # writes /etc/systemd/system/telemetry-agent.service
sudo telemetry-agent service stop | start | uninstall
journalctl -u telemetry-agent -f
```

The unit ([packaging/systemd/telemetry-agent.service](../packaging/systemd/telemetry-agent.service)) runs with
`DynamicUser=yes`, a private state directory and a read-only system.

## Check health

```bash
telemetry-agent status          # exit 0 only while the last heartbeat succeeded
telemetry-agent status --json   # the same, for monitoring
telemetry-agent config show     # the gateway config in use
telemetry-agent poll            # read every source once and print the values; sends nothing
```

`status` shows the heartbeat, config version and origin, upload state, outbox counters (`accepted`,
`duplicate`, `rejected`, `quarantined`, `dropped_overflow`, `dropped_expired`) and each source's last poll.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Heartbeat `401` | agent revoked on the backend, or the clock is more than 300 s off |
| Upload `403` or `409` | the agent is not registered as a gateway, or has no scope |
| A source shows `no_response` on every channel | converter unreachable, or wrong serial settings on the converter |
| One channel `no_response`, others fine | that field device is unpowered, miswired, or at another address |
| `address_conflict` | the source's IP now answers with a different MAC (DHCP change); fix the reservation |
| Values wrong by a factor or sign | wrong `scale`, `type` or `word_order` in the profile; run `telemetry-agent bench` |
| `config` from `file` while a backend is set | the backend has no config endpoint yet (`404`), and `config_source = "auto"` |

## Remove

```bash
sudo telemetry-agent service uninstall
sudo telemetry-agent unenroll        # deletes the identity and queued readings; revoke the agent on the backend
```
