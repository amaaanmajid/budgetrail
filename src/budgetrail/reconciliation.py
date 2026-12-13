"""Fail-closed reconciliation for model calls with unknown provider outcomes."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from budgetrail.controller import AdmissionController
from budgetrail.pricing import TokenUsage
from budgetrail.storage import ReservationStatus, StoredReservation, UsageEvent
from budgetrail.usage import CostSource, UsageReport


class EvidenceOutcome(StrEnum):
    """Conclusion reported by a trusted provider-evidence adapter."""

    UNKNOWN = "unknown"
    COMPLETED = "completed"
    NOT_BILLED = "not_billed"


@dataclass(frozen=True)
class ReconciliationEvidence:
    """Privacy-safe evidence for one uncertain reservation."""

    reservation_id: str
    provider: str
    source: str
    outcome: EvidenceOutcome
    event_id: str | None = None
    model: str | None = None
    tokens: TokenUsage | None = None
    reported_cost_usd: Decimal | None = None

    def __post_init__(self) -> None:
        if not self.reservation_id.strip() or not self.provider.strip() or not self.source.strip():
            raise ValueError("Reservation ID, provider, and evidence source are required.")
        if self.reported_cost_usd is not None and self.reported_cost_usd < 0:
            raise ValueError("Reported reconciliation cost cannot be negative.")
        if self.outcome is EvidenceOutcome.COMPLETED:
            if not self.event_id or not self.event_id.strip():
                raise ValueError("Completed evidence requires a provider event ID.")
            if self.tokens is None:
                raise ValueError("Completed evidence requires provider token usage.")
        elif any(
            value is not None
            for value in (self.event_id, self.model, self.tokens, self.reported_cost_usd)
        ):
            raise ValueError("Only completed evidence may include usage or cost details.")


@dataclass(frozen=True)
class ReconciliationResult:
    """Result of one evidence check."""

    outcome: EvidenceOutcome
    reservation: StoredReservation
    usage_event: UsageEvent | None = None


class ReservationReconciler:
    """Settle, release, or retain uncertain money using trusted evidence."""

    def __init__(self, controller: AdmissionController) -> None:
        self.controller = controller

    def reconcile(self, evidence: ReconciliationEvidence) -> ReconciliationResult:
        """Apply evidence atomically where money changes; unknown evidence remains held."""
        reservation = self.controller.store.get_reservation(evidence.reservation_id)
        if reservation.provider is None or reservation.model is None:
            raise ValueError("Reservation is missing provider reconciliation metadata.")
        if reservation.provider.lower() != evidence.provider.strip().lower():
            raise ValueError("Evidence provider does not match the reservation provider.")

        if reservation.status is ReservationStatus.RELEASED:
            if (
                evidence.outcome is EvidenceOutcome.NOT_BILLED
                and reservation.resolution_source == evidence.source
            ):
                return ReconciliationResult(EvidenceOutcome.NOT_BILLED, reservation)
            raise ValueError("Reservation was already released using different evidence.")
        if reservation.status is ReservationStatus.SETTLED:
            if (
                evidence.outcome is EvidenceOutcome.COMPLETED
                and reservation.usage_event_id == evidence.event_id
            ):
                event = next(
                    event
                    for event in self.controller.store.list_usage_events(reservation.budget_id)
                    if event.event_id == reservation.usage_event_id
                )
                return ReconciliationResult(EvidenceOutcome.COMPLETED, reservation, event)
            raise ValueError("Reservation was already settled using different evidence.")
        if reservation.status is not ReservationStatus.UNCERTAIN:
            raise ValueError("Only uncertain reservations can be reconciled.")

        if evidence.outcome is EvidenceOutcome.UNKNOWN:
            retained = self.controller.store.note_reconciliation_attempt(reservation.id)
            return ReconciliationResult(EvidenceOutcome.UNKNOWN, retained)

        if evidence.outcome is EvidenceOutcome.NOT_BILLED:
            released = self.controller.store.release_uncertain_reservation(
                reservation.id,
                evidence.source,
            )
            return ReconciliationResult(EvidenceOutcome.NOT_BILLED, released)

        assert evidence.event_id is not None
        assert evidence.tokens is not None
        report = UsageReport(
            provider=reservation.provider,
            model=evidence.model or reservation.model,
            tokens=evidence.tokens,
            reported_cost_usd=evidence.reported_cost_usd,
            reported_cost_source=(
                CostSource.PROVIDER if evidence.reported_cost_usd is not None else None
            ),
        )
        event = self.controller.settle(
            reservation.id,
            evidence.event_id,
            report,
            resolution_source=evidence.source,
        )
        settled = self.controller.store.get_reservation(reservation.id)
        return ReconciliationResult(EvidenceOutcome.COMPLETED, settled, event)


EvidenceLookup = Callable[[StoredReservation], Awaitable[ReconciliationEvidence]]


class AutomaticReconciliationService:
    """Fetch and apply trusted evidence without exposing settlement to the model."""

    def __init__(
        self,
        reconciler: ReservationReconciler,
        lookups: dict[str, EvidenceLookup],
    ) -> None:
        self.reconciler = reconciler
        self.lookups = {provider.strip().lower(): lookup for provider, lookup in lookups.items()}

    async def reconcile_reservation(self, reservation_id: str) -> ReconciliationResult:
        """Try one provider lookup and retain funds whenever evidence is unavailable."""
        reservation = self.reconciler.controller.store.get_reservation(reservation_id)
        if reservation.status is not ReservationStatus.UNCERTAIN:
            raise ValueError("Only uncertain reservations can be reconciled automatically.")
        provider = (reservation.provider or "").lower()
        lookup = self.lookups.get(provider)
        if lookup is None:
            evidence = ReconciliationEvidence(
                reservation.id,
                provider or "unknown",
                "no_provider_evidence_adapter",
                EvidenceOutcome.UNKNOWN,
            )
        else:
            evidence = await lookup(reservation)
        return self.reconciler.reconcile(evidence)

    async def reconcile_budget(self, budget_id: str) -> list[ReconciliationResult]:
        """Retry every uncertain reservation for one task before admitting more work."""
        results: list[ReconciliationResult] = []
        reservations = self.reconciler.controller.store.list_uncertain_reservations(budget_id)
        for reservation in reservations:
            results.append(await self.reconcile_reservation(reservation.id))
        return results
