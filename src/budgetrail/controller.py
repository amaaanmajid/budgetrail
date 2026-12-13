"""Reservation-aware admission control for model calls."""

import asyncio
from decimal import Decimal
from time import monotonic

from budgetrail.budget import BudgetExceededError
from budgetrail.pricing import PricingRegistry
from budgetrail.storage import BudgetStore, StoredReservation, UsageEvent
from budgetrail.telemetry import NullTelemetry, TelemetrySink
from budgetrail.usage import CostResolver, UsageReport


class AdmissionDeniedError(RuntimeError):
    """Raised when a model call cannot safely fit within its task budget."""


class ReservationEstimator:
    """Calculate a safe token-priced reservation for an upcoming model call."""

    def __init__(self, pricing_registry: PricingRegistry) -> None:
        self.pricing_registry = pricing_registry

    def estimate(
        self,
        provider: str,
        model: str,
        input_tokens: int,
        max_output_tokens: int,
        cached_input_tokens: int = 0,
        additional_cost_usd: Decimal = Decimal("0"),
    ) -> Decimal:
        """Return the maximum token cost implied by the request limits."""
        pricing = self.pricing_registry.get(provider, model)
        if min(input_tokens, max_output_tokens, cached_input_tokens) < 0:
            raise ValueError("Token limits cannot be negative.")
        if additional_cost_usd < 0:
            raise ValueError("Additional bounded cost cannot be negative.")
        # Fail closed: an expected cache hit may miss, and an Anthropic cache write can
        # cost more than ordinary input. Reserve every input token at the highest
        # applicable input/cache rate, then reserve the full output allowance.
        maximum_input_rate = max(
            pricing.input_per_million_usd,
            pricing.cached_input_per_million_usd,
            pricing.cache_write_input_per_million_usd,
            pricing.cache_write_1h_input_per_million_usd,
        )
        input_cost = (
            Decimal(input_tokens + cached_input_tokens) * maximum_input_rate / Decimal("1000000")
        )
        output_cost = (
            Decimal(max_output_tokens) * pricing.output_per_million_usd / Decimal("1000000")
        )
        return input_cost + output_cost + additional_cost_usd


class AdmissionController:
    """Coordinate reservation, settlement, and release around model calls."""

    def __init__(
        self,
        store: BudgetStore,
        cost_resolver: CostResolver,
        poll_interval_seconds: float = 0.25,
        telemetry: TelemetrySink | None = None,
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("Poll interval must be greater than zero.")
        self.store = store
        self.cost_resolver = cost_resolver
        self.poll_interval_seconds = poll_interval_seconds
        self.telemetry = telemetry or NullTelemetry()

    async def reserve_when_available(
        self,
        budget_id: str,
        maximum_cost_usd: Decimal,
        wait_timeout_seconds: float = 30.0,
        provider: str | None = None,
        model: str | None = None,
        client_request_id: str | None = None,
    ) -> StoredReservation:
        """Reserve funds, waiting briefly for active calls to settle if necessary."""
        if wait_timeout_seconds < 0:
            raise ValueError("Wait timeout cannot be negative.")

        deadline = monotonic() + wait_timeout_seconds
        while True:
            try:
                return self.store.create_reservation(
                    budget_id,
                    maximum_cost_usd,
                    provider,
                    model,
                    client_request_id,
                )
            except BudgetExceededError as error:
                remaining_wait = deadline - monotonic()
                if remaining_wait <= 0:
                    raise AdmissionDeniedError(
                        "Model call was not dispatched because its maximum cost "
                        "could not fit within the remaining budget."
                    ) from error
                await asyncio.sleep(min(self.poll_interval_seconds, remaining_wait))

    def settle(
        self,
        reservation_id: str,
        event_id: str,
        report: UsageReport,
        resolution_source: str | None = None,
    ) -> UsageEvent:
        """Resolve actual cost and settle a successful model call."""
        resolved_cost = self.cost_resolver.resolve(report)
        event = self.store.settle_reservation(
            reservation_id,
            event_id,
            report,
            resolved_cost,
            resolution_source,
        )
        self.telemetry.record_usage(event)
        state = self.store.get_task_state(event.budget_id)
        self.telemetry.record_task_state(state, self.store.get(event.budget_id))
        return event

    def release(self, reservation_id: str) -> StoredReservation:
        """Release a reservation after a failed or cancelled model call."""
        return self.store.release_reservation(reservation_id)

    def mark_uncertain(
        self,
        reservation_id: str,
        reason: str,
        provider_event_id: str | None = None,
    ) -> StoredReservation:
        """Keep a post-dispatch reservation held for later reconciliation."""
        return self.store.mark_reservation_uncertain(
            reservation_id,
            reason,
            provider_event_id,
        )
