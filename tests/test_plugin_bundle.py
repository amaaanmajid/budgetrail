"""Validate the installable Codex and Claude Code plugin bundle."""

import json
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).parents[1] / "plugin"


def load(relative: str) -> dict[str, Any]:
    value = json.loads((PLUGIN_ROOT / relative).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def test_plugin_manifests_and_mcp_files_are_valid_json() -> None:
    portable = load("plugin.json")
    codex = load(".codex-plugin/plugin.json")
    claude = load(".claude-plugin/plugin.json")
    portable_mcp = load("mcp.json")
    claude_mcp = load(".mcp.json")

    assert portable["name"] == codex["name"] == claude["name"] == "budgetrail"
    assert portable["extensions"]["com.openai"]["hooks"] == "./hooks/codex.json"
    portable_server = portable_mcp["mcpServers"]["budgetrail"]
    claude_server = claude_mcp["mcpServers"]["budgetrail"]
    assert portable_server == {
        "type": "stdio",
        "command": "/bin/sh",
        "args": ["${PLUGIN_ROOT}/runtime/launch.sh", "mcp"],
    }
    assert claude_server == {
        "command": "/bin/sh",
        "args": ["${CLAUDE_PLUGIN_ROOT}/runtime/launch.sh", "mcp"],
    }


def test_hooks_store_nothing_until_set_budget() -> None:
    for relative, harness in (("hooks/codex.json", "codex"), ("hooks/hooks.json", "claude")):
        configuration = load(relative)
        hooks = configuration["hooks"]
        expected = {
            "PreToolUse",
            "PostToolUse",
            "Stop",
            "SubagentStart",
            "SubagentStop",
            "SessionEnd",
        }
        if harness == "codex":
            expected.add("PostModelRequest")
        assert set(hooks) == expected
        assert hooks["PreToolUse"][0]["matcher"].endswith("__set_budget") or hooks["PreToolUse"][0][
            "matcher"
        ].endswith("__set_budget$")
        command = hooks["PreToolUse"][0]["hooks"][0]["command"]
        expected_root = "CLAUDE_PLUGIN_ROOT" if harness == "claude" else "PLUGIN_ROOT"
        assert command == (
            f'/bin/sh "${{{expected_root}}}/runtime/launch.sh" hook --harness {harness}'
        )
        assert hooks["PostToolUse"][0]["matcher"] == "*"
        assert hooks["SubagentStart"][0]["matcher"] == "*"
        assert hooks["SubagentStop"][0]["matcher"] == "*"


def test_all_referenced_plugin_files_exist() -> None:
    portable = load("plugin.json")
    hook_path = portable["extensions"]["com.openai"]["hooks"].removeprefix("./")

    assert (PLUGIN_ROOT / hook_path).is_file()
    assert (PLUGIN_ROOT / "mcp.json").is_file()
    assert (PLUGIN_ROOT / "runtime/launch.sh").is_file()
    assert (PLUGIN_ROOT / "hooks/hooks.json").is_file()
    assert (PLUGIN_ROOT / "skills/budget-control/SKILL.md").is_file()
