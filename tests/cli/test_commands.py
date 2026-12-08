import json

from telemetry_agent.cli import main
from tests.support import EXAMPLES


def _config_file(tmp_path, port):
    document = json.loads((EXAMPLES / "gateway-config.json").read_text())
    source = document["data"]["sources"][0]
    source["settings"].update(host="127.0.0.1", port=port, request_timeout_ms=300)
    document["data"]["sources"] = [source]
    path = tmp_path / "gateway-config.json"
    path.write_text(json.dumps(document))
    return path


def test_poll_reads_every_channel_once(tmp_path, capsys, converter_port):
    config = _config_file(tmp_path, converter_port)
    assert main(["--state-dir", str(tmp_path / "state"), "poll", "--config", str(config)]) == 0
    (source,) = json.loads(capsys.readouterr().out)
    assert source["device_uid"] == "A4:CF:12:9B:00:21"
    assert source["error"] is None
    assert {r["metric"]: r["value"] for r in source["readings"]} == {
        "power_w": "1830.5",
        "temperature_c": "24.1",
        "humidity_percent": "55.2",
    }


def test_poll_unknown_source_and_missing_config(tmp_path, capsys, converter_port):
    config = _config_file(tmp_path, converter_port)
    state = str(tmp_path / "state")
    assert main(["--state-dir", state, "poll", "--config", str(config), "--source", "nope"]) == 1
    assert "No source 'nope'" in capsys.readouterr().err
    assert main(["--state-dir", state, "poll"]) == 1
    assert "No cached config" in capsys.readouterr().err


def test_config_show_from_local_file(tmp_path, capsys):
    settings = tmp_path / "agent.toml"
    settings.write_text(f'config_source = "file"\nlocal_config = "{EXAMPLES / "gateway-config.json"}"\n')
    assert main(["--settings", str(settings), "--state-dir", str(tmp_path / "state"), "config", "show"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["data"]["config_version"] == 17
    assert "from file" in captured.err


def test_config_show_without_any_config(tmp_path, capsys):
    settings = tmp_path / "agent.toml"
    settings.write_text('config_source = "file"\nlocal_config = "/nonexistent/gateway.json"\n')
    assert main(["--settings", str(settings), "--state-dir", str(tmp_path / "state"), "config", "show"]) == 1
    assert "local config" in capsys.readouterr().err


def test_unenroll_removes_local_state(backend, tmp_path, capsys):
    state = tmp_path / "state"
    args = ["--url", backend.url, "--agent-uid", backend.agent_uid, "--grant", backend.grant, "--unattended"]
    assert main(["--state-dir", str(state), "enroll", *args]) == 0
    assert (state / "identity.json").exists()
    assert main(["--state-dir", str(state), "unenroll", "--yes"]) == 0
    assert not (state / "identity.json").exists()
    assert main(["--state-dir", str(state), "unenroll", "--yes"]) == 0
    assert "Not enrolled" in capsys.readouterr().out


def test_enroll_without_grant_in_unattended_mode(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("TELEMETRY_AGENT_GRANT", raising=False)
    code = main(["--state-dir", str(tmp_path), "enroll", "--url", "http://x", "--agent-uid", "u", "--unattended"])
    assert code == 2
    assert "No grant given" in capsys.readouterr().err
