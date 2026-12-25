# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Enrollment with a one-time grant and an Ed25519 key; every backend request is signed.
- Gateway config from the backend with `ETag` revalidation, local-file fallback and an offline cache.
- Modbus TCP and RTU-over-TCP sources (function codes 3 and 4), decoded with device-profile read maps; reads
  of one device merged into few requests, with automatic fallback.
- Durable SQLite outbox and batched uploads with per-sample acknowledgement, backoff and batch splitting.
- Heartbeat, status file and `status` / `check` commands.
- Discovery: `discover network` and `discover units`, periodic scans, and answers to staff scan requests.
- `bench` command to test a draft device profile against a device.
- systemd service install and control.
- CI: pull requests that change the docs are checked against the Lab Mango docs site, which rebuilds after the merge.

### Changed

- Requires Python 3.14. Sample ids use the standard library's `uuid.uuid7()`; the hand-written
  implementation is removed.
- Named `telemetry-agent` (package `telemetry_agent`), independent of the backend's name.
- Source code grouped into `backend`, `config`, `sources`, `modbus`, `pipeline`, `discovery`, `runtime` and `cli`.
