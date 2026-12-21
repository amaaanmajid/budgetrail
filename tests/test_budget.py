"""Tests for the core budget rules."""

from decimal import Decimal
from unittest import TestCase

from budgetrail.budget import (
    Budget,
    BudgetExceededError,
    BudgetHealth,
    InvalidBudgetError,
    assess_budget_safety,
)


class BudgetTests(TestCase):
    """Verify budget calculations and safeguards."""

    def test_observed_usage_during_an_existing_hold(self) -> None:
        budget = Budget(Decimal("1"), Decimal("0.9"), Decimal("0.5"))
        with self.assertRaises(BudgetExceededError):
            budget.reserve(Decimal("0.01"))
        budget.settle_reservation(Decimal("0.5"), Decimal("0.4"))
        self.assertEqual(budget.remaining_usd, Decimal("-0.3"))

    def test_remaining_amount_is_calculated(self) -> None:
        budget = Budget(limit_usd=Decimal("10.00"), spent_usd=Decimal("3.25"))

        self.assertEqual(budget.remaining_usd, Decimal("6.75"))

    def test_spend_is_recorded(self) -> None:
        budget = Budget(limit_usd=Decimal("10.00"))

        budget.record_spend(Decimal("2.40"))

        self.assertEqual(budget.spent_usd, Decimal("2.40"))
        self.assertEqual(budget.remaining_usd, Decimal("7.60"))

    def test_charge_over_remaining_budget_is_rejected(self) -> None:
        budget = Budget(limit_usd=Decimal("10.00"), spent_usd=Decimal("9.00"))

        with self.assertRaises(BudgetExceededError):
            budget.record_spend(Decimal("1.01"))

        self.assertEqual(budget.spent_usd, Decimal("9.00"))

    def test_zero_budget_is_rejected(self) -> None:
        with self.assertRaises(InvalidBudgetError):
            Budget(limit_usd=Decimal("0"))

    def test_negative_charge_is_rejected(self) -> None:
        budget = Budget(limit_usd=Decimal("10.00"))

        with self.assertRaises(InvalidBudgetError):
            budget.record_spend(Decimal("-1.00"))

    def test_reservation_reduces_remaining_budget(self) -> None:
        budget = Budget(limit_usd=Decimal("10.00"))

        budget.reserve(Decimal("3.00"))

        self.assertEqual(budget.reserved_usd, Decimal("3.00"))
        self.assertEqual(budget.remaining_usd, Decimal("7.00"))

    def test_releasing_reservation_restores_remaining_budget(self) -> None:
        budget = Budget(limit_usd=Decimal("10.00"), reserved_usd=Decimal("3.00"))

        budget.release(Decimal("1.25"))

        self.assertEqual(budget.reserved_usd, Decimal("1.75"))
        self.assertEqual(budget.remaining_usd, Decimal("8.25"))

    def test_settlement_replaces_estimate_with_actual_cost(self) -> None:
        budget = Budget(limit_usd=Decimal("10.00"), reserved_usd=Decimal("3.00"))

        budget.settle_reservation(Decimal("3.00"), Decimal("2.40"))

        self.assertEqual(budget.reserved_usd, Decimal("0"))
        self.assertEqual(budget.spent_usd, Decimal("2.40"))
        self.assertEqual(budget.remaining_usd, Decimal("7.60"))

    def test_request_cannot_use_money_reserved_by_another_request(self) -> None:
        budget = Budget(limit_usd=Decimal("10.00"), reserved_usd=Decimal("8.00"))

        with self.assertRaises(BudgetExceededError):
            budget.record_spend(Decimal("2.01"))

    def test_budget_safety_warns_and_stops_before_the_limit(self) -> None:
        warning = assess_budget_safety(Budget(Decimal("10"), spent_usd=Decimal("8")))
        stop = assess_budget_safety(Budget(Decimal("10"), spent_usd=Decimal("9")))

        self.assertEqual(warning.health, BudgetHealth.WARNING)
        self.assertTrue(warning.should_start_new_work)
        self.assertEqual(stop.health, BudgetHealth.STOP)
        self.assertFalse(stop.should_start_new_work)

    def test_budget_safety_counts_active_reservations_as_unavailable(self) -> None:
        assessment = assess_budget_safety(
            Budget(Decimal("10"), spent_usd=Decimal("7"), reserved_usd=Decimal("2"))
        )

        self.assertEqual(assessment.health, BudgetHealth.STOP)

    def test_observed_overspend_can_be_represented_but_not_extended(self) -> None:
        budget = Budget(Decimal("1"), spent_usd=Decimal("1.25"))

        self.assertEqual(budget.remaining_usd, Decimal("-0.25"))
        self.assertEqual(assess_budget_safety(budget).health, BudgetHealth.STOP)
        with self.assertRaises(BudgetExceededError):
            budget.record_spend(Decimal("0.01"))
