"""Tests for the IDE-facing budget operations."""

from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from budgetrail.mcp_tools import BudgetTools
from budgetrail.pricing import ModelPricing, PricingRegistry, TokenUsage
from budgetrail.repository_estimator import RepositoryTaskEstimator
from budgetrail.storage import BudgetStore
from budgetrail.usage import CostSource, ResolvedCost, UsageReport


class BudgetToolsTests(TestCase):
    """Verify MCP operations independently from protocol transport."""

    def setUp(self) -> None:
        self.temporary_directory = TemporaryDirectory()
        self.project = Path(self.temporary_directory.name)
        self.store = BudgetStore(self.project / "test.db")
        pricing = PricingRegistry(
            [
                ModelPricing("openai", "model-a", Decimal("2"), Decimal("8")),
                ModelPricing("anthropic", "model-a", Decimal("3"), Decimal("15")),
            ]
        )
        self.tools = BudgetTools(self.store, RepositoryTaskEstimator(pricing))

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def create_linked_budget(self, task: str, limit: str) -> dict[str, object]:
        """Create a test budget linked to this temporary project."""
        self.store.register_session("codex", "thread-123", str(self.project))
        grant = self.store.create_session_hook_grant("codex", "thread-123")
        return self.tools.set_budget(task, limit, hook_grant=grant.token)

    def test_set_budget_returns_agent_friendly_status(self) -> None:
        result = self.tools.set_budget("Implement login", "10.00")

        self.assertEqual(result["task"], "Implement login")
        self.assertEqual(result["remaining_usd"], "10.00")
        self.assertFalse(result["hard_cap"])
        self.assertEqual(result["tracking_mode"], "ledger_only")

    def test_set_budget_links_hook_registered_session(self) -> None:
        self.store.register_session("codex", "thread-123", "/project")
        grant = self.store.create_session_hook_grant("codex", "thread-123")

        result = self.tools.set_budget("Implement login", "10.00", hook_grant=grant.token)

        link = self.store.get_active_session_budget("codex", "thread-123")
        self.assertTrue(result["session_linked"])
        self.assertIsNotNone(link)
        assert link is not None
        self.assertEqual(link.budget_id, result["budget_id"])

        with self.assertRaisesRegex(ValueError, "already used"):
            self.tools.set_budget("Replay", "10.00", hook_grant=grant.token)

    def test_get_budget_status_includes_active_reservations(self) -> None:
        created = self.tools.set_budget("Implement login", "10.00")
        budget_id = str(created["budget_id"])
        self.store.create_reservation(budget_id, Decimal("2.50"))

        result = self.tools.get_budget_status(budget_id)

        self.assertEqual(result["reserved_usd"], "2.50")
        self.assertEqual(result["remaining_usd"], "7.50")

    def test_get_budget_status_identifies_uncertain_reserved_money(self) -> None:
        created = self.tools.set_budget("Implement login", "10.00")
        budget_id = str(created["budget_id"])
        reservation = self.store.create_reservation(
            budget_id,
            Decimal("2.50"),
            provider="openai",
            model="model-a",
            client_request_id="client-1",
        )
        self.store.mark_reservation_uncertain(reservation.id, "provider_result_unknown")

        result = self.tools.get_budget_status(budget_id)

        self.assertEqual(result["uncertain_reservations"], 1)
        self.assertEqual(result["uncertain_reserved_usd"], "2.50")

    def test_estimate_task_compares_range_without_reserving_money(self) -> None:
        (self.project / "app.py").write_text("print('hello')\n", encoding="utf-8")
        created = self.create_linked_budget("Implement login", "10.00")
        budget_id = str(created["budget_id"])
        self.store.record_spend(budget_id, Decimal("2"))
        self.store.create_reservation(budget_id, Decimal("1"))

        result = self.tools.estimate_task(budget_id, "model-a")

        self.assertEqual(result["available_usd"], "7.00")
        self.assertEqual(result["estimate_source"], "local_repository_heuristic")
        self.assertEqual(result["estimate_confidence"], "low")
        self.assertEqual(result["repository_source_files"], 1)
        self.assertFalse(result["source_contents_read"])
        self.assertFalse(result["money_reserved"])
        self.assertEqual(self.store.get(budget_id).budget.reserved_usd, Decimal("1"))

    def test_checkpoint_recommends_scope_reduction_for_uncertain_estimate(self) -> None:
        created = self.tools.set_budget("Implement login", "10")

        result = self.tools.checkpoint_budget(
            str(created["budget_id"]),
            "50",
            "7",
            "12",
        )

        self.assertEqual(result["progress_percent"], "50")
        self.assertEqual(result["feasibility"], "may_fit")
        self.assertEqual(result["recommended_action"], "reduce_scope")

    def test_checkpoint_stops_new_work_at_safety_threshold(self) -> None:
        created = self.tools.set_budget("Implement login", "10")
        budget_id = str(created["budget_id"])
        self.store.record_spend(budget_id, Decimal("9"))

        result = self.tools.checkpoint_budget(budget_id, "90", "0.25", "0.50")

        self.assertEqual(result["budget_health"], "stop")
        self.assertFalse(result["should_start_new_work"])
        self.assertEqual(result["recommended_action"], "stop_safely")

    def test_reduce_scope_checks_fit_but_does_not_change_task_automatically(self) -> None:
        created = self.tools.set_budget("Build everything", "10")
        budget_id = str(created["budget_id"])

        result = self.tools.reduce_scope(budget_id, "Build login only", "4")

        self.assertTrue(result["scope_fits"])
        self.assertFalse(result["scope_changed"])
        self.assertTrue(result["requires_user_acceptance"])
        self.assertEqual(self.store.get(budget_id).task, "Build everything")

    def test_request_more_budget_requires_approval_and_never_changes_limit(self) -> None:
        created = self.tools.set_budget("Implement login", "10")
        budget_id = str(created["budget_id"])

        result = self.tools.request_more_budget(budget_id, "15")

        self.assertTrue(result["approval_required"])
        self.assertFalse(result["approved"])
        self.assertFalse(result["limit_changed"])
        self.assertEqual(result["request_status"], "pending")
        self.assertIsInstance(result["request_id"], str)
        self.assertEqual(result["additional_usd_requested"], "5")
        self.assertEqual(self.store.get(budget_id).budget.limit_usd, Decimal("10"))

    def test_approved_budget_increase_changes_exact_limit(self) -> None:
        created = self.tools.set_budget("Implement login", "10")
        request = self.tools.request_more_budget(str(created["budget_id"]), "15")

        result = self.tools.approve_budget_increase(str(request["request_id"]), "15")

        self.assertTrue(result["approved"])
        self.assertTrue(result["limit_changed"])
        self.assertEqual(result["limit_usd"], "15")

    def test_invalid_checkpoints_and_budget_requests_are_rejected(self) -> None:
        created = self.tools.set_budget("Implement login", "10")
        budget_id = str(created["budget_id"])

        with self.assertRaisesRegex(ValueError, "between 0 and 100"):
            self.tools.checkpoint_budget(budget_id, "101", "1", "2")
        with self.assertRaisesRegex(ValueError, "greater than"):
            self.tools.request_more_budget(budget_id, "10")
        with self.assertRaisesRegex(ValueError, "finite"):
            self.tools.checkpoint_budget(budget_id, "50", "NaN", "5")

    def test_automatic_estimate_requires_an_active_session_link(self) -> None:
        created = self.tools.set_budget("Implement login", "10")

        with self.assertRaisesRegex(LookupError, "active coding session"):
            self.tools.estimate_task(str(created["budget_id"]), "model-a")

    def test_finish_task_summarizes_usage(self) -> None:
        created = self.tools.set_budget("Implement login", "10.00")
        budget_id = str(created["budget_id"])
        report = UsageReport(
            "example",
            "model-a",
            TokenUsage(input_tokens=100, output_tokens=20, cached_input_tokens=50),
        )
        self.store.record_usage_event(
            budget_id,
            "request-1",
            report,
            ResolvedCost(Decimal("0.25"), CostSource.PROVIDER),
        )

        result = self.tools.finish_task(budget_id, "completed")

        self.assertEqual(result["outcome"], "completed")
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(result["input_tokens"], 100)
        self.assertEqual(result["spent_usd"], "0.25")

    def test_finish_task_waits_for_active_reservations(self) -> None:
        created = self.tools.set_budget("Implement login", "10.00")
        budget_id = str(created["budget_id"])
        self.store.create_reservation(budget_id, Decimal("2.50"))

        result = self.tools.finish_task(budget_id, "completed")

        self.assertEqual(result["task_status"], "finishing")
        self.assertFalse(result["summary_final"])
        self.assertFalse(result["should_start_new_work"])

    def test_finish_task_waits_for_linked_session_and_finished_task_blocks_new_work(self) -> None:
        created = self.create_linked_budget("Implement login", "10.00")
        budget_id = str(created["budget_id"])

        finishing = self.tools.finish_task(budget_id, "completed")

        self.assertEqual(finishing["task_status"], "finishing")
        self.assertFalse(finishing["summary_final"])
        self.assertFalse(finishing["should_start_new_work"])

        self.store.end_session("codex", "thread-123")
        finished = self.tools.get_budget_status(budget_id)

        self.assertEqual(finished["task_status"], "finished")
        self.assertFalse(finished["should_start_new_work"])

    def test_finish_from_different_trusted_session_recovers_crashed_link(self) -> None:
        created = self.create_linked_budget("Implement login", "10.00")
        budget_id = str(created["budget_id"])
        self.store.register_session("codex", "recovery-session", "/project")
        grant = self.store.create_session_hook_grant("codex", "recovery-session")

        normal = self.tools.finish_task(budget_id, "done", hook_grant=grant.token)
        self.assertEqual(normal["task_status"], "finishing")
        grant = self.store.create_session_hook_grant("codex", "recovery-session")
        result = self.tools.finish_task(
            budget_id,
            "recovered after crash",
            hook_grant=grant.token,
            recover_crashed_session=True,
        )

        self.assertEqual(result["task_status"], "finished")
        self.assertTrue(result["summary_final"])
        self.assertEqual(
            self.store.get_session("codex", "thread-123").status.value,
            "ended",
        )

    def test_unpriced_usage_blocks_new_work_and_final_summary(self) -> None:
        created = self.tools.set_budget("Implement login", "10.00")
        budget_id = str(created["budget_id"])
        self.store.record_accounting_issue(
            budget_id,
            "codex:future-call",
            "unpriced_model_call",
            "future-model",
        )

        status = self.tools.get_budget_status(budget_id)
        finished = self.tools.finish_task(budget_id, "stopped safely")

        self.assertFalse(status["cost_tracking_complete"])
        checkpoint = self.tools.checkpoint_budget(budget_id, "50", "1", "2")
        self.assertEqual(checkpoint["recommended_action"], "stop_safely")
        self.assertEqual(status["unpriced_calls"], 1)
        self.assertFalse(status["should_start_new_work"])
        self.assertFalse(finished["summary_final"])
