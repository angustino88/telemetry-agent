import json

import pytest

from telemetry_agent.config.gateway import ConfigError, load_config_cache, parse_gateway_config, save_config_cache
from tests.support import EXAMPLES


def example():
    return json.loads((EXAMPLES / "gateway-config.json").read_text())


def test_parses_proposal_example():
    config = parse_gateway_config(example())
    assert config.config_version == 17
    assert config.scope == {"type": "room", "id": 3}
    assert [s.device_uid for s in config.sources] == ["A4:CF:12:9B:00:21", "A4:CF:12:9B:00:35"]
    assert config.channel_count == 6
    assert config.profiles["es35_sw@1"].read_map["temperature_c"]["scale"] == 0.1


def test_bare_object_is_accepted():
    assert parse_gateway_config(example()["data"]).config_version == 17


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("config_version"),
        lambda d: d.update(poll_interval_s=0),
        lambda d: d["sources"].append(dict(d["sources"][0])),
        lambda d: d["sources"][1]["channels"].append(d["sources"][0]["channels"][0]),
        lambda d: d["sources"][0]["channels"][0].update(channel_id=0),
        lambda d: d["profiles"].update(bad={"protocol": "modbus"}),
    ],
)
def test_rejects_invalid(mutate):
    document = example()["data"]
    mutate(document)
    with pytest.raises(ConfigError):
        parse_gateway_config(document)


def test_cache_roundtrip(tmp_path):
    config = parse_gateway_config(example())
    save_config_cache(tmp_path, config, "server")
    cached, origin = load_config_cache(tmp_path)
    assert origin == "server"
    assert cached.raw == config.raw
    (tmp_path / "config-cache.json").write_text("{broken")
    assert load_config_cache(tmp_path) is None


def test_scans_are_parsed_and_validated():
    document = example()["data"]
    document["scans"] = [{"device_uid": "A4:CF:12:9B:00:21", "kind": "modbus_tcp", "address": "192.168.50.21"}]
    config = parse_gateway_config(document)
    assert config.scans[0].address == "192.168.50.21"
    document["scans"] = [{"kind": "modbus_tcp"}]
    with pytest.raises(ConfigError):
        parse_gateway_config(document)
