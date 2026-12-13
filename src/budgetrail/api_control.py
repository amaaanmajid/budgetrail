"""Fail-closed provider API control for exact metered hard-budget calls."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from budgetrail.controller import AdmissionController, ReservationEstimator
from budgetrail.pricing import TokenUsage
from budgetrail.reconciliation import (
    AutomaticReconciliationService,
    EvidenceOutcome,
    ReconciliationEvidence,
    ReservationReconciler,
)
from budgetrail.storage import StoredReservation, UsageEvent
from budgetrail.usage import UsageReport

ANTHROPIC_WEB_SEARCH_COST_USD = Decimal("0.01")


class ProviderRequestError(RuntimeError):
    """Sanitized provider failure that never includes prompts or credentials."""


class ProviderResponseValidationError(ProviderRequestError):
    """A response had a provider ID but lacked trustworthy usage data."""

    def __init__(self, provider_event_id: str) -> None:
        self.provider_event_id = provider_event_id
        super().__init__("Provider returned a response with invalid usage data.")


class AmbiguousDispatchError(ProviderRequestError):
    """Provider result is unknown and its reservation remains held."""

    def __init__(self, reservation_id: str, client_request_id: str) -> None:
        self.reservation_id = reservation_id
        self.client_request_id = client_request_id
        super().__init__(
            "Provider result could not be verified; reservation "
            f"{reservation_id} remains held for reconciliation."
        )


class UnsupportedMeteringError(ValueError):
    """Raised when a request contains costs the hard-cap path cannot bound safely."""


class JsonHttpClient(Protocol):
    """Minimal async JSON transport used by provider adapters."""

    async def post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """POST JSON and return a decoded JSON object."""

    async def get_json(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        """GET JSON and return a decoded JSON object."""

    def post_sse(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> AsyncIterator[bytes]:
        """POST JSON and yield raw server-sent-event lines."""


class UrllibJsonHttpClient:
    """Dependency-free HTTPS client with sanitized errors and bounded timeouts."""

    def __init__(self, timeout_seconds: float = 120.0) -> None:
        if timeout_seconds <= 0:
            raise ValueError("HTTP timeout must be greater than zero.")
        self.timeout_seconds = timeout_seconds

    async def post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self._post_json, url, headers, payload)

    async def get_json(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        return await asyncio.to_thread(self._get_json, url, headers)

    async def post_sse(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> AsyncIterator[bytes]:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = Request(url, data=body, headers=headers, method="POST")  # noqa: S310
        response = await asyncio.to_thread(self._open_stream, request)
        try:
            while True:
                line = await asyncio.to_thread(response.readline)
                if not line:
                    break
                yield line
        finally:
            response.close()

    def _post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = Request(url, data=body, headers=headers, method="POST")  # noqa: S310
        return self._send(request)

    def _get_json(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        request = Request(url, headers=headers, method="GET")  # noqa: S310
        return self._send(request)

    def _send(self, request: Request) -> dict[str, Any]:
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:  # noqa: S310
                decoded = json.loads(response.read())
        except HTTPError as error:
            request_id = error.headers.get("x-request-id") or error.headers.get("request-id")
            suffix = f" (request {request_id})" if request_id else ""
            raise ProviderRequestError(f"Provider returned HTTP {error.code}{suffix}.") from error
        except (URLError, TimeoutError) as error:
            raise ProviderRequestError("Provider request failed or timed out.") from error
        except json.JSONDecodeError as error:
            raise ProviderRequestError("Provider returned invalid JSON.") from error
        if not isinstance(decoded, dict):
            raise ProviderRequestError("Provider returned an unexpected JSON value.")
        return decoded

    def _open_stream(self, request: Request) -> Any:
        try:
            return urlopen(request, timeout=self.timeout_seconds)  # noqa: S310
        except HTTPError as error:
            request_id = error.headers.get("x-request-id") or error.headers.get("request-id")
            suffix = f" (request {request_id})" if request_id else ""
            raise ProviderRequestError(f"Provider returned HTTP {error.code}{suffix}.") from error
        except (URLError, TimeoutError) as error:
            raise ProviderRequestError("Provider request failed or timed out.") from error


@dataclass(frozen=True)
class ControlledCall:
    """One non-streaming provider call whose complete cost can be bounded."""

    budget_id: str
    provider: str
    model: str
    max_output_tokens: int
    payload: dict[str, Any] = field(repr=False)
    wait_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        if not self.budget_id.strip() or not self.provider.strip() or not self.model.strip():
            raise ValueError("Budget, provider, and model are required.")
        if self.max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be greater than zero.")
        if self.wait_timeout_seconds < 0:
            raise ValueError("Wait timeout cannot be negative.")


@dataclass(frozen=True)
class MeteredProviderResponse:
    """Privacy-safe usage plus the in-memory provider response body."""

    event_id: str
    tokens: TokenUsage
    body: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class ControlledCallResult:
    """Successful provider response and its persisted budget charge."""

    response: MeteredProviderResponse
    usage_event: UsageEvent


@dataclass(frozen=True)
class StreamObservation:
    """Safe identifiers and final usage observed while relaying one SSE stream."""

    event_id: str | None = None
    completed: MeteredProviderResponse | None = None


class ProviderStreamParser(Protocol):
    """Incrementally extract only accounting metadata from provider SSE events."""

    @property
    def event_id(self) -> str | None:
        """Return the provider event identifier once observed."""

    def feed(self, event: dict[str, Any]) -> MeteredProviderResponse | None:
        """Consume one decoded SSE event and return final metered usage when complete."""


class MeteredProviderAdapter(Protocol):
    """Provider operations needed by the hard-cap gateway."""

    provider: str

    async def count_input_tokens(self, model: str, payload: dict[str, Any]) -> int:
        """Return the provider's exact preflight input count."""

    async def complete(
        self,
        model: str,
        max_output_tokens: int,
        payload: dict[str, Any],
        client_request_id: str,
    ) -> MeteredProviderResponse:
        """Make one bounded call and return provider-reported usage."""

    async def lookup_evidence(
        self,
        reservation: StoredReservation,
    ) -> ReconciliationEvidence:
        """Return privacy-safe provider evidence for an uncertain call."""

    def maximum_additional_cost(self, payload: dict[str, Any]) -> Decimal:
        """Validate provider tools and return their bounded maximum charge."""

    def stream(
        self,
        model: str,
        max_output_tokens: int,
        payload: dict[str, Any],
        client_request_id: str,
    ) -> AsyncIterator[bytes]:
        """Dispatch a streaming provider request and yield raw SSE lines."""

    def stream_parser(self, model: str) -> ProviderStreamParser:
        """Create accounting parser state for one provider stream."""


@dataclass(frozen=True)
class PreparedCall:
    """A preflight-counted call with money already held atomically."""

    call: ControlledCall
    adapter: MeteredProviderAdapter
    reservation: StoredReservation
    client_request_id: str


class HardCapGateway:
    """Count, reserve, dispatch, and settle one supported provider API call."""

    def __init__(
        self,
        controller: AdmissionController,
        estimator: ReservationEstimator,
        adapters: list[MeteredProviderAdapter],
    ) -> None:
        self.controller = controller
        self.estimator = estimator
        self.adapters = {adapter.provider: adapter for adapter in adapters}
        self.reconciliation = AutomaticReconciliationService(
            ReservationReconciler(controller),
            {provider: adapter.lookup_evidence for provider, adapter in self.adapters.items()},
        )

    async def execute(self, call: ControlledCall) -> ControlledCallResult:
        """Execute a call only after its exact token bounds fit the task budget."""
        prepared = await self.prepare(call)
        adapter = prepared.adapter
        reservation = prepared.reservation
        client_request_id = prepared.client_request_id
        # Once dispatch begins, a timeout or malformed response may still have been
        # billed by the provider. Keep the reservation active and fail closed; a
        # later provider reconciliation can safely settle or release it.
        try:
            response = await adapter.complete(
                call.model,
                call.max_output_tokens,
                call.payload,
                client_request_id,
            )
        except asyncio.CancelledError:
            self.controller.mark_uncertain(reservation.id, "dispatch_cancelled")
            raise
        except ProviderResponseValidationError as error:
            self.controller.mark_uncertain(
                reservation.id,
                "provider_usage_invalid",
                error.provider_event_id,
            )
            result = await self.reconciliation.reconcile_reservation(reservation.id)
            if result.outcome is EvidenceOutcome.COMPLETED:
                raise ProviderRequestError(
                    "Provider response was unusable, but its verified usage was recorded."
                ) from error
            raise AmbiguousDispatchError(reservation.id, client_request_id) from error
        except Exception as error:
            self.controller.mark_uncertain(reservation.id, "provider_result_unknown")
            raise AmbiguousDispatchError(reservation.id, client_request_id) from error

        report = UsageReport(
            provider=call.provider,
            model=call.model,
            tokens=response.tokens,
        )
        event = self.controller.settle(reservation.id, response.event_id, report)
        return ControlledCallResult(response=response, usage_event=event)

    async def prepare(self, call: ControlledCall) -> PreparedCall:
        """Validate, count, and reserve a call before any billable dispatch."""
        try:
            adapter = self.adapters[call.provider.strip().lower()]
        except KeyError as error:
            raise UnsupportedMeteringError(
                f"Provider {call.provider!r} is not supported by the hard-cap path."
            ) from error
        # A previous response may have become retrievable since its timeout. Resolve
        # those held funds before deciding whether this new call can fit.
        await self.reconciliation.reconcile_budget(call.budget_id)
        additional_cost = adapter.maximum_additional_cost(call.payload)
        input_tokens = await adapter.count_input_tokens(call.model, call.payload)
        maximum_cost = self.estimator.estimate(
            call.provider,
            call.model,
            input_tokens,
            call.max_output_tokens,
            additional_cost_usd=additional_cost,
        )
        client_request_id = str(uuid4())
        reservation = await self.controller.reserve_when_available(
            call.budget_id,
            maximum_cost,
            call.wait_timeout_seconds,
            call.provider,
            call.model,
            client_request_id,
        )
        return PreparedCall(call, adapter, reservation, client_request_id)

    async def execute_stream(
        self,
        prepared: PreparedCall,
        send: Callable[[bytes], None],
    ) -> UsageEvent:
        """Relay one admitted SSE stream and settle only from its final usage event."""
        parser = prepared.adapter.stream_parser(prepared.call.model)
        data_lines: list[str] = []
        try:
            async for raw_line in prepared.adapter.stream(
                prepared.call.model,
                prepared.call.max_output_tokens,
                prepared.call.payload,
                prepared.client_request_id,
            ):
                send(raw_line)
                stripped = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if stripped.startswith("data:"):
                    data_lines.append(stripped.removeprefix("data:").lstrip())
                elif not stripped and data_lines:
                    raw_data = "\n".join(data_lines)
                    data_lines.clear()
                    if raw_data == "[DONE]":
                        continue
                    try:
                        event = json.loads(raw_data)
                    except json.JSONDecodeError as error:
                        raise ProviderRequestError(
                            "Provider stream contained invalid JSON."
                        ) from error
                    if not isinstance(event, dict):
                        raise ProviderRequestError("Provider stream contained an invalid event.")
                    parser.feed(event)
        except asyncio.CancelledError:
            self.controller.mark_uncertain(
                prepared.reservation.id,
                "stream_cancelled",
                parser.event_id,
            )
            raise
        except Exception as error:
            self.controller.mark_uncertain(
                prepared.reservation.id,
                "stream_result_unknown",
                parser.event_id,
            )
            raise AmbiguousDispatchError(
                prepared.reservation.id,
                prepared.client_request_id,
            ) from error
        completed = getattr(parser, "completed", None)
        if not isinstance(completed, MeteredProviderResponse):
            self.controller.mark_uncertain(
                prepared.reservation.id,
                "stream_ended_without_final_usage",
                parser.event_id,
            )
            raise AmbiguousDispatchError(
                prepared.reservation.id,
                prepared.client_request_id,
            )
        report = UsageReport(
            provider=prepared.call.provider,
            model=prepared.call.model,
            tokens=completed.tokens,
        )
        return self.controller.settle(prepared.reservation.id, completed.event_id, report)


class OpenAIResponsesAdapter:
    """Metered adapter for non-streaming OpenAI Responses API calls."""

    provider = "openai"
    base_url = "https://api.openai.com/v1"

    def __init__(self, api_key: str, http: JsonHttpClient | None = None) -> None:
        if not api_key.strip():
            raise ValueError("OpenAI API key cannot be empty.")
        self._api_key = api_key
        self.http = http or UrllibJsonHttpClient()

    async def count_input_tokens(self, model: str, payload: dict[str, Any]) -> int:
        body = self._prepare(model, payload, for_count=True)
        response = await self.http.post_json(
            f"{self.base_url}/responses/input_tokens",
            self._headers(),
            body,
        )
        return _positive_integer(response.get("input_tokens"), "OpenAI input token count")

    async def complete(
        self,
        model: str,
        max_output_tokens: int,
        payload: dict[str, Any],
        client_request_id: str,
    ) -> MeteredProviderResponse:
        body = self._prepare(model, payload, for_count=False)
        body["max_output_tokens"] = max_output_tokens
        response = await self.http.post_json(
            f"{self.base_url}/responses",
            self._headers(client_request_id),
            body,
        )
        event_id = _required_string(response.get("id"), "OpenAI response ID")
        try:
            tokens = _openai_tokens(response)
        except ProviderRequestError as error:
            raise ProviderResponseValidationError(event_id) from error
        return MeteredProviderResponse(
            event_id=event_id,
            tokens=tokens,
            body=response,
        )

    async def lookup_evidence(
        self,
        reservation: StoredReservation,
    ) -> ReconciliationEvidence:
        source = "openai_response_retrieve"
        if reservation.provider_event_id is None:
            return ReconciliationEvidence(
                reservation.id,
                self.provider,
                source,
                EvidenceOutcome.UNKNOWN,
            )
        try:
            response = await self.http.get_json(
                f"{self.base_url}/responses/{reservation.provider_event_id}",
                self._headers(),
            )
            event_id = _required_string(response.get("id"), "OpenAI response ID")
            tokens = _openai_tokens(response)
        except ProviderRequestError:
            return ReconciliationEvidence(
                reservation.id,
                self.provider,
                source,
                EvidenceOutcome.UNKNOWN,
            )
        model = response.get("model")
        return ReconciliationEvidence(
            reservation.id,
            self.provider,
            source,
            EvidenceOutcome.COMPLETED,
            event_id=event_id,
            model=model if isinstance(model, str) and model.strip() else reservation.model,
            tokens=tokens,
        )

    def maximum_additional_cost(self, payload: dict[str, Any]) -> Decimal:
        if payload.get("tools"):
            raise UnsupportedMeteringError(
                "OpenAI hosted tools are not hard-cap supported because one response can "
                "make an unbounded number of separately billed tool calls."
            )
        return Decimal("0")

    async def stream(
        self,
        model: str,
        max_output_tokens: int,
        payload: dict[str, Any],
        client_request_id: str,
    ) -> AsyncIterator[bytes]:
        body = self._prepare(model, payload, for_count=False)
        body["max_output_tokens"] = max_output_tokens
        body["stream"] = True
        async for line in self.http.post_sse(
            f"{self.base_url}/responses",
            self._headers(client_request_id),
            body,
        ):
            yield line

    def stream_parser(self, model: str) -> ProviderStreamParser:
        return OpenAIStreamParser(model)

    def _prepare(
        self,
        model: str,
        payload: dict[str, Any],
        *,
        for_count: bool,
    ) -> dict[str, Any]:
        body = dict(payload)
        body["model"] = model
        body.pop("stream", None)
        body.pop("max_output_tokens", None)
        if for_count:
            allowed = {
                "model",
                "input",
                "instructions",
                "conversation",
                "previous_response_id",
                "reasoning",
                "text",
                "tool_choice",
                "truncation",
            }
            body = {key: value for key, value in body.items() if key in allowed}
        return body

    def _headers(self, client_request_id: str | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        if client_request_id is not None:
            headers["X-Client-Request-Id"] = client_request_id
        return headers


def _openai_tokens(response: dict[str, Any]) -> TokenUsage:
    usage = _object(response.get("usage"), "OpenAI usage")
    input_details = _optional_object(usage.get("input_tokens_details"))
    output_details = _optional_object(usage.get("output_tokens_details"))
    total_input = _nonnegative_integer(usage.get("input_tokens"), "OpenAI input tokens")
    cached = _nonnegative_integer(input_details.get("cached_tokens", 0), "cached tokens")
    return TokenUsage(
        input_tokens=max(0, total_input - cached),
        output_tokens=_nonnegative_integer(usage.get("output_tokens"), "OpenAI output tokens"),
        cached_input_tokens=cached,
        reasoning_output_tokens=_nonnegative_integer(
            output_details.get("reasoning_tokens", 0), "reasoning tokens"
        ),
    )


class AnthropicMessagesAdapter:
    """Metered adapter for non-streaming Anthropic Messages API calls."""

    provider = "anthropic"
    base_url = "https://api.anthropic.com/v1"

    def __init__(
        self,
        api_key: str,
        http: JsonHttpClient | None = None,
        api_version: str = "2023-06-01",
    ) -> None:
        if not api_key.strip():
            raise ValueError("Anthropic API key cannot be empty.")
        self._api_key = api_key
        self.http = http or UrllibJsonHttpClient()
        self.api_version = api_version

    async def count_input_tokens(self, model: str, payload: dict[str, Any]) -> int:
        body = self._prepare(model, payload, for_count=True)
        response = await self.http.post_json(
            f"{self.base_url}/messages/count_tokens",
            self._headers(),
            body,
        )
        return _positive_integer(response.get("input_tokens"), "Anthropic input token count")

    async def complete(
        self,
        model: str,
        max_output_tokens: int,
        payload: dict[str, Any],
        client_request_id: str,
    ) -> MeteredProviderResponse:
        body = self._prepare(model, payload, for_count=False)
        body["max_tokens"] = max_output_tokens
        response = await self.http.post_json(
            f"{self.base_url}/messages",
            self._headers(),
            body,
        )
        tokens = _anthropic_tokens(_object(response.get("usage"), "Anthropic usage"))
        return MeteredProviderResponse(
            event_id=_required_string(response.get("id"), "Anthropic message ID"),
            tokens=tokens,
            body=response,
        )

    async def lookup_evidence(
        self,
        reservation: StoredReservation,
    ) -> ReconciliationEvidence:
        # Anthropic currently exposes message creation and token counting, but no
        # per-message retrieval endpoint that can prove a timed-out call's outcome.
        return ReconciliationEvidence(
            reservation.id,
            self.provider,
            "anthropic_message_api_unavailable",
            EvidenceOutcome.UNKNOWN,
        )

    def maximum_additional_cost(self, payload: dict[str, Any]) -> Decimal:
        maximum_searches = 0
        raw_tools = payload.get("tools")
        if raw_tools is None:
            return Decimal("0")
        if not isinstance(raw_tools, list):
            raise UnsupportedMeteringError("Anthropic tools must be a JSON array.")
        for raw_tool in raw_tools:
            tool = _object(raw_tool, "Anthropic tool")
            tool_type = tool.get("type")
            if not isinstance(tool_type, str) or not tool_type.startswith("web_search_"):
                raise UnsupportedMeteringError(
                    "Only bounded Anthropic web_search server tools are hard-cap supported."
                )
            max_uses = tool.get("max_uses")
            if not isinstance(max_uses, int) or isinstance(max_uses, bool) or max_uses <= 0:
                raise UnsupportedMeteringError(
                    "Anthropic web_search requires a positive max_uses for hard-cap enforcement."
                )
            maximum_searches += max_uses
        return Decimal(maximum_searches) * ANTHROPIC_WEB_SEARCH_COST_USD

    async def stream(
        self,
        model: str,
        max_output_tokens: int,
        payload: dict[str, Any],
        client_request_id: str,
    ) -> AsyncIterator[bytes]:
        body = self._prepare(model, payload, for_count=False)
        body["max_tokens"] = max_output_tokens
        body["stream"] = True
        async for line in self.http.post_sse(
            f"{self.base_url}/messages",
            self._headers(),
            body,
        ):
            yield line

    def stream_parser(self, model: str) -> ProviderStreamParser:
        return AnthropicStreamParser(model)

    def _prepare(
        self,
        model: str,
        payload: dict[str, Any],
        *,
        for_count: bool,
    ) -> dict[str, Any]:
        body = dict(payload)
        body["model"] = model
        body.pop("stream", None)
        body.pop("max_tokens", None)
        if for_count:
            allowed = {
                "model",
                "messages",
                "system",
                "thinking",
                "cache_control",
                "output_config",
                "tool_choice",
                "tools",
            }
            body = {key: value for key, value in body.items() if key in allowed}
        return body

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "anthropic-version": self.api_version,
            "Content-Type": "application/json",
        }


class OpenAIStreamParser:
    """Extract final OpenAI Responses usage without retaining streamed content."""

    def __init__(self, model: str) -> None:
        self.model = model
        self._event_id: str | None = None
        self.completed: MeteredProviderResponse | None = None

    @property
    def event_id(self) -> str | None:
        return self._event_id

    def feed(self, event: dict[str, Any]) -> MeteredProviderResponse | None:
        event_type = event.get("type")
        if event_type in {"response.created", "response.in_progress", "response.completed"}:
            response = _object(event.get("response"), "OpenAI streamed response")
            candidate = response.get("id")
            if isinstance(candidate, str) and candidate.strip():
                self._event_id = candidate
            if event_type == "response.completed":
                if self._event_id is None:
                    raise ProviderRequestError("OpenAI stream is missing its response ID.")
                self.completed = MeteredProviderResponse(
                    event_id=self._event_id,
                    tokens=_openai_tokens(response),
                    body={},
                )
        elif event_type in {"response.failed", "error"}:
            raise ProviderRequestError("OpenAI stream ended with a provider error.")
        return self.completed


class AnthropicStreamParser:
    """Combine Anthropic start/delta usage and ignore streamed prompt/output content."""

    def __init__(self, model: str) -> None:
        self.model = model
        self._event_id: str | None = None
        self._usage: dict[str, Any] = {}
        self.completed: MeteredProviderResponse | None = None

    @property
    def event_id(self) -> str | None:
        return self._event_id

    def feed(self, event: dict[str, Any]) -> MeteredProviderResponse | None:
        event_type = event.get("type")
        if event_type == "message_start":
            message = _object(event.get("message"), "Anthropic streamed message")
            self._event_id = _required_string(message.get("id"), "Anthropic message ID")
            self._merge_usage(_optional_object(message.get("usage")))
        elif event_type == "message_delta":
            self._merge_usage(_optional_object(event.get("usage")))
        elif event_type == "error":
            raise ProviderRequestError("Anthropic stream ended with a provider error.")
        elif event_type == "message_stop":
            if self._event_id is None:
                raise ProviderRequestError("Anthropic stream is missing its message ID.")
            self.completed = MeteredProviderResponse(
                event_id=self._event_id,
                tokens=_anthropic_tokens(self._usage),
                body={},
            )
        return self.completed

    def _merge_usage(self, usage: dict[str, Any]) -> None:
        for key, value in usage.items():
            if key == "server_tool_use" and isinstance(value, dict):
                current = _optional_object(self._usage.get(key))
                self._usage[key] = {**current, **value}
            else:
                self._usage[key] = value


def _anthropic_tokens(usage: dict[str, Any]) -> TokenUsage:
    creation = _optional_object(usage.get("cache_creation"))
    creation_total = _nonnegative_integer(
        usage.get("cache_creation_input_tokens", 0), "cache creation tokens"
    )
    cache_5m = _nonnegative_integer(
        creation.get("ephemeral_5m_input_tokens", creation_total), "5-minute cache tokens"
    )
    cache_1h = _nonnegative_integer(
        creation.get("ephemeral_1h_input_tokens", 0), "1-hour cache tokens"
    )
    server_tools = _optional_object(usage.get("server_tool_use"))
    return TokenUsage(
        input_tokens=_nonnegative_integer(usage.get("input_tokens", 0), "Anthropic input tokens"),
        output_tokens=_nonnegative_integer(
            usage.get("output_tokens", 0), "Anthropic output tokens"
        ),
        cached_input_tokens=_nonnegative_integer(
            usage.get("cache_read_input_tokens", 0), "cache read tokens"
        ),
        cache_write_input_tokens=cache_5m,
        cache_write_1h_input_tokens=cache_1h,
        web_search_requests=_nonnegative_integer(
            server_tools.get("web_search_requests", 0), "web search requests"
        ),
    )


def _object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProviderRequestError(f"Provider response is missing {label}.")
    return value


def _optional_object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _required_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProviderRequestError(f"Provider response is missing {label}.")
    return value


def _nonnegative_integer(value: object, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ProviderRequestError(f"Provider response has invalid {label}.")
    return value


def _positive_integer(value: object, label: str) -> int:
    parsed = _nonnegative_integer(value, label)
    if parsed == 0:
        raise ProviderRequestError(f"Provider response has zero {label}.")
    return parsed
