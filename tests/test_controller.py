"""Tests for reservation-aware model-call admission."""

import asyncio
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase

from budgetrail.controller import AdmissionController, AdmissionDeniedError, ReservationEstimator
from budgetrail.pricing import ModelPricing, PricingRegistry, TokenUsage
from budgetrail.storage import BudgetStore, ReservationStatus
from budgetrail.usage import CostResolver, CostSource, UsageReport


def pricing_registry() -> PricingRegistry:
    """Return deterministic test pricing."""
    return PricingRegistry(
        [
            ModelPricing(
                provider="example",
                model="model-a",
                input_per_million_usd=Decimal("2"),
                output_per_million_usd=Decimal("8"),
            )
        ]
    )


class ReservationEstimatorTests(TestCase):
    """Verify maximum token cost estimation."""

    def test_estimate_uses_input_and_maximum_output(self) -> None:
        estimator = ReservationEstimator(pricing_registry())

        amount = estimator.estimate("example", "model-a", 500_000, 250_000)

        self.assertEqual(amount, Decimal("3.00"))

    def test_estimate_uses_highest_cache_write_rate_to_fail_closed(self) -> None:
        prices = PricingRegistry(
            [
                ModelPricing(
                    provider="example",
                    model="cached-model",
                    input_per_million_usd=Decimal("2"),
                    output_per_million_usd=Decimal("8"),
                    cached_input_per_million_usd=Decimal("0.2"),
                    cache_write_input_per_million_usd=Decimal("2.5"),
                    cache_write_1h_input_per_million_usd=Decimal("4"),
                )
            ]
        )

        amount = ReservationEstimator(prices).estimate(
            "example",
            "cached-model",
            1_000_000,
            1_000_000,
        )

        self.assertEqual(amount, Decimal("12"))


class AdmissionControllerTests(IsolatedAsyncioTestCase):
    """Verify calls wait, settle, release, or fail closed."""

    def setUp(self) -> None:
        self.temporary_directory = TemporaryDirectory()
        self.store = BudgetStore(Path(self.temporary_directory.name) / "test.db")
        self.store.initialize()
        registry = pricing_registry()
        self.controller = AdmissionController(
            self.store,
            CostResolver(registry),
            poll_interval_seconds=0.01,
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    async def test_call_waits_until_another_reservation_is_released(self) -> None:
        budget = self.store.create("Implement login", Decimal("5.00"))
        blocking = self.store.create_reservation(budget.id, Decimal("5.00"))
        waiting = asyncio.create_task(
            self.controller.reserve_when_available(
                budget.id,
                Decimal("2.00"),
                wait_timeout_seconds=1.0,
            )
        )

        await asyncio.sleep(0.03)
        self.assertFalse(waiting.done())
        self.controller.release(blocking.id)
        admitted = await waiting

        self.assertEqual(admitted.status, ReservationStatus.ACTIVE)
        self.assertEqual(admitted.amount_usd, Decimal("2.00"))

    async def test_call_is_denied_when_budget_stays_unavailable(self) -> None:
        budget = self.store.create("Implement login", Decimal("5.00"))
        self.store.create_reservation(budget.id, Decimal("5.00"))

        with self.assertRaises(AdmissionDeniedError):
            await self.controller.reserve_when_available(
                budget.id,
                Decimal("2.00"),
                wait_timeout_seconds=0.02,
            )

    async def test_successful_call_settles_using_provider_cost(self) -> None:
        budget = self.store.create("Implement login", Decimal("5.00"))
        reservation = await self.controller.reserve_when_available(
            budget.id,
            Decimal("2.00"),
        )
        report = UsageReport(
            provider="example",
            model="model-a",
            tokens=TokenUsage(input_tokens=100),
            reported_cost_usd=Decimal("1.25"),
            reported_cost_source=CostSource.PROVIDER,
        )

        event = self.controller.settle(reservation.id, "request-1", report)

        self.assertEqual(event.cost_usd, Decimal("1.25"))
        stored = self.store.get(budget.id)
        self.assertEqual(stored.budget.spent_usd, Decimal("1.25"))
        self.assertEqual(stored.budget.reserved_usd, Decimal("0"))
