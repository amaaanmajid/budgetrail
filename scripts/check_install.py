"""Install a release ZIP into an empty Codex home and exercise hook-to-MCP linking."""

import json
import os
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any


def verify(archive: Path, home: Path) -> None:
    codex = home / ".codex"
    codex.mkdir()
    env = dict(os.environ, HOME=str(home), CODEX_HOME=str(codex), USERPROFILE=str(home))
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)

    def run(*args: str, payload: str = "") -> str:
        return subprocess.run(
            args,
            input=payload,
            cwd=home,
            env=env,
            capture_output=False,
            stdout=subprocess.PIPE,
            text=True,
            check=True,
            timeout=90,
        ).stdout

    run("unzip", "-q", str(archive.resolve()))
    run("codex", "plugin", "marketplace", "add", str(home / "budgetrail-marketplace"))
    run("codex", "plugin", "add", "budgetrail@budgetrail-beta")
    (runtime,) = (codex / "plugins/cache/budgetrail-beta").rglob("budgetrail-runtime")
    root = runtime.parents[2]
    config = json.loads((root / "mcp.json").read_text())["mcpServers"]["budgetrail"]
    assert (root / config["command"]).resolve() == runtime.resolve()
    event = {
        "hook_event_name": "PreToolUse",
        "cwd": str(home),
        "session_id": "release-test",
        "tool_name": "mcp__plugin_budgetrail_budgetrail__set_budget",
        "tool_input": {"task": "release smoke test", "limit_usd": "1"},
    }
    response = run(
        "/bin/sh",
        str(root / "runtime/launch.sh"),
        "hook",
        "--harness",
        "codex",
        payload=json.dumps(event),
    )
    args = json.loads(response)["hookSpecificOutput"]["updatedInput"]
    assert args["hook_grant"]

    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        messages = [
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "1"},
                },
            },
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        ]
        with subprocess.Popen(
            [str(runtime), *config["args"]],
            cwd=home,
            env=env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as server:
            assert server.stdin and server.stdout
            try:
                for message in messages:
                    server.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
                    server.stdin.flush()
                    if "id" in message:
                        while True:
                            reply = json.loads(server.stdout.readline())
                            if reply.get("id") == message["id"]:
                                result = reply["result"]
                                break
                assert not result.get("isError"), name
                return result["structuredContent"]
            finally:
                server.terminate()

    created = call("set_budget", args)
    assert created["session_linked"] is True
    status = call("get_budget_status", {"budget_id": created["budget_id"]})
    assert Decimal(status["remaining_usd"]) == 1 and status["hard_cap"] is False
    print("Codex installation, hook grant, MCP session link and persisted balance verified.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        verify(Path(sys.argv[1]), Path(directory))
