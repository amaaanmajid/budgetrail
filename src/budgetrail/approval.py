"""Model-independent localhost confirmation for money-limit changes."""

from __future__ import annotations

import html
import os
import threading
import webbrowser
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_urlsafe
from urllib.parse import parse_qs, urlparse


class ApprovalTimeoutError(TimeoutError):
    """Raised when the user does not answer a local approval request in time."""


class LocalApprovalGate:
    """Open a loopback-only page and wait for a direct human decision."""

    def __init__(
        self,
        timeout_seconds: float = 120.0,
        opener: Callable[[str], object] = webbrowser.open,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("Approval timeout must be greater than zero.")
        self.timeout_seconds = timeout_seconds
        self.opener = opener

    @classmethod
    def from_environment(cls) -> LocalApprovalGate:
        raw_timeout = os.environ.get("BUDGETRAIL_APPROVAL_TIMEOUT_SECONDS", "120")
        try:
            timeout = float(raw_timeout)
        except ValueError as error:
            raise ValueError("BUDGETRAIL_APPROVAL_TIMEOUT_SECONDS must be numeric.") from error
        return cls(timeout)

    def confirm_budget_increase(self, request_id: str, approved_limit_usd: str) -> bool:
        """Return true only after a browser click carrying the private one-time token."""
        token = token_urlsafe(32)
        decision = _ApprovalDecision(token, request_id, approved_limit_usd)
        server = _ApprovalHTTPServer(("127.0.0.1", 0), decision)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = int(server.server_address[1])
        try:
            self.opener(f"http://127.0.0.1:{port}/?token={token}")
            if not decision.completed.wait(self.timeout_seconds):
                raise ApprovalTimeoutError("Budget increase approval timed out without a decision.")
            return decision.approved
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class _ApprovalDecision:
    def __init__(self, token: str, request_id: str, approved_limit_usd: str) -> None:
        self.token = token
        self.request_id = request_id
        self.approved_limit_usd = approved_limit_usd
        self.completed = threading.Event()
        self.approved = False
        self._lock = threading.Lock()

    def decide(self, approved: bool) -> bool:
        """Record exactly one decision even if the browser retries a request."""
        with self._lock:
            if self.completed.is_set():
                return False
            self.approved = approved
            self.completed.set()
            return True


class _ApprovalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], decision: _ApprovalDecision) -> None:
        super().__init__(address, _ApprovalRequestHandler)
        self.decision = decision


class _ApprovalRequestHandler(BaseHTTPRequestHandler):
    server: _ApprovalHTTPServer

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlparse(self.path)
        token = parse_qs(parsed.query).get("token", [""])[0]
        if token != self.server.decision.token:
            self._send(HTTPStatus.FORBIDDEN, "Invalid or expired approval link.")
            return
        if parsed.path == "/":
            request_id = html.escape(self.server.decision.request_id)
            limit = html.escape(self.server.decision.approved_limit_usd)
            body = f"""
<!doctype html><meta charset="utf-8"><title>BudgetRail approval</title>
<style>
body{{font:16px system-ui;max-width:560px;margin:60px auto;padding:24px}}
button{{font:inherit;padding:12px 20px;margin-right:12px}}
.approve{{background:#176b5b;color:white}}
</style>
<h1>Approve budget increase?</h1>
<p>Pending request <code>{request_id}</code> will set the task limit to <b>${limit}</b>.</p>
<p>This page was opened by the local BudgetRail runtime. No prompt or source code is shown.</p>
<button class="approve" onclick="location.href='/approve?token={token}'">Approve</button>
<button onclick="location.href='/reject?token={token}'">Reject</button>
"""
            self._send(HTTPStatus.OK, body)
            return
        if parsed.path in {"/approve", "/reject"}:
            accepted = self.server.decision.decide(parsed.path == "/approve")
            if not accepted:
                self._send(HTTPStatus.CONFLICT, "This approval request was already answered.")
                return
            result = "approved" if self.server.decision.approved else "rejected"
            self._send(HTTPStatus.OK, f"Budget increase {result}. You may close this tab.")
            return
        self._send(HTTPStatus.NOT_FOUND, "Not found.")

    def log_message(self, format: str, *args: object) -> None:
        """Avoid logging the one-time approval URL or token."""

    def _send(self, status: HTTPStatus, body: str) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status.value)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'",
        )
        self.end_headers()
        self.wfile.write(encoded)
