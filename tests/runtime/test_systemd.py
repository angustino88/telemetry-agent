from telemetry_agent.runtime.systemd import render_unit
from tests.support import REPO_ROOT

PACKAGED_UNIT = REPO_ROOT / "packaging" / "systemd" / "telemetry-agent.service"


def test_packaged_unit_matches_generated_unit():
    """The unit shipped in packaging/ is what `service install` writes for the documented install path."""
    expected = render_unit("/opt/telemetry-agent/bin/telemetry-agent")
    assert PACKAGED_UNIT.read_text() == expected


def test_unit_is_hardened():
    unit = render_unit("/usr/bin/telemetry-agent")
    for directive in (
        "DynamicUser=yes",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "StateDirectory=telemetry-agent",
    ):
        assert directive in unit
