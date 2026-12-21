"""Persistent, privacy-safe coding-harness usage history."""

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from budgetrail.pricing import TokenUsage
from budgetrail.sessions import QuotaSnapshot, SessionCall


@dataclass(frozen=True)
class LogCursor:
    """Last safely processed position for one hashed transcript path."""

    harness: str
    file_key: str
    device: int
    inode: int
    byte_offset: int
    parser_state: dict[str, object]


class UsageHistoryStore:
    """Store token metadata and quota snapshots without conversation content."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    def initialize(self) -> None:
        self.database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt" and self.database_path.parent == Path.home() / ".budgetrail":
            self.database_path.parent.chmod(0o700)
        if not self.database_path.exists():
            self.database_path.touch(mode=0o600)
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS session_calls (
                    harness TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    cached_input_tokens INTEGER NOT NULL,
                    cache_write_input_tokens INTEGER NOT NULL,
                    cache_write_1h_input_tokens INTEGER NOT NULL DEFAULT 0,
                    reasoning_output_tokens INTEGER NOT NULL,
                    is_subagent INTEGER NOT NULL,
                    PRIMARY KEY (harness, event_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS log_cursors (
                    harness TEXT NOT NULL,
                    file_key TEXT NOT NULL,
                    device INTEGER NOT NULL,
                    inode INTEGER NOT NULL,
                    byte_offset INTEGER NOT NULL,
                    parser_state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (harness, file_key)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS quota_snapshots (
                    harness TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    window_name TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    used_percent TEXT NOT NULL,
                    resets_at TEXT NOT NULL,
                    model TEXT,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    cached_input_tokens INTEGER NOT NULL,
                    cache_write_input_tokens INTEGER NOT NULL,
                    cache_write_1h_input_tokens INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (harness, session_id, window_name, timestamp)
                )
                """
            )
            self._ensure_column(
                connection,
                "session_calls",
                "cache_write_1h_input_tokens",
                "INTEGER NOT NULL DEFAULT 0",
            )
            self._ensure_column(
                connection,
                "quota_snapshots",
                "cache_write_1h_input_tokens",
                "INTEGER NOT NULL DEFAULT 0",
            )
        if os.name != "nt":
            self.database_path.chmod(0o600)

    def import_calls(self, calls: list[SessionCall]) -> int:
        """Insert new calls and return the number not seen previously."""
        inserted = 0
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for call in calls:
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO session_calls (
                        harness, event_id, session_id, model, timestamp, input_tokens,
                        output_tokens, cached_input_tokens, cache_write_input_tokens,
                        cache_write_1h_input_tokens, reasoning_output_tokens, is_subagent
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        call.harness,
                        call.event_id,
                        call.session_id,
                        call.model,
                        call.timestamp.isoformat(),
                        call.tokens.input_tokens,
                        call.tokens.output_tokens,
                        call.tokens.cached_input_tokens,
                        call.tokens.cache_write_input_tokens,
                        call.tokens.cache_write_1h_input_tokens,
                        call.reasoning_output_tokens,
                        int(call.is_subagent),
                    ),
                )
                inserted += cursor.rowcount
                if cursor.rowcount == 0:
                    # Re-normalize existing rows when provider token semantics improve.
                    connection.execute(
                        """
                        UPDATE session_calls
                        SET input_tokens = ?, output_tokens = ?, cached_input_tokens = ?,
                            cache_write_input_tokens = ?, cache_write_1h_input_tokens = ?,
                            reasoning_output_tokens = ?, model = ?, session_id = ?,
                            is_subagent = CASE
                                WHEN is_subagent = 1 OR ? = 1 THEN 1 ELSE 0
                            END
                        WHERE harness = ? AND event_id = ?
                        """,
                        (
                            call.tokens.input_tokens,
                            call.tokens.output_tokens,
                            call.tokens.cached_input_tokens,
                            call.tokens.cache_write_input_tokens,
                            call.tokens.cache_write_1h_input_tokens,
                            call.reasoning_output_tokens,
                            call.model,
                            call.session_id,
                            int(call.is_subagent),
                            call.harness,
                            call.event_id,
                        ),
                    )
        return inserted

    def import_snapshots(self, snapshots: list[QuotaSnapshot]) -> int:
        """Insert new quota snapshots and return the number not seen previously."""
        inserted = 0
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for snapshot in snapshots:
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO quota_snapshots (
                        harness, session_id, window_name, timestamp, used_percent,
                        resets_at, model, input_tokens, output_tokens,
                        cached_input_tokens, cache_write_input_tokens,
                        cache_write_1h_input_tokens
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        snapshot.harness,
                        snapshot.session_id,
                        snapshot.window_name,
                        snapshot.timestamp.isoformat(),
                        str(snapshot.used_percent),
                        snapshot.resets_at.isoformat(),
                        snapshot.model,
                        snapshot.last_usage.input_tokens,
                        snapshot.last_usage.output_tokens,
                        snapshot.last_usage.cached_input_tokens,
                        snapshot.last_usage.cache_write_input_tokens,
                        snapshot.last_usage.cache_write_1h_input_tokens,
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    def list_snapshots(self, harness: str | None = None) -> list[QuotaSnapshot]:
        query = """
            SELECT harness, session_id, window_name, used_percent, resets_at,
                   timestamp, model, input_tokens, output_tokens,
                   cached_input_tokens, cache_write_input_tokens,
                   cache_write_1h_input_tokens
            FROM quota_snapshots
        """
        parameters: tuple[str, ...] = ()
        if harness is not None:
            query += " WHERE harness = ?"
            parameters = (harness,)
        query += " ORDER BY timestamp, window_name"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [
            QuotaSnapshot(
                harness=str(row[0]),
                session_id=str(row[1]),
                window_name=str(row[2]),
                used_percent=Decimal(str(row[3])),
                resets_at=datetime.fromisoformat(str(row[4])),
                timestamp=datetime.fromisoformat(str(row[5])),
                model=None if row[6] is None else str(row[6]),
                last_usage=TokenUsage(
                    input_tokens=int(row[7]),
                    output_tokens=int(row[8]),
                    cached_input_tokens=int(row[9]),
                    cache_write_input_tokens=int(row[10]),
                    cache_write_1h_input_tokens=int(row[11]),
                ),
            )
            for row in rows
        ]

    def list_calls(self, harness: str | None = None) -> list[SessionCall]:
        """Return imported model calls without any prompt or response content."""
        query = """
            SELECT harness, session_id, event_id, model, timestamp, input_tokens,
                   output_tokens, cached_input_tokens, cache_write_input_tokens,
                   cache_write_1h_input_tokens, reasoning_output_tokens, is_subagent
            FROM session_calls
        """
        parameters: tuple[str, ...] = ()
        if harness is not None:
            query += " WHERE harness = ?"
            parameters = (harness,)
        query += " ORDER BY timestamp, event_id"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [
            SessionCall(
                harness=str(row[0]),
                session_id=str(row[1]),
                event_id=str(row[2]),
                model=str(row[3]),
                timestamp=datetime.fromisoformat(str(row[4])),
                tokens=TokenUsage(
                    input_tokens=int(row[5]),
                    output_tokens=int(row[6]),
                    cached_input_tokens=int(row[7]),
                    cache_write_input_tokens=int(row[8]),
                    cache_write_1h_input_tokens=int(row[9]),
                    reasoning_output_tokens=int(row[10]),
                ),
                reasoning_output_tokens=int(row[10]),
                is_subagent=bool(row[11]),
            )
            for row in rows
        ]

    def counts(self) -> dict[str, int]:
        with self._connect() as connection:
            calls = int(connection.execute("SELECT COUNT(*) FROM session_calls").fetchone()[0])
            snapshots = int(
                connection.execute("SELECT COUNT(*) FROM quota_snapshots").fetchone()[0]
            )
        return {"calls": calls, "quota_snapshots": snapshots}

    def get_cursor(self, harness: str, file_key: str) -> LogCursor | None:
        """Return the saved cursor without storing the private transcript path."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT harness, file_key, device, inode, byte_offset, parser_state_json
                FROM log_cursors
                WHERE harness = ? AND file_key = ?
                """,
                (harness, file_key),
            ).fetchone()
        if row is None:
            return None
        raw_state = json.loads(str(row[5]))
        parser_state = raw_state if isinstance(raw_state, dict) else {}
        return LogCursor(
            harness=str(row[0]),
            file_key=str(row[1]),
            device=int(row[2]),
            inode=int(row[3]),
            byte_offset=int(row[4]),
            parser_state=parser_state,
        )

    def save_cursor(self, cursor: LogCursor) -> None:
        """Advance a cursor atomically without allowing concurrent scans to regress it."""
        if cursor.byte_offset < 0:
            raise ValueError("Cursor offset cannot be negative.")
        now = datetime.now().astimezone().isoformat()
        state_json = json.dumps(cursor.parser_state, separators=(",", ":"), sort_keys=True)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO log_cursors (
                    harness, file_key, device, inode, byte_offset,
                    parser_state_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(harness, file_key) DO UPDATE SET
                    device = excluded.device,
                    inode = excluded.inode,
                    byte_offset = excluded.byte_offset,
                    parser_state_json = excluded.parser_state_json,
                    updated_at = excluded.updated_at
                WHERE excluded.device != log_cursors.device
                   OR excluded.inode != log_cursors.inode
                   OR excluded.byte_offset >= log_cursors.byte_offset
                """,
                (
                    cursor.harness,
                    cursor.file_key,
                    cursor.device,
                    cursor.inode,
                    cursor.byte_offset,
                    state_json,
                    now,
                ),
            )

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection,
        table: str,
        column: str,
        declaration: str,
    ) -> None:
        columns = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, isolation_level=None)
        connection.execute("PRAGMA busy_timeout = 5000")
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
