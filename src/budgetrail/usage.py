"""Normalize usage and cost data received from external vendors."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from budgetrail.pricing import PricingRegistry, TokenUsage

WEB_SEARCH_PER_REQUEST_USD = {"anthropic": Decimal("0.01")}


class CostSource(StrEnum):
    """Describe where a usage event's USD cost came from."""

    PROVIDER = "provider"
    PHOENIX = "phoenix"
    CALCULATED = "calculated"


@dataclass(frozen=True)
class UsageReport:
    """Provider-neutral usage information for one model call."""

    provider: str
    model: str
    tokens: TokenUsage
    reported_cost_usd: Decimal | None = None
    reported_cost_source: CostSource | None = None

    def __post_init__(self) -> None:
        if not self.provider.strip() or not self.model.strip():
            raise ValueError("Provider and model names cannot be empty.")
        if self.reported_cost_usd is not None and self.reported_cost_usd < 0:
            raise ValueError("Reported cost cannot be negative.")
        if (self.reported_cost_usd is None) != (self.reported_cost_source is None):
            raise ValueError("Reported cost and its source must be provided together.")


@dataclass(frozen=True)
class ResolvedCost:
    """A normalized USD cost and evidence describing its source."""

    amount_usd: Decimal
    source: CostSource


class CostResolver:
    """Prefer vendor costs and calculate only when no vendor cost exists."""

    def __init__(self, pricing_registry: PricingRegistry) -> None:
        self.pricing_registry = pricing_registry

    def resolve(self, report: UsageReport) -> ResolvedCost:
        """Resolve the most authoritative available cost for one model call."""
        if report.reported_cost_usd is not None and report.reported_cost_source is not None:
            return ResolvedCost(
                amount_usd=report.reported_cost_usd,
                source=report.reported_cost_source,
            )

        pricing = self.pricing_registry.get(report.provider, report.model)
        web_search_cost = Decimal(
            report.tokens.web_search_requests
        ) * WEB_SEARCH_PER_REQUEST_USD.get(report.provider.strip().lower(), Decimal("0"))
        return ResolvedCost(
            amount_usd=pricing.calculate_cost(report.tokens) + web_search_cost,
            source=CostSource.CALCULATED,
        )
