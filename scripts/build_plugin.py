"""Build a platform-specific, no-Python-required BudgetRail plugin archive."""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_SOURCE = PROJECT_ROOT / "plugin"


def platform_tag() -> str:
    """Return the release tag for the current operating system and CPU."""
    systems = {"Darwin": "macos", "Linux": "linux", "Windows": "windows"}
    machines = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "AMD64": "x64"}
    try:
        system = systems[platform.system()]
        machine = machines[platform.machine()]
    except KeyError as error:
        raise RuntimeError(
            f"Unsupported release platform: {platform.system()} {platform.machine()}"
        ) from error
    return f"{system}-{machine}"


def _load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.write_text(f"{json.dumps(value, indent=2)}\n", encoding="utf-8")


def _add_windows_suffix(plugin_root: Path) -> None:
    """Adjust staged executable paths for a Windows release."""
    for relative in ("mcp.json", ".mcp.json"):
        path = plugin_root / relative
        value = _load_json(path)
        server = value["mcpServers"]["budgetrail"]
        root_variable = "CLAUDE_PLUGIN_ROOT" if relative == ".mcp.json" else "PLUGIN_ROOT"
        server["command"] = f"${{{root_variable}}}/runtime/bin/budgetrail-runtime.exe"
        server["args"] = ["mcp"]
        _write_json(path, value)

    for relative, harness, root_variable in (
        ("hooks/codex.json", "codex", "PLUGIN_ROOT"),
        ("hooks/hooks.json", "claude", "CLAUDE_PLUGIN_ROOT"),
    ):
        path = plugin_root / relative
        value = _load_json(path)
        for groups in value["hooks"].values():
            for group in groups:
                for hook in group["hooks"]:
                    hook["command"] = (
                        f'"${{{root_variable}}}/runtime/bin/budgetrail-runtime.exe" '
                        f"hook --harness {harness}"
                    )
        _write_json(path, value)


def build(output_directory: Path) -> Path:
    """Build and return one plugin ZIP for the machine running this script."""
    tag = platform_tag()
    executable_name = (
        "budgetrail-runtime.exe" if tag.startswith("windows-") else "budgetrail-runtime"
    )
    output_directory.mkdir(parents=True, exist_ok=True)
    archive = output_directory / f"budgetrail-plugin-{tag}.zip"

    with tempfile.TemporaryDirectory(prefix="budgetrail-build-") as temporary:
        temporary_root = Path(temporary)
        staged_plugin = temporary_root / "budgetrail"
        shutil.copytree(PLUGIN_SOURCE, staged_plugin)
        runtime_directory = staged_plugin / "runtime" / "bin"
        runtime_directory.mkdir(parents=True)

        subprocess.run(
            [
                sys.executable,
                "-m",
                "PyInstaller",
                "--clean",
                "--noconfirm",
                "--onefile",
                "--paths",
                str(PROJECT_ROOT / "src"),
                "--name",
                "budgetrail-runtime",
                "--distpath",
                str(runtime_directory),
                "--workpath",
                str(temporary_root / "work"),
                "--specpath",
                str(temporary_root / "spec"),
                str(PROJECT_ROOT / "scripts" / "runtime_entry.py"),
            ],
            cwd=PROJECT_ROOT,
            check=True,
        )
        executable = runtime_directory / executable_name
        if not executable.is_file():
            raise RuntimeError(f"PyInstaller did not create {executable}")
        if tag.startswith("windows-"):
            _add_windows_suffix(staged_plugin)

        archive.unlink(missing_ok=True)
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(staged_plugin.rglob("*")):
                if path.is_file():
                    bundle.write(path, Path("budgetrail") / path.relative_to(staged_plugin))
    return archive


def main() -> int:
    """Parse release options and create a platform archive."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-directory",
        type=Path,
        default=PROJECT_ROOT / "dist",
        help="Directory for the release ZIP (default: dist).",
    )
    args = parser.parse_args()
    archive = build(args.output_directory.resolve())
    print(f"Built {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
