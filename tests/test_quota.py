from datetime import UTC, datetime, timedelta
from decimal import Decimal

from budgetrail.pricing import ModelPricing, PricingRegistry, TokenUsage
from budgetrail.quota import QuotaEstimate, QuotaEstimator, SubscriptionQuotaGuard
from budgetrail.sessions import QuotaSnapshot


def snapshot(minutes: int, used: str, tokens: int = 1000) -> QuotaSnapshot:
    timestamp = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=minutes)
    return QuotaSnapshot(
        harness="codex",
        session_id="session-1",
        window_name="primary:300m",
        used_percent=Decimal(used),
        resets_at=datetime(2026, 1, 2, tzinfo=UTC),
        timestamp=timestamp,
        model="model-a",
        last_usage=TokenUsage(input_tokens=tokens),
    )


def registry() -> PricingRegistry:
    return PricingRegistry(
        [
            ModelPricing(
                provider="openai",
                model="model-a",
                input_per_million_usd=Decimal("10"),
                output_per_million_usd=Decimal("20"),
            )
        ]
    )


def test_quota_estimator_learns_from_percentage_deltas() -> None:
    estimates = QuotaEstimator(registry(), safety_multiplier=Decimal("1")).estimate(
        [snapshot(0, "10"), snapshot(1, "11"), snapshot(2, "12")],
        "openai",
        "model-a",
        TokenUsage(input_tokens=2000),
    )

    assert estimates == [QuotaEstimate("primary:300m", Decimal("2"), 2)]


def test_subscription_guard_stops_before_threshold() -> None:
    decision = SubscriptionQuotaGuard(
        stop_at_percent=Decimal("90"), minimum_observations=2
    ).evaluate(
        [snapshot(0, "89")],
        [QuotaEstimate("primary:300m", Decimal("1.5"), 4)],
    )

    assert decision.allowed is False
    assert decision.projected_percent_by_window["primary:300m"] == Decimal("90.5")


def test_subscription_guard_fails_closed_without_enough_history() -> None:
    decision = SubscriptionQuotaGuard(minimum_observations=3).evaluate(
        [snapshot(0, "20")],
        [QuotaEstimate("primary:300m", Decimal("1"), 2)],
    )

    assert decision.allowed is False
    assert decision.projected_percent_by_window == {}
