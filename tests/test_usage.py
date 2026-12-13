"""Tests for vendor-neutral usage and cost resolution."""

from decimal import Decimal
from unittest import TestCase

from budgetrail.pricing import ModelPricing, PricingRegistry, TokenUsage
from budgetrail.usage import CostResolver, CostSource, UsageReport


class CostResolverTests(TestCase):
    """Verify vendor costs take priority over fallback calculations."""

    def setUp(self) -> None:
        pricing = ModelPricing(
            provider="example",
            model="model-a",
            input_per_million_usd=Decimal("2"),
            output_per_million_usd=Decimal("8"),
        )
        self.resolver = CostResolver(PricingRegistry([pricing]))

    def test_provider_reported_cost_is_preferred(self) -> None:
        report = UsageReport(
            provider="example",
            model="model-a",
            tokens=TokenUsage(input_tokens=1_000_000),
            reported_cost_usd=Decimal("1.75"),
            reported_cost_source=CostSource.PROVIDER,
        )

        resolved = self.resolver.resolve(report)

        self.assertEqual(resolved.amount_usd, Decimal("1.75"))
        self.assertEqual(resolved.source, CostSource.PROVIDER)

    def test_phoenix_reported_cost_is_preferred(self) -> None:
        report = UsageReport(
            provider="example",
            model="model-a",
            tokens=TokenUsage(),
            reported_cost_usd=Decimal("0.42"),
            reported_cost_source=CostSource.PHOENIX,
        )

        resolved = self.resolver.resolve(report)

        self.assertEqual(resolved.amount_usd, Decimal("0.42"))
        self.assertEqual(resolved.source, CostSource.PHOENIX)

    def test_pricing_registry_is_only_a_fallback(self) -> None:
        report = UsageReport(
            provider="example",
            model="model-a",
            tokens=TokenUsage(input_tokens=500_000, output_tokens=125_000),
        )

        resolved = self.resolver.resolve(report)

        self.assertEqual(resolved.amount_usd, Decimal("2.00"))
        self.assertEqual(resolved.source, CostSource.CALCULATED)

    def test_reported_cost_requires_a_source(self) -> None:
        with self.assertRaises(ValueError):
            UsageReport(
                provider="example",
                model="model-a",
                tokens=TokenUsage(),
                reported_cost_usd=Decimal("0.42"),
            )
