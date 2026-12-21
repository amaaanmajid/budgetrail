"""Application services exposed as MCP tools."""

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from budgetrail.budget import BudgetHealth, assess_budget_safety
from budgetrail.estimation import TaskCostAssessment, assess_task_cost
from budgetrail.repository_estimator import (
    LiveRepositoryTaskEstimator,
    RepositoryTaskEstimator,
)
from budgetrail.storage import BudgetStore, TaskStatus

TaskEstimator = RepositoryTaskEstimator | LiveRepositoryTaskEstimator


class BudgetTools:
    """IDE-facing operations backed by the local budget ledger."""

    def __init__(self, store: BudgetStore, task_estimator: TaskEstimator | None = None) -> None:
        self.store = store
        self.task_estimator = task_estimator
        self.store.initialize()

    def set_budget(
        self,
        task: str,
        limit_usd: str,
        hook_grant: str | None = None,
    ) -> dict[str, Any]:
        """Create a hard USD budget for a coding task."""
        limit = self._decimal(limit_usd, "budget limit")

        grant = None
        if hook_grant is not None:
            grant = self.store.consume_session_hook_grant(hook_grant)

        stored = self.store.create(task, limit)
        response = self._budget_response(stored.id)
        response["session_linked"] = False
        if grant is not None:
            self.store.link_session_to_budget(grant.harness, grant.session_id, stored.id)
            response["session_linked"] = True
            response["harness"] = grant.harness
        return response

    def get_budget_status(self, budget_id: str) -> dict[str, Any]:
        """Return current spend, reservations, and remaining task budget."""
        return self._budget_response(budget_id)

    def estimate_task(
        self,
        budget_id: str,
        model: str,
    ) -> dict[str, Any]:
        """Estimate the task from repository metadata and compare it with available money."""
        if self.task_estimator is None:
            raise RuntimeError("Automatic task estimation is not configured.")
        cleaned_model = model.strip()
        if not cleaned_model:
            raise ValueError("Model cannot be empty.")
        stored = self.store.get(budget_id)
        session = self.store.get_active_session_for_budget(budget_id)
        provider = {"claude": "anthropic", "codex": "openai"}.get(session.harness)
        if provider is None:
            raise ValueError(f"Unsupported coding harness {session.harness!r}.")
        estimate = self.task_estimator.estimate(
            stored.task,
            Path(session.cwd),
            provider,
            cleaned_model,
        )
        assessment = assess_task_cost(
            max(Decimal("0"), stored.budget.remaining_usd),
            estimate.minimum_cost_usd,
            estimate.maximum_cost_usd,
        )
        response = self._budget_response(budget_id)
        response.update(self._assessment_response(assessment))
        response["estimate_only"] = True
        response["money_reserved"] = False
        response.update(
            {
                "estimate_source": "local_repository_heuristic",
                "estimate_confidence": "low",
                "cost_kind": "api_equivalent_estimate",
                "provider": estimate.provider,
                "model": estimate.model,
                "task_complexity": estimate.complexity.value,
                "estimated_model_calls_min": estimate.minimum_calls,
                "estimated_model_calls_max": estimate.maximum_calls,
                "estimated_input_tokens_min": estimate.minimum_tokens.input_tokens,
                "estimated_input_tokens_max": estimate.maximum_tokens.input_tokens,
                "estimated_output_tokens_min": estimate.minimum_tokens.output_tokens,
                "estimated_output_tokens_max": estimate.maximum_tokens.output_tokens,
                "repository_files_scanned": estimate.signals.files_scanned,
                "repository_source_files": estimate.signals.source_files,
                "repository_test_files": estimate.signals.test_files,
                "repository_scan_truncated": estimate.signals.scan_truncated,
                "source_contents_read": False,
            }
        )
        return response

    def checkpoint_budget(
        self,
        budget_id: str,
        progress_percent: str,
        estimated_remaining_min_usd: str,
        estimated_remaining_max_usd: str,
    ) -> dict[str, Any]:
        """Return budget health at a progress checkpoint without persisting private work details."""
        progress = self._decimal(progress_percent, "progress percentage")
        if progress < 0 or progress > 100:
            raise ValueError("Progress percentage must be between 0 and 100.")
        assessment = self._assessment(
            budget_id,
            estimated_remaining_min_usd,
            estimated_remaining_max_usd,
        )
        response = self._budget_response(budget_id)
        response.update(self._assessment_response(assessment))
        response["progress_percent"] = str(progress)
        health = BudgetHealth(str(response["budget_health"]))
        if not response["should_start_new_work"]:
            recommended_action = "stop_safely"
        elif assessment.feasibility.value == "does_not_fit":
            recommended_action = "stop_or_request_more_budget"
        elif assessment.feasibility.value == "may_fit":
            recommended_action = "reduce_scope"
        elif health is BudgetHealth.WARNING:
            recommended_action = "finish_current_scope_no_optional_work"
        else:
            recommended_action = "continue"
        response["recommended_action"] = recommended_action
        return response

    def reduce_scope(
        self,
        budget_id: str,
        proposed_scope: str,
        estimated_cost_usd: str,
    ) -> dict[str, Any]:
        """Check whether one model-proposed smaller scope safely fits available money."""
        cleaned_scope = proposed_scope.strip()
        if not cleaned_scope:
            raise ValueError("Proposed scope cannot be empty.")
        estimate = self._decimal(estimated_cost_usd, "scope estimate")
        assessment = self._assessment(budget_id, str(estimate), str(estimate))
        response = self._budget_response(budget_id)
        response.update(self._assessment_response(assessment))
        response["proposed_scope"] = cleaned_scope
        response["scope_fits"] = assessment.feasibility.value == "fits"
        response["scope_changed"] = False
        response["requires_user_acceptance"] = True
        return response

    def request_more_budget(
        self,
        budget_id: str,
        requested_new_limit_usd: str,
    ) -> dict[str, Any]:
        """Prepare an increase request without allowing the model to change the limit."""
        requested_limit = self._decimal(requested_new_limit_usd, "requested budget limit")
        stored = self.store.get(budget_id)
        request = self.store.create_budget_increase_request(budget_id, requested_limit)
        response = self._budget_response(budget_id)
        response.update(
            {
                "request_id": request.id,
                "request_status": request.status.value,
                "requested_new_limit_usd": str(requested_limit),
                "additional_usd_requested": str(requested_limit - stored.budget.limit_usd),
                "approval_required": True,
                "approved": False,
                "limit_changed": False,
            }
        )
        return response

    def approve_budget_increase(
        self,
        request_id: str,
        approved_new_limit_usd: str,
    ) -> dict[str, Any]:
        """Apply a user-approved pending increase after validating its exact amount."""
        approved_limit = self._decimal(approved_new_limit_usd, "approved budget limit")
        request = self.store.approve_budget_increase_request(request_id, approved_limit)
        response = self._budget_response(request.budget_id)
        response.update(
            {
                "request_id": request.id,
                "request_status": request.status.value,
                "approved": True,
                "limit_changed": True,
                "approved_new_limit_usd": str(request.requested_limit_usd),
            }
        )
        return response

    def finish_task(
        self,
        budget_id: str,
        outcome: str,
        hook_grant: str | None = None,
        recover_crashed_session: bool = False,
    ) -> dict[str, Any]:
        """Return a final budget and usage summary for a completed or stopped task."""
        if not outcome.strip():
            raise ValueError("Outcome cannot be empty.")
        if recover_crashed_session and not hook_grant:
            raise ValueError("Recovery requires a trusted session.")
        if hook_grant is not None:
            grant = self.store.consume_session_hook_grant(hook_grant)
            if recover_crashed_session:
                self.store.end_other_budget_sessions(budget_id, grant.harness, grant.session_id)
        task_state = self.store.request_finish(budget_id, outcome)
        response = self._budget_response(budget_id)
        events = self.store.list_usage_events(budget_id)
        cost_tracking_complete = self.store.count_accounting_issues(budget_id) == 0
        response.update(
            {
                "outcome": task_state.outcome,
                "task_status": task_state.status.value,
                "summary_final": (
                    task_state.status is TaskStatus.FINISHED and cost_tracking_complete
                ),
                "model_calls": len(events),
                "input_tokens": sum(event.tokens.input_tokens for event in events),
                "output_tokens": sum(event.tokens.output_tokens for event in events),
                "cached_input_tokens": sum(event.tokens.cached_input_tokens for event in events),
                "cache_write_input_tokens": sum(
                    event.tokens.cache_write_input_tokens for event in events
                ),
                "cache_write_1h_input_tokens": sum(
                    event.tokens.cache_write_1h_input_tokens for event in events
                ),
                "reasoning_output_tokens": sum(
                    event.tokens.reasoning_output_tokens for event in events
                ),
                "web_search_requests": sum(event.tokens.web_search_requests for event in events),
            }
        )
        return response

    def _budget_response(self, budget_id: str) -> dict[str, Any]:
        stored = self.store.get(budget_id)
        task_state = self.store.get_task_state(budget_id)
        safety = assess_budget_safety(stored.budget)
        uncertain = self.store.list_uncertain_reservations(budget_id)
        accounting_issues = self.store.count_accounting_issues(budget_id)
        return {
            "budget_id": stored.id,
            "task": stored.task,
            "limit_usd": str(stored.budget.limit_usd),
            "spent_usd": str(stored.budget.spent_usd),
            "reserved_usd": str(stored.budget.reserved_usd),
            "remaining_usd": str(stored.budget.remaining_usd),
            "over_budget_usd": str(max(Decimal("0"), -stored.budget.remaining_usd)),
            "hard_cap": False,
            "tracking_mode": "ledger_only",
            "task_status": task_state.status.value,
            "budget_health": safety.health.value,
            "remaining_percent": str(safety.remaining_percent),
            "warning_threshold_percent": str(safety.warning_threshold_percent),
            "stop_threshold_percent": str(safety.stop_threshold_percent),
            "should_start_new_work": (
                safety.should_start_new_work
                and task_state.status is TaskStatus.ACTIVE
                and accounting_issues == 0
            ),
            "cost_tracking_complete": accounting_issues == 0,
            "unpriced_calls": accounting_issues,
            "uncertain_reservations": len(uncertain),
            "uncertain_reserved_usd": str(
                sum((item.amount_usd for item in uncertain), Decimal("0"))
            ),
        }

    def _assessment(
        self,
        budget_id: str,
        minimum: str,
        maximum: str,
    ) -> TaskCostAssessment:
        stored = self.store.get(budget_id)
        return assess_task_cost(
            max(Decimal("0"), stored.budget.remaining_usd),
            self._decimal(minimum, "minimum estimate"),
            self._decimal(maximum, "maximum estimate"),
        )

    @staticmethod
    def _assessment_response(assessment: TaskCostAssessment) -> dict[str, Any]:
        return {
            "available_usd": str(assessment.available_usd),
            "estimated_min_usd": str(assessment.estimated_min_usd),
            "estimated_max_usd": str(assessment.estimated_max_usd),
            "estimated_shortfall_usd": str(assessment.estimated_shortfall_usd),
            "feasibility": assessment.feasibility.value,
        }

    @staticmethod
    def _decimal(value: str, label: str) -> Decimal:
        try:
            parsed = Decimal(value)
        except InvalidOperation as error:
            raise ValueError(f"{value!r} is not a valid {label}.") from error
        if not parsed.is_finite():
            raise ValueError(f"{value!r} is not a finite {label}.")
        return parsed
