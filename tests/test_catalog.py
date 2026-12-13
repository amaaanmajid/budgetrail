import json
import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from budgetrail.catalog import LivePricingCatalog
from budgetrail.pricing import TokenUsage


def test_load_registry_uses_catalog_token_rates(tmp_path: Path) -> None:
    cache = tmp_path / "prices.json"
    cache.write_text(
        json.dumps(
            {
                "openai/model-a": {
                    "litellm_provider": "openai",
                    "input_cost_per_token": 0.000001,
                    "output_cost_per_token": 0.000002,
                    "cache_read_input_token_cost": 0.0000001,
                    "cache_creation_input_token_cost": 0.00000125,
                    "cache_creation_input_token_cost_above_1hr": 0.000002,
                }
            }
        ),
        encoding="utf-8",
    )

    pricing = LivePricingCatalog(cache).load_registry().get("openai", "model-a")

    assert pricing.calculate_cost(TokenUsage(input_tokens=1_000_000)) == Decimal("1.0000000")
    assert pricing.cache_write_1h_input_per_million_usd == Decimal("2.000000")


def test_fresh_catalog_is_not_downloaded(tmp_path: Path) -> None:
    cache = tmp_path / "prices.json"
    cache.write_text("{}", encoding="utf-8")
    os.utime(cache, None)

    refreshed = LivePricingCatalog(cache, "https://invalid.example").refresh_if_stale(
        timedelta(days=1)
    )

    assert refreshed is False
