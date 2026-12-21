"""Connect normalized harness calls to their linked task budgets."""

from dataclasses import dataclass
from enum import StrEnum

from budgetrail.budget import BudgetExceededError
from budgetrail.pricing import UnknownModelError
from budgetrail.sessions import SessionCall
from budgetrail.storage import BudgetStore
from budgetrail.usage import CostResolver, UsageReport


class CallAccountingStatus(StrEnum):
    """Outcome of attempting to charge one imported model call."""

    SETTLED = "settled"
    ALREADY_SETTLED = "already_settled"
    UNLINKED = "unlinked"
    UNPRICED = "unpriced"
    OVER_BUDGET = "over_budget"


@dataclass(frozen=True)
class CallAccountingResult:
    """Privacy-safe result for one call accounting attempt."""

    event_id: str
    status: CallAccountingStatus


@dataclass(frozen=True)
class AccountingSummary:
    """Counts from accounting a collection of model calls."""

    settled: int = 0
    already_settled: int = 0
    unlinked: int = 0
    unpriced: int = 0
    over_budget: int = 0


class SessionAccountingService:
    """Price and charge calls that occurred during an exact session-budget link."""

    def __init__(self, store: BudgetStore, cost_resolver: CostResolver) -> None:
        self.store = store
        self.store.initialize()
        self.cost_resolver = cost_resolver

    def account_call(self, call: SessionCall) -> CallAccountingResult:
        """Charge one call exactly once when it belongs to a linked budget."""
        event_id = f"{call.harness}:{call.event_id}"
        if self.store.usage_event_exists(event_id) or self.store.accounting_issue_exists(event_id):
            return CallAccountingResult(event_id, CallAccountingStatus.ALREADY_SETTLED)

        link = self.store.get_session_budget_at(call.harness, call.session_id, call.timestamp)
        if link is None:
            return CallAccountingResult(event_id, CallAccountingStatus.UNLINKED)

        provider = {"claude": "anthropic", "codex": "openai"}.get(call.harness)
        if provider is None or call.model == "<synthetic>":
            self.store.record_accounting_issue(
                link.budget_id,
                event_id,
                "unpriced_model_call",
                call.model,
            )
            return CallAccountingResult(event_id, CallAccountingStatus.UNPRICED)
        report = UsageReport(provider=provider, model=call.model, tokens=call.tokens)
        try:
            resolved = self.cost_resolver.resolve(report)
            over_budget = resolved.amount_usd > self.store.get(link.budget_id).budget.remaining_usd
            self.store.record_usage_event(
                link.budget_id,
                event_id,
                report,
                resolved,
                allow_observed_overrun=True,
            )
        except UnknownModelError:
            self.store.record_accounting_issue(
                link.budget_id,
                event_id,
                "unpriced_model_call",
                call.model,
            )
            return CallAccountingResult(event_id, CallAccountingStatus.UNPRICED)
        except BudgetExceededError:
            return CallAccountingResult(event_id, CallAccountingStatus.OVER_BUDGET)
        if over_budget:
            return CallAccountingResult(event_id, CallAccountingStatus.OVER_BUDGET)
        return CallAccountingResult(event_id, CallAccountingStatus.SETTLED)

    def account_calls(self, calls: list[SessionCall]) -> AccountingSummary:
        """Account calls and return aggregate outcomes without private content."""
        counts = {status: 0 for status in CallAccountingStatus}
        for call in calls:
            counts[self.account_call(call).status] += 1
        return AccountingSummary(
            settled=counts[CallAccountingStatus.SETTLED],
            already_settled=counts[CallAccountingStatus.ALREADY_SETTLED],
            unlinked=counts[CallAccountingStatus.UNLINKED],
            unpriced=counts[CallAccountingStatus.UNPRICED],
            over_budget=counts[CallAccountingStatus.OVER_BUDGET],
        )
