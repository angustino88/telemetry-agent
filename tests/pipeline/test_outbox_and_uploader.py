import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from telemetry_agent.backend.client import Response, TransportError
from telemetry_agent.backend.uploader import BackoffRequired, Uploader, batch_items, encode_batch
from telemetry_agent.pipeline.outbox import Outbox
from telemetry_agent.pipeline.samples import Reading, build_samples


def sample(uid="src", observed_at=None, readings=None):
    observed_at = observed_at or datetime.now(UTC)
    readings = readings or [Reading(1, "ok", "1.5"), Reading(2, "no_response")]
    return build_samples(uid, observed_at, 3, readings)


def test_sample_ids_are_time_ordered_uuid7():
    first, second = sample()[0].sample_id, sample()[0].sample_id
    assert first.version == 7
    assert first < second  # the standard library keeps UUIDv7 monotonic within a process


def test_wire_format_never_sends_zero_for_missing_value():
    (item,) = sample()
    wire = item.to_wire()
    assert wire["readings"] == [{"channel_id": 1, "value": "1.5"}, {"channel_id": 2, "status": "no_response"}]
    assert wire["observed_at"].endswith("Z")
    assert wire["config_version"] == 3


def test_large_source_splits_into_operations_of_200():
    readings = [Reading(i, "ok", "1") for i in range(1, 451)]
    samples = sample(readings=readings)
    assert [len(s.readings) for s in samples] == [200, 200, 50]
    assert len({s.sample_id for s in samples}) == 3


def test_outbox_bounds_and_counters(tmp_path):
    outbox = Outbox(tmp_path / "o.sqlite", max_samples=3, max_age_s=3600)
    for _ in range(5):
        outbox.put(sample())
    assert outbox.depth() == 3
    assert outbox.counters()["dropped_overflow"] == 2
    old = sample(observed_at=datetime.now(UTC) - timedelta(hours=2))
    outbox.put(old)
    assert outbox.expire() >= 1
    assert outbox.counters()["dropped_expired"] >= 1
    items = outbox.peek(10)
    outbox.ack({items[0].seq: "accepted"})
    assert outbox.depth() == len(items) - 1
    assert outbox.counters()["accepted"] == 1


def test_outbox_survives_reopen(tmp_path):
    path = tmp_path / "o.sqlite"
    outbox = Outbox(path)
    outbox.put(sample())
    outbox.close()
    assert Outbox(path).depth() == 1


def test_batch_respects_byte_limit(tmp_path):
    outbox = Outbox(tmp_path / "o.sqlite")
    for _ in range(10):
        outbox.put(sample())
    items = outbox.peek(10)
    one = len(encode_batch(items[:1]))
    batch = batch_items(items, max_operations=500, max_bytes=one * 3)
    assert 1 <= len(batch) < 10
    assert len(encode_batch(batch)) <= one * 3
    json.loads(encode_batch(batch))


class ScriptedClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def request(self, method, path, *, body=None, headers=None, signed=True):
        payload = json.loads(body)
        self.calls.append(len(payload["operations"]))
        return self.handler(payload)


def ok_response(payload, version=1, status="accepted"):
    results = [{"status": status, "errors": []} for _ in payload["operations"]]
    return Response(200, json.dumps({"data": {"results": results, "config_version": version}}).encode())


def run_drain(tmp_path, handler, count=4, **kwargs):
    outbox = Outbox(tmp_path / "o.sqlite")
    for _ in range(count):
        outbox.put(sample())
    client = ScriptedClient(handler)
    uploader = Uploader(client, outbox, **kwargs)
    return uploader, outbox, client


def test_success_acks_everything_and_reports_config_version(tmp_path):
    versions = []
    uploader, outbox, client = run_drain(
        tmp_path, lambda p: ok_response(p, version=9), on_config_version=versions.append
    )
    assert asyncio.run(uploader.drain()) == 4
    assert outbox.depth() == 0
    assert versions == [9]
    assert client.calls == [4]


def test_rejected_and_partial_are_final(tmp_path):
    def handler(payload):
        results = [
            {"status": "rejected", "errors": [{"code": "source_not_claimed"}]},
            {"status": "partially_accepted", "errors": [{"code": "channel_not_bound", "reading": 1}]},
        ]
        return Response(200, json.dumps({"data": {"results": results, "config_version": 1}}).encode())

    uploader, outbox, _ = run_drain(tmp_path, handler, count=2)
    asyncio.run(uploader.drain())
    counters = outbox.counters()
    assert outbox.depth() == 0
    assert counters["rejected"] == 1
    assert counters["partially_accepted"] == 1


@pytest.mark.parametrize("status", [401, 409, 429, 503])
def test_transient_failures_keep_samples(tmp_path, status):
    uploader, outbox, _ = run_drain(tmp_path, lambda p: Response(status, b"{}", {"retry-after": "7"}))
    with pytest.raises(BackoffRequired) as raised:
        asyncio.run(uploader.drain())
    assert outbox.depth() == 4
    if status == 429:
        assert raised.value.retry_after == 7
    assert uploader.backoff_delay(raised.value.retry_after) >= (raised.value.retry_after or 0)


def test_network_error_keeps_samples(tmp_path):
    def handler(payload):
        raise TransportError("down")

    uploader, outbox, _ = run_drain(tmp_path, handler)
    with pytest.raises(BackoffRequired):
        asyncio.run(uploader.drain())
    assert outbox.depth() == 4


def test_413_splits_batch(tmp_path):
    uploader, outbox, client = run_drain(
        tmp_path, lambda p: Response(413, b"{}") if len(p["operations"]) > 1 else ok_response(p)
    )
    asyncio.run(uploader.drain())
    assert outbox.depth() == 0
    assert client.calls == [4, 2, 1, 1, 2, 1, 1]


def test_422_isolates_and_quarantines_bad_sample(tmp_path):
    def handler(payload):
        bad = any(op["data"]["readings"][0]["channel_id"] == 999 for op in payload["operations"])
        return Response(422, b'{"error":{"code":"validation_failed"}}') if bad else ok_response(payload)

    outbox = Outbox(tmp_path / "o.sqlite")
    for _ in range(3):
        outbox.put(sample())
    outbox.put(sample(readings=[Reading(999, "ok", "1")]))
    uploader = Uploader(ScriptedClient(handler), outbox)
    asyncio.run(uploader.drain())
    assert outbox.depth() == 0
    assert outbox.counters()["quarantined"] == 1
    assert outbox.counters()["accepted"] == 3


def test_malformed_response_keeps_samples(tmp_path):
    uploader, outbox, _ = run_drain(tmp_path, lambda p: Response(200, b'{"data":{"results":[]}}'))
    with pytest.raises(BackoffRequired):
        asyncio.run(uploader.drain())
    assert outbox.depth() == 4
