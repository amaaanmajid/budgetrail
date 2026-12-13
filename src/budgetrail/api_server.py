"""Localhost HTTP entry point for controlled hard-cap provider API calls."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Callable, Sequence
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from budgetrail.api_control import (
    AnthropicMessagesAdapter,
    ControlledCall,
    HardCapGateway,
    JsonHttpClient,
    OpenAIResponsesAdapter,
    ProviderRequestError,
    UnsupportedMeteringError,
    UrllibJsonHttpClient,
)
from budgetrail.budget import BudgetExceededError
from budgetrail.catalog import LivePricingCatalog
from budgetrail.cli import default_database_path
from budgetrail.controller import AdmissionController, AdmissionDeniedError, ReservationEstimator
from budgetrail.pricing import PricingRegistry
from budgetrail.storage import BudgetNotFoundError, BudgetStore, TaskStateError
from budgetrail.usage import CostResolver

MAX_REQUEST_BYTES = 32 * 1024 * 1024


class GatewayService:
    """Convert localhost HTTP requests into controlled provider calls."""

    def __init__(
        self,
        store: BudgetStore,
        pricing: PricingRegistry,
        http: JsonHttpClient | None = None,
    ) -> None:
        self.controller = AdmissionController(store, CostResolver(pricing))
        self.estimator = ReservationEstimator(pricing)
        self.http = http or UrllibJsonHttpClient()

    async def execute(
        self,
        provider: str,
        budget_id: str,
        api_key: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Run one provider-shaped request and return its original response body."""
        model = payload.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("Request body must include a model.")
        output_field = "max_output_tokens" if provider == "openai" else "max_tokens"
        maximum_output = payload.get(output_field)
        if not isinstance(maximum_output, int) or isinstance(maximum_output, bool):
            raise ValueError(f"Request body must include integer {output_field}.")
        adapter = (
            OpenAIResponsesAdapter(api_key, self.http)
            if provider == "openai"
            else AnthropicMessagesAdapter(api_key, self.http)
        )
        gateway = HardCapGateway(self.controller, self.estimator, [adapter])
        result = await gateway.execute(
            ControlledCall(
                budget_id=budget_id,
                provider=provider,
                model=model,
                max_output_tokens=maximum_output,
                payload=payload,
            )
        )
        return result.response.body

    async def execute_stream(
        self,
        provider: str,
        budget_id: str,
        api_key: str,
        payload: dict[str, Any],
        ready: Callable[[], None],
        send: Callable[[bytes], None],
    ) -> None:
        """Preflight one SSE call, then relay it while accounting final usage."""
        model = payload.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("Request body must include a model.")
        output_field = "max_output_tokens" if provider == "openai" else "max_tokens"
        maximum_output = payload.get(output_field)
        if not isinstance(maximum_output, int) or isinstance(maximum_output, bool):
            raise ValueError(f"Request body must include integer {output_field}.")
        adapter = (
            OpenAIResponsesAdapter(api_key, self.http)
            if provider == "openai"
            else AnthropicMessagesAdapter(api_key, self.http)
        )
        gateway = HardCapGateway(self.controller, self.estimator, [adapter])
        prepared = await gateway.prepare(
            ControlledCall(
                budget_id=budget_id,
                provider=provider,
                model=model,
                max_output_tokens=maximum_output,
                payload=payload,
            )
        )
        ready()
        await gateway.execute_stream(prepared, send)


class BudgetRailHTTPServer(ThreadingHTTPServer):
    """Threaded loopback server carrying one shared gateway service."""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        service: GatewayService,
    ) -> None:
        super().__init__(server_address, BudgetRailRequestHandler)
        self.service = service


class BudgetRailRequestHandler(BaseHTTPRequestHandler):
    """Provider-compatible endpoints without request or credential logging."""

    server: BudgetRailHTTPServer

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/health":
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        provider = self._provider_for_path()
        if provider is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            return
        stream_started = False
        try:
            budget_id = self._required_header("X-BudgetRail-Budget-ID")
            api_key = self._api_key(provider)
            payload = self._read_json_body()
            if payload.get("stream") is True:

                def ready() -> None:
                    nonlocal stream_started
                    self._send_stream_headers()
                    stream_started = True

                asyncio.run(
                    self.server.service.execute_stream(
                        provider,
                        budget_id,
                        api_key,
                        payload,
                        ready,
                        self._send_stream_chunk,
                    )
                )
                return
            response = asyncio.run(
                self.server.service.execute(provider, budget_id, api_key, payload)
            )
        except (ValueError, UnsupportedMeteringError) as error:
            if stream_started:
                self.close_connection = True
                return
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        except BudgetNotFoundError as error:
            if stream_started:
                self.close_connection = True
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(error)})
            return
        except (AdmissionDeniedError, BudgetExceededError, TaskStateError) as error:
            if stream_started:
                self.close_connection = True
                return
            self._send_json(HTTPStatus.PAYMENT_REQUIRED, {"error": str(error)})
            return
        except ProviderRequestError as error:
            if stream_started:
                self.close_connection = True
                return
            self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})
            return
        self._send_json(HTTPStatus.OK, response)

    def _send_stream_headers(self) -> None:
        self.send_response(HTTPStatus.OK.value)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

    def _send_stream_chunk(self, chunk: bytes) -> None:
        self.wfile.write(chunk)
        self.wfile.flush()

    def log_message(self, format: str, *args: object) -> None:
        """Disable the base server's URL/request logging."""

    def _provider_for_path(self) -> str | None:
        if self.path == "/v1/responses":
            return "openai"
        if self.path == "/v1/messages":
            return "anthropic"
        return None

    def _api_key(self, provider: str) -> str:
        if provider == "anthropic":
            return self._required_header("x-api-key")
        authorization = self._required_header("Authorization")
        prefix = "Bearer "
        if not authorization.startswith(prefix) or not authorization.removeprefix(prefix).strip():
            raise ValueError("Authorization must contain a Bearer API key.")
        return authorization.removeprefix(prefix).strip()

    def _required_header(self, name: str) -> str:
        value = self.headers.get(name)
        if value is None or not value.strip():
            raise ValueError(f"Missing required {name} header.")
        return value.strip()

    def _read_json_body(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ValueError("Content-Length is required.")
        try:
            length = int(raw_length)
        except ValueError as error:
            raise ValueError("Content-Length must be an integer.") from error
        if length <= 0 or length > MAX_REQUEST_BYTES:
            raise ValueError("Request body size is invalid or exceeds 32 MB.")
        try:
            value = json.loads(self.rfile.read(length))
        except json.JSONDecodeError as error:
            raise ValueError("Request body must be valid JSON.") from error
        if not isinstance(value, dict):
            raise ValueError("Request body must be a JSON object.")
        return value

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status.value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def build_service() -> GatewayService:
    """Build a gateway using the same local ledger and live pricing catalogue."""
    database_path = default_database_path()
    store = BudgetStore(database_path)
    store.initialize()
    catalog = LivePricingCatalog(database_path.parent / "model-prices.json")
    try:
        catalog.refresh_if_stale()
    except OSError:
        if not catalog.cache_path.exists():
            raise
    return GatewayService(store, catalog.load_registry())


def main(argv: Sequence[str] | None = None) -> int:
    """Run the controlled provider gateway on the loopback interface only."""
    parser = argparse.ArgumentParser(prog="budgetrail-gateway")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535.")
    server = BudgetRailHTTPServer(("127.0.0.1", args.port), build_service())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
