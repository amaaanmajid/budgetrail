"""Tests for charging linked coding-harness calls to task budgets."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from budgetrail.accounting import CallAccountingStatus, SessionAccountingService
from budgetrail.pricing import ModelPricing, PricingRegistry, TokenUsage
from budgetrail.sessions import SessionCall
from budgetrail.storage import BudgetStore
from budgetrail.usage import CostResolver


def service(tmp_path: Path) -> tuple[SessionAccountingService, BudgetStore]:
    store = BudgetStore(tmp_path / "accounting.db")
    store.initialize()
    pricing = PricingRegistry([ModelPricing("openai", "model-a", Decimal("1"), Decimal("2"))])
    return SessionAccountingService(store, CostResolver(pricing)), store


def call(timestamp: datetime, tokens: int = 100_000) -> SessionCall:
    return SessionCall(
        harness="codex",
        session_id="thread-1",
        event_id=f"response-{tokens}",
        model="model-a",
        timestamp=timestamp,
        tokens=TokenUsage(input_tokens=tokens),
    )


def test_linked_call_charges_budget_once(tmp_path: Path) -> None:
    accounting, store = service(tmp_path)
    store.register_session("codex", "thread-1", "/project")
    budget = store.create("Task", Decimal("1"))
    link = store.link_session_to_budget("codex", "thread-1", budget.id)
    model_call = call(link.linked_at + timedelta(milliseconds=1))

    first = accounting.account_call(model_call)
    second = accounting.account_call(model_call)

    assert first.status is CallAccountingStatus.SETTLED
    assert second.status is CallAccountingStatus.ALREADY_SETTLED
    assert store.get(budget.id).budget.spent_usd == Decimal("0.1")


def test_call_before_budget_link_is_not_charged(tmp_path: Path) -> None:
    accounting, store = service(tmp_path)
    store.register_session("codex", "thread-1", "/project")
    budget = store.create("Task", Decimal("1"))
    link = store.link_session_to_budget("codex", "thread-1", budget.id)

    result = accounting.account_call(call(link.linked_at - timedelta(seconds=1)))

    assert result.status is CallAccountingStatus.UNLINKED
    assert store.get(budget.id).budget.spent_usd == 0


def test_post_call_overrun_is_recorded_and_stops_new_work(tmp_path: Path) -> None:
    accounting, store = service(tmp_path)
    store.register_session("codex", "thread-1", "/project")
    budget = store.create("Task", Decimal("0.05"))
    link = store.link_session_to_budget("codex", "thread-1", budget.id)

    result = accounting.account_call(call(link.linked_at + timedelta(milliseconds=1)))

    assert result.status is CallAccountingStatus.OVER_BUDGET
    assert store.get(budget.id).budget.spent_usd == Decimal("0.1")
    assert store.get(budget.id).budget.remaining_usd == Decimal("-0.05")
    assert len(store.list_usage_events(budget.id)) == 1


def test_unknown_model_is_persisted_as_fail_closed_issue(tmp_path: Path) -> None:
    accounting, store = service(tmp_path)
    store.register_session("codex", "thread-1", "/project")
    budget = store.create("Task", Decimal("1"))
    link = store.link_session_to_budget("codex", "thread-1", budget.id)
    unknown = SessionCall(
        harness="codex",
        session_id="thread-1",
        event_id="unknown-response",
        model="future-model",
        timestamp=link.linked_at + timedelta(milliseconds=1),
        tokens=TokenUsage(input_tokens=100),
    )

    first = accounting.account_call(unknown)
    second = accounting.account_call(unknown)

    assert first.status is CallAccountingStatus.UNPRICED
    assert second.status is CallAccountingStatus.ALREADY_SETTLED
    assert store.count_accounting_issues(budget.id) == 1


def test_timezone_offsets_are_compared_chronologically(tmp_path: Path) -> None:
    accounting, store = service(tmp_path)
    store.register_session("codex", "thread-1", "/project")
    budget = store.create("Task", Decimal("1"))
    link = store.link_session_to_budget("codex", "thread-1", budget.id)
    same_instant_utc = link.linked_at.astimezone(UTC) + timedelta(milliseconds=1)

    assert accounting.account_call(call(same_instant_utc)).status is CallAccountingStatus.SETTLED
