"""Optional telemetry integrations for BudgetRail."""

from typing import Any, Protocol

from budgetrail.storage import StoredBudget, TaskState, UsageEvent


class TelemetrySink(Protocol):
    """Receive privacy-safe task and usage telemetry."""

    def record_usage(self, event: UsageEvent) -> None:
        """Record one settled model call."""

    def record_task_state(self, state: TaskState, budget: StoredBudget) -> None:
        """Record a task lifecycle state."""


class NullTelemetry:
    """Default telemetry sink that sends nothing anywhere."""

    def record_usage(self, event: UsageEvent) -> None:
        pass

    def record_task_state(self, state: TaskState, budget: StoredBudget) -> None:
        pass


class PhoenixTelemetry:
    """Export privacy-safe OpenInference spans to an Arize Phoenix collector."""

    def __init__(self, tracer: Any) -> None:
        self._tracer = tracer

    @classmethod
    def connect(
        cls,
        endpoint: str,
        project_name: str = "budgetrail",
        api_key: str | None = None,
    ) -> "PhoenixTelemetry":
        """Connect to Phoenix using its official OpenTelemetry registration helper."""
        try:
            from phoenix.otel import register
        except ImportError as error:
            raise RuntimeError(
                "Phoenix support is not installed. Run: pip install 'budgetrail[phoenix]'"
            ) from error

        tracer_provider = register(
            endpoint=endpoint,
            project_name=project_name,
            api_key=api_key,
            batch=True,
            verbose=False,
        )
        return cls(tracer_provider.get_tracer("budgetrail"))

    def record_usage(self, event: UsageEvent) -> None:
        """Export raw model/token facts so Phoenix calculates cost independently."""
        attributes: dict[str, str | int | float] = {
            "openinference.span.kind": "LLM",
            "budgetrail.budget_id": event.budget_id,
            "budgetrail.event_id": event.event_id,
            "budgetrail.cost_source": event.cost_source.value,
            "llm.provider": event.provider,
            "llm.model_name": event.model,
            "llm.token_count.prompt": event.tokens.input_tokens,
            "llm.token_count.completion": event.tokens.output_tokens,
            "llm.token_count.prompt_details.cache_read": event.tokens.cached_input_tokens,
            "llm.token_count.prompt_details.cache_write": (
                event.tokens.cache_write_input_tokens + event.tokens.cache_write_1h_input_tokens
            ),
            "llm.token_count.completion_details.reasoning": (event.tokens.reasoning_output_tokens),
            "llm.token_count.total": (
                event.tokens.input_tokens
                + event.tokens.output_tokens
                + event.tokens.cached_input_tokens
                + event.tokens.cache_write_input_tokens
                + event.tokens.cache_write_1h_input_tokens
            ),
        }
        with self._tracer.start_as_current_span("budgetrail.model_call") as span:
            span.set_attributes(attributes)

    def record_task_state(self, state: TaskState, budget: StoredBudget) -> None:
        """Export task lifecycle and budget totals without the task description."""
        attributes: dict[str, str | float] = {
            "openinference.span.kind": "AGENT",
            "budgetrail.budget_id": budget.id,
            "budgetrail.task_status": state.status.value,
            "budgetrail.limit_usd": float(budget.budget.limit_usd),
            "budgetrail.spent_usd": float(budget.budget.spent_usd),
            "budgetrail.reserved_usd": float(budget.budget.reserved_usd),
            "budgetrail.remaining_usd": float(budget.budget.remaining_usd),
        }
        with self._tracer.start_as_current_span("budgetrail.task_state") as span:
            span.set_attributes(attributes)
