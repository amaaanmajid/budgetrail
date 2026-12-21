"""Core budget rules for BudgetRail."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


class InvalidBudgetError(ValueError):
    """Raised when a budget or spend amount is invalid."""


class BudgetExceededError(ValueError):
    """Raised when a charge would exceed the budget limit."""


class BudgetHealth(StrEnum):
    """Safety state derived from currently available task money."""

    HEALTHY = "healthy"
    WARNING = "warning"
    STOP = "stop"


@dataclass(frozen=True)
class BudgetSafetyAssessment:
    """Conservative guidance for deciding whether more task work should begin."""

    health: BudgetHealth
    remaining_percent: Decimal
    warning_threshold_percent: Decimal
    stop_threshold_percent: Decimal

    @property
    def should_start_new_work(self) -> bool:
        """Return whether starting another work phase is considered safe."""
        return self.health is not BudgetHealth.STOP


def assess_budget_safety(
    budget: "Budget",
    warning_threshold_percent: Decimal = Decimal("25"),
    stop_threshold_percent: Decimal = Decimal("10"),
) -> BudgetSafetyAssessment:
    """Classify available funds using conservative warning and stop thresholds."""
    if not Decimal("0") < stop_threshold_percent < warning_threshold_percent < Decimal("100"):
        raise InvalidBudgetError("Safety thresholds must satisfy 0 < stop < warning < 100.")
    remaining_percent = budget.remaining_usd * Decimal("100") / budget.limit_usd
    if remaining_percent <= stop_threshold_percent:
        health = BudgetHealth.STOP
    elif remaining_percent <= warning_threshold_percent:
        health = BudgetHealth.WARNING
    else:
        health = BudgetHealth.HEALTHY
    return BudgetSafetyAssessment(
        health=health,
        remaining_percent=remaining_percent,
        warning_threshold_percent=warning_threshold_percent,
        stop_threshold_percent=stop_threshold_percent,
    )


@dataclass
class Budget:
    """Track spending against one task's USD limit."""

    limit_usd: Decimal
    spent_usd: Decimal = Decimal("0")
    reserved_usd: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        """Validate values immediately after creating a budget."""
        if not all(v.is_finite() for v in (self.limit_usd, self.spent_usd, self.reserved_usd)):
            raise InvalidBudgetError("Budget amounts must be finite.")
        if self.limit_usd <= 0:
            raise InvalidBudgetError("Budget limit must be greater than zero.")
        if self.spent_usd < 0:
            raise InvalidBudgetError("Spent amount cannot be negative.")
        if self.reserved_usd < 0:
            raise InvalidBudgetError("Reserved amount cannot be negative.")
        # Previously admitted holds may coexist with later observed subscription overruns.
        if self.reserved_usd > self.limit_usd:
            raise BudgetExceededError("Reservations cannot exceed the budget limit.")

    @property
    def remaining_usd(self) -> Decimal:
        """Return the unspent portion of the budget."""
        return self.limit_usd - self.spent_usd - self.reserved_usd

    def can_spend(self, amount_usd: Decimal) -> bool:
        """Return whether an amount can be charged without exceeding the limit."""
        self._validate_charge(amount_usd)
        return amount_usd <= self.remaining_usd

    def record_spend(self, amount_usd: Decimal) -> None:
        """Record a charge, rejecting it if the budget cannot cover it."""
        if not self.can_spend(amount_usd):
            raise BudgetExceededError(
                f"Charge of ${amount_usd} exceeds the remaining ${self.remaining_usd}."
            )
        self.spent_usd += amount_usd

    def reserve(self, amount_usd: Decimal) -> None:
        """Reserve money before dispatching a potentially billable request."""
        if not self.can_spend(amount_usd):
            raise BudgetExceededError(
                f"Reservation of ${amount_usd} exceeds the remaining ${self.remaining_usd}."
            )
        self.reserved_usd += amount_usd

    def release(self, amount_usd: Decimal) -> None:
        """Return reserved money to the available budget."""
        self._validate_charge(amount_usd)
        if amount_usd > self.reserved_usd:
            raise InvalidBudgetError("Cannot release more than the reserved amount.")
        self.reserved_usd -= amount_usd

    def settle_reservation(self, reserved_usd: Decimal, actual_usd: Decimal) -> None:
        """Replace a reservation with the request's actual cost."""
        self._validate_charge(reserved_usd)
        if actual_usd < 0:
            raise InvalidBudgetError("Actual cost cannot be negative.")
        if reserved_usd > self.reserved_usd:
            raise InvalidBudgetError("Cannot settle more than the reserved amount.")

        reserved_after_settlement = self.reserved_usd - reserved_usd
        available_after_release = self.limit_usd - self.spent_usd - reserved_after_settlement
        if actual_usd > max(reserved_usd, available_after_release):
            raise BudgetExceededError(
                f"Actual cost of ${actual_usd} exceeds the available ${available_after_release}."
            )

        self.reserved_usd = reserved_after_settlement
        self.spent_usd += actual_usd

    @staticmethod
    def _validate_charge(amount_usd: Decimal) -> None:
        if amount_usd <= 0:
            raise InvalidBudgetError("Charge must be greater than zero.")
