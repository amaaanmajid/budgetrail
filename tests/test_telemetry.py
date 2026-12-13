"""Tests for privacy-safe Phoenix span generation."""

from contextlib import AbstractContextManager
from decimal import Decimal
from typing import Any
from unittest import TestCase

from budgetrail.budget import Budget
from budgetrail.pricing import TokenUsage
from budgetrail.storage import (
    StoredBudget,
    TaskState,
    TaskStatus,
    UsageEvent,
)
from budgetrail.telemetry import PhoenixTelemetry
from budgetrail.usage import CostSource


class FakeSpan:
    """Collect attributes like an OpenTelemetry span."""

    def __init__(self) -> None:
        self.attributes: dict[str, Any] = {}

    def set_attributes(self, attributes: dict[str, Any]) -> None:
        self.attributes.update(attributes)


class FakeSpanContext(AbstractContextManager[FakeSpan]):
    def __init__(self, span: FakeSpan) -> None:
        self.span = span

    def __enter__(self) -> FakeSpan:
        return self.span

    def __exit__(self, *args: object) -> None:
        return None


class FakeTracer:
    def __init__(self) -> None:
        self.spans: list[tuple[str, FakeSpan]] = []

    def start_as_current_span(self, name: str) -> FakeSpanContext:
        span = FakeSpan()
        self.spans.append((name, span))
        return FakeSpanContext(span)


class PhoenixTelemetryTests(TestCase):
    """Verify the adapter exports costs without private content."""

    def setUp(self) -> None:
        self.tracer = FakeTracer()
        self.telemetry = PhoenixTelemetry(self.tracer)

    def test_usage_span_contains_raw_tokens_but_not_our_cost(self) -> None:
        event = UsageEvent(
            event_id="request-1",
            budget_id="budget-1",
            provider="example",
            model="model-a",
            tokens=TokenUsage(100, 20, 50),
            cost_usd=Decimal("0.25"),
            cost_source=CostSource.PROVIDER,
            created_at=__import__("datetime").datetime.now().astimezone(),
        )

        self.telemetry.record_usage(event)

        name, span = self.tracer.spans[0]
        self.assertEqual(name, "budgetrail.model_call")
        self.assertNotIn("llm.cost.total", span.attributes)
        self.assertEqual(span.attributes["llm.token_count.total"], 170)
        self.assertNotIn("prompt", span.attributes)
        self.assertNotIn("task", span.attributes)

    def test_task_span_omits_task_description(self) -> None:
        budget = StoredBudget("budget-1", "Secret project", Budget(Decimal("10")))
        state = TaskState("budget-1", TaskStatus.ACTIVE)

        self.telemetry.record_task_state(state, budget)

        _, span = self.tracer.spans[0]
        self.assertEqual(span.attributes["budgetrail.limit_usd"], 10.0)
        self.assertNotIn("Secret project", str(span.attributes))
