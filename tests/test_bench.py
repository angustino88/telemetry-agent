import asyncio
import json
import threading

import pytest
from fakes import FakeModbusDevice, float_words

from labmango_telemetry.bench import BenchError, alternatives, load_draft, parse_expectations, run_bench
from labmango_telemetry.cli import main
from labmango_telemetry.profiles import parse_read_entry

PROBE = {
    "temperature_c": {"function_code": 3, "register": 0, "type": "int16", "scale": 0.1},
    "humidity_percent": {"function_code": 3, "register": 1, "type": "uint16", "scale": 0.1},
}


def serve(device):
    holder = {}

    async def run():
        holder["port"] = await device.start()
        holder["event"] = asyncio.Event()
        await holder["event"].wait()
        await device.stop()

    loop = asyncio.new_event_loop()
    threading.Thread(target=lambda: loop.run_until_complete(run()), daemon=True).start()
    while "event" not in holder:
        pass
    return holder["port"], lambda: loop.call_soon_threadsafe(holder["event"].set)


def test_alternatives_show_common_mistakes():
    spec = parse_read_entry({"function_code": 3, "register": 0, "type": "float32", "scale": 1})
    high, low = float_words(1830.5)
    assert alternatives(spec, [high, low]) == {"word_order=little": format(_swap(high, low), "")}
    probe = parse_read_entry(PROBE["temperature_c"])
    assert alternatives(probe, [0xFF9C]) == {"type=uint16": "6543.6", "unscaled": "-100"}


def _swap(high, low):
    from labmango_telemetry.profiles import decode, format_value

    return format_value(decode(parse_read_entry({"function_code": 3, "register": 0, "type": "float32"}), [low, high]))


def test_load_draft_and_expectations(tmp_path):
    body = tmp_path / "es35.json"
    body.write_text(json.dumps({"key": "es35_sw", "protocol": "modbus", "read_map": PROBE}))
    assert load_draft(body) == ("es35_sw", PROBE)
    bare = tmp_path / "meter.json"
    bare.write_text(json.dumps(PROBE))
    assert load_draft(bare) == ("meter", PROBE)
    assert parse_expectations(["temperature_c=24.1"]) == {"temperature_c": 24.1}
    with pytest.raises(BenchError):
        parse_expectations(["temperature_c"])


def test_run_bench_compares_with_reference():
    async def scenario():
        device = FakeModbusDevice({2: {0: 241, 1: 552}})
        port = await device.start()
        try:
            return await run_bench(
                host="127.0.0.1",
                port=port,
                framing="mbap",
                unit_id=2,
                read_map=PROBE,
                samples=2,
                interval_s=0,
                expected={"temperature_c": 24.0, "humidity_percent": 60.0},
            )
        finally:
            await device.stop()

    temperature, humidity = asyncio.run(scenario())
    assert temperature.raw == [[241], [241]] and temperature.decoded == ["24.1", "24.1"]
    assert temperature.passed and temperature.deviation_percent == pytest.approx(0.417, abs=0.001)
    assert humidity.decoded == ["55.2", "55.2"] and humidity.passed is False


def test_cli_bench_writes_record(tmp_path, capsys):
    port, stop = serve(FakeModbusDevice({2: {0: 241, 1: 552}}))
    draft = tmp_path / "es35_sw.json"
    draft.write_text(json.dumps({"key": "es35_sw", "read_map": PROBE}))
    output = tmp_path / "record.json"
    try:
        code = main(
            [
                "bench",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--unit",
                "2",
                "--profile",
                str(draft),
                "--samples",
                "1",
                "--expect",
                "temperature_c=24.1",
                "--output",
                str(output),
            ]
        )
    finally:
        stop()
    assert code == 0
    assert "temperature_c" in capsys.readouterr().out
    record = json.loads(output.read_text())
    assert record["profile_key"] == "es35_sw" and record["all_passed"] is True
    assert record["device"] == {"host": "127.0.0.1", "port": port, "framing": "mbap", "unit_id": 2}


def test_cli_bench_unreachable_device_fails(tmp_path):
    draft = tmp_path / "p.json"
    draft.write_text(json.dumps(PROBE))
    assert (
        main(
            [
                "bench",
                "--host",
                "127.0.0.1",
                "--port",
                "1",
                "--unit",
                "1",
                "--profile",
                str(draft),
                "--samples",
                "1",
                "--timeout",
                "0.2",
            ]
        )
        == 1
    )
