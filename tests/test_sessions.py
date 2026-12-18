"""Tests for Claude Code and Codex local-session adapters."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from budgetrail.sessions import ClaudeSessionReader, CodexSessionReader


class SessionReaderTests(TestCase):
    def setUp(self) -> None:
        self.temporary_directory = TemporaryDirectory()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def _jsonl(self, name: str, records: list[dict[str, object]]) -> Path:
        path = Path(self.temporary_directory.name) / name
        path.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")
        return path

    def test_claude_reader_extracts_metadata_without_content(self) -> None:
        path = self._jsonl(
            "claude.jsonl",
            [
                {
                    "type": "assistant",
                    "requestId": "request-1",
                    "sessionId": "session-1",
                    "timestamp": "2026-01-01T00:00:00Z",
                    "isSidechain": True,
                    "message": {
                        "id": "message-1",
                        "model": "claude-test",
                        "content": "must never be read",
                        "usage": {
                            "input_tokens": 10,
                            "output_tokens": 20,
                            "cache_read_input_tokens": 30,
                            "cache_creation_input_tokens": 40,
                            "cache_creation": {
                                "ephemeral_5m_input_tokens": 15,
                                "ephemeral_1h_input_tokens": 25,
                            },
                        },
                    },
                }
            ],
        )

        calls = ClaudeSessionReader().read(path)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].tokens.cached_input_tokens, 30)
        self.assertEqual(calls[0].tokens.cache_write_input_tokens, 15)
        self.assertEqual(calls[0].tokens.cache_write_1h_input_tokens, 25)
        self.assertTrue(calls[0].is_subagent)

    def test_claude_reader_synthesizes_stable_unique_ids_when_provider_ids_are_missing(
        self,
    ) -> None:
        records = [
            {
                "type": "assistant",
                "sessionId": "session-1",
                "timestamp": timestamp,
                "message": {
                    "model": "claude-test",
                    "usage": {"input_tokens": 10, "output_tokens": 20},
                },
            }
            for timestamp in ("2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z")
        ]

        first = ClaudeSessionReader().read_records(records)
        second = ClaudeSessionReader().read_records(records)

        self.assertEqual([call.event_id for call in first], [call.event_id for call in second])
        self.assertEqual(len({call.event_id for call in first}), 2)
        self.assertTrue(all(call.event_id.startswith("synthetic:") for call in first))

    def test_codex_reader_extracts_calls_and_quota(self) -> None:
        path = self._jsonl(
            "codex.jsonl",
            [
                {"type": "session_meta", "payload": {"session_id": "session-1"}},
                {
                    "type": "turn_context",
                    "payload": {"turn_id": "turn-1", "model": "gpt-test"},
                },
                {
                    "type": "token_usage_record",
                    "timestamp": "2026-01-01T00:00:00Z",
                    "payload": {
                        "session_id": "session-1",
                        "turn_id": "turn-1",
                        "response_id": "response-1",
                        "usage": {
                            "input_tokens": 100,
                            "cached_input_tokens": 70,
                            "cache_write_input_tokens": 10,
                            "output_tokens": 20,
                            "reasoning_output_tokens": 5,
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "timestamp": "2026-01-01T00:00:01Z",
                    "payload": {
                        "type": "token_count",
                        "info": {"last_token_usage": {"input_tokens": 100}},
                        "rate_limits": {
                            "primary": {
                                "used_percent": 25,
                                "window_minutes": 300,
                                "resets_at": 1767229200,
                            }
                        },
                    },
                },
            ],
        )

        calls, snapshots = CodexSessionReader().read(path)

        self.assertEqual(calls[0].tokens.input_tokens, 20)
        self.assertEqual(calls[0].reasoning_output_tokens, 5)
        self.assertEqual(calls[0].tokens.reasoning_output_tokens, 5)
        self.assertEqual(snapshots[0].window_name, "primary:300m")
        self.assertEqual(str(snapshots[0].used_percent), "25")

    def test_codex_reader_marks_subagent_calls_and_preserves_incremental_state(self) -> None:
        initial = [
            {
                "type": "session_meta",
                "payload": {
                    "session_id": "child-session",
                    "thread_source": "subagent",
                    "parent_thread_id": "parent-session",
                },
            },
            {
                "type": "session_meta",
                "payload": {
                    "session_id": "parent-session",
                    "thread_source": "user",
                },
            },
            {
                "type": "turn_context",
                "payload": {"turn_id": "turn-1", "model": "gpt-test"},
            },
            {
                "type": "token_usage_record",
                "timestamp": "2026-01-01T00:00:00Z",
                "payload": {
                    "turn_id": "turn-1",
                    "response_id": "response-1",
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                },
            },
        ]

        first, _, state = CodexSessionReader().read_records(initial)
        second, _, _ = CodexSessionReader().read_records(
            [
                {
                    "type": "token_usage_record",
                    "timestamp": "2026-01-01T00:00:01Z",
                    "payload": {
                        "turn_id": "turn-1",
                        "response_id": "response-2",
                        "usage": {"input_tokens": 20, "output_tokens": 4},
                    },
                }
            ],
            state,
        )

        self.assertTrue(first[0].is_subagent)
        self.assertTrue(second[0].is_subagent)
        self.assertTrue(state.to_json()["is_subagent"])
