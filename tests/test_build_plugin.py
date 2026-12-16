"""Tests for platform-specific plugin release construction helpers."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

SCRIPT = Path(__file__).parents[1] / "scripts" / "build_plugin.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("build_plugin", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_platform_tag_normalizes_supported_machine() -> None:
    module = load_script()
    with (
        patch.object(module.platform, "system", return_value="Darwin"),
        patch.object(module.platform, "machine", return_value="arm64"),
    ):
        assert module.platform_tag() == "macos-arm64"


def test_windows_release_paths_gain_executable_suffix(tmp_path: Path) -> None:
    module = load_script()
    plugin = tmp_path / "plugin"
    (plugin / "hooks").mkdir(parents=True)
    mcp = {
        "mcpServers": {
            "budgetrail": {
                "command": "./runtime/bin/budgetrail-runtime",
                "args": ["mcp"],
            }
        }
    }
    hook = {
        "hooks": {
            "SessionEnd": [
                {
                    "hooks": [
                        {
                            "command": '/bin/sh "${PLUGIN_ROOT}/runtime/launch.sh" '
                            "hook --harness codex"
                        }
                    ]
                }
            ]
        }
    }
    for relative in ("mcp.json", ".mcp.json"):
        (plugin / relative).write_text(json.dumps(mcp), encoding="utf-8")
    for relative in ("hooks/codex.json", "hooks/hooks.json"):
        (plugin / relative).write_text(json.dumps(hook), encoding="utf-8")

    module._add_windows_suffix(plugin)

    updated_mcp = json.loads((plugin / "mcp.json").read_text(encoding="utf-8"))
    updated_hook = json.loads((plugin / "hooks/codex.json").read_text(encoding="utf-8"))
    assert updated_mcp["mcpServers"]["budgetrail"]["command"] == (
        "./runtime/bin/budgetrail-runtime.exe"
    )
    assert "budgetrail-runtime.exe" in updated_hook["hooks"]["SessionEnd"][0]["hooks"][0]["command"]
