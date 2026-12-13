"""Smoke-test a built standalone runtime when a release archive is available."""

import platform
import subprocess
import zipfile
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ROOT = Path(__file__).parents[1]


def current_archive() -> Path:
    systems = {"Darwin": "macos", "Linux": "linux", "Windows": "windows"}
    machines = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "AMD64": "x64"}
    tag = f"{systems[platform.system()]}-{machines[platform.machine()]}"
    return PROJECT_ROOT / "dist" / f"budgetrail-plugin-{tag}.zip"


def test_built_runtime_starts_without_system_python(tmp_path: Path) -> None:
    archive = current_archive()
    if not archive.exists():
        pytest.skip("Build the optional release archive before running this smoke test.")
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(tmp_path)
    runtime_root = tmp_path / "budgetrail" / "runtime"
    executable = runtime_root / "bin" / "budgetrail-runtime"
    if platform.system() == "Windows":
        executable = executable.with_suffix(".exe")
        command = [executable, "--help"]
    else:
        command = ["/bin/sh", runtime_root / "launch.sh", "--help"]

    result = subprocess.run(command, check=True, capture_output=True, text=True)

    assert "{mcp,hook,gateway}" in result.stdout
    assert executable.stat().st_mode & 0o100


def test_built_runtime_exposes_all_budget_tools(tmp_path: Path) -> None:
    archive = current_archive()
    if not archive.exists():
        pytest.skip("Build the optional release archive before running this smoke test.")
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(tmp_path)
    runtime_root = tmp_path / "budgetrail" / "runtime"
    if platform.system() == "Windows":
        command = runtime_root / "bin" / "budgetrail-runtime.exe"
        arguments = ["mcp"]
    else:
        command = Path("/bin/sh")
        arguments = [str(runtime_root / "launch.sh"), "mcp"]

    async def list_tool_names() -> set[str]:
        server = StdioServerParameters(
            command=str(command),
            args=arguments,
            env={"BUDGETRAIL_DATA_DIR": str(tmp_path / "data")},
        )
        async with stdio_client(server) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()
                return {tool.name for tool in (await session.list_tools()).tools}

    assert anyio.run(list_tool_names) == {
        "set_budget",
        "get_budget_status",
        "estimate_task",
        "checkpoint_budget",
        "reduce_scope",
        "request_more_budget",
        "approve_budget_increase",
        "finish_task",
    }
