"""Read privacy-safe usage metadata from Claude Code and Codex sessions."""

import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from budgetrail.pricing import TokenUsage


@dataclass(frozen=True)
class SessionCall:
    """One completed model call extracted from a local harness log."""

    harness: str
    session_id: str
    event_id: str
    model: str
    timestamp: datetime
    tokens: TokenUsage
    reasoning_output_tokens: int = 0
    is_subagent: bool = False


@dataclass(frozen=True)
class QuotaSnapshot:
    """One rate-limit snapshot emitted by a coding harness."""

    harness: str
    session_id: str
    window_name: str
    used_percent: Decimal
    resets_at: datetime
    timestamp: datetime
    model: str | None
    last_usage: TokenUsage


@dataclass(frozen=True)
class CodexReaderState:
    """Minimal non-content parser state retained between incremental scans."""

    session_id: str = "unknown"
    current_model: str | None = None
    models_by_turn: tuple[tuple[str, str], ...] = ()
    is_subagent: bool = False

    @classmethod
    def from_json(cls, value: dict[str, Any] | None) -> "CodexReaderState":
        """Restore validated parser state from the cursor store."""
        if value is None:
            return cls()
        raw_models = value.get("models_by_turn")
        models: list[tuple[str, str]] = []
        if isinstance(raw_models, dict):
            models = [(str(turn), str(model)) for turn, model in raw_models.items()]
        current_model = value.get("current_model")
        return cls(
            session_id=str(value.get("session_id") or "unknown"),
            current_model=None if current_model is None else str(current_model),
            models_by_turn=tuple(models),
            is_subagent=bool(value.get("is_subagent")),
        )

    def to_json(self) -> dict[str, Any]:
        """Return privacy-safe state suitable for SQLite JSON storage."""
        return {
            "session_id": self.session_id,
            "current_model": self.current_model,
            "models_by_turn": dict(self.models_by_turn),
            "is_subagent": self.is_subagent,
        }


class ClaudeSessionReader:
    """Extract usage metadata from Claude Code JSONL sessions."""

    def read(self, path: Path) -> list[SessionCall]:
        """Read all complete calls from one Claude transcript."""
        return self.read_records(_jsonl_records(path))

    def read_records(self, records: Iterable[dict[str, Any]]) -> list[SessionCall]:
        """Read calls from already-decoded records for incremental scanning."""
        calls: dict[str, SessionCall] = {}
        for record in records:
            if record.get("type") != "assistant":
                continue
            message = _mapping(record.get("message"))
            usage = _mapping(message.get("usage"))
            if not usage:
                continue
            event_id = _claude_event_id(record, message, usage)
            session_id = str(record.get("sessionId") or "unknown")
            cache_creation = _mapping(usage.get("cache_creation"))
            cache_creation_total = _integer(usage.get("cache_creation_input_tokens"))
            cache_write_5m = _integer(cache_creation.get("ephemeral_5m_input_tokens"))
            cache_write_1h = _integer(cache_creation.get("ephemeral_1h_input_tokens"))
            if not cache_creation:
                cache_write_5m = cache_creation_total
            calls[event_id] = SessionCall(
                harness="claude",
                session_id=session_id,
                event_id=event_id,
                model=str(message.get("model") or "unknown"),
                timestamp=_timestamp(record.get("timestamp")),
                tokens=TokenUsage(
                    input_tokens=_integer(usage.get("input_tokens")),
                    output_tokens=_integer(usage.get("output_tokens")),
                    cached_input_tokens=_integer(usage.get("cache_read_input_tokens")),
                    cache_write_input_tokens=cache_write_5m,
                    cache_write_1h_input_tokens=cache_write_1h,
                ),
                is_subagent=bool(record.get("isSidechain")),
            )
        return sorted(calls.values(), key=lambda call: (call.timestamp, call.event_id))


class CodexSessionReader:
    """Extract usage and quota metadata from Codex JSONL sessions."""

    def read(self, path: Path) -> tuple[list[SessionCall], list[QuotaSnapshot]]:
        """Read all calls and snapshots from one Codex transcript."""
        calls, snapshots, _ = self.read_records(_jsonl_records(path))
        return calls, snapshots

    def read_records(
        self,
        records: Iterable[dict[str, Any]],
        state: CodexReaderState | None = None,
    ) -> tuple[list[SessionCall], list[QuotaSnapshot], CodexReaderState]:
        """Read decoded records and return parser state for the next chunk."""
        calls: dict[str, SessionCall] = {}
        snapshots: list[QuotaSnapshot] = []
        restored = state or CodexReaderState()
        models_by_turn = dict(restored.models_by_turn)
        current_model = restored.current_model
        session_id = restored.session_id
        is_subagent = restored.is_subagent

        for record in records:
            record_type = record.get("type")
            payload = _mapping(record.get("payload"))
            if record_type == "session_meta":
                session_id = str(payload.get("session_id") or payload.get("id") or session_id)
                source = _mapping(payload.get("source"))
                is_subagent = bool(
                    is_subagent
                    or payload.get("thread_source") == "subagent"
                    or source.get("subagent")
                )
            elif record_type == "turn_context":
                current_model = str(payload.get("model") or current_model or "unknown")
                turn_id = payload.get("turn_id")
                if turn_id:
                    models_by_turn[str(turn_id)] = current_model
            elif record_type == "token_usage_record":
                usage = _mapping(payload.get("usage"))
                turn_id = str(payload.get("turn_id") or "")
                event_id = str(payload.get("response_id") or f"{turn_id}:{record.get('timestamp')}")
                model = models_by_turn.get(turn_id, current_model or "unknown")
                calls[event_id] = SessionCall(
                    harness="codex",
                    session_id=str(payload.get("session_id") or session_id),
                    event_id=event_id,
                    model=model,
                    timestamp=_timestamp(record.get("timestamp")),
                    tokens=_codex_usage(usage),
                    reasoning_output_tokens=_integer(usage.get("reasoning_output_tokens")),
                    is_subagent=is_subagent,
                )
            elif record_type == "event_msg" and payload.get("type") == "token_count":
                snapshots.extend(self._quota_snapshots(record, payload, session_id, current_model))
        return (
            sorted(calls.values(), key=lambda call: (call.timestamp, call.event_id)),
            sorted(snapshots, key=lambda snapshot: (snapshot.timestamp, snapshot.window_name)),
            CodexReaderState(
                session_id=session_id,
                current_model=current_model,
                models_by_turn=tuple(models_by_turn.items()),
                is_subagent=is_subagent,
            ),
        )

    @staticmethod
    def _quota_snapshots(
        record: dict[str, Any],
        payload: dict[str, Any],
        session_id: str,
        model: str | None,
    ) -> list[QuotaSnapshot]:
        rate_limits = _mapping(payload.get("rate_limits"))
        info = _mapping(payload.get("info"))
        last_usage = _codex_usage(_mapping(info.get("last_token_usage")))
        timestamp = _timestamp(record.get("timestamp"))
        output: list[QuotaSnapshot] = []
        for name in ("primary", "secondary"):
            window = _mapping(rate_limits.get(name))
            if not window or window.get("used_percent") is None or window.get("resets_at") is None:
                continue
            output.append(
                QuotaSnapshot(
                    harness="codex",
                    session_id=session_id,
                    window_name=f"{name}:{_integer(window.get('window_minutes'))}m",
                    used_percent=Decimal(str(window["used_percent"])),
                    resets_at=datetime.fromtimestamp(float(window["resets_at"])).astimezone(),
                    timestamp=timestamp,
                    model=model,
                    last_usage=last_usage,
                )
            )
        return output


def _jsonl_records(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                yield value


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _claude_event_id(
    record: dict[str, Any],
    message: dict[str, Any],
    usage: dict[str, Any],
) -> str:
    """Return a provider ID or a stable privacy-safe fallback for one Claude call."""
    provider_id = record.get("requestId") or message.get("id") or record.get("uuid")
    if provider_id is not None and str(provider_id).strip():
        return str(provider_id)
    metadata = {
        "session_id": record.get("sessionId"),
        "timestamp": record.get("timestamp"),
        "model": message.get("model"),
        "usage": usage,
        "is_sidechain": bool(record.get("isSidechain")),
    }
    encoded = json.dumps(metadata, sort_keys=True, separators=(",", ":"), default=str).encode()
    return f"synthetic:{hashlib.sha256(encoded).hexdigest()}"


def _integer(value: object) -> int:
    return int(value) if isinstance(value, (int, float)) else 0


def _timestamp(value: object) -> datetime:
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value).astimezone()
    return datetime.fromtimestamp(0).astimezone()


def _codex_usage(usage: dict[str, Any]) -> TokenUsage:
    total_input = _integer(usage.get("input_tokens"))
    cached_input = _integer(usage.get("cached_input_tokens"))
    cache_write = _integer(usage.get("cache_write_input_tokens"))
    return TokenUsage(
        input_tokens=max(0, total_input - cached_input - cache_write),
        output_tokens=_integer(usage.get("output_tokens")),
        cached_input_tokens=cached_input,
        cache_write_input_tokens=cache_write,
        reasoning_output_tokens=_integer(usage.get("reasoning_output_tokens")),
    )
