from datetime import UTC, datetime
from decimal import Decimal

from budgetrail.estimation import Feasibility, assess_task_cost, estimate_api_equivalent_cost
from budgetrail.pricing import ModelPricing, PricingRegistry, TokenUsage
from budgetrail.sessions import SessionCall


def test_estimate_api_equivalent_cost_groups_models() -> None:
    pricing = PricingRegistry([ModelPricing("openai", "model-a", Decimal("1"), Decimal("2"))])
    now = datetime.now(UTC)
    calls = [
        SessionCall("codex", "s", "1", "model-a", now, TokenUsage(1_000_000)),
        SessionCall("codex", "s", "2", "unknown", now, TokenUsage(1)),
    ]

    report = estimate_api_equivalent_cost(calls, pricing)

    assert report.total_cost_usd == Decimal("1")
    assert report.summaries[0].calls == 1
    assert report.unpriced_calls == {("codex", "unknown"): 1}


def test_task_cost_assessment_distinguishes_safe_uncertain_and_unaffordable() -> None:
    fits = assess_task_cost(Decimal("7"), Decimal("4"), Decimal("6"))
    uncertain = assess_task_cost(Decimal("7"), Decimal("5"), Decimal("8"))
    unaffordable = assess_task_cost(Decimal("7"), Decimal("8"), Decimal("10"))

    assert fits.feasibility is Feasibility.FITS
    assert uncertain.feasibility is Feasibility.MAY_FIT
    assert uncertain.estimated_shortfall_usd == Decimal("1")
    assert unaffordable.feasibility is Feasibility.DOES_NOT_FIT
