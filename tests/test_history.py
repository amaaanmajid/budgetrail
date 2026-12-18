"""Tests for privacy-safe session history persistence."""

import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from budgetrail.history import LogCursor, UsageHistoryStore
from budgetrail.pricing import TokenUsage
from budgetrail.sessions import QuotaSnapshot, SessionCall


class UsageHistoryStoreTests(TestCase):
    def setUp(self) -> None:
        self.temporary_directory = TemporaryDirectory()
        self.store = UsageHistoryStore(Path(self.temporary_directory.name) / "history.db")
        self.store.initialize()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_import_is_idempotent(self) -> None:
        now = datetime.now().astimezone()
        call = SessionCall("codex", "s1", "e1", "model", now, TokenUsage(1, 2, 3))
        snapshot = QuotaSnapshot(
            "codex",
            "s1",
            "primary:300m",
            Decimal("10"),
            now,
            now,
            "model",
            TokenUsage(1),
        )

        self.assertEqual(self.store.import_calls([call]), 1)
        self.assertEqual(self.store.import_calls([call]), 0)
        self.assertEqual(self.store.list_calls(), [call])
        self.assertEqual(self.store.import_snapshots([snapshot]), 1)
        self.assertEqual(self.store.import_snapshots([snapshot]), 0)
        self.assertEqual(self.store.counts(), {"calls": 1, "quota_snapshots": 1})

    def test_initialize_migrates_old_cache_schema(self) -> None:
        database_path = Path(self.temporary_directory.name) / "old-history.db"
        with sqlite3.connect(database_path) as connection:
            connection.execute(
                """
                CREATE TABLE session_calls (
                    harness TEXT, event_id TEXT, session_id TEXT, model TEXT,
                    timestamp TEXT, input_tokens INTEGER, output_tokens INTEGER,
                    cached_input_tokens INTEGER, cache_write_input_tokens INTEGER,
                    reasoning_output_tokens INTEGER, is_subagent INTEGER,
                    PRIMARY KEY (harness, event_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE quota_snapshots (
                    harness TEXT, session_id TEXT, window_name TEXT, timestamp TEXT,
                    used_percent TEXT, resets_at TEXT, model TEXT, input_tokens INTEGER,
                    output_tokens INTEGER, cached_input_tokens INTEGER,
                    cache_write_input_tokens INTEGER,
                    PRIMARY KEY (harness, session_id, window_name, timestamp)
                )
                """
            )

        UsageHistoryStore(database_path).initialize()

        with sqlite3.connect(database_path) as connection:
            call_columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(session_calls)")
            }
        self.assertIn("cache_write_1h_input_tokens", call_columns)

    def test_cursor_never_regresses_for_same_file(self) -> None:
        first = LogCursor("codex", "hashed-path", 1, 2, 100, {"model": "a"})
        stale = LogCursor("codex", "hashed-path", 1, 2, 50, {"model": "old"})

        self.store.save_cursor(first)
        self.store.save_cursor(stale)

        self.assertEqual(self.store.get_cursor("codex", "hashed-path"), first)

    def test_reimport_upgrades_call_to_subagent(self) -> None:
        now = datetime.now().astimezone()
        parent_copy = SessionCall("codex", "parent", "e1", "model", now, TokenUsage(1))
        child_copy = SessionCall(
            "codex",
            "child",
            "e1",
            "model",
            now,
            TokenUsage(1),
            is_subagent=True,
        )

        self.store.import_calls([parent_copy])
        self.store.import_calls([child_copy])

        stored = self.store.list_calls()[0]
        self.assertTrue(stored.is_subagent)
        self.assertEqual(stored.session_id, "child")
