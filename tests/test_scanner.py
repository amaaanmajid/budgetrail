"""Integration tests for targeted hook-driven session scanning."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from budgetrail.accounting import SessionAccountingService
from budgetrail.history import UsageHistoryStore
from budgetrail.pricing import ModelPricing, PricingRegistry
from budgetrail.scanner import SessionScanner
from budgetrail.storage import BudgetStore
from budgetrail.usage import CostResolver


def test_subagent_transcript_is_charged_to_trusted_parent_session(tmp_path: Path) -> None:
    database = tmp_path / "budgetrail.db"
    budget_store = BudgetStore(database)
    budget_store.initialize()
    budget_store.register_session("claude", "parent-session", "/project")
    budget = budget_store.create("Task", Decimal("10"))
    budget_store.link_session_to_budget("claude", "parent-session", budget.id)

    transcript = tmp_path / "subagent.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "requestId": "request-1",
                "sessionId": "untrusted-child-id",
                "timestamp": (datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
                "isSidechain": True,
                "message": {
                    "id": "message-1",
                    "model": "claude-test",
                    "usage": {"input_tokens": 1_000_000, "output_tokens": 1_000_000},
                },
            }
        ),
        encoding="utf-8",
    )
    pricing = PricingRegistry(
        [
            ModelPricing(
                provider="anthropic",
                model="claude-test",
                input_per_million_usd=Decimal("1"),
                output_per_million_usd=Decimal("2"),
            )
        ]
    )
    scanner = SessionScanner(
        UsageHistoryStore(database),
        SessionAccountingService(budget_store, CostResolver(pricing)),
    )

    result = scanner.scan_files(
        claude_files=[transcript],
        session_id_override="parent-session",
    )

    assert result.new_calls == 1
    assert result.accounting.settled == 1
    assert budget_store.get(budget.id).budget.spent_usd == Decimal("3")


def test_incremental_codex_scan_reads_only_appended_records_and_keeps_model_state(
    tmp_path: Path,
) -> None:
    database = tmp_path / "budgetrail.db"
    history = UsageHistoryStore(database)
    scanner = SessionScanner(history)
    transcript = tmp_path / "codex.jsonl"
    initial = [
        {"type": "session_meta", "payload": {"session_id": "session-1"}},
        {"type": "turn_context", "payload": {"turn_id": "turn-1", "model": "gpt-test"}},
        {
            "type": "token_usage_record",
            "timestamp": "2026-01-01T00:00:00Z",
            "payload": {
                "turn_id": "turn-1",
                "response_id": "response-1",
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in initial),
        encoding="utf-8",
    )

    first = scanner.scan_incremental_files(codex_files=[transcript])
    appended = {
        "type": "token_usage_record",
        "timestamp": "2026-01-01T00:00:01Z",
        "payload": {
            "turn_id": "turn-1",
            "response_id": "response-2",
            "usage": {"input_tokens": 20, "output_tokens": 4},
        },
    }
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(f"{json.dumps(appended)}\n")
    second = scanner.scan_incremental_files(codex_files=[transcript])
    third = scanner.scan_incremental_files(codex_files=[transcript])

    assert first.new_calls == 1
    assert second.new_calls == 1
    assert third.new_calls == 0
    calls = history.list_calls("codex")
    assert [call.event_id for call in calls] == ["response-1", "response-2"]
    assert all(call.model == "gpt-test" for call in calls)


def test_incremental_scan_waits_for_partial_json_line(tmp_path: Path) -> None:
    history = UsageHistoryStore(tmp_path / "history.db")
    scanner = SessionScanner(history)
    transcript = tmp_path / "claude.jsonl"
    record = json.dumps(
        {
            "type": "assistant",
            "requestId": "request-1",
            "sessionId": "session-1",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {
                "model": "claude-test",
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
        }
    )
    midpoint = len(record) // 2
    transcript.write_text(record[:midpoint], encoding="utf-8")

    first = scanner.scan_incremental_files(claude_files=[transcript])
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(f"{record[midpoint:]}\n")
    second = scanner.scan_incremental_files(claude_files=[transcript])

    assert first.new_calls == 0
    assert second.new_calls == 1
