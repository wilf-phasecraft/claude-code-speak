import json
from pathlib import Path

import pytest

HOOKS_JSON = Path(__file__).resolve().parent.parent / "hooks" / "hooks.json"


def test_all_events_registered():
    hooks = json.loads(HOOKS_JSON.read_text())["hooks"]
    assert set(hooks) == {"Stop", "PreToolUse", "Notification",
                          "UserPromptSubmit", "SessionStart", "SessionEnd"}
    for blocks in hooks.values():
        for hook in blocks[0]["hooks"]:
            assert hook["type"] == "command" and "scripts/speak.py" in hook["command"]


def test_mode_gated_events_declare_modes():
    hooks = json.loads(HOOKS_JSON.read_text())["hooks"]
    assert "--modes=B,C" in hooks["PreToolUse"][0]["hooks"][0]["command"]
    assert "--modes=C" in hooks["Notification"][0]["hooks"][0]["command"]
    assert "--modes" not in hooks["Stop"][0]["hooks"][0]["command"]


@pytest.mark.parametrize("mode, argv, expected", [
    ("A", ["speak.py", "--modes=B,C"], False),
    ("B", ["speak.py", "--modes=B,C"], True),
    ("B", ["speak.py", "--modes=C"], False),
    ("A", ["speak.py"], True),
])
def test_mode_gate(voice_home, write_config, mode, argv, expected):
    from scripts import speak

    write_config({"enabled": True, "mode": mode})
    assert speak._mode_gate_passes(argv) is expected


def test_mode_gate_blocks_when_disabled(voice_home, write_config):
    from scripts import speak

    write_config({"enabled": False, "mode": "C"})
    assert speak._mode_gate_passes(["speak.py", "--modes=C"]) is False
