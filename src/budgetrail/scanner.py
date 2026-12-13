"""Discover and import local Claude Code and Codex usage metadata."""

import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from budgetrail.accounting import AccountingSummary, SessionAccountingService
from budgetrail.catalog import LivePricingCatalog
from budgetrail.history import LogCursor, UsageHistoryStore
from budgetrail.sessions import (
    ClaudeSessionReader,
    CodexReaderState,
    CodexSessionReader,
    QuotaSnapshot,
    SessionCall,
)
from budgetrail.storage import BudgetStore
from budgetrail.usage import CostResolver


@dataclass(frozen=True)
class ScanResult:
    files: int
    new_calls: int
    new_quota_snapshots: int
    accounting: AccountingSummary = AccountingSummary()


class SessionScanner:
    def __init__(
        self,
        store: UsageHistoryStore,
        accounting: SessionAccountingService | None = None,
    ) -> None:
        self.store = store
        self.accounting = accounting
        self.store.initialize()

    def scan(self, home: Path | None = None) -> ScanResult:
        """Incrementally scan all known local harness transcripts."""
        root = home or Path.home()
        claude_files = list((root / ".claude" / "projects").rglob("*.jsonl"))
        codex_files = list((root / ".codex" / "sessions").rglob("*.jsonl"))
        return self.scan_incremental_files(
            claude_files=claude_files,
            codex_files=codex_files,
        )

    def scan_incremental_files(
        self,
        *,
        claude_files: list[Path] | None = None,
        codex_files: list[Path] | None = None,
        session_id_override: str | None = None,
    ) -> ScanResult:
        """Read only transcript bytes not processed by an earlier successful scan."""
        all_calls: list[SessionCall] = []
        all_snapshots: list[QuotaSnapshot] = []
        pending_cursors: list[LogCursor] = []
        claude_paths = claude_files or []
        codex_paths = codex_files or []

        for path in claude_paths:
            records, cursor = self._incremental_records("claude", path)
            calls = ClaudeSessionReader().read_records(records)
            all_calls.extend(calls)
            pending_cursors.append(cursor)

        for path in codex_paths:
            records, prior, cursor_identity = self._incremental_records_with_prior("codex", path)
            state = CodexReaderState.from_json(prior.parser_state if prior is not None else None)
            calls, snapshots, next_state = CodexSessionReader().read_records(records, state)
            all_calls.extend(calls)
            all_snapshots.extend(snapshots)
            pending_cursors.append(replace(cursor_identity, parser_state=next_state.to_json()))

        result = self._import_and_account(
            all_calls,
            all_snapshots,
            files=len(claude_paths) + len(codex_paths),
            session_id_override=session_id_override,
        )
        for cursor in pending_cursors:
            self.store.save_cursor(cursor)
        return result

    def scan_files(
        self,
        *,
        claude_files: list[Path] | None = None,
        codex_files: list[Path] | None = None,
        session_id_override: str | None = None,
    ) -> ScanResult:
        """Import only the supplied transcript files for hook-driven settlement."""
        claude_paths = claude_files or []
        codex_paths = codex_files or []
        claude_calls = [call for path in claude_paths for call in ClaudeSessionReader().read(path)]
        codex_data = [CodexSessionReader().read(path) for path in codex_paths]
        codex_calls = [call for calls, _ in codex_data for call in calls]
        snapshots = [snapshot for _, items in codex_data for snapshot in items]
        return self._import_and_account(
            claude_calls + codex_calls,
            snapshots,
            files=len(claude_paths) + len(codex_paths),
            session_id_override=session_id_override,
        )

    def _import_and_account(
        self,
        calls: list[SessionCall],
        snapshots: list[QuotaSnapshot],
        *,
        files: int,
        session_id_override: str | None,
    ) -> ScanResult:
        """Normalize trusted identity, persist metadata, and charge linked calls."""
        if session_id_override is not None:
            calls = [replace(call, session_id=session_id_override) for call in calls]
            snapshots = [
                replace(snapshot, session_id=session_id_override) for snapshot in snapshots
            ]
        return ScanResult(
            files=files,
            new_calls=self.store.import_calls(calls),
            new_quota_snapshots=self.store.import_snapshots(snapshots),
            accounting=(
                self.accounting.account_calls(calls)
                if self.accounting is not None
                else AccountingSummary()
            ),
        )

    def _incremental_records(
        self,
        harness: str,
        path: Path,
    ) -> tuple[list[dict[str, Any]], LogCursor]:
        records, _, cursor = self._incremental_records_with_prior(harness, path)
        return records, cursor

    def _incremental_records_with_prior(
        self,
        harness: str,
        path: Path,
    ) -> tuple[list[dict[str, Any]], LogCursor | None, LogCursor]:
        """Read new complete JSON objects and return the next safe byte cursor."""
        resolved = path.resolve()
        file_key = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()
        stat = resolved.stat()
        prior = self.store.get_cursor(harness, file_key)
        same_file = bool(
            prior is not None
            and prior.device == stat.st_dev
            and prior.inode == stat.st_ino
            and prior.byte_offset <= stat.st_size
        )
        offset = prior.byte_offset if same_file and prior is not None else 0
        if not same_file:
            prior = None

        records: list[dict[str, Any]] = []
        safe_offset = offset
        with resolved.open("rb") as handle:
            handle.seek(offset)
            while True:
                raw = handle.readline()
                if not raw:
                    break
                candidate_offset = handle.tell()
                try:
                    value = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    if not raw.endswith((b"\n", b"\r")):
                        break
                    safe_offset = candidate_offset
                    continue
                safe_offset = candidate_offset
                if isinstance(value, dict):
                    records.append(value)

        cursor = LogCursor(
            harness=harness,
            file_key=file_key,
            device=stat.st_dev,
            inode=stat.st_ino,
            byte_offset=safe_offset,
            parser_state={} if prior is None else prior.parser_state,
        )
        return records, prior, cursor


def build_session_scanner(database_path: Path) -> SessionScanner:
    """Build the production scanner shared by CLI and lifecycle hooks."""
    catalog = LivePricingCatalog(database_path.parent / "model-prices.json")
    try:
        catalog.refresh_if_stale()
    except OSError:
        if not catalog.cache_path.exists():
            raise
    accounting = SessionAccountingService(
        BudgetStore(database_path),
        CostResolver(catalog.load_registry()),
    )
    return SessionScanner(UsageHistoryStore(database_path), accounting)
