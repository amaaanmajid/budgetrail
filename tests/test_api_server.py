"""Integration tests for the localhost hard-cap HTTP gateway."""

import json
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from budgetrail.api_server import BudgetRailHTTPServer, GatewayService
from budgetrail.pricing import ModelPricing, PricingRegistry
from budgetrail.storage import BudgetStore


class FakeHttp:
    def __init__(
        self,
        responses: list[dict[str, Any]],
        streams: list[list[bytes]] | None = None,
    ) -> None:
        self.responses = responses
        self.streams = streams or []
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    async def post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        self.requests.append((url, headers, payload))
        return self.responses.pop(0)

    async def post_sse(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ):
        self.requests.append((url, headers, payload))
        for line in self.streams.pop(0):
            yield line


def test_local_gateway_forwards_and_settles_without_persisting_private_input(
    tmp_path: Path,
) -> None:
    database = tmp_path / "budgetrail.db"
    store = BudgetStore(database)
    store.initialize()
    budget = store.create("Task", Decimal("10"))
    pricing = PricingRegistry(
        [
            ModelPricing(
                provider="openai",
                model="gpt-test",
                input_per_million_usd=Decimal("2"),
                output_per_million_usd=Decimal("8"),
            )
        ]
    )
    http = FakeHttp(
        [
            {"input_tokens": 100, "object": "response.input_tokens"},
            {
                "id": "response-1",
                "usage": {"input_tokens": 100, "output_tokens": 20},
                "output": [{"type": "message"}],
            },
        ]
    )
    server = BudgetRailHTTPServer(("127.0.0.1", 0), GatewayService(store, pricing, http))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = int(server.server_address[1])
    private_prompt = "private-source-content-must-not-persist"
    api_key = "private-api-key-must-not-persist"
    request = Request(
        f"http://127.0.0.1:{port}/v1/responses",
        data=json.dumps(
            {
                "model": "gpt-test",
                "input": private_prompt,
                "max_output_tokens": 50,
            }
        ).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "X-BudgetRail-Budget-ID": budget.id,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=5) as response:  # noqa: S310 - loopback test server
            body = json.loads(response.read())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert body["id"] == "response-1"
    assert store.get(budget.id).budget.spent_usd == Decimal("0.00036")
    assert http.requests[1][1]["Authorization"] == f"Bearer {api_key}"
    persisted = database.read_bytes()
    assert private_prompt.encode() not in persisted
    assert api_key.encode() not in persisted


def test_local_gateway_relays_sse_and_settles_final_usage(tmp_path: Path) -> None:
    database = tmp_path / "budgetrail.db"
    store = BudgetStore(database)
    store.initialize()
    budget = store.create("Task", Decimal("10"))
    pricing = PricingRegistry([ModelPricing("openai", "gpt-test", Decimal("2"), Decimal("8"))])
    completed = json.dumps(
        {
            "type": "response.completed",
            "response": {
                "id": "response-stream",
                "usage": {"input_tokens": 100, "output_tokens": 20},
            },
        }
    )
    http = FakeHttp(
        [{"input_tokens": 100}],
        [[f"data: {completed}\n".encode(), b"\n"]],
    )
    server = BudgetRailHTTPServer(("127.0.0.1", 0), GatewayService(store, pricing, http))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = int(server.server_address[1])
    request = Request(
        f"http://127.0.0.1:{port}/v1/responses",
        data=json.dumps(
            {
                "model": "gpt-test",
                "input": "hello",
                "max_output_tokens": 50,
                "stream": True,
            }
        ).encode(),
        headers={
            "Authorization": "Bearer secret",
            "X-BudgetRail-Budget-ID": budget.id,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=5) as response:  # noqa: S310 - loopback test
            streamed = response.read()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert b"response.completed" in streamed
    assert store.get(budget.id).budget.reserved_usd == Decimal("0")
    assert store.list_usage_events(budget.id)[0].event_id == "response-stream"
