"""Enroll against a fake backend, run the service against a fake Modbus converter, check what arrives."""

import asyncio
import json

import pytest
from conftest import EXAMPLES
from fakes import FakeBackend, FakeModbusDevice, float_words

from labmango_telemetry.cli import main
from labmango_telemetry.enrollment import EXIT_CONFLICT, EXIT_INVALID_GRANT, EXIT_UNREACHABLE
from labmango_telemetry.identity import Identity
from labmango_telemetry.service import Service
from labmango_telemetry.settings import Settings


@pytest.fixture
def backend():
    fake = FakeBackend()
    url = fake.start()
    fake.url = url
    yield fake
    fake.stop()


def enroll(backend, state_dir, grant=None):
    return main(
        [
            "--state-dir",
            str(state_dir),
            "enroll",
            "--url",
            backend.url,
            "--agent-uid",
            backend.agent_uid,
            "--grant",
            grant or backend.grant,
            "--unattended",
        ]
    )


def test_enroll_exit_codes(backend, tmp_path):
    assert enroll(backend, tmp_path, grant="eg_wrong") == EXIT_INVALID_GRANT
    assert enroll(backend, tmp_path) == 0
    identity = Identity.load(tmp_path)
    assert identity.backend_id == "dept_test" and identity.agent_uid == backend.agent_uid
    assert "eg_" not in (tmp_path / "identity.json").read_text()
    assert enroll(backend, tmp_path) == EXIT_CONFLICT
    assert (
        main(
            [
                "--state-dir",
                str(tmp_path / "x"),
                "enroll",
                "--url",
                "http://127.0.0.1:9",
                "--agent-uid",
                backend.agent_uid,
                "--grant",
                "eg_x",
                "--unattended",
            ]
        )
        == EXIT_UNREACHABLE
    )


def test_check_command_signs_heartbeat(backend, tmp_path):
    assert enroll(backend, tmp_path) == 0
    assert main(["--state-dir", str(tmp_path), "check"]) == 0
    assert backend.heartbeats == 1


def run_service(settings, identity, seconds):
    async def scenario():
        service = Service(settings, identity)
        task = asyncio.create_task(service.run())
        await asyncio.sleep(seconds)
        service.stop()
        await task
        return service

    return asyncio.run(scenario())


def converter_config(port, version=17):
    document = json.loads((EXAMPLES / "gateway-config.json").read_text())["data"]
    source = document["sources"][0]
    source["settings"].update(host="127.0.0.1", port=port, request_timeout_ms=300)
    document.update(config_version=version, sources=[source], poll_interval_s=1, push_interval_s=1)
    return document


def start_device():
    async def boot():
        device = FakeModbusDevice({1: dict(enumerate(float_words(1830.5))), 2: {0: 241, 1: 552}})
        return device, await device.start()

    # Serve the device from its own event loop in a background thread.
    import threading

    ready = {}
    loop = asyncio.new_event_loop()

    def serve():
        asyncio.set_event_loop(loop)
        ready["device"], ready["port"] = loop.run_until_complete(boot())
        loop.run_forever()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    while "port" not in ready:
        pass
    return ready["device"], ready["port"], loop


def test_service_polls_and_uploads_with_server_config(backend, tmp_path):
    _device, port, loop = start_device()
    backend.config = converter_config(port)
    assert enroll(backend, tmp_path) == 0
    settings = Settings(state_dir=tmp_path, heartbeat_interval_s=30, verify_source_mac=False, config_refresh_s=1)
    run_service(settings, Identity.load(tmp_path), 3.5)
    loop.call_soon_threadsafe(loop.stop)

    assert backend.heartbeats >= 1
    assert len(backend.operations) >= 2
    operation = backend.operations[0]
    assert operation["device_uid"] == "A4:CF:12:9B:00:21" and operation["config_version"] == 17
    values = {r["channel_id"]: r.get("value") for r in operation["readings"]}
    assert values == {101: "1830.5", 102: "24.1", 103: "55.2"}
    assert len({op["sample_id"] for op in backend.operations}) == len(backend.operations)
    status = json.loads((tmp_path / "status.json").read_text())
    # Stopping mid-cycle may leave the newest sample queued or unacknowledged; it is retried next start.
    assert 2 <= status["upload"]["counters"]["accepted"] <= len(backend.operations)
    assert status["config"]["origin"] == "server" and status["upload"]["queued"] <= 1
    assert "private_key" not in json.dumps(status)
    # Later fetches revalidate with the server's ETag and get 304.
    assert ("GET", "/agent/telemetry/config", 200) in backend.requests
    assert ("GET", "/agent/telemetry/config", 304) in backend.requests
    assert json.loads((tmp_path / "config-cache.json").read_text())["etag"].startswith('"')


def test_service_falls_back_to_local_file_and_survives_outage(backend, tmp_path):
    _device, port, loop = start_device()
    backend.serve_config = False
    backend.ingest_status = [503]  # first upload fails: samples must wait in the outbox, then arrive
    local = tmp_path / "gateway.json"
    local.write_text(json.dumps({"data": converter_config(port, version=4)}))
    assert enroll(backend, tmp_path / "state") == 0
    settings = Settings(
        state_dir=tmp_path / "state", local_config=local, heartbeat_interval_s=30, verify_source_mac=False
    )
    run_service(settings, Identity.load(tmp_path / "state"), 4.5)
    loop.call_soon_threadsafe(loop.stop)

    assert ("POST", "/agent/telemetry/samples/bulk", 503) in backend.requests
    assert backend.operations and backend.operations[0]["config_version"] == 4
    assert main(["--state-dir", str(tmp_path / "state"), "status"]) in (0, 1)


def test_service_reports_discovered_devices(backend, tmp_path, monkeypatch):
    from labmango_telemetry import netcheck

    _device, port, loop = start_device()
    table = tmp_path / "arp"
    table.write_text("IP address HW type Flags HW address Mask Device\n127.0.0.1 0x1 0x2 a4:cf:12:9b:00:42 * lo\n")
    monkeypatch.setattr(netcheck, "ARP_TABLE", table)
    backend.config = converter_config(port)
    assert enroll(backend, tmp_path / "state") == 0
    settings = Settings(
        state_dir=tmp_path / "state",
        heartbeat_interval_s=30,
        verify_source_mac=False,
        discovery_networks=["127.0.0.1/32"],
        discovery_port=port,
    )
    run_service(settings, Identity.load(tmp_path / "state"), 2.0)
    loop.call_soon_threadsafe(loop.stop)
    assert backend.discovered["A4:CF:12:9B:00:42"]["address"] == f"127.0.0.1:{port}"
    status = json.loads((tmp_path / "state" / "status.json").read_text())
    assert status["discovery"]["new"] == 1


def test_service_answers_staff_scan_requests_with_a_probe(backend, tmp_path):
    _device, port, loop = start_device()  # units 1 and 2 hold registers; the fake answers every unit
    backend.config = converter_config(port)
    backend.config["scans"] = [{"device_uid": "A4:CF:12:9B:00:21", "kind": "modbus_tcp", "address": "127.0.0.1"}]
    assert enroll(backend, tmp_path / "state") == 0
    settings = Settings(
        state_dir=tmp_path / "state",
        heartbeat_interval_s=30,
        verify_source_mac=False,
        config_refresh_s=1,
        scan_units="1-4",
        scan_timeout_s=0.2,
    )
    run_service(settings, Identity.load(tmp_path / "state"), 3.0)
    loop.call_soon_threadsafe(loop.stop)
    reported = backend.discovered["A4:CF:12:9B:00:21"]
    # Port comes from the source's settings because the scan address is a bare host.
    assert reported["probe"] == {"unit_ids": [1, 2, 3, 4]} and reported["address"] == f"127.0.0.1:{port}"
    assert backend.config["scans"] == []  # the backend cleared the request; it was answered once
    status = json.loads((tmp_path / "state" / "status.json").read_text())
    assert status["last_scan"]["unit_ids"] == [1, 2, 3, 4]
