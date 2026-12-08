# telemetry-agent

A telemetry gateway agent. It runs on a dedicated gateway PC (for example one per room), polls field devices
(temperature, humidity and power meters) over Modbus, and pushes signed readings to a backend. The backend owns
the configuration and decides what each reading is about; the agent only reports
"source *S*, channel *C*, value *V* at time *T*".

```
field devices ──RS485──▶ converter (Modbus TCP) ──▶ gateway PC: telemetry-agent ──signed HTTPS──▶ backend
```

The backend it speaks to today is [Lab Mango](docs/backend-protocol.md). The agent is a separate program with
its own release cycle; only the wire protocol is shared.

## Features

- **Configured by the backend**: downloads what to poll, revalidates with `ETag`, works offline from a cache.
- **Modbus TCP and RTU-over-TCP** (function codes 3 and 4), with reads of one device merged into few requests.
- **Never loses or invents data**: every sample is on disk before it is sent; silent channels are reported as
  `no_response`, never as `0`; retries are deduplicated by the backend.
- **Commissioning tools**: find converters and RS485 addresses, and bench-test a device profile before approval.
- **Small footprint**: Python 3.14+, one runtime dependency (`cryptography`), runs as a hardened systemd service.

## Quick start

```bash
# Python 3.14 via uv (see docs/operations.md for details)
sudo UV_PYTHON_INSTALL_DIR=/opt/python uv venv --python 3.14 /opt/telemetry-agent
sudo VIRTUAL_ENV=/opt/telemetry-agent uv pip install telemetry-agent-*.whl
sudo ln -s /opt/telemetry-agent/bin/telemetry-agent /usr/local/bin/

sudo telemetry-agent enroll --url https://backend.example --agent-uid <uuid>   # grant prompted, never stored
sudo telemetry-agent check                                                     # identity, clock, heartbeat
sudo telemetry-agent service install --start
telemetry-agent status
```

## Documentation

| Topic | |
|---|---|
| [Operations](docs/operations.md) | install, enroll, run as a service, status, troubleshooting |
| [Configuration](docs/configuration.md) | every setting, the gateway config document, the state directory |
| [Commissioning](docs/commissioning.md) | discover converters and addresses, bench-test device profiles |
| [Architecture](docs/architecture.md) | components, data flow, design decisions, limitations |
| [Backend protocol](docs/backend-protocol.md) | endpoints, signing, wire limits, compatibility |

## Development

```bash
uv sync
make check      # lint, format check, type check, tests
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the layout and conventions, and [CHANGELOG.md](CHANGELOG.md).
