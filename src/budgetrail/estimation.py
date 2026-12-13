"""API-equivalent cost estimates for imported coding-harness calls."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from budgetrail.pricing import PricingRegistry, UnknownModelError
from budgetrail.sessions import SessionCall


@dataclass(frozen=True)
class ModelCostSummary:
    """Aggregate API-equivalent cost for one harness model."""

    harness: str
    model: str
    calls: int
    cost_usd: Decimal


@dataclass(frozen=True)
class UsageCostReport:
    """Priced calls plus model names absent from the live catalogue."""

    summaries: list[ModelCostSummary]
    unpriced_calls: dict[tuple[str, str], int]

    @property
    def total_cost_usd(self) -> Decimal:
        return sum((summary.cost_usd for summary in self.summaries), Decimal("0"))


class Feasibility(StrEnum):
    """How a cost range compares with currently available task money."""

    FITS = "fits"
    MAY_FIT = "may_fit"
    DOES_NOT_FIT = "does_not_fit"


@dataclass(frozen=True)
class TaskCostAssessment:
    """Deterministic comparison of an estimate range with available USD."""

    available_usd: Decimal
    estimated_min_usd: Decimal
    estimated_max_usd: Decimal
    feasibility: Feasibility

    @property
    def estimated_shortfall_usd(self) -> Decimal:
        """Return money needed to cover the estimate's safe upper bound."""
        return max(Decimal("0"), self.estimated_max_usd - self.available_usd)


def assess_task_cost(
    available_usd: Decimal,
    estimated_min_usd: Decimal,
    estimated_max_usd: Decimal,
) -> TaskCostAssessment:
    """Compare a model-provided task estimate without reserving or spending money."""
    if available_usd < 0:
        raise ValueError("Available budget cannot be negative.")
    if estimated_min_usd < 0 or estimated_max_usd <= 0:
        raise ValueError("Task estimates must be non-negative and have a positive maximum.")
    if estimated_min_usd > estimated_max_usd:
        raise ValueError("Minimum task estimate cannot exceed maximum estimate.")
    if estimated_max_usd <= available_usd:
        feasibility = Feasibility.FITS
    elif estimated_min_usd <= available_usd:
        feasibility = Feasibility.MAY_FIT
    else:
        feasibility = Feasibility.DOES_NOT_FIT
    return TaskCostAssessment(
        available_usd=available_usd,
        estimated_min_usd=estimated_min_usd,
        estimated_max_usd=estimated_max_usd,
        feasibility=feasibility,
    )


def estimate_api_equivalent_cost(
    calls: list[SessionCall], pricing: PricingRegistry
) -> UsageCostReport:
    """Price session metadata using current public API rates."""
    totals: dict[tuple[str, str], tuple[int, Decimal]] = {}
    unpriced: dict[tuple[str, str], int] = {}
    for call in calls:
        provider = _provider_for_harness(call.harness)
        key = (call.harness, call.model)
        if provider is None or call.model == "<synthetic>":
            unpriced[key] = unpriced.get(key, 0) + 1
            continue
        try:
            cost = pricing.get(provider, call.model).calculate_cost(call.tokens)
        except UnknownModelError:
            unpriced[key] = unpriced.get(key, 0) + 1
            continue
        count, total = totals.get(key, (0, Decimal("0")))
        totals[key] = (count + 1, total + cost)
    summaries = [
        ModelCostSummary(harness, model, count, cost)
        for (harness, model), (count, cost) in sorted(totals.items())
    ]
    return UsageCostReport(summaries, unpriced)


def _provider_for_harness(harness: str) -> str | None:
    return {"claude": "anthropic", "codex": "openai"}.get(harness)
