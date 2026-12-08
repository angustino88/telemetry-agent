import pytest

from telemetry_agent import __version__
from telemetry_agent.cli import build_parser, main

COMMANDS = {"enroll", "unenroll", "run", "status", "check", "config", "poll", "bench", "discover", "service"}


def test_every_command_is_registered():
    subparsers = next(action for action in build_parser()._actions if action.dest == "command")
    assert set(subparsers.choices) == COMMANDS


def test_version(capsys):
    with pytest.raises(SystemExit) as raised:
        main(["--version"])
    assert raised.value.code == 0
    assert capsys.readouterr().out.strip() == f"telemetry-agent {__version__}"


def test_status_without_enrollment(tmp_path, capsys):
    assert main(["--state-dir", str(tmp_path), "status"]) == 1
    assert "Not enrolled" in capsys.readouterr().out


def test_invalid_settings_file_is_reported(tmp_path, capsys):
    settings = tmp_path / "agent.toml"
    settings.write_text('config_source = "nowhere"\n')
    assert main(["--settings", str(settings), "status"]) == 2
    assert "config_source" in capsys.readouterr().err
