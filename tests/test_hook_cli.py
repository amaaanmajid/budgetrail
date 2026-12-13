"""End-to-end lifecycle-hook settlement tests for both coding harnesses."""

import json
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

from budgetrail.hook_cli import main
from budgetrail.storage import BudgetStore


def write_catalog(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "claude-test": {
                    "litellm_provider": "anthropic",
                    "input_cost_per_token": 0.000001,
                    "output_cost_per_token": 0.000002,
                },
                "gpt-test": {
                    "litellm_provider": "openai",
                    "input_cost_per_token": 0.000001,
                    "output_cost_per_token": 0.000002,
                },
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_stop_hook_settles_new_usage_once(harness: str, tmp_path: Path) -> None:
    data_directory = tmp_path / "data"
    data_directory.mkdir()
    write_catalog(data_directory / "model-prices.json")
    database = data_directory / "budgetrail.db"
    store = BudgetStore(database)
    store.initialize()
    store.register_session(harness, "session-1", "/safe/project")
    budget = store.create("Task", Decimal("10"))
    store.link_session_to_budget(harness, "session-1", budget.id)
    timestamp = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    transcript = tmp_path / f"{harness}.jsonl"
    if harness == "claude":
        records = [
            {
                "type": "assistant",
                "requestId": "request-1",
                "sessionId": "session-1",
                "timestamp": timestamp,
                "message": {
                    "model": "claude-test",
                    "usage": {"input_tokens": 10, "output_tokens": 20},
                },
            }
        ]
    else:
        records = [
            {"type": "session_meta", "payload": {"session_id": "session-1"}},
            {"type": "turn_context", "payload": {"turn_id": "turn-1", "model": "gpt-test"}},
            {
                "type": "token_usage_record",
                "timestamp": timestamp,
                "payload": {
                    "turn_id": "turn-1",
                    "response_id": "response-1",
                    "usage": {"input_tokens": 10, "output_tokens": 20},
                },
            },
        ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records),
        encoding="utf-8",
    )
    payload = {
        "hook_event_name": "Stop",
        "session_id": "session-1",
        "cwd": "/safe/project",
        "transcript_path": str(transcript),
    }

    for _ in range(2):
        output = StringIO()
        with (
            patch.dict("os.environ", {"BUDGETRAIL_DATA_DIR": str(data_directory)}),
            patch("sys.stdin", StringIO(json.dumps(payload))),
            redirect_stdout(output),
        ):
            assert main(("--harness", harness)) == 0
        assert json.loads(output.getvalue()) == {"continue": True, "suppressOutput": True}

    stored = store.get(budget.id)
    assert stored.budget.spent_usd == Decimal("0.00005")
    assert len(store.list_usage_events(budget.id)) == 1
