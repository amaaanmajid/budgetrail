"""SQLite persistence for task budgets."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from secrets import token_urlsafe
from typing import cast
from uuid import uuid4

from budgetrail.budget import Budget
from budgetrail.pricing import TokenUsage
from budgetrail.usage import CostSource, ResolvedCost, UsageReport

BudgetRow = tuple[str, str, str, str, str]


class BudgetNotFoundError(LookupError):
    """Raised when a requested budget does not exist."""


class DuplicateUsageEventError(ValueError):
    """Raised when an event ID is reused for different usage data."""


class ReservationStateError(ValueError):
    """Raised when an operation is invalid for a reservation's current state."""


class ReservationStatus(StrEnum):
    """Lifecycle states for a persisted reservation."""

    ACTIVE = "active"
    UNCERTAIN = "uncertain"
    SETTLED = "settled"
    RELEASED = "released"


class TaskStatus(StrEnum):
    """Lifecycle states for a budgeted coding task."""

    ACTIVE = "active"
    FINISHING = "finishing"
    FINISHED = "finished"


class BudgetIncreaseRequestStatus(StrEnum):
    """User-approval lifecycle for a requested task-budget increase."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class HarnessSessionStatus(StrEnum):
    """Lifecycle state for a Claude Code or Codex session."""

    ACTIVE = "active"
    ENDED = "ended"


class TaskStateError(RuntimeError):
    """Raised when an operation is invalid for the task lifecycle."""


@dataclass(frozen=True)
class StoredBudget:
    """A budget together with its persistent identity and task description."""

    id: str
    task: str
    budget: Budget


@dataclass(frozen=True)
class UsageEvent:
    """One persisted and charged model-usage event."""

    event_id: str
    budget_id: str
    provider: str
    model: str
    tokens: TokenUsage
    cost_usd: Decimal
    cost_source: CostSource
    created_at: datetime


@dataclass(frozen=True)
class StoredReservation:
    """Money held for one pending model request."""

    id: str
    budget_id: str
    amount_usd: Decimal
    status: ReservationStatus
    created_at: datetime
    usage_event_id: str | None = None
    provider: str | None = None
    model: str | None = None
    client_request_id: str | None = None
    provider_event_id: str | None = None
    uncertain_at: datetime | None = None
    uncertainty_reason: str | None = None
    reconciliation_attempts: int = 0
    last_reconciled_at: datetime | None = None
    resolution_source: str | None = None


@dataclass(frozen=True)
class TaskState:
    """Persistent completion state for one budgeted task."""

    budget_id: str
    status: TaskStatus
    outcome: str | None = None


@dataclass(frozen=True)
class BudgetIncreaseRequest:
    """A model-created request that cannot change money without user approval."""

    id: str
    budget_id: str
    current_limit_usd: Decimal
    requested_limit_usd: Decimal
    status: BudgetIncreaseRequestStatus
    created_at: datetime


@dataclass(frozen=True)
class HarnessSession:
    """One coding-harness session registered by a lifecycle hook."""

    harness: str
    session_id: str
    cwd: str
    status: HarnessSessionStatus
    first_seen_at: datetime
    last_seen_at: datetime


@dataclass(frozen=True)
class SessionBudgetLink:
    """The active task budget assigned to one coding session."""

    harness: str
    session_id: str
    budget_id: str
    linked_at: datetime


@dataclass(frozen=True)
class SessionHookGrant:
    """Short-lived proof that session identity came from a harness hook."""

    token: str
    harness: str
    session_id: str
    expires_at: datetime


class BudgetStore:
    """Save and update budgets in an embedded SQLite database."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    def initialize(self) -> None:
        """Create the database directory and tables when needed."""
        self.database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt" and self.database_path.parent == Path.home() / ".budgetrail":
            self.database_path.parent.chmod(0o700)
        if not self.database_path.exists():
            self.database_path.touch(mode=0o600)
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS budgets (
                    id TEXT PRIMARY KEY,
                    task TEXT NOT NULL,
                    limit_usd TEXT NOT NULL,
                    spent_usd TEXT NOT NULL,
                    reserved_usd TEXT NOT NULL DEFAULT '0'
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS harness_sessions (
                    harness TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    status TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    PRIMARY KEY (harness, session_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS session_hook_grants (
                    token TEXT PRIMARY KEY,
                    harness TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT,
                    FOREIGN KEY (harness, session_id)
                        REFERENCES harness_sessions(harness, session_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS session_budget_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    harness TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    budget_id TEXT NOT NULL,
                    linked_at TEXT NOT NULL,
                    unlinked_at TEXT,
                    FOREIGN KEY (harness, session_id)
                        REFERENCES harness_sessions(harness, session_id),
                    FOREIGN KEY (budget_id) REFERENCES budgets(id)
                )
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_budget_per_session
                ON session_budget_links(harness, session_id)
                WHERE unlinked_at IS NULL
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS task_states (
                    budget_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    outcome TEXT,
                    FOREIGN KEY (budget_id) REFERENCES budgets(id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS budget_increase_requests (
                    id TEXT PRIMARY KEY,
                    budget_id TEXT NOT NULL,
                    current_limit_usd TEXT NOT NULL,
                    requested_limit_usd TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (budget_id) REFERENCES budgets(id)
                )
                """
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS one_pending_budget_increase
                ON budget_increase_requests(budget_id)
                WHERE status = 'pending'
                """
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO task_states (budget_id, status, outcome)
                SELECT id, ?, NULL FROM budgets
                """,
                (TaskStatus.ACTIVE.value,),
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS reservations (
                    id TEXT PRIMARY KEY,
                    budget_id TEXT NOT NULL,
                    amount_usd TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    usage_event_id TEXT,
                    provider TEXT,
                    model TEXT,
                    client_request_id TEXT,
                    provider_event_id TEXT,
                    uncertain_at TEXT,
                    uncertainty_reason TEXT,
                    reconciliation_attempts INTEGER NOT NULL DEFAULT 0,
                    last_reconciled_at TEXT,
                    resolution_source TEXT,
                    FOREIGN KEY (budget_id) REFERENCES budgets(id),
                    FOREIGN KEY (usage_event_id) REFERENCES usage_events(event_id)
                )
                """
            )
            reservation_columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(reservations)").fetchall()
            }
            reservation_migrations = {
                "provider": "TEXT",
                "model": "TEXT",
                "client_request_id": "TEXT",
                "provider_event_id": "TEXT",
                "uncertain_at": "TEXT",
                "uncertainty_reason": "TEXT",
                "reconciliation_attempts": "INTEGER NOT NULL DEFAULT 0",
                "last_reconciled_at": "TEXT",
                "resolution_source": "TEXT",
            }
            for column, definition in reservation_migrations.items():
                if column not in reservation_columns:
                    connection.execute(f"ALTER TABLE reservations ADD COLUMN {column} {definition}")
            budget_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(budgets)").fetchall()
            }
            if "reserved_usd" not in budget_columns:
                connection.execute(
                    "ALTER TABLE budgets ADD COLUMN reserved_usd TEXT NOT NULL DEFAULT '0'"
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS usage_events (
                    event_id TEXT PRIMARY KEY,
                    budget_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    cached_input_tokens INTEGER NOT NULL,
                    cache_write_input_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_write_1h_input_tokens INTEGER NOT NULL DEFAULT 0,
                    reasoning_output_tokens INTEGER NOT NULL DEFAULT 0,
                    web_search_requests INTEGER NOT NULL DEFAULT 0,
                    cost_usd TEXT NOT NULL,
                    cost_source TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (budget_id) REFERENCES budgets(id)
                )
                """
            )
            usage_columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(usage_events)").fetchall()
            }
            for column in (
                "cache_write_input_tokens",
                "cache_write_1h_input_tokens",
                "reasoning_output_tokens",
                "web_search_requests",
            ):
                if column not in usage_columns:
                    connection.execute(
                        f"ALTER TABLE usage_events ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                    )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS accounting_issues (
                    event_id TEXT PRIMARY KEY,
                    budget_id TEXT NOT NULL,
                    issue_kind TEXT NOT NULL,
                    model TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (budget_id) REFERENCES budgets(id)
                )
                """
            )
        if os.name != "nt":
            self.database_path.chmod(0o600)

    def create(self, task: str, limit_usd: Decimal) -> StoredBudget:
        """Create and persist a new task budget."""
        cleaned_task = task.strip()
        if not cleaned_task:
            raise ValueError("Task description cannot be empty.")

        budget = Budget(limit_usd=limit_usd)
        budget_id = str(uuid4())
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO budgets (id, task, limit_usd, spent_usd, reserved_usd)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    budget_id,
                    cleaned_task,
                    str(budget.limit_usd),
                    str(budget.spent_usd),
                    str(budget.reserved_usd),
                ),
            )
            connection.execute(
                """
                INSERT INTO task_states (budget_id, status, outcome)
                VALUES (?, ?, NULL)
                """,
                (budget_id, TaskStatus.ACTIVE.value),
            )
        return StoredBudget(id=budget_id, task=cleaned_task, budget=budget)

    def register_session(self, harness: str, session_id: str, cwd: str) -> HarnessSession:
        """Create or refresh a coding session reported by a trusted hook."""
        cleaned_harness = self._clean_harness(harness)
        cleaned_session_id = session_id.strip()
        if not cleaned_session_id:
            raise ValueError("Session ID cannot be empty.")
        cleaned_cwd = cwd.strip()
        if not cleaned_cwd:
            raise ValueError("Session working directory cannot be empty.")
        now = datetime.now().astimezone()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO harness_sessions (
                    harness, session_id, cwd, status, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(harness, session_id) DO UPDATE SET
                    cwd = excluded.cwd,
                    status = excluded.status,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    cleaned_harness,
                    cleaned_session_id,
                    cleaned_cwd,
                    HarnessSessionStatus.ACTIVE.value,
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            row = connection.execute(
                """
                SELECT harness, session_id, cwd, status, first_seen_at, last_seen_at
                FROM harness_sessions WHERE harness = ? AND session_id = ?
                """,
                (cleaned_harness, cleaned_session_id),
            ).fetchone()
        assert row is not None
        return self._session_from_row(row)

    def end_session(self, harness: str, session_id: str) -> HarnessSession:
        """Mark a coding session ended and close its active budget link."""
        cleaned_harness = self._clean_harness(harness)
        cleaned_session_id = session_id.strip()
        now = datetime.now().astimezone()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            linked_budget_rows = connection.execute(
                """
                SELECT DISTINCT budget_id FROM session_budget_links
                WHERE harness = ? AND session_id = ? AND unlinked_at IS NULL
                """,
                (cleaned_harness, cleaned_session_id),
            ).fetchall()
            cursor = connection.execute(
                """
                UPDATE harness_sessions SET status = ?, last_seen_at = ?
                WHERE harness = ? AND session_id = ?
                """,
                (
                    HarnessSessionStatus.ENDED.value,
                    now.isoformat(),
                    cleaned_harness,
                    cleaned_session_id,
                ),
            )
            if cursor.rowcount == 0:
                raise LookupError(f"Session {cleaned_session_id!r} was not registered.")
            connection.execute(
                """
                UPDATE session_budget_links SET unlinked_at = ?
                WHERE harness = ? AND session_id = ? AND unlinked_at IS NULL
                """,
                (now.isoformat(), cleaned_harness, cleaned_session_id),
            )
            for budget_row in linked_budget_rows:
                stored_budget = self._from_row(self._select_budget(connection, str(budget_row[0])))
                self._finalize_task_if_ready(connection, stored_budget)
            row = connection.execute(
                """
                SELECT harness, session_id, cwd, status, first_seen_at, last_seen_at
                FROM harness_sessions WHERE harness = ? AND session_id = ?
                """,
                (cleaned_harness, cleaned_session_id),
            ).fetchone()
        assert row is not None
        return self._session_from_row(row)

    def end_other_budget_sessions(
        self,
        budget_id: str,
        current_harness: str,
        current_session_id: str,
    ) -> int:
        """Close orphaned links when a different trusted session finishes a task."""
        cleaned_harness = self._clean_harness(current_harness)
        cleaned_session_id = current_session_id.strip()
        if not cleaned_session_id:
            raise ValueError("Current session ID cannot be empty.")
        now = datetime.now().astimezone().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._select_budget(connection, budget_id)
            rows = connection.execute(
                """
                SELECT harness, session_id
                FROM session_budget_links
                WHERE budget_id = ? AND unlinked_at IS NULL
                  AND NOT (harness = ? AND session_id = ?)
                """,
                (budget_id, cleaned_harness, cleaned_session_id),
            ).fetchall()
            for harness, session_id in rows:
                connection.execute(
                    """
                    UPDATE harness_sessions
                    SET status = ?, last_seen_at = ?
                    WHERE harness = ? AND session_id = ?
                    """,
                    (
                        HarnessSessionStatus.ENDED.value,
                        now,
                        str(harness),
                        str(session_id),
                    ),
                )
                connection.execute(
                    """
                    UPDATE session_budget_links SET unlinked_at = ?
                    WHERE budget_id = ? AND harness = ? AND session_id = ?
                      AND unlinked_at IS NULL
                    """,
                    (now, budget_id, str(harness), str(session_id)),
                )
        return len(rows)

    def get_session(self, harness: str, session_id: str) -> HarnessSession:
        """Return one hook-registered coding session."""
        cleaned_harness = self._clean_harness(harness)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT harness, session_id, cwd, status, first_seen_at, last_seen_at
                FROM harness_sessions WHERE harness = ? AND session_id = ?
                """,
                (cleaned_harness, session_id.strip()),
            ).fetchone()
        if row is None:
            raise LookupError(f"Session {session_id!r} was not registered.")
        return self._session_from_row(row)

    def session_exists(self, harness: str, session_id: str) -> bool:
        """Return whether a budget-aware hook has registered this session."""
        cleaned_harness = self._clean_harness(harness)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM harness_sessions
                WHERE harness = ? AND session_id = ?
                """,
                (cleaned_harness, session_id.strip()),
            ).fetchone()
        return row is not None

    def link_session_to_budget(
        self, harness: str, session_id: str, budget_id: str
    ) -> SessionBudgetLink:
        """Atomically make a budget the active budget for a registered session."""
        cleaned_harness = self._clean_harness(harness)
        cleaned_session_id = session_id.strip()
        linked_at = datetime.now().astimezone()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            session_row = connection.execute(
                """
                SELECT status FROM harness_sessions
                WHERE harness = ? AND session_id = ?
                """,
                (cleaned_harness, cleaned_session_id),
            ).fetchone()
            if session_row is None:
                raise LookupError(f"Session {cleaned_session_id!r} was not registered.")
            if HarnessSessionStatus(str(session_row[0])) is not HarnessSessionStatus.ACTIVE:
                raise ValueError("An ended session cannot be linked to a budget.")
            self._select_budget(connection, budget_id)
            connection.execute(
                """
                UPDATE session_budget_links SET unlinked_at = ?
                WHERE harness = ? AND session_id = ? AND unlinked_at IS NULL
                """,
                (linked_at.isoformat(), cleaned_harness, cleaned_session_id),
            )
            connection.execute(
                """
                INSERT INTO session_budget_links (
                    harness, session_id, budget_id, linked_at, unlinked_at
                ) VALUES (?, ?, ?, ?, NULL)
                """,
                (cleaned_harness, cleaned_session_id, budget_id, linked_at.isoformat()),
            )
        return SessionBudgetLink(cleaned_harness, cleaned_session_id, budget_id, linked_at)

    def create_session_hook_grant(
        self,
        harness: str,
        session_id: str,
        lifetime: timedelta = timedelta(seconds=60),
    ) -> SessionHookGrant:
        """Create an unguessable, short-lived grant for one hooked MCP call."""
        if lifetime.total_seconds() <= 0:
            raise ValueError("Hook grant lifetime must be positive.")
        session = self.get_session(harness, session_id)
        if session.status is not HarnessSessionStatus.ACTIVE:
            raise ValueError("Cannot issue a hook grant for an ended session.")
        grant = SessionHookGrant(
            token=token_urlsafe(32),
            harness=session.harness,
            session_id=session.session_id,
            expires_at=datetime.now().astimezone() + lifetime,
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO session_hook_grants (
                    token, harness, session_id, expires_at, consumed_at
                ) VALUES (?, ?, ?, ?, NULL)
                """,
                (grant.token, grant.harness, grant.session_id, grant.expires_at.isoformat()),
            )
        return grant

    def consume_session_hook_grant(self, token: str) -> SessionHookGrant:
        """Atomically consume a valid hook grant, preventing spoofing and replay."""
        cleaned_token = token.strip()
        if not cleaned_token:
            raise ValueError("Hook grant cannot be empty.")
        consumed_at = datetime.now().astimezone()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT token, harness, session_id, expires_at, consumed_at
                FROM session_hook_grants WHERE token = ?
                """,
                (cleaned_token,),
            ).fetchone()
            if row is None:
                raise ValueError("Hook grant is invalid.")
            if row[4] is not None:
                raise ValueError("Hook grant was already used.")
            expires_at = datetime.fromisoformat(str(row[3]))
            if consumed_at >= expires_at:
                raise ValueError("Hook grant has expired.")
            connection.execute(
                "UPDATE session_hook_grants SET consumed_at = ? WHERE token = ?",
                (consumed_at.isoformat(), cleaned_token),
            )
        return SessionHookGrant(
            token=str(row[0]),
            harness=str(row[1]),
            session_id=str(row[2]),
            expires_at=expires_at,
        )

    def get_active_session_budget(self, harness: str, session_id: str) -> SessionBudgetLink | None:
        """Return the current budget link for a coding session, if one exists."""
        cleaned_harness = self._clean_harness(harness)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT harness, session_id, budget_id, linked_at
                FROM session_budget_links
                WHERE harness = ? AND session_id = ? AND unlinked_at IS NULL
                """,
                (cleaned_harness, session_id.strip()),
            ).fetchone()
        if row is None:
            return None
        return SessionBudgetLink(
            harness=str(row[0]),
            session_id=str(row[1]),
            budget_id=str(row[2]),
            linked_at=datetime.fromisoformat(str(row[3])),
        )

    def get_active_session_for_budget(self, budget_id: str) -> HarnessSession:
        """Return the most recently linked active coding session for a task budget."""
        with self._connect() as connection:
            self._select_budget(connection, budget_id)
            row = connection.execute(
                """
                SELECT sessions.harness, sessions.session_id, sessions.cwd, sessions.status,
                       sessions.first_seen_at, sessions.last_seen_at
                FROM session_budget_links AS links
                JOIN harness_sessions AS sessions
                  ON sessions.harness = links.harness
                 AND sessions.session_id = links.session_id
                WHERE links.budget_id = ?
                  AND links.unlinked_at IS NULL
                  AND sessions.status = ?
                ORDER BY links.linked_at DESC
                LIMIT 1
                """,
                (budget_id, HarnessSessionStatus.ACTIVE.value),
            ).fetchone()
        if row is None:
            raise LookupError("Task budget is not linked to an active coding session.")
        return self._session_from_row(row)

    def get_session_budget_at(
        self,
        harness: str,
        session_id: str,
        observed_at: datetime,
    ) -> SessionBudgetLink | None:
        """Return the budget linked to a session when a model call occurred."""
        cleaned_harness = self._clean_harness(harness)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT harness, session_id, budget_id, linked_at
                FROM session_budget_links
                WHERE harness = ? AND session_id = ?
                  AND julianday(linked_at) <= julianday(?)
                  AND (unlinked_at IS NULL OR julianday(?) < julianday(unlinked_at))
                ORDER BY julianday(linked_at) DESC
                LIMIT 1
                """,
                (
                    cleaned_harness,
                    session_id.strip(),
                    observed_at.isoformat(),
                    observed_at.isoformat(),
                ),
            ).fetchone()
        if row is None:
            return None
        return SessionBudgetLink(
            harness=str(row[0]),
            session_id=str(row[1]),
            budget_id=str(row[2]),
            linked_at=datetime.fromisoformat(str(row[3])),
        )

    def usage_event_exists(self, event_id: str) -> bool:
        """Return whether a model call has already been charged."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM usage_events WHERE event_id = ?",
                (event_id.strip(),),
            ).fetchone()
        return row is not None

    def accounting_issue_exists(self, event_id: str) -> bool:
        """Return whether a model call already produced a persistent accounting issue."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM accounting_issues WHERE event_id = ?",
                (event_id.strip(),),
            ).fetchone()
        return row is not None

    def record_accounting_issue(
        self,
        budget_id: str,
        event_id: str,
        issue_kind: str,
        model: str,
    ) -> None:
        """Persist a fail-closed usage problem without storing prompt content."""
        cleaned_event_id = event_id.strip()
        cleaned_kind = issue_kind.strip()
        cleaned_model = model.strip()
        if not cleaned_event_id or not cleaned_kind or not cleaned_model:
            raise ValueError("Accounting issue fields cannot be empty.")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._select_budget(connection, budget_id)
            connection.execute(
                """
                INSERT OR IGNORE INTO accounting_issues (
                    event_id, budget_id, issue_kind, model, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    cleaned_event_id,
                    budget_id,
                    cleaned_kind,
                    cleaned_model,
                    datetime.now().astimezone().isoformat(),
                ),
            )

    def count_accounting_issues(self, budget_id: str) -> int:
        """Return unresolved usage events whose cost could not be determined."""
        with self._connect() as connection:
            self._select_budget(connection, budget_id)
            row = connection.execute(
                "SELECT COUNT(*) FROM accounting_issues WHERE budget_id = ?",
                (budget_id,),
            ).fetchone()
        assert row is not None
        return int(row[0])

    def get(self, budget_id: str) -> StoredBudget:
        """Load one budget by its ID."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, task, limit_usd, spent_usd, reserved_usd
                FROM budgets
                WHERE id = ?
                """,
                (budget_id,),
            ).fetchone()

        if row is None:
            raise BudgetNotFoundError(f"Budget {budget_id!r} was not found.")
        return self._from_row(row)

    def record_spend(self, budget_id: str, amount_usd: Decimal) -> StoredBudget:
        """Atomically validate and record spending for one budget."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT id, task, limit_usd, spent_usd, reserved_usd
                FROM budgets
                WHERE id = ?
                """,
                (budget_id,),
            ).fetchone()
            if row is None:
                raise BudgetNotFoundError(f"Budget {budget_id!r} was not found.")

            stored_budget = self._from_row(row)
            stored_budget.budget.record_spend(amount_usd)
            connection.execute(
                """
                UPDATE budgets
                SET spent_usd = ?
                WHERE id = ?
                """,
                (str(stored_budget.budget.spent_usd), budget_id),
            )
        return stored_budget

    def record_usage_event(
        self,
        budget_id: str,
        event_id: str,
        report: UsageReport,
        resolved_cost: ResolvedCost,
        *,
        allow_observed_overrun: bool = False,
    ) -> UsageEvent:
        """Persist one usage event and atomically charge its task budget."""
        cleaned_event_id = event_id.strip()
        if not cleaned_event_id:
            raise ValueError("Usage event ID cannot be empty.")
        if resolved_cost.amount_usd < 0:
            raise ValueError("Usage event cost cannot be negative.")

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing_row = connection.execute(
                """
                SELECT event_id, budget_id, provider, model, input_tokens, output_tokens,
                       cached_input_tokens, cache_write_input_tokens,
                       cache_write_1h_input_tokens, reasoning_output_tokens,
                       web_search_requests, cost_usd, cost_source, created_at
                FROM usage_events
                WHERE event_id = ?
                """,
                (cleaned_event_id,),
            ).fetchone()
            if existing_row is not None:
                existing = self._usage_event_from_row(existing_row)
                if self._same_usage(existing, budget_id, report, resolved_cost):
                    return existing
                raise DuplicateUsageEventError(
                    f"Usage event {cleaned_event_id!r} already exists with different data."
                )

            budget_row = connection.execute(
                """
                SELECT id, task, limit_usd, spent_usd, reserved_usd
                FROM budgets
                WHERE id = ?
                """,
                (budget_id,),
            ).fetchone()
            if budget_row is None:
                raise BudgetNotFoundError(f"Budget {budget_id!r} was not found.")

            stored_budget = self._from_row(budget_row)
            if resolved_cost.amount_usd > 0:
                if allow_observed_overrun:
                    stored_budget.budget.spent_usd += resolved_cost.amount_usd
                else:
                    stored_budget.budget.record_spend(resolved_cost.amount_usd)

            created_at = datetime.now().astimezone()
            connection.execute(
                """
                INSERT INTO usage_events (
                    event_id, budget_id, provider, model, input_tokens, output_tokens,
                    cached_input_tokens, cache_write_input_tokens,
                    cache_write_1h_input_tokens, reasoning_output_tokens,
                    web_search_requests, cost_usd, cost_source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cleaned_event_id,
                    budget_id,
                    report.provider,
                    report.model,
                    report.tokens.input_tokens,
                    report.tokens.output_tokens,
                    report.tokens.cached_input_tokens,
                    report.tokens.cache_write_input_tokens,
                    report.tokens.cache_write_1h_input_tokens,
                    report.tokens.reasoning_output_tokens,
                    report.tokens.web_search_requests,
                    str(resolved_cost.amount_usd),
                    resolved_cost.source.value,
                    created_at.isoformat(),
                ),
            )
            connection.execute(
                "UPDATE budgets SET spent_usd = ? WHERE id = ?",
                (str(stored_budget.budget.spent_usd), budget_id),
            )

        return UsageEvent(
            event_id=cleaned_event_id,
            budget_id=budget_id,
            provider=report.provider,
            model=report.model,
            tokens=report.tokens,
            cost_usd=resolved_cost.amount_usd,
            cost_source=resolved_cost.source,
            created_at=created_at,
        )

    def create_reservation(
        self,
        budget_id: str,
        amount_usd: Decimal,
        provider: str | None = None,
        model: str | None = None,
        client_request_id: str | None = None,
    ) -> StoredReservation:
        """Atomically reserve money for a pending model request."""
        cleaned_provider = self._optional_nonempty(provider, "Provider")
        cleaned_model = self._optional_nonempty(model, "Model")
        cleaned_request_id = self._optional_nonempty(client_request_id, "Client request ID")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task_state = self._select_task_state(connection, budget_id)
            if task_state.status is not TaskStatus.ACTIVE:
                raise TaskStateError("New model calls are blocked because the task is finishing.")
            budget_row = self._select_budget(connection, budget_id)
            stored_budget = self._from_row(budget_row)
            stored_budget.budget.reserve(amount_usd)

            reservation = StoredReservation(
                id=str(uuid4()),
                budget_id=budget_id,
                amount_usd=amount_usd,
                status=ReservationStatus.ACTIVE,
                created_at=datetime.now().astimezone(),
                provider=cleaned_provider,
                model=cleaned_model,
                client_request_id=cleaned_request_id,
            )
            connection.execute(
                """
                INSERT INTO reservations (
                    id, budget_id, amount_usd, status, created_at, usage_event_id,
                    provider, model, client_request_id
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    reservation.id,
                    reservation.budget_id,
                    str(reservation.amount_usd),
                    reservation.status.value,
                    reservation.created_at.isoformat(),
                    reservation.provider,
                    reservation.model,
                    reservation.client_request_id,
                ),
            )
            self._update_budget_amounts(connection, stored_budget)
        return reservation

    def release_reservation(self, reservation_id: str) -> StoredReservation:
        """Release an active reservation and return its money to the budget."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            reservation = self._select_reservation(connection, reservation_id)
            if reservation.status is ReservationStatus.RELEASED:
                return reservation
            if reservation.status is ReservationStatus.SETTLED:
                raise ReservationStateError("A settled reservation cannot be released.")
            if reservation.status is ReservationStatus.UNCERTAIN:
                raise ReservationStateError(
                    "An uncertain reservation requires verified reconciliation evidence."
                )

            stored_budget = self._from_row(self._select_budget(connection, reservation.budget_id))
            stored_budget.budget.release(reservation.amount_usd)
            connection.execute(
                "UPDATE reservations SET status = ? WHERE id = ?",
                (ReservationStatus.RELEASED.value, reservation.id),
            )
            self._update_budget_amounts(connection, stored_budget)
            self._finalize_task_if_ready(connection, stored_budget)

        return StoredReservation(
            id=reservation.id,
            budget_id=reservation.budget_id,
            amount_usd=reservation.amount_usd,
            status=ReservationStatus.RELEASED,
            created_at=reservation.created_at,
            provider=reservation.provider,
            model=reservation.model,
            client_request_id=reservation.client_request_id,
            provider_event_id=reservation.provider_event_id,
        )

    def get_reservation(self, reservation_id: str) -> StoredReservation:
        """Return one persisted reservation with reconciliation metadata."""
        with self._connect() as connection:
            return self._select_reservation(connection, reservation_id)

    def list_uncertain_reservations(self, budget_id: str | None = None) -> list[StoredReservation]:
        """Return reservations that must remain held pending verified evidence."""
        query = """
            SELECT id, budget_id, amount_usd, status, created_at, usage_event_id,
                   provider, model, client_request_id, uncertain_at,
                   provider_event_id,
                   uncertainty_reason, reconciliation_attempts,
                   last_reconciled_at, resolution_source
            FROM reservations
            WHERE status = ?
        """
        parameters: tuple[str, ...] = (ReservationStatus.UNCERTAIN.value,)
        if budget_id is not None:
            query += " AND budget_id = ?"
            parameters += (budget_id,)
        query += " ORDER BY uncertain_at, id"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._reservation_from_row(row) for row in rows]

    def mark_reservation_uncertain(
        self,
        reservation_id: str,
        reason: str,
        provider_event_id: str | None = None,
    ) -> StoredReservation:
        """Keep funds held after dispatch when the provider result is unknown."""
        cleaned_reason = reason.strip()
        if not cleaned_reason:
            raise ValueError("Uncertainty reason cannot be empty.")
        cleaned_event_id = self._optional_nonempty(provider_event_id, "Provider event ID")
        uncertain_at = datetime.now().astimezone()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            reservation = self._select_reservation(connection, reservation_id)
            if reservation.status is ReservationStatus.UNCERTAIN:
                return reservation
            if reservation.status is not ReservationStatus.ACTIVE:
                raise ReservationStateError("Only an active reservation can become uncertain.")
            connection.execute(
                """
                UPDATE reservations
                SET status = ?, uncertain_at = ?, uncertainty_reason = ?, provider_event_id = ?
                WHERE id = ?
                """,
                (
                    ReservationStatus.UNCERTAIN.value,
                    uncertain_at.isoformat(),
                    cleaned_reason,
                    cleaned_event_id,
                    reservation.id,
                ),
            )
        return StoredReservation(
            id=reservation.id,
            budget_id=reservation.budget_id,
            amount_usd=reservation.amount_usd,
            status=ReservationStatus.UNCERTAIN,
            created_at=reservation.created_at,
            provider=reservation.provider,
            model=reservation.model,
            client_request_id=reservation.client_request_id,
            provider_event_id=cleaned_event_id,
            uncertain_at=uncertain_at,
            uncertainty_reason=cleaned_reason,
        )

    def note_reconciliation_attempt(self, reservation_id: str) -> StoredReservation:
        """Record one check while keeping an unresolved reservation fail-closed."""
        checked_at = datetime.now().astimezone()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            reservation = self._select_reservation(connection, reservation_id)
            if reservation.status is not ReservationStatus.UNCERTAIN:
                raise ReservationStateError("Only uncertain reservations can be reconciled.")
            connection.execute(
                """
                UPDATE reservations
                SET reconciliation_attempts = reconciliation_attempts + 1,
                    last_reconciled_at = ?
                WHERE id = ?
                """,
                (checked_at.isoformat(), reservation.id),
            )
        return self.get_reservation(reservation.id)

    def release_uncertain_reservation(
        self,
        reservation_id: str,
        evidence_source: str,
    ) -> StoredReservation:
        """Release held funds only after trusted evidence proves no charge occurred."""
        cleaned_source = evidence_source.strip()
        if not cleaned_source:
            raise ValueError("Reconciliation evidence source cannot be empty.")
        checked_at = datetime.now().astimezone()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            reservation = self._select_reservation(connection, reservation_id)
            if reservation.status is ReservationStatus.RELEASED:
                if reservation.resolution_source == cleaned_source:
                    return reservation
                raise ReservationStateError(
                    "Reservation was already released using different evidence."
                )
            if reservation.status is not ReservationStatus.UNCERTAIN:
                raise ReservationStateError("Only uncertain reservations can be reconciled.")
            stored_budget = self._from_row(self._select_budget(connection, reservation.budget_id))
            stored_budget.budget.release(reservation.amount_usd)
            connection.execute(
                """
                UPDATE reservations
                SET status = ?, resolution_source = ?,
                    reconciliation_attempts = reconciliation_attempts + 1,
                    last_reconciled_at = ?
                WHERE id = ?
                """,
                (
                    ReservationStatus.RELEASED.value,
                    cleaned_source,
                    checked_at.isoformat(),
                    reservation.id,
                ),
            )
            self._update_budget_amounts(connection, stored_budget)
            self._finalize_task_if_ready(connection, stored_budget)
        return self.get_reservation(reservation.id)

    def settle_reservation(
        self,
        reservation_id: str,
        event_id: str,
        report: UsageReport,
        resolved_cost: ResolvedCost,
        resolution_source: str | None = None,
    ) -> UsageEvent:
        """Replace an active reservation with a persisted actual-cost event."""
        cleaned_event_id = event_id.strip()
        if not cleaned_event_id:
            raise ValueError("Usage event ID cannot be empty.")

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            reservation = self._select_reservation(connection, reservation_id)
            if reservation.status is ReservationStatus.RELEASED:
                raise ReservationStateError("A released reservation cannot be settled.")
            if reservation.status is ReservationStatus.SETTLED:
                if reservation.usage_event_id != cleaned_event_id:
                    raise ReservationStateError(
                        "Reservation was already settled with another usage event."
                    )
                event_row = self._select_usage_event(connection, cleaned_event_id)
                return self._usage_event_from_row(event_row)

            stored_budget = self._from_row(self._select_budget(connection, reservation.budget_id))
            stored_budget.budget.settle_reservation(
                reservation.amount_usd,
                resolved_cost.amount_usd,
            )
            created_at = datetime.now().astimezone()
            connection.execute(
                """
                INSERT INTO usage_events (
                    event_id, budget_id, provider, model, input_tokens, output_tokens,
                    cached_input_tokens, cache_write_input_tokens,
                    cache_write_1h_input_tokens, reasoning_output_tokens,
                    web_search_requests, cost_usd, cost_source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cleaned_event_id,
                    reservation.budget_id,
                    report.provider,
                    report.model,
                    report.tokens.input_tokens,
                    report.tokens.output_tokens,
                    report.tokens.cached_input_tokens,
                    report.tokens.cache_write_input_tokens,
                    report.tokens.cache_write_1h_input_tokens,
                    report.tokens.reasoning_output_tokens,
                    report.tokens.web_search_requests,
                    str(resolved_cost.amount_usd),
                    resolved_cost.source.value,
                    created_at.isoformat(),
                ),
            )
            cleaned_resolution_source = self._optional_nonempty(
                resolution_source, "Resolution source"
            )
            connection.execute(
                """
                UPDATE reservations
                SET status = ?, usage_event_id = ?, resolution_source = ?,
                    reconciliation_attempts = reconciliation_attempts + ?,
                    last_reconciled_at = CASE WHEN ? IS NULL THEN last_reconciled_at ELSE ? END
                WHERE id = ?
                """,
                (
                    ReservationStatus.SETTLED.value,
                    cleaned_event_id,
                    cleaned_resolution_source,
                    int(cleaned_resolution_source is not None),
                    cleaned_resolution_source,
                    created_at.isoformat(),
                    reservation.id,
                ),
            )
            self._update_budget_amounts(connection, stored_budget)
            self._finalize_task_if_ready(connection, stored_budget)

        return UsageEvent(
            event_id=cleaned_event_id,
            budget_id=reservation.budget_id,
            provider=report.provider,
            model=report.model,
            tokens=report.tokens,
            cost_usd=resolved_cost.amount_usd,
            cost_source=resolved_cost.source,
            created_at=created_at,
        )

    def request_finish(self, budget_id: str, outcome: str) -> TaskState:
        """Block new calls and finish now or after active reservations settle."""
        cleaned_outcome = outcome.strip()
        if not cleaned_outcome:
            raise ValueError("Outcome cannot be empty.")

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            stored_budget = self._from_row(self._select_budget(connection, budget_id))
            current = self._select_task_state(connection, budget_id)
            if current.status is TaskStatus.FINISHED:
                return current

            active_session = connection.execute(
                """
                SELECT 1 FROM session_budget_links
                WHERE budget_id = ? AND unlinked_at IS NULL
                LIMIT 1
                """,
                (budget_id,),
            ).fetchone()
            next_status = (
                TaskStatus.FINISHED
                if stored_budget.budget.reserved_usd == 0 and active_session is None
                else TaskStatus.FINISHING
            )
            connection.execute(
                """
                UPDATE task_states
                SET status = ?, outcome = ?
                WHERE budget_id = ?
                """,
                (next_status.value, cleaned_outcome, budget_id),
            )
        return TaskState(budget_id, next_status, cleaned_outcome)

    def create_budget_increase_request(
        self,
        budget_id: str,
        requested_limit_usd: Decimal,
    ) -> BudgetIncreaseRequest:
        """Create or update one pending request without changing the budget limit."""
        if not requested_limit_usd.is_finite():
            raise ValueError("Requested budget limit must be finite.")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            stored = self._from_row(self._select_budget(connection, budget_id))
            task_state = self._select_task_state(connection, budget_id)
            if task_state.status is not TaskStatus.ACTIVE:
                raise TaskStateError(
                    "More budget cannot be requested after a task starts finishing."
                )
            if requested_limit_usd <= stored.budget.limit_usd:
                raise ValueError("Requested budget limit must be greater than the current limit.")
            existing = connection.execute(
                """
                SELECT id, created_at
                FROM budget_increase_requests
                WHERE budget_id = ? AND status = ?
                """,
                (budget_id, BudgetIncreaseRequestStatus.PENDING.value),
            ).fetchone()
            request_id = str(existing[0]) if existing is not None else str(uuid4())
            created_at = (
                datetime.fromisoformat(str(existing[1]))
                if existing is not None
                else datetime.now().astimezone()
            )
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO budget_increase_requests (
                        id, budget_id, current_limit_usd, requested_limit_usd,
                        status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        request_id,
                        budget_id,
                        str(stored.budget.limit_usd),
                        str(requested_limit_usd),
                        BudgetIncreaseRequestStatus.PENDING.value,
                        created_at.isoformat(),
                    ),
                )
            else:
                connection.execute(
                    """
                    UPDATE budget_increase_requests
                    SET current_limit_usd = ?, requested_limit_usd = ?
                    WHERE id = ?
                    """,
                    (str(stored.budget.limit_usd), str(requested_limit_usd), request_id),
                )
        return BudgetIncreaseRequest(
            id=request_id,
            budget_id=budget_id,
            current_limit_usd=stored.budget.limit_usd,
            requested_limit_usd=requested_limit_usd,
            status=BudgetIncreaseRequestStatus.PENDING,
            created_at=created_at,
        )

    def approve_budget_increase_request(
        self,
        request_id: str,
        approved_limit_usd: Decimal,
    ) -> BudgetIncreaseRequest:
        """Atomically apply an explicitly approved, still-current budget increase."""
        cleaned_request_id = request_id.strip()
        if not cleaned_request_id:
            raise ValueError("Budget increase request ID cannot be empty.")
        if not approved_limit_usd.is_finite():
            raise ValueError("Approved budget limit must be finite.")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT id, budget_id, current_limit_usd, requested_limit_usd,
                       status, created_at
                FROM budget_increase_requests
                WHERE id = ?
                """,
                (cleaned_request_id,),
            ).fetchone()
            if row is None:
                raise LookupError(f"Budget increase request {cleaned_request_id!r} was not found.")
            request = self._budget_increase_request_from_row(row)
            if request.status is BudgetIncreaseRequestStatus.APPROVED:
                if request.requested_limit_usd == approved_limit_usd:
                    return request
                raise ValueError("Budget increase request was already approved for another limit.")
            if request.status is not BudgetIncreaseRequestStatus.PENDING:
                raise ValueError("Only a pending budget increase request can be approved.")
            if request.requested_limit_usd != approved_limit_usd:
                raise ValueError("Approved limit does not match the pending request.")

            stored = self._from_row(self._select_budget(connection, request.budget_id))
            task_state = self._select_task_state(connection, request.budget_id)
            if task_state.status is not TaskStatus.ACTIVE:
                raise TaskStateError(
                    "A budget cannot be increased after its task starts finishing."
                )
            if stored.budget.limit_usd != request.current_limit_usd:
                raise ValueError(
                    "Budget changed after this request; create a new increase request."
                )
            connection.execute(
                "UPDATE budgets SET limit_usd = ? WHERE id = ?",
                (str(approved_limit_usd), request.budget_id),
            )
            connection.execute(
                "UPDATE budget_increase_requests SET status = ? WHERE id = ?",
                (BudgetIncreaseRequestStatus.APPROVED.value, request.id),
            )
        return BudgetIncreaseRequest(
            id=request.id,
            budget_id=request.budget_id,
            current_limit_usd=request.current_limit_usd,
            requested_limit_usd=request.requested_limit_usd,
            status=BudgetIncreaseRequestStatus.APPROVED,
            created_at=request.created_at,
        )

    def get_task_state(self, budget_id: str) -> TaskState:
        """Return the completion state of one budgeted task."""
        with self._connect() as connection:
            self._select_budget(connection, budget_id)
            return self._select_task_state(connection, budget_id)

    def list_usage_events(self, budget_id: str) -> list[UsageEvent]:
        """Return all usage events for a budget in creation order."""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT event_id, budget_id, provider, model, input_tokens, output_tokens,
                       cached_input_tokens, cache_write_input_tokens,
                       cache_write_1h_input_tokens, reasoning_output_tokens,
                       web_search_requests, cost_usd, cost_source, created_at
                FROM usage_events
                WHERE budget_id = ?
                ORDER BY created_at, event_id
                """,
                (budget_id,),
            ).fetchall()
        return [self._usage_event_from_row(row) for row in rows]

    @staticmethod
    def _budget_increase_request_from_row(row: tuple[object, ...]) -> BudgetIncreaseRequest:
        return BudgetIncreaseRequest(
            id=str(row[0]),
            budget_id=str(row[1]),
            current_limit_usd=Decimal(str(row[2])),
            requested_limit_usd=Decimal(str(row[3])),
            status=BudgetIncreaseRequestStatus(str(row[4])),
            created_at=datetime.fromisoformat(str(row[5])),
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, isolation_level=None)
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            if connection.in_transaction:
                connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _select_budget(connection: sqlite3.Connection, budget_id: str) -> BudgetRow:
        row = connection.execute(
            """
            SELECT id, task, limit_usd, spent_usd, reserved_usd
            FROM budgets
            WHERE id = ?
            """,
            (budget_id,),
        ).fetchone()
        if row is None:
            raise BudgetNotFoundError(f"Budget {budget_id!r} was not found.")
        return cast(BudgetRow, row)

    @staticmethod
    def _update_budget_amounts(
        connection: sqlite3.Connection,
        stored_budget: StoredBudget,
    ) -> None:
        connection.execute(
            """
            UPDATE budgets
            SET spent_usd = ?, reserved_usd = ?
            WHERE id = ?
            """,
            (
                str(stored_budget.budget.spent_usd),
                str(stored_budget.budget.reserved_usd),
                stored_budget.id,
            ),
        )

    @staticmethod
    def _select_task_state(connection: sqlite3.Connection, budget_id: str) -> TaskState:
        row = connection.execute(
            """
            SELECT budget_id, status, outcome
            FROM task_states
            WHERE budget_id = ?
            """,
            (budget_id,),
        ).fetchone()
        if row is None:
            raise TaskStateError(f"Task state for budget {budget_id!r} was not found.")
        return TaskState(
            budget_id=str(row[0]),
            status=TaskStatus(str(row[1])),
            outcome=None if row[2] is None else str(row[2]),
        )

    @staticmethod
    def _finalize_task_if_ready(
        connection: sqlite3.Connection,
        stored_budget: StoredBudget,
    ) -> None:
        if stored_budget.budget.reserved_usd != 0:
            return
        active_session = connection.execute(
            """
            SELECT 1 FROM session_budget_links
            WHERE budget_id = ? AND unlinked_at IS NULL
            LIMIT 1
            """,
            (stored_budget.id,),
        ).fetchone()
        if active_session is not None:
            return
        connection.execute(
            """
            UPDATE task_states
            SET status = ?
            WHERE budget_id = ? AND status = ?
            """,
            (
                TaskStatus.FINISHED.value,
                stored_budget.id,
                TaskStatus.FINISHING.value,
            ),
        )

    @staticmethod
    def _select_reservation(
        connection: sqlite3.Connection,
        reservation_id: str,
    ) -> StoredReservation:
        row = connection.execute(
            """
            SELECT id, budget_id, amount_usd, status, created_at, usage_event_id,
                   provider, model, client_request_id, uncertain_at,
                   provider_event_id,
                   uncertainty_reason, reconciliation_attempts,
                   last_reconciled_at, resolution_source
            FROM reservations
            WHERE id = ?
            """,
            (reservation_id,),
        ).fetchone()
        if row is None:
            raise ReservationStateError(f"Reservation {reservation_id!r} was not found.")
        return BudgetStore._reservation_from_row(row)

    @staticmethod
    def _reservation_from_row(row: tuple[object, ...]) -> StoredReservation:
        return StoredReservation(
            id=str(row[0]),
            budget_id=str(row[1]),
            amount_usd=Decimal(str(row[2])),
            status=ReservationStatus(str(row[3])),
            created_at=datetime.fromisoformat(str(row[4])),
            usage_event_id=None if row[5] is None else str(row[5]),
            provider=None if row[6] is None else str(row[6]),
            model=None if row[7] is None else str(row[7]),
            client_request_id=None if row[8] is None else str(row[8]),
            uncertain_at=None if row[9] is None else datetime.fromisoformat(str(row[9])),
            provider_event_id=None if row[10] is None else str(row[10]),
            uncertainty_reason=None if row[11] is None else str(row[11]),
            reconciliation_attempts=int(str(row[12])),
            last_reconciled_at=(None if row[13] is None else datetime.fromisoformat(str(row[13]))),
            resolution_source=None if row[14] is None else str(row[14]),
        )

    @staticmethod
    def _select_usage_event(
        connection: sqlite3.Connection,
        event_id: str,
    ) -> tuple[object, ...]:
        row = connection.execute(
            """
            SELECT event_id, budget_id, provider, model, input_tokens, output_tokens,
                   cached_input_tokens, cache_write_input_tokens,
                   cache_write_1h_input_tokens, reasoning_output_tokens,
                   web_search_requests, cost_usd, cost_source, created_at
            FROM usage_events
            WHERE event_id = ?
            """,
            (event_id,),
        ).fetchone()
        if row is None:
            raise ReservationStateError("Settled reservation is missing its usage event.")
        return cast(tuple[object, ...], row)

    @staticmethod
    def _from_row(row: BudgetRow) -> StoredBudget:
        budget_id, task, limit_usd, spent_usd, reserved_usd = row
        return StoredBudget(
            id=budget_id,
            task=task,
            budget=Budget(
                limit_usd=Decimal(limit_usd),
                spent_usd=Decimal(spent_usd),
                reserved_usd=Decimal(reserved_usd),
            ),
        )

    @staticmethod
    def _usage_event_from_row(row: tuple[object, ...]) -> UsageEvent:
        return UsageEvent(
            event_id=str(row[0]),
            budget_id=str(row[1]),
            provider=str(row[2]),
            model=str(row[3]),
            tokens=TokenUsage(
                input_tokens=int(str(row[4])),
                output_tokens=int(str(row[5])),
                cached_input_tokens=int(str(row[6])),
                cache_write_input_tokens=int(str(row[7])),
                cache_write_1h_input_tokens=int(str(row[8])),
                reasoning_output_tokens=int(str(row[9])),
                web_search_requests=int(str(row[10])),
            ),
            cost_usd=Decimal(str(row[11])),
            cost_source=CostSource(str(row[12])),
            created_at=datetime.fromisoformat(str(row[13])),
        )

    @staticmethod
    def _session_from_row(row: tuple[object, ...]) -> HarnessSession:
        return HarnessSession(
            harness=str(row[0]),
            session_id=str(row[1]),
            cwd=str(row[2]),
            status=HarnessSessionStatus(str(row[3])),
            first_seen_at=datetime.fromisoformat(str(row[4])),
            last_seen_at=datetime.fromisoformat(str(row[5])),
        )

    @staticmethod
    def _clean_harness(harness: str) -> str:
        cleaned = harness.strip().lower()
        if cleaned not in {"claude", "codex"}:
            raise ValueError("Harness must be 'claude' or 'codex'.")
        return cleaned

    @staticmethod
    def _optional_nonempty(value: str | None, label: str) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(f"{label} cannot be empty.")
        return cleaned

    @staticmethod
    def _same_usage(
        existing: UsageEvent,
        budget_id: str,
        report: UsageReport,
        resolved_cost: ResolvedCost,
    ) -> bool:
        return (
            existing.budget_id == budget_id
            and existing.provider == report.provider
            and existing.model == report.model
            and existing.tokens == report.tokens
            and existing.cost_usd == resolved_cost.amount_usd
            and existing.cost_source == resolved_cost.source
        )
