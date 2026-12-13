"""Model pricing and token-cost calculations."""

from dataclasses import dataclass
from decimal import Decimal

TOKENS_PER_MILLION = Decimal("1000000")


class UnknownModelError(LookupError):
    """Raised when pricing for a requested model is unavailable."""


@dataclass(frozen=True)
class TokenUsage:
    """Billable token counts reported by a model provider."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    cache_write_1h_input_tokens: int = 0
    reasoning_output_tokens: int = 0
    web_search_requests: int = 0

    def __post_init__(self) -> None:
        if (
            min(
                self.input_tokens,
                self.output_tokens,
                self.cached_input_tokens,
                self.cache_write_input_tokens,
                self.cache_write_1h_input_tokens,
                self.reasoning_output_tokens,
                self.web_search_requests,
            )
            < 0
        ):
            raise ValueError("Token counts cannot be negative.")


@dataclass(frozen=True)
class ModelPricing:
    """USD prices per one million tokens for one provider model."""

    provider: str
    model: str
    input_per_million_usd: Decimal
    output_per_million_usd: Decimal
    cached_input_per_million_usd: Decimal = Decimal("0")
    cache_write_input_per_million_usd: Decimal = Decimal("0")
    cache_write_1h_input_per_million_usd: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        prices = (
            self.input_per_million_usd,
            self.output_per_million_usd,
            self.cached_input_per_million_usd,
            self.cache_write_input_per_million_usd,
            self.cache_write_1h_input_per_million_usd,
        )
        if min(prices) < 0:
            raise ValueError("Model prices cannot be negative.")
        if not self.provider.strip() or not self.model.strip():
            raise ValueError("Provider and model names cannot be empty.")

    def calculate_cost(self, usage: TokenUsage) -> Decimal:
        """Calculate total USD cost for reported token usage."""
        input_cost = Decimal(usage.input_tokens) * self.input_per_million_usd / TOKENS_PER_MILLION
        output_cost = (
            Decimal(usage.output_tokens) * self.output_per_million_usd / TOKENS_PER_MILLION
        )
        cached_input_cost = (
            Decimal(usage.cached_input_tokens)
            * self.cached_input_per_million_usd
            / TOKENS_PER_MILLION
        )
        cache_write_cost = (
            Decimal(usage.cache_write_input_tokens)
            * self.cache_write_input_per_million_usd
            / TOKENS_PER_MILLION
        )
        cache_write_1h_cost = (
            Decimal(usage.cache_write_1h_input_tokens)
            * self.cache_write_1h_input_per_million_usd
            / TOKENS_PER_MILLION
        )
        # Provider output totals already include reasoning tokens. The separate
        # reasoning count is retained for reporting and must not be charged twice.
        return input_cost + output_cost + cached_input_cost + cache_write_cost + cache_write_1h_cost


class PricingRegistry:
    """Look up pricing by provider and model name."""

    def __init__(self, prices: list[ModelPricing] | None = None) -> None:
        self._prices: dict[tuple[str, str], ModelPricing] = {}
        for price in prices or []:
            self.add(price)

    def add(self, pricing: ModelPricing) -> None:
        """Add or replace a model price."""
        key = self._key(pricing.provider, pricing.model)
        self._prices[key] = pricing

    def get(self, provider: str, model: str) -> ModelPricing:
        """Return pricing for a provider model."""
        key = self._key(provider, model)
        try:
            return self._prices[key]
        except KeyError as error:
            raise UnknownModelError(
                f"No pricing found for provider {provider!r}, model {model!r}."
            ) from error

    @staticmethod
    def _key(provider: str, model: str) -> tuple[str, str]:
        return provider.strip().lower(), model.strip().lower()
