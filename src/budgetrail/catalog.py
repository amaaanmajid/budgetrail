"""Live model-pricing catalogue compatible with Phoenix's upstream data."""

import json
import ssl
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.request import urlopen

import certifi

from budgetrail.pricing import ModelPricing, PricingRegistry

DEFAULT_CATALOG_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)


class LivePricingCatalog:
    """Download and cache the pricing data used upstream by Phoenix."""

    def __init__(self, cache_path: Path, url: str = DEFAULT_CATALOG_URL) -> None:
        self.cache_path = cache_path
        self.url = url

    def refresh(self) -> None:
        """Atomically replace the local cache with the latest catalogue."""
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tls_context = ssl.create_default_context(cafile=certifi.where())
        with urlopen(  # noqa: S310 - fixed HTTPS default
            self.url,
            timeout=20,
            context=tls_context,
        ) as response:
            payload = response.read()
        parsed = json.loads(payload)
        if not isinstance(parsed, dict) or len(parsed) < 10:
            raise ValueError("Pricing catalogue response is invalid.")
        temporary_path = self.cache_path.with_suffix(".tmp")
        temporary_path.write_bytes(payload)
        temporary_path.replace(self.cache_path)

    def refresh_if_stale(self, maximum_age: timedelta = timedelta(hours=24)) -> bool:
        """Refresh a missing or stale cache and report whether it was downloaded."""
        if maximum_age.total_seconds() < 0:
            raise ValueError("Maximum catalogue age cannot be negative.")
        if self.cache_path.exists():
            modified = datetime.fromtimestamp(self.cache_path.stat().st_mtime, tz=UTC)
            if datetime.now(UTC) - modified <= maximum_age:
                return False
        self.refresh()
        return True

    def load_registry(self) -> PricingRegistry:
        """Load cached OpenAI and Anthropic token prices."""
        raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
        prices: list[ModelPricing] = []
        for identifier, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            provider = str(entry.get("litellm_provider") or "").lower()
            if provider not in {"openai", "anthropic"}:
                continue
            input_rate = entry.get("input_cost_per_token")
            output_rate = entry.get("output_cost_per_token")
            if input_rate is None or output_rate is None:
                continue
            model = str(identifier).split("/", 1)[-1]
            prices.append(
                ModelPricing(
                    provider=provider,
                    model=model,
                    input_per_million_usd=Decimal(str(input_rate)) * Decimal("1000000"),
                    output_per_million_usd=Decimal(str(output_rate)) * Decimal("1000000"),
                    cached_input_per_million_usd=Decimal(
                        str(entry.get("cache_read_input_token_cost") or 0)
                    )
                    * Decimal("1000000"),
                    cache_write_input_per_million_usd=Decimal(
                        str(entry.get("cache_creation_input_token_cost") or 0)
                    )
                    * Decimal("1000000"),
                    cache_write_1h_input_per_million_usd=Decimal(
                        str(entry.get("cache_creation_input_token_cost_above_1hr") or 0)
                    )
                    * Decimal("1000000"),
                )
            )
        return PricingRegistry(prices)
