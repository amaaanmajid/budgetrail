"""Tests for fail-closed metered provider API control."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import IsolatedAsyncioTestCase

from budgetrail.api_control import (
    AmbiguousDispatchError,
    AnthropicMessagesAdapter,
    ControlledCall,
    HardCapGateway,
    OpenAIResponsesAdapter,
    ProviderRequestError,
    UnsupportedMeteringError,
)
from budgetrail.controller import AdmissionController, AdmissionDeniedError, ReservationEstimator
from budgetrail.pricing import ModelPricing, PricingRegistry
from budgetrail.storage import BudgetStore, ReservationStatus
from budgetrail.usage import CostResolver


class FakeHttp:
    def __init__(
        self,
        responses: list[dict[str, Any] | Exception],
        get_responses: list[dict[str, Any] | Exception] | None = None,
        streams: list[list[bytes] | Exception] | None = None,
    ) -> None:
        self.responses = responses
        self.get_responses = get_responses or []
        self.streams = streams or []
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.get_requests: list[tuple[str, dict[str, str]]] = []

    async def post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        self.requests.append((url, headers, payload))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def get_json(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        self.get_requests.append((url, headers))
        response = self.get_responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def post_sse(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ):
        self.requests.append((url, headers, payload))
        stream = self.streams.pop(0)
        if isinstance(stream, Exception):
            raise stream
        for line in stream:
            yield line


def registry() -> PricingRegistry:
    return PricingRegistry(
        [
            ModelPricing(
                provider="openai",
                model="gpt-test",
                input_per_million_usd=Decimal("2"),
                output_per_million_usd=Decimal("8"),
                cached_input_per_million_usd=Decimal("1"),
            ),
            ModelPricing(
                provider="anthropic",
                model="claude-test",
                input_per_million_usd=Decimal("3"),
                output_per_million_usd=Decimal("15"),
                cached_input_per_million_usd=Decimal("0.3"),
                cache_write_input_per_million_usd=Decimal("3.75"),
                cache_write_1h_input_per_million_usd=Decimal("6"),
            ),
        ]
    )


class HardCapGatewayTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.database = Path(self.enterContext(self._temporary_directory())) / "test.db"
        self.store = BudgetStore(self.database)
        self.store.initialize()
        prices = registry()
        self.controller = AdmissionController(
            self.store,
            CostResolver(prices),
            poll_interval_seconds=0.001,
        )
        self.estimator = ReservationEstimator(prices)

    @staticmethod
    def _temporary_directory():
        from tempfile import TemporaryDirectory

        return TemporaryDirectory()

    async def test_openai_call_is_counted_reserved_forwarded_and_settled(self) -> None:
        budget = self.store.create("Task", Decimal("10"))
        http = FakeHttp(
            [
                {"object": "response.input_tokens", "input_tokens": 100},
                {
                    "id": "resp-1",
                    "usage": {
                        "input_tokens": 100,
                        "input_tokens_details": {"cached_tokens": 40},
                        "output_tokens": 20,
                        "output_tokens_details": {"reasoning_tokens": 5},
                    },
                    "output": [],
                },
            ]
        )
        gateway = HardCapGateway(
            self.controller,
            self.estimator,
            [OpenAIResponsesAdapter("secret", http)],
        )

        result = await gateway.execute(
            ControlledCall(
                budget_id=budget.id,
                provider="openai",
                model="gpt-test",
                max_output_tokens=50,
                payload={"input": "private prompt", "store": False},
            )
        )

        self.assertEqual(result.usage_event.cost_usd, Decimal("0.00032"))
        self.assertEqual(self.store.get(budget.id).budget.reserved_usd, Decimal("0"))
        self.assertEqual(len(http.requests), 2)
        self.assertTrue(http.requests[0][0].endswith("/responses/input_tokens"))
        self.assertTrue(http.requests[1][0].endswith("/responses"))
        self.assertEqual(http.requests[1][2]["max_output_tokens"], 50)
        self.assertNotIn("private prompt", repr(result.response))

    async def test_anthropic_uses_exact_count_and_highest_cache_rate_for_reservation(self) -> None:
        budget = self.store.create("Task", Decimal("30"))
        http = FakeHttp(
            [
                {"input_tokens": 1_000_000},
                {
                    "id": "msg-1",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 10,
                        "cache_read_input_tokens": 20,
                        "cache_creation_input_tokens": 30,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 10,
                            "ephemeral_1h_input_tokens": 20,
                        },
                    },
                    "content": [],
                },
            ]
        )
        gateway = HardCapGateway(
            self.controller,
            self.estimator,
            [AnthropicMessagesAdapter("secret", http)],
        )

        result = await gateway.execute(
            ControlledCall(
                budget_id=budget.id,
                provider="anthropic",
                model="claude-test",
                max_output_tokens=1_000_000,
                payload={"messages": [{"role": "user", "content": "hello"}]},
            )
        )

        self.assertEqual(result.response.tokens.cache_write_input_tokens, 10)
        self.assertEqual(result.response.tokens.cache_write_1h_input_tokens, 20)
        self.assertEqual(self.store.get(budget.id).budget.reserved_usd, Decimal("0"))

    async def test_ambiguous_provider_failure_keeps_reservation_fail_closed(self) -> None:
        budget = self.store.create("Task", Decimal("10"))
        http = FakeHttp(
            [
                {"input_tokens": 100},
                ProviderRequestError("Provider request failed."),
            ]
        )
        gateway = HardCapGateway(
            self.controller,
            self.estimator,
            [OpenAIResponsesAdapter("secret", http)],
        )

        with self.assertRaises(AmbiguousDispatchError) as caught:
            await gateway.execute(
                ControlledCall(
                    budget.id,
                    "openai",
                    "gpt-test",
                    50,
                    {"input": "hello"},
                )
            )

        self.assertGreater(self.store.get(budget.id).budget.reserved_usd, Decimal("0"))
        uncertain = self.store.list_uncertain_reservations(budget.id)
        self.assertEqual(len(uncertain), 1)
        self.assertEqual(uncertain[0].status, ReservationStatus.UNCERTAIN)
        self.assertEqual(uncertain[0].provider, "openai")
        self.assertEqual(uncertain[0].model, "gpt-test")
        self.assertEqual(caught.exception.reservation_id, uncertain[0].id)

    async def test_openai_dispatch_sends_traceable_client_request_id(self) -> None:
        budget = self.store.create("Task", Decimal("10"))
        http = FakeHttp(
            [
                {"input_tokens": 100},
                {
                    "id": "resp-1",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                },
            ]
        )
        gateway = HardCapGateway(
            self.controller,
            self.estimator,
            [OpenAIResponsesAdapter("secret", http)],
        )

        await gateway.execute(
            ControlledCall(budget.id, "openai", "gpt-test", 50, {"input": "hello"})
        )

        request_id = http.requests[1][1].get("X-Client-Request-Id")
        self.assertIsInstance(request_id, str)
        self.assertTrue(request_id)

    async def test_invalid_openai_usage_is_retrieved_and_settled_automatically(self) -> None:
        budget = self.store.create("Task", Decimal("10"))
        http = FakeHttp(
            [
                {"input_tokens": 100},
                {"id": "resp-recoverable", "usage": None},
            ],
            [
                {
                    "id": "resp-recoverable",
                    "model": "gpt-test",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                }
            ],
        )
        gateway = HardCapGateway(
            self.controller,
            self.estimator,
            [OpenAIResponsesAdapter("secret", http)],
        )

        with self.assertRaisesRegex(ProviderRequestError, "verified usage was recorded"):
            await gateway.execute(
                ControlledCall(budget.id, "openai", "gpt-test", 50, {"input": "hello"})
            )

        self.assertEqual(len(self.store.list_uncertain_reservations(budget.id)), 0)
        self.assertEqual(self.store.get(budget.id).budget.reserved_usd, Decimal("0"))
        self.assertEqual(self.store.list_usage_events(budget.id)[0].event_id, "resp-recoverable")
        self.assertTrue(http.get_requests[0][0].endswith("/responses/resp-recoverable"))

    async def test_call_is_not_forwarded_when_reservation_cannot_fit(self) -> None:
        budget = self.store.create("Task", Decimal("1"))
        http = FakeHttp([{"input_tokens": 1_000_000}])
        gateway = HardCapGateway(
            self.controller,
            self.estimator,
            [OpenAIResponsesAdapter("secret", http)],
        )

        with self.assertRaises(AdmissionDeniedError):
            await gateway.execute(
                ControlledCall(
                    budget.id,
                    "openai",
                    "gpt-test",
                    1,
                    {"input": "hello"},
                    wait_timeout_seconds=0,
                )
            )

        self.assertEqual(len(http.requests), 1)
        self.assertTrue(http.requests[0][0].endswith("/responses/input_tokens"))

    async def test_unbounded_openai_tool_charges_fail_closed(self) -> None:
        budget = self.store.create("Task", Decimal("10"))
        http = FakeHttp([])
        gateway = HardCapGateway(
            self.controller,
            self.estimator,
            [OpenAIResponsesAdapter("secret", http)],
        )

        with self.assertRaises(UnsupportedMeteringError):
            await gateway.execute(
                ControlledCall(budget.id, "openai", "gpt-test", 50, {"tools": [{}]})
            )

        self.assertEqual(http.requests, [])

    async def test_openai_sse_stream_is_relayed_and_settled(self) -> None:
        budget = self.store.create("Task", Decimal("10"))
        completed = {
            "type": "response.completed",
            "response": {
                "id": "resp-stream",
                "usage": {"input_tokens": 100, "output_tokens": 20},
            },
        }
        http = FakeHttp(
            [{"input_tokens": 100}],
            streams=[
                [
                    b'data: {"type":"response.created","response":{"id":"resp-stream"}}\n',
                    b"\n",
                    f"data: {json.dumps(completed)}\n".encode(),
                    b"\n",
                ]
            ],
        )
        gateway = HardCapGateway(
            self.controller,
            self.estimator,
            [OpenAIResponsesAdapter("secret", http)],
        )
        prepared = await gateway.prepare(
            ControlledCall(budget.id, "openai", "gpt-test", 50, {"input": "hello"})
        )
        chunks: list[bytes] = []

        event = await gateway.execute_stream(prepared, chunks.append)

        self.assertEqual(event.event_id, "resp-stream")
        self.assertEqual(self.store.get(budget.id).budget.reserved_usd, Decimal("0"))
        self.assertIn(b"response.completed", b"".join(chunks))

    async def test_anthropic_bounded_web_search_is_reserved_and_charged(self) -> None:
        budget = self.store.create("Task", Decimal("10"))
        http = FakeHttp(
            [
                {"input_tokens": 100},
                {
                    "id": "msg-search",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "server_tool_use": {"web_search_requests": 2},
                    },
                },
            ]
        )
        gateway = HardCapGateway(
            self.controller,
            self.estimator,
            [AnthropicMessagesAdapter("secret", http)],
        )
        payload = {
            "messages": [{"role": "user", "content": "news"}],
            "tools": [{"type": "web_search_20260209", "name": "web_search", "max_uses": 3}],
        }

        result = await gateway.execute(
            ControlledCall(budget.id, "anthropic", "claude-test", 50, payload)
        )

        self.assertEqual(result.response.tokens.web_search_requests, 2)
        self.assertEqual(result.usage_event.cost_usd, Decimal("0.0206"))
