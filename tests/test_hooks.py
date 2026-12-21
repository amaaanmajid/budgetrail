"""Tests for lifecycle-hook session mapping."""

from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from budgetrail.hooks import HookEvent, HookProcessor, HookUsageSettlement
from budgetrail.scanner import SessionScanner
from budgetrail.storage import BudgetStore, HarnessSessionStatus


def test_session_start_does_not_store_unbudgeted_session(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "hooks.db")
    processor = HookProcessor(store)

    output = processor.handle(
        "codex",
        {
            "hook_event_name": "SessionStart",
            "session_id": "thread-123",
            "cwd": "/project",
        },
    )

    assert output is None
    assert store.session_exists("codex", "thread-123") is False


def test_set_budget_tool_input_receives_session_identity(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "hooks.db")
    output = HookProcessor(store).handle(
        "codex",
        {
            "hook_event_name": "PreToolUse",
            "session_id": "thread-123",
            "cwd": "/project",
            "tool_name": "mcp__budgetrail__set_budget",
            "tool_input": {"task": "Build login", "limit_usd": "10"},
        },
    )

    assert output is not None
    updated = output["hookSpecificOutput"]["updatedInput"]
    assert isinstance(updated["hook_grant"], str)
    assert len(updated["hook_grant"]) >= 32
    assert updated["limit_usd"] == "10"
    assert store.get_session("codex", "thread-123").cwd == "/project"


def test_set_budget_accepts_slash_separated_codex_tool_name(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "hooks.db")

    output = HookProcessor(store).handle(
        "codex",
        {
            "hook_event_name": "PreToolUse",
            "session_id": "thread-123",
            "cwd": "/project",
            "tool_name": "budgetrail/set_budget",
            "tool_input": {"task": "Build login", "limit_usd": "10"},
        },
    )

    assert output is not None
    assert "hook_grant" in output["hookSpecificOutput"]["updatedInput"]


def test_finish_task_receives_trusted_session_grant(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "hooks.db")

    output = HookProcessor(store).handle(
        "codex",
        {
            "hook_event_name": "PreToolUse",
            "session_id": "recovery-session",
            "cwd": "/project",
            "tool_name": "mcp__budgetrail__finish_task",
            "tool_input": {"budget_id": "budget-1", "outcome": "recovered"},
        },
    )

    assert output is not None
    assert "hook_grant" in output["hookSpecificOutput"]["updatedInput"]
    assert store.session_exists("codex", "recovery-session")


def test_unrelated_tool_does_not_store_session(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "hooks.db")

    output = HookProcessor(store).handle(
        "claude",
        {
            "hook_event_name": "PreToolUse",
            "session_id": "session-456",
            "cwd": "/project",
            "tool_name": "read_file",
            "tool_input": {"path": "README.md"},
        },
    )

    assert output is None
    assert store.session_exists("claude", "session-456") is False


def test_session_end_closes_budget_link(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "hooks.db")
    processor = HookProcessor(store)
    payload = {"session_id": "thread-123", "cwd": "/project"}
    store.register_session("codex", "thread-123", "/project")
    budget = store.create("Task", Decimal("10"))
    store.link_session_to_budget("codex", "thread-123", budget.id)

    processor.handle("codex", {**payload, "hook_event_name": "SessionEnd"})

    assert store.get_active_session_budget("codex", "thread-123") is None
    assert store.get_session("codex", "thread-123").status is HarnessSessionStatus.ENDED


def test_post_tool_use_triggers_settlement_only_for_budgeted_session(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "hooks.db")
    settlement = Mock()
    processor = HookProcessor(store, settlement)
    store.register_session("codex", "budgeted", "/project")

    processor.handle(
        "codex",
        {"hook_event_name": "PostToolUse", "session_id": "budgeted", "cwd": "/project"},
    )
    processor.handle(
        "codex",
        {"hook_event_name": "PostToolUse", "session_id": "other", "cwd": "/project"},
    )

    assert settlement.call_count == 1
    assert settlement.call_args.args[0] == "codex"
    assert settlement.call_args.args[1].session_id == "budgeted"


def test_post_tool_use_injects_warning_after_usage_settlement(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "hooks.db")
    store.initialize()
    store.register_session("codex", "thread-123", "/project")
    budget = store.create("Task", Decimal("10"))
    store.link_session_to_budget("codex", "thread-123", budget.id)

    def settle_usage(_harness: str, _event: HookEvent) -> None:
        store.record_spend(budget.id, Decimal("8"))

    output = HookProcessor(store, settle_usage).handle(
        "codex",
        {"hook_event_name": "PostToolUse", "session_id": "thread-123", "cwd": "/project"},
    )

    assert output is not None
    guidance = output["hookSpecificOutput"]["additionalContext"]
    assert "budget warning" in guidance
    assert "$2" in guidance


def test_post_tool_use_injects_stop_guidance_at_safety_threshold(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "hooks.db")
    store.initialize()
    store.register_session("claude", "session-123", "/project")
    budget = store.create("Task", Decimal("10"))
    store.link_session_to_budget("claude", "session-123", budget.id)
    store.record_spend(budget.id, Decimal("9"))

    output = HookProcessor(store).handle(
        "claude",
        {"hook_event_name": "PostToolUse", "session_id": "session-123", "cwd": "/project"},
    )

    assert output is not None
    guidance = output["hookSpecificOutput"]["additionalContext"]
    assert "Do not start more work" in guidance


def test_stop_and_subagent_events_return_valid_continue_output(tmp_path: Path) -> None:
    processor = HookProcessor(BudgetStore(tmp_path / "hooks.db"))

    for event_name in ("Stop", "SubagentStart", "SubagentStop"):
        output = processor.handle(
            "codex",
            {"hook_event_name": event_name, "session_id": "thread-123", "cwd": "/project"},
        )
        assert output == {"continue": True, "suppressOutput": True}


def test_hook_settlement_prefers_subagent_transcript(tmp_path: Path) -> None:
    transcript = tmp_path / "subagent.jsonl"
    transcript.write_text("", encoding="utf-8")
    scanner = Mock(spec=SessionScanner)
    settlement = HookUsageSettlement(scanner)

    settlement(
        "codex",
        HookEvent(
            event_name="SubagentStop",
            session_id="parent-session",
            cwd="/project",
            transcript_path=str(tmp_path / "main.jsonl"),
            agent_transcript_path=str(transcript),
        ),
    )

    scanner.scan_incremental_files.assert_called_once_with(
        codex_files=[transcript],
        session_id_override="parent-session",
    )
    scanner.scan.assert_not_called()


def test_session_end_settles_before_closing_link(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "hooks.db")
    store.initialize()
    store.register_session("codex", "thread-123", "/project")
    budget = store.create("Task", Decimal("10"))
    store.link_session_to_budget("codex", "thread-123", budget.id)

    def assert_link_is_still_active(harness: str, event: HookEvent) -> None:
        assert event.event_name == "SessionEnd"
        assert store.get_active_session_budget(harness, event.session_id) is not None

    HookProcessor(store, assert_link_is_still_active).handle(
        "codex",
        {"hook_event_name": "SessionEnd", "session_id": "thread-123", "cwd": "/project"},
    )

    assert store.get_active_session_budget("codex", "thread-123") is None


def test_session_end_scans_direct_codex_subagent_transcripts(tmp_path: Path) -> None:
    parent = tmp_path / "parent.jsonl"
    child = tmp_path / "child.jsonl"
    unrelated = tmp_path / "unrelated.jsonl"
    parent.write_text(
        '{"type":"session_meta","payload":{"session_id":"parent-session"}}\n',
        encoding="utf-8",
    )
    child.write_text(
        '{"type":"session_meta","payload":{"session_id":"child-session",'
        '"thread_source":"subagent","parent_thread_id":"parent-session"}}\n',
        encoding="utf-8",
    )
    unrelated.write_text(
        '{"type":"session_meta","payload":{"session_id":"other",'
        '"thread_source":"subagent","parent_thread_id":"other-parent"}}\n',
        encoding="utf-8",
    )
    scanner = Mock(spec=SessionScanner)

    HookUsageSettlement(scanner)(
        "codex",
        HookEvent(
            event_name="SessionEnd",
            session_id="parent-session",
            cwd="/project",
            transcript_path=str(parent),
        ),
    )

    scanner.scan_incremental_files.assert_called_once_with(
        codex_files=[parent, child],
        session_id_override="parent-session",
    )
