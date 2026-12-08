# Contributing

## Setup

Requires [uv](https://docs.astral.sh/uv/) and Python 3.14+ (uv installs it if missing).

```bash
uv sync                      # creates .venv with the package (editable) and dev tools
uvx pre-commit install      # optional: run lint and format on every commit
```

## Everyday commands

| Command | What it does |
|---|---|
| `make check` | everything CI runs: lint, format check, type check, tests |
| `make test` | tests |
| `make cov` | tests with a coverage report |
| `make fmt` | format and apply safe lint fixes |
| `make typecheck` | `mypy --strict` on `src/` |
| `make build` | wheel and sdist into `dist/` |

## Layout

```
src/telemetry_agent/
  backend/     HTTP client, identity and signing, enrollment, config sync, uploader
  config/      agent settings and the backend-owned gateway config
  sources/     one adapter per source kind (modbus_tcp)
  modbus/      Modbus client, register decoding, profile bench test
  pipeline/    samples and the durable outbox
  discovery/   subnet and unit-ID scans, ARP lookups
  runtime/     the long-running service, systemd integration
  cli/         one module per command group
tests/          mirrors src/; shared fakes in tests/support, fixtures in tests/conftest.py
docs/           operations, configuration, commissioning, architecture, backend protocol
examples/       settings template, gateway config, device profile
packaging/      systemd unit
```

See [docs/architecture.md](docs/architecture.md) for how the parts fit together.

## Conventions

- **Imports** are absolute (`from telemetry_agent.backend.client import ...`); relative imports are rejected by lint.
- **Types**: `src/` passes `mypy --strict`. Annotate new code fully.
- **Tests** live next to the matching package under `tests/`. Use the `backend`, `modbus_server` and
  `converter_port` fixtures instead of starting servers by hand. Tests must not need network access beyond
  localhost.
- **Never** log or persist enrollment grants or private keys.
- **Wire protocol**: the `labmango-…` signing labels and the payload shapes in
  [docs/backend-protocol.md](docs/backend-protocol.md) are defined by the backend. Change them only together with it.
- **Dependencies**: the runtime depends on `cryptography` only. A new runtime dependency needs a stated reason in
  the pull request.

## Pull requests

- Keep each change focused; describe what changed and how it was verified.
- `make check` must pass. Add or update tests for behaviour changes, and docs for user-visible changes.
- Add an entry under `[Unreleased]` in [CHANGELOG.md](CHANGELOG.md).
