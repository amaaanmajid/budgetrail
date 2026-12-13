"""Tests for fail-closed uncertain reservation reconciliation."""

from decimal import Decimal
from pathlib import Path

import pytest

from budgetrail.controller import AdmissionController
from budgetrail.pricing import ModelPricing, PricingRegistry, TokenUsage
from budgetrail.reconciliation import (
    EvidenceOutcome,
    ReconciliationEvidence,
    ReservationReconciler,
)
from budgetrail.storage import BudgetStore, ReservationStatus
from budgetrail.usage import CostResolver


def build_reconciler(tmp_path: Path) -> tuple[BudgetStore, ReservationReconciler, str]:
    store = BudgetStore(tmp_path / "reconciliation.db")
    store.initialize()
    budget = store.create("Task", Decimal("10"))
    reservation = store.create_reservation(
        budget.id,
        Decimal("2"),
        provider="openai",
        model="model-a",
        client_request_id="client-1",
    )
    store.mark_reservation_uncertain(reservation.id, "provider_result_unknown")
    pricing = PricingRegistry([ModelPricing("openai", "model-a", Decimal("2"), Decimal("8"))])
    controller = AdmissionController(store, CostResolver(pricing))
    return store, ReservationReconciler(controller), reservation.id


def test_unknown_evidence_keeps_money_held(tmp_path: Path) -> None:
    store, reconciler, reservation_id = build_reconciler(tmp_path)

    result = reconciler.reconcile(
        ReconciliationEvidence(
            reservation_id,
            "openai",
            "provider_request_lookup",
            EvidenceOutcome.UNKNOWN,
        )
    )

    assert result.reservation.status is ReservationStatus.UNCERTAIN
    assert result.reservation.reconciliation_attempts == 1
    assert store.get(result.reservation.budget_id).budget.reserved_usd == Decimal("2")


def test_completed_evidence_settles_actual_provider_cost(tmp_path: Path) -> None:
    store, reconciler, reservation_id = build_reconciler(tmp_path)

    result = reconciler.reconcile(
        ReconciliationEvidence(
            reservation_id,
            "openai",
            "provider_response_lookup",
            EvidenceOutcome.COMPLETED,
            event_id="resp-1",
            model="model-a",
            tokens=TokenUsage(input_tokens=100, output_tokens=20),
            reported_cost_usd=Decimal("1.40"),
        )
    )

    assert result.usage_event is not None
    assert result.usage_event.cost_usd == Decimal("1.40")
    assert result.reservation.status is ReservationStatus.SETTLED
    assert result.reservation.resolution_source == "provider_response_lookup"
    budget = store.get(result.reservation.budget_id).budget
    assert budget.spent_usd == Decimal("1.40")
    assert budget.reserved_usd == Decimal("0")


def test_not_billed_evidence_releases_full_reservation(tmp_path: Path) -> None:
    store, reconciler, reservation_id = build_reconciler(tmp_path)

    result = reconciler.reconcile(
        ReconciliationEvidence(
            reservation_id,
            "openai",
            "provider_request_lookup",
            EvidenceOutcome.NOT_BILLED,
        )
    )

    assert result.reservation.status is ReservationStatus.RELEASED
    assert store.get(result.reservation.budget_id).budget.remaining_usd == Decimal("10")

    repeated = reconciler.reconcile(
        ReconciliationEvidence(
            reservation_id,
            "openai",
            "provider_request_lookup",
            EvidenceOutcome.NOT_BILLED,
        )
    )
    assert repeated.reservation.status is ReservationStatus.RELEASED


def test_mismatched_provider_evidence_is_rejected(tmp_path: Path) -> None:
    _store, reconciler, reservation_id = build_reconciler(tmp_path)

    with pytest.raises(ValueError, match="does not match"):
        reconciler.reconcile(
            ReconciliationEvidence(
                reservation_id,
                "anthropic",
                "provider_lookup",
                EvidenceOutcome.UNKNOWN,
            )
        )
