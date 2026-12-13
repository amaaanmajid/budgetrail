"""Learn conservative subscription-quota estimates from local history."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from budgetrail.pricing import PricingRegistry, TokenUsage
from budgetrail.sessions import QuotaSnapshot


@dataclass(frozen=True)
class QuotaEstimate:
    """Predicted percentage consumption for one subscription window."""

    window_name: str
    estimated_percent: Decimal
    observations: int


@dataclass(frozen=True)
class QuotaAdmissionDecision:
    """Whether another subscription-backed call is safe to start."""

    allowed: bool
    reason: str
    projected_percent_by_window: dict[str, Decimal]


class QuotaEstimator:
    """Estimate quota burn using historical quota deltas per API-equivalent USD."""

    def __init__(self, pricing: PricingRegistry, safety_multiplier: Decimal = Decimal("1.25")):
        if safety_multiplier < 1:
            raise ValueError("Safety multiplier must be at least 1.")
        self.pricing = pricing
        self.safety_multiplier = safety_multiplier

    def estimate(
        self,
        snapshots: list[QuotaSnapshot],
        provider: str,
        model: str,
        expected_usage: TokenUsage,
    ) -> list[QuotaEstimate]:
        """Predict quota burn using a conservative 90th-percentile historical ratio."""
        pricing = self.pricing.get(provider, model)
        expected_cost = pricing.calculate_cost(expected_usage)
        if expected_cost <= 0:
            return []

        ratios_by_window: dict[str, list[Decimal]] = {}
        previous: dict[tuple[str, str, datetime], QuotaSnapshot] = {}
        for snapshot in snapshots:
            if snapshot.model != model:
                continue
            key = (snapshot.session_id, snapshot.window_name, snapshot.resets_at)
            prior = previous.get(key)
            previous[key] = snapshot
            if prior is None:
                continue
            delta = snapshot.used_percent - prior.used_percent
            if delta <= 0:
                continue
            historical_cost = pricing.calculate_cost(snapshot.last_usage)
            if historical_cost <= 0:
                continue
            ratios_by_window.setdefault(snapshot.window_name, []).append(delta / historical_cost)

        estimates: list[QuotaEstimate] = []
        for window, ratios in sorted(ratios_by_window.items()):
            ratios.sort()
            index = max(0, ((len(ratios) * 9 + 9) // 10) - 1)
            conservative_ratio = ratios[min(index, len(ratios) - 1)]
            predicted = expected_cost * conservative_ratio * self.safety_multiplier
            estimates.append(
                QuotaEstimate(
                    window_name=window,
                    estimated_percent=min(Decimal("100"), predicted),
                    observations=len(ratios),
                )
            )
        return estimates


class SubscriptionQuotaGuard:
    """Stop calls before a configured subscription quota safety threshold."""

    def __init__(
        self,
        stop_at_percent: Decimal = Decimal("90"),
        minimum_observations: int = 3,
    ) -> None:
        if not Decimal("0") < stop_at_percent <= Decimal("100"):
            raise ValueError("Stop percentage must be greater than 0 and at most 100.")
        if minimum_observations < 1:
            raise ValueError("Minimum observations must be positive.")
        self.stop_at_percent = stop_at_percent
        self.minimum_observations = minimum_observations

    def evaluate(
        self,
        snapshots: list[QuotaSnapshot],
        estimates: list[QuotaEstimate],
    ) -> QuotaAdmissionDecision:
        """Reject when current plus estimated burn reaches the safety threshold."""
        latest: dict[str, QuotaSnapshot] = {}
        for snapshot in snapshots:
            current = latest.get(snapshot.window_name)
            if current is None or snapshot.timestamp > current.timestamp:
                latest[snapshot.window_name] = snapshot

        usable = {
            estimate.window_name: estimate
            for estimate in estimates
            if estimate.observations >= self.minimum_observations
        }
        projected: dict[str, Decimal] = {}
        for window_name, snapshot in latest.items():
            estimate = usable.get(window_name)
            if estimate is None:
                continue
            projected[window_name] = snapshot.used_percent + estimate.estimated_percent

        if not projected:
            return QuotaAdmissionDecision(
                allowed=False,
                reason="Insufficient quota history for a safe subscription estimate.",
                projected_percent_by_window={},
            )

        blocked = [
            window for window, percent in projected.items() if percent >= self.stop_at_percent
        ]
        if blocked:
            return QuotaAdmissionDecision(
                allowed=False,
                reason=(
                    "Call stopped before the subscription safety threshold in: "
                    + ", ".join(sorted(blocked))
                ),
                projected_percent_by_window=projected,
            )
        return QuotaAdmissionDecision(
            allowed=True,
            reason="Estimated quota consumption fits within the safety threshold.",
            projected_percent_by_window=projected,
        )
