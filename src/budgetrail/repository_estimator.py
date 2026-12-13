"""Privacy-safe repository reconnaissance and heuristic task-cost estimation."""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import StrEnum
from pathlib import Path

from budgetrail.catalog import LivePricingCatalog
from budgetrail.pricing import PricingRegistry, TokenUsage

MAX_SCANNED_FILES = 20_000
IGNORED_DIRECTORIES = frozenset(
    {
        ".git",
        ".hg",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "target",
        "vendor",
    }
)
SOURCE_SUFFIXES = frozenset(
    {
        ".c",
        ".cc",
        ".cpp",
        ".cs",
        ".css",
        ".go",
        ".h",
        ".hpp",
        ".html",
        ".java",
        ".js",
        ".jsx",
        ".kt",
        ".kts",
        ".php",
        ".py",
        ".rb",
        ".rs",
        ".scala",
        ".sh",
        ".sql",
        ".swift",
        ".ts",
        ".tsx",
        ".vue",
    }
)
HIGH_COMPLEXITY_TERMS = frozenset(
    {
        "architecture",
        "authentication",
        "authorization",
        "database migration",
        "distributed",
        "integration",
        "multi-agent",
        "payment",
        "performance",
        "production",
        "refactor",
        "security",
    }
)
LOW_COMPLEXITY_TERMS = frozenset({"comment", "documentation", "readme", "rename", "typo"})


class TaskComplexity(StrEnum):
    """Coarse task complexity inferred without reading repository contents."""

    SMALL = "small"
    MEDIUM = "medium"
    LARGE = "large"


@dataclass(frozen=True)
class RepositorySignals:
    """Aggregated repository facts that reveal no source or prompt contents."""

    files_scanned: int
    source_files: int
    test_files: int
    source_bytes: int
    scan_truncated: bool


@dataclass(frozen=True)
class RepositoryTaskEstimate:
    """API-equivalent task estimate derived from repository metadata and live rates."""

    provider: str
    model: str
    complexity: TaskComplexity
    minimum_calls: int
    maximum_calls: int
    minimum_tokens: TokenUsage
    maximum_tokens: TokenUsage
    minimum_cost_usd: Decimal
    maximum_cost_usd: Decimal
    signals: RepositorySignals


class RepositoryTaskEstimator:
    """Estimate task cost without reading or persisting file contents."""

    def __init__(self, pricing: PricingRegistry) -> None:
        self.pricing = pricing

    def estimate(
        self,
        task: str,
        repository: Path,
        provider: str,
        model: str,
    ) -> RepositoryTaskEstimate:
        """Scan repository metadata and apply the selected model's public API rates."""
        cleaned_task = task.strip()
        if not cleaned_task:
            raise ValueError("Task description cannot be empty.")
        if not repository.is_dir():
            raise ValueError(f"Repository path {repository} is not a directory.")
        signals = scan_repository(repository)
        complexity = classify_task_complexity(cleaned_task, signals)
        minimum_calls, maximum_calls = _call_range(complexity, signals.test_files)
        repository_tokens = min(signals.source_bytes // 4, 250_000)
        minimum_input_per_call = 4_000 + min(repository_tokens // 25, 12_000)
        maximum_input_per_call = 12_000 + min(repository_tokens // 5, 70_000)
        output_ranges = {
            TaskComplexity.SMALL: (800, 3_000),
            TaskComplexity.MEDIUM: (1_200, 5_000),
            TaskComplexity.LARGE: (2_000, 8_000),
        }
        minimum_output_per_call, maximum_output_per_call = output_ranges[complexity]
        minimum_tokens = TokenUsage(
            input_tokens=minimum_calls * minimum_input_per_call,
            output_tokens=minimum_calls * minimum_output_per_call,
        )
        maximum_tokens = TokenUsage(
            input_tokens=maximum_calls * maximum_input_per_call,
            output_tokens=maximum_calls * maximum_output_per_call,
        )
        model_pricing = self.pricing.get(provider, model)
        minimum_cost = model_pricing.calculate_cost(minimum_tokens)
        # Tool results and changing context make the upper estimate less certain.
        maximum_cost = model_pricing.calculate_cost(maximum_tokens) * Decimal("1.25")
        return RepositoryTaskEstimate(
            provider=provider,
            model=model,
            complexity=complexity,
            minimum_calls=minimum_calls,
            maximum_calls=maximum_calls,
            minimum_tokens=minimum_tokens,
            maximum_tokens=maximum_tokens,
            minimum_cost_usd=_round_usd(minimum_cost, ROUND_FLOOR),
            maximum_cost_usd=_round_usd(maximum_cost, ROUND_CEILING),
            signals=signals,
        )


class LiveRepositoryTaskEstimator:
    """Refresh live public pricing only when a repository estimate is requested."""

    def __init__(self, catalog: LivePricingCatalog) -> None:
        self.catalog = catalog

    def estimate(
        self,
        task: str,
        repository: Path,
        provider: str,
        model: str,
    ) -> RepositoryTaskEstimate:
        """Estimate using the cached catalogue, refreshing it at most once per day."""
        try:
            self.catalog.refresh_if_stale()
        except OSError:
            if not self.catalog.cache_path.exists():
                raise
        return RepositoryTaskEstimator(self.catalog.load_registry()).estimate(
            task,
            repository,
            provider,
            model,
        )


def scan_repository(repository: Path) -> RepositorySignals:
    """Return aggregate file metadata without opening source files or following symlinks."""
    files_scanned = 0
    source_files = 0
    test_files = 0
    source_bytes = 0
    truncated = False
    for directory, directory_names, file_names in os.walk(repository, followlinks=False):
        directory_names[:] = [
            name
            for name in directory_names
            if name not in IGNORED_DIRECTORIES and not name.startswith(".")
        ]
        for file_name in file_names:
            if files_scanned >= MAX_SCANNED_FILES:
                truncated = True
                break
            path = Path(directory) / file_name
            if path.is_symlink():
                continue
            files_scanned += 1
            if path.suffix.lower() not in SOURCE_SUFFIXES:
                continue
            source_files += 1
            lowered_parts = {part.lower() for part in path.parts}
            lowered_stem = path.stem.lower()
            if (
                "test" in lowered_parts
                or "tests" in lowered_parts
                or "spec" in lowered_parts
                or lowered_stem.startswith("test_")
                or lowered_stem.endswith("_test")
                or lowered_stem.endswith(".spec")
            ):
                test_files += 1
            try:
                source_bytes += path.stat().st_size
            except OSError:
                continue
        if truncated:
            break
    return RepositorySignals(
        files_scanned=files_scanned,
        source_files=source_files,
        test_files=test_files,
        source_bytes=source_bytes,
        scan_truncated=truncated,
    )


def classify_task_complexity(task: str, signals: RepositorySignals) -> TaskComplexity:
    """Classify task scope using its short description and repository aggregates."""
    lowered_task = task.lower()
    score = 1
    if signals.source_files >= 100 or signals.source_bytes >= 1_000_000:
        score += 1
    if signals.source_files >= 1_000 or signals.source_bytes >= 10_000_000:
        score += 1
    score += min(2, sum(term in lowered_task for term in HIGH_COMPLEXITY_TERMS))
    if any(term in lowered_task for term in LOW_COMPLEXITY_TERMS):
        score -= 1
    if score <= 1:
        return TaskComplexity.SMALL
    if score <= 2:
        return TaskComplexity.MEDIUM
    return TaskComplexity.LARGE


def _call_range(complexity: TaskComplexity, test_files: int) -> tuple[int, int]:
    ranges = {
        TaskComplexity.SMALL: (2, 5),
        TaskComplexity.MEDIUM: (4, 9),
        TaskComplexity.LARGE: (7, 16),
    }
    minimum, maximum = ranges[complexity]
    if test_files == 0:
        maximum += 2
    return minimum, maximum


def _round_usd(value: Decimal, rounding: str) -> Decimal:
    rounded = value.quantize(Decimal("0.000001"), rounding=rounding)
    return max(Decimal("0.000001"), rounded)
