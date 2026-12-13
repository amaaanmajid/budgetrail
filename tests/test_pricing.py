"""Tests for token-cost calculations and price lookup."""

from decimal import Decimal
from unittest import TestCase

from budgetrail.pricing import ModelPricing, PricingRegistry, TokenUsage, UnknownModelError


class ModelPricingTests(TestCase):
    """Verify precise model-cost calculations."""

    def setUp(self) -> None:
        self.pricing = ModelPricing(
            provider="example",
            model="example-model",
            input_per_million_usd=Decimal("2"),
            output_per_million_usd=Decimal("8"),
            cached_input_per_million_usd=Decimal("0.20"),
            cache_write_input_per_million_usd=Decimal("2.50"),
            cache_write_1h_input_per_million_usd=Decimal("4"),
        )

    def test_cost_combines_each_token_category(self) -> None:
        usage = TokenUsage(
            input_tokens=500_000,
            output_tokens=250_000,
            cached_input_tokens=1_000_000,
            cache_write_input_tokens=100_000,
            cache_write_1h_input_tokens=100_000,
            reasoning_output_tokens=50_000,
        )

        cost = self.pricing.calculate_cost(usage)

        self.assertEqual(cost, Decimal("3.85"))

    def test_small_cost_keeps_sub_cent_precision(self) -> None:
        usage = TokenUsage(input_tokens=1, output_tokens=1)

        cost = self.pricing.calculate_cost(usage)

        self.assertEqual(cost, Decimal("0.000010"))

    def test_negative_tokens_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            TokenUsage(input_tokens=-1)


class PricingRegistryTests(TestCase):
    """Verify provider/model price lookup."""

    def test_lookup_is_case_insensitive(self) -> None:
        pricing = ModelPricing(
            provider="Example",
            model="Model-A",
            input_per_million_usd=Decimal("1"),
            output_per_million_usd=Decimal("2"),
        )
        registry = PricingRegistry([pricing])

        self.assertIs(registry.get("example", "model-a"), pricing)

    def test_unknown_model_raises_clear_error(self) -> None:
        registry = PricingRegistry()

        with self.assertRaises(UnknownModelError):
            registry.get("example", "missing")
