"""Tests for SQLite budget persistence."""

import os
import sqlite3
import stat
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from budgetrail.budget import BudgetExceededError
from budgetrail.pricing import TokenUsage
from budgetrail.storage import (
    BudgetIncreaseRequestStatus,
    BudgetNotFoundError,
    BudgetStore,
    DuplicateUsageEventError,
    ReservationStateError,
    ReservationStatus,
    TaskStateError,
    TaskStatus,
)
from budgetrail.usage import CostSource, ResolvedCost, UsageReport


class BudgetStoreTests(TestCase):
    """Verify that budgets survive and update safely in SQLite."""

    def setUp(self) -> None:
        self.temporary_directory = TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "budgetrail.db"
        self.store = BudgetStore(self.database_path)
        self.store.initialize()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_created_budget_can_be_loaded(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))

        loaded = self.store.get(created.id)

        self.assertEqual(loaded.task, "Implement login")
        self.assertEqual(loaded.budget.limit_usd, Decimal("10.00"))
        self.assertEqual(loaded.budget.spent_usd, Decimal("0"))

    def test_recorded_spend_is_persisted(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))

        self.store.record_spend(created.id, Decimal("2.75"))
        loaded = self.store.get(created.id)

        self.assertEqual(loaded.budget.spent_usd, Decimal("2.75"))
        self.assertEqual(loaded.budget.remaining_usd, Decimal("7.25"))

    def test_local_database_permissions_are_private(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX permission bits do not apply on Windows.")

        self.assertEqual(stat.S_IMODE(self.database_path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.database_path.stat().st_mode), 0o600)

    def test_overspend_does_not_change_saved_amount(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))

        with self.assertRaises(BudgetExceededError):
            self.store.record_spend(created.id, Decimal("10.01"))

        self.assertEqual(self.store.get(created.id).budget.spent_usd, Decimal("0"))

    def test_missing_budget_raises_clear_error(self) -> None:
        with self.assertRaises(BudgetNotFoundError):
            self.store.get("missing-id")

    def test_usage_event_charges_budget_and_is_saved(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))
        report = UsageReport(
            provider="example",
            model="model-a",
            tokens=TokenUsage(
                input_tokens=100,
                output_tokens=20,
                cached_input_tokens=30,
                cache_write_input_tokens=40,
                cache_write_1h_input_tokens=50,
                reasoning_output_tokens=10,
            ),
        )
        cost = ResolvedCost(Decimal("0.25"), CostSource.CALCULATED)

        event = self.store.record_usage_event(created.id, "request-1", report, cost)

        self.assertEqual(event.cost_usd, Decimal("0.25"))
        self.assertEqual(self.store.get(created.id).budget.spent_usd, Decimal("0.25"))
        self.assertEqual(self.store.list_usage_events(created.id), [event])

    def test_same_usage_event_is_not_charged_twice(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))
        report = UsageReport("example", "model-a", TokenUsage(input_tokens=100))
        cost = ResolvedCost(Decimal("0.25"), CostSource.PROVIDER)

        first = self.store.record_usage_event(created.id, "request-1", report, cost)
        second = self.store.record_usage_event(created.id, "request-1", report, cost)

        self.assertEqual(first, second)
        self.assertEqual(self.store.get(created.id).budget.spent_usd, Decimal("0.25"))

    def test_conflicting_duplicate_event_is_rejected(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))
        report = UsageReport("example", "model-a", TokenUsage(input_tokens=100))
        self.store.record_usage_event(
            created.id,
            "request-1",
            report,
            ResolvedCost(Decimal("0.25"), CostSource.PROVIDER),
        )

        with self.assertRaises(DuplicateUsageEventError):
            self.store.record_usage_event(
                created.id,
                "request-1",
                report,
                ResolvedCost(Decimal("0.50"), CostSource.PROVIDER),
            )

    def test_rejected_usage_event_is_not_saved(self) -> None:
        created = self.store.create("Implement login", Decimal("1.00"))
        report = UsageReport("example", "model-a", TokenUsage(input_tokens=100))

        with self.assertRaises(BudgetExceededError):
            self.store.record_usage_event(
                created.id,
                "request-1",
                report,
                ResolvedCost(Decimal("1.01"), CostSource.PROVIDER),
            )

        self.assertEqual(self.store.get(created.id).budget.spent_usd, Decimal("0"))
        self.assertEqual(self.store.list_usage_events(created.id), [])

    def test_reservation_is_persisted_and_reduces_remaining(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))

        reservation = self.store.create_reservation(created.id, Decimal("3.00"))

        self.assertEqual(reservation.status, ReservationStatus.ACTIVE)
        loaded = self.store.get(created.id)
        self.assertEqual(loaded.budget.reserved_usd, Decimal("3.00"))
        self.assertEqual(loaded.budget.remaining_usd, Decimal("7.00"))

    def test_releasing_reservation_restores_budget(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))
        reservation = self.store.create_reservation(created.id, Decimal("3.00"))

        released = self.store.release_reservation(reservation.id)

        self.assertEqual(released.status, ReservationStatus.RELEASED)
        self.assertEqual(self.store.get(created.id).budget.remaining_usd, Decimal("10.00"))

    def test_uncertain_reservation_stays_held_until_verified(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))
        reservation = self.store.create_reservation(
            created.id,
            Decimal("3.00"),
            provider="openai",
            model="model-a",
            client_request_id="client-1",
        )

        uncertain = self.store.mark_reservation_uncertain(
            reservation.id,
            "provider_result_unknown",
            "resp-1",
        )

        self.assertEqual(uncertain.status, ReservationStatus.UNCERTAIN)
        self.assertEqual(uncertain.provider_event_id, "resp-1")
        self.assertEqual(self.store.get(created.id).budget.reserved_usd, Decimal("3.00"))
        with self.assertRaisesRegex(ReservationStateError, "verified reconciliation"):
            self.store.release_reservation(reservation.id)
        listed = self.store.list_uncertain_reservations(created.id)
        self.assertEqual([item.id for item in listed], [reservation.id])

    def test_verified_not_billed_evidence_releases_uncertain_money(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))
        reservation = self.store.create_reservation(
            created.id,
            Decimal("3.00"),
            provider="openai",
            model="model-a",
            client_request_id="client-1",
        )
        self.store.mark_reservation_uncertain(reservation.id, "provider_result_unknown")

        released = self.store.release_uncertain_reservation(
            reservation.id,
            "provider_request_lookup",
        )

        self.assertEqual(released.status, ReservationStatus.RELEASED)
        self.assertEqual(released.resolution_source, "provider_request_lookup")
        self.assertEqual(released.reconciliation_attempts, 1)
        self.assertEqual(self.store.get(created.id).budget.reserved_usd, Decimal("0.00"))

    def test_existing_reservation_table_migrates_reconciliation_columns(self) -> None:
        legacy_path = Path(self.temporary_directory.name) / "legacy.db"
        with sqlite3.connect(legacy_path) as connection:
            connection.execute(
                """
                CREATE TABLE reservations (
                    id TEXT PRIMARY KEY,
                    budget_id TEXT NOT NULL,
                    amount_usd TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    usage_event_id TEXT
                )
                """
            )

        BudgetStore(legacy_path).initialize()

        with sqlite3.connect(legacy_path) as connection:
            columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(reservations)").fetchall()
            }
        self.assertIn("client_request_id", columns)
        self.assertIn("provider_event_id", columns)
        self.assertIn("uncertain_at", columns)
        self.assertIn("reconciliation_attempts", columns)
        self.assertIn("resolution_source", columns)

    def test_settlement_records_actual_cost_and_usage(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))
        reservation = self.store.create_reservation(created.id, Decimal("3.00"))
        report = UsageReport("example", "model-a", TokenUsage(input_tokens=100))

        event = self.store.settle_reservation(
            reservation.id,
            "request-1",
            report,
            ResolvedCost(Decimal("2.40"), CostSource.PROVIDER),
        )

        loaded = self.store.get(created.id)
        self.assertEqual(event.cost_usd, Decimal("2.40"))
        self.assertEqual(loaded.budget.spent_usd, Decimal("2.40"))
        self.assertEqual(loaded.budget.reserved_usd, Decimal("0"))
        self.assertEqual(loaded.budget.remaining_usd, Decimal("7.60"))

    def test_settled_reservation_cannot_be_released(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))
        reservation = self.store.create_reservation(created.id, Decimal("3.00"))
        self.store.settle_reservation(
            reservation.id,
            "request-1",
            UsageReport("example", "model-a", TokenUsage()),
            ResolvedCost(Decimal("2.40"), CostSource.PROVIDER),
        )

        with self.assertRaises(ReservationStateError):
            self.store.release_reservation(reservation.id)

    def test_finish_request_completes_after_last_settlement(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))
        reservation = self.store.create_reservation(created.id, Decimal("3.00"))

        state = self.store.request_finish(created.id, "completed")
        self.assertEqual(state.status, TaskStatus.FINISHING)

        self.store.settle_reservation(
            reservation.id,
            "request-1",
            UsageReport("example", "model-a", TokenUsage()),
            ResolvedCost(Decimal("2.00"), CostSource.PROVIDER),
        )

        self.assertEqual(self.store.get_task_state(created.id).status, TaskStatus.FINISHED)

    def test_finish_request_waits_for_linked_session_to_end(self) -> None:
        self.store.register_session("codex", "session-1", "/project")
        created = self.store.create("Implement login", Decimal("10.00"))
        self.store.link_session_to_budget("codex", "session-1", created.id)

        state = self.store.request_finish(created.id, "completed")
        self.assertEqual(state.status, TaskStatus.FINISHING)

        self.store.end_session("codex", "session-1")

        self.assertEqual(self.store.get_task_state(created.id).status, TaskStatus.FINISHED)

    def test_finishing_task_blocks_new_reservations(self) -> None:
        created = self.store.create("Implement login", Decimal("10.00"))
        reservation = self.store.create_reservation(created.id, Decimal("3.00"))
        self.store.request_finish(created.id, "completed")

        with self.assertRaises(TaskStateError):
            self.store.create_reservation(created.id, Decimal("1.00"))

        self.store.release_reservation(reservation.id)
        self.assertEqual(self.store.get_task_state(created.id).status, TaskStatus.FINISHED)

    def test_budget_increase_request_is_pending_and_does_not_change_limit(self) -> None:
        created = self.store.create("Implement login", Decimal("10"))

        request = self.store.create_budget_increase_request(created.id, Decimal("15"))
        updated = self.store.create_budget_increase_request(created.id, Decimal("20"))

        self.assertEqual(updated.id, request.id)
        self.assertEqual(updated.requested_limit_usd, Decimal("20"))
        self.assertEqual(updated.status.value, "pending")
        self.assertEqual(self.store.get(created.id).budget.limit_usd, Decimal("10"))

    def test_budget_increase_requires_matching_atomic_approval(self) -> None:
        created = self.store.create("Implement login", Decimal("10"))
        request = self.store.create_budget_increase_request(created.id, Decimal("15"))

        with self.assertRaisesRegex(ValueError, "does not match"):
            self.store.approve_budget_increase_request(request.id, Decimal("20"))

        approved = self.store.approve_budget_increase_request(request.id, Decimal("15"))

        self.assertEqual(approved.status, BudgetIncreaseRequestStatus.APPROVED)
        self.assertEqual(self.store.get(created.id).budget.limit_usd, Decimal("15"))
        repeated = self.store.approve_budget_increase_request(request.id, Decimal("15"))
        self.assertEqual(repeated.status, BudgetIncreaseRequestStatus.APPROVED)
