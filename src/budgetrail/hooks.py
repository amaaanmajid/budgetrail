"""Lifecycle-hook handling for exact coding-session identification."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from budgetrail.budget import BudgetHealth, assess_budget_safety
from budgetrail.scanner import SessionScanner
from budgetrail.storage import BudgetStore


@dataclass(frozen=True)
class HookEvent:
    """The small, privacy-safe subset of a harness hook event we consume."""

    event_name: str
    session_id: str
    cwd: str
    tool_name: str | None = None
    tool_input: dict[str, Any] | None = None
    transcript_path: str | None = None
    agent_transcript_path: str | None = None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "HookEvent":
        """Normalize Claude/Codex hook field naming."""
        event_name = str(payload.get("hook_event_name") or payload.get("hookEventName") or "")
        session_id = str(payload.get("session_id") or payload.get("sessionId") or "")
        cwd = str(payload.get("cwd") or "")
        tool_name_value = payload.get("tool_name") or payload.get("toolName")
        raw_tool_input = payload.get("tool_input") or payload.get("toolInput")
        transcript_path = payload.get("transcript_path") or payload.get("transcriptPath")
        agent_transcript_path = payload.get("agent_transcript_path") or payload.get(
            "agentTranscriptPath"
        )
        return cls(
            event_name=event_name,
            session_id=session_id,
            cwd=cwd,
            tool_name=None if tool_name_value is None else str(tool_name_value),
            tool_input=raw_tool_input if isinstance(raw_tool_input, dict) else None,
            transcript_path=None if transcript_path is None else str(transcript_path),
            agent_transcript_path=(
                None if agent_transcript_path is None else str(agent_transcript_path)
            ),
        )


class UsageSettlementTrigger(Protocol):
    """Callable boundary between lifecycle hooks and usage accounting."""

    def __call__(self, harness: str, event: HookEvent) -> None:
        """Settle newly available usage for one lifecycle event."""


class HookUsageSettlement:
    """Run the existing scanner when a budgeted lifecycle boundary occurs."""

    def __init__(self, scanner: SessionScanner) -> None:
        self.scanner = scanner

    def __call__(self, harness: str, event: HookEvent) -> None:
        """Prefer the event transcript and fall back to a full reconciliation scan."""
        transcript = event.agent_transcript_path or event.transcript_path
        if transcript:
            path = Path(transcript)
            if path.is_file():
                if harness == "claude":
                    self.scanner.scan_incremental_files(
                        claude_files=[path],
                        session_id_override=event.session_id,
                    )
                else:
                    transcripts = [path]
                    if event.event_name == "SessionEnd":
                        transcripts.extend(_codex_child_transcripts(path, event.session_id))
                    self.scanner.scan_incremental_files(
                        codex_files=transcripts,
                        session_id_override=event.session_id,
                    )
                return
        self.scanner.scan()


def _codex_child_transcripts(parent: Path, parent_session_id: str) -> list[Path]:
    """Find direct child transcripts using only their first metadata record."""
    children: list[Path] = []
    for candidate in parent.parent.glob("*.jsonl"):
        if candidate == parent:
            continue
        try:
            with candidate.open(encoding="utf-8") as handle:
                first_line = handle.readline()
            record = json.loads(first_line)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict) or record.get("type") != "session_meta":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("parent_thread_id") == parent_session_id:
            children.append(candidate)
    return sorted(children)


class HookProcessor:
    """Register sessions and inject exact session identity into budget creation."""

    def __init__(
        self,
        store: BudgetStore,
        settle_usage: UsageSettlementTrigger | None = None,
    ) -> None:
        self.store = store
        self.settle_usage = settle_usage
        self.store.initialize()

    def handle(self, harness: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Process one hook payload and optionally return a tool-input rewrite."""
        event = HookEvent.from_payload(payload)
        if not event.event_name:
            raise ValueError("Hook event must include an event name.")

        session_is_budgeted = bool(
            event.session_id and self.store.session_exists(harness, event.session_id)
        )
        usage_boundaries = {
            "PostModelRequest",
            "PostToolUse",
            "Stop",
            "SubagentStop",
            "SessionEnd",
        }
        if (
            event.event_name in usage_boundaries
            and session_is_budgeted
            and self.settle_usage is not None
        ):
            self.settle_usage(harness, event)

        budget_guidance = self._budget_guidance(harness, event)

        if event.event_name == "SessionEnd":
            if session_is_budgeted:
                self.store.end_session(harness, event.session_id)
            return None

        if event.event_name == "PostModelRequest":
            return None

        if event.event_name in {"Stop", "SubagentStart", "SubagentStop"}:
            return {"continue": True, "suppressOutput": True}

        if event.event_name == "PostToolUse":
            return budget_guidance

        is_budget_tool = self._is_set_budget(event.tool_name) or self._is_finish_task(
            event.tool_name
        )
        if event.event_name != "PreToolUse" or not is_budget_tool:
            return None
        if not event.session_id or not event.cwd:
            raise ValueError("Budget hook event must include session ID and cwd.")
        if event.tool_input is None:
            raise ValueError("Budget hook event is missing tool input.")

        self.store.register_session(harness, event.session_id, event.cwd)
        updated_input = dict(event.tool_input)
        grant = self.store.create_session_hook_grant(harness, event.session_id)
        updated_input["hook_grant"] = grant.token
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": updated_input,
            }
        }

    @staticmethod
    def _is_set_budget(tool_name: str | None) -> bool:
        if tool_name is None:
            return False
        return (
            tool_name == "set_budget"
            or tool_name.endswith("__set_budget")
            or tool_name.endswith("/set_budget")
        )

    @staticmethod
    def _is_finish_task(tool_name: str | None) -> bool:
        if tool_name is None:
            return False
        return (
            tool_name == "finish_task"
            or tool_name.endswith("__finish_task")
            or tool_name.endswith("/finish_task")
        )

    def _budget_guidance(
        self,
        harness: str,
        event: HookEvent,
    ) -> dict[str, Any] | None:
        """Inject concise guidance after settlement only when funds are running low."""
        if event.event_name != "PostToolUse" or not event.session_id:
            return None
        link = self.store.get_active_session_budget(harness, event.session_id)
        if link is None:
            return None
        stored = self.store.get(link.budget_id)
        safety = assess_budget_safety(stored.budget)
        accounting_issues = self.store.count_accounting_issues(link.budget_id)
        if accounting_issues:
            message = (
                "BudgetRail cannot price one or more completed model calls. "
                "Do not start more work until pricing is available; report that the cost total "
                "is incomplete."
            )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": message,
                }
            }
        if safety.health is BudgetHealth.HEALTHY:
            return None
        if safety.health is BudgetHealth.STOP:
            message = (
                "BudgetRail safety threshold reached: "
                f"${stored.budget.remaining_usd} ({safety.remaining_percent}%) remains. "
                "Do not start more work. Preserve the working tree and provide a useful "
                "partial or final report."
            )
        else:
            message = (
                "BudgetRail budget warning: "
                f"${stored.budget.remaining_usd} ({safety.remaining_percent}%) remains. "
                "Avoid optional work and run a budget checkpoint before the next phase."
            )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": message,
            }
        }
