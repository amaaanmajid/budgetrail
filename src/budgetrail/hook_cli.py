"""Executable adapter invoked by Claude Code and Codex lifecycle hooks."""

import argparse
import json
import sys
from collections.abc import Sequence

from budgetrail.cli import default_database_path
from budgetrail.hooks import HookProcessor, HookUsageSettlement
from budgetrail.scanner import build_session_scanner
from budgetrail.storage import BudgetStore


def main(argv: Sequence[str] | None = None) -> int:
    """Read one hook event from stdin and emit an optional hook decision."""
    parser = argparse.ArgumentParser(prog="budgetrail-hook")
    parser.add_argument("--harness", required=True, choices=("claude", "codex"))
    args = parser.parse_args(argv)
    payload = json.load(sys.stdin)
    if not isinstance(payload, dict):
        raise ValueError("Hook input must be a JSON object.")
    database_path = default_database_path()
    store = BudgetStore(database_path)
    store.initialize()
    event_name = str(payload.get("hook_event_name") or payload.get("hookEventName") or "")
    session_id = str(payload.get("session_id") or payload.get("sessionId") or "")
    settle_usage = None
    if event_name in {
        "PostModelRequest",
        "PostToolUse",
        "Stop",
        "SubagentStop",
        "SessionEnd",
    } and store.session_exists(args.harness, session_id):
        settle_usage = HookUsageSettlement(build_session_scanner(database_path))
    response = HookProcessor(store, settle_usage).handle(args.harness, payload)
    if response is not None:
        json.dump(response, sys.stdout, separators=(",", ":"))
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
