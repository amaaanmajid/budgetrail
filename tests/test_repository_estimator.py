"""Tests for privacy-safe repository task estimation."""

from decimal import Decimal
from pathlib import Path

from budgetrail.pricing import ModelPricing, PricingRegistry
from budgetrail.repository_estimator import (
    RepositoryTaskEstimator,
    TaskComplexity,
    classify_task_complexity,
    scan_repository,
)


def test_scan_repository_returns_only_aggregated_metadata(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    private_text = "private-source-content-must-not-be-returned"
    (tmp_path / "src" / "app.py").write_text(private_text, encoding="utf-8")
    (tmp_path / "tests" / "test_app.py").write_text("def test_app(): pass", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "ignored.py").write_text("ignored", encoding="utf-8")

    signals = scan_repository(tmp_path)

    assert signals.source_files == 2
    assert signals.test_files == 1
    assert signals.files_scanned == 2
    assert private_text not in repr(signals)


def test_repository_estimate_uses_model_rates_and_conservative_range(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    pricing = PricingRegistry([ModelPricing("openai", "model-a", Decimal("2"), Decimal("8"))])

    estimate = RepositoryTaskEstimator(pricing).estimate(
        "Implement authentication and security integration",
        tmp_path,
        "openai",
        "model-a",
    )

    assert estimate.complexity is TaskComplexity.LARGE
    assert estimate.minimum_calls < estimate.maximum_calls
    assert estimate.minimum_cost_usd < estimate.maximum_cost_usd
    assert estimate.minimum_tokens.input_tokens > 0


def test_simple_documentation_task_is_small(tmp_path: Path) -> None:
    signals = scan_repository(tmp_path)

    complexity = classify_task_complexity("Fix README typo", signals)

    assert complexity is TaskComplexity.SMALL
