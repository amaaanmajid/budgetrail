"""Tests for model-independent localhost budget approval."""

from urllib.request import urlopen

import pytest

from budgetrail.approval import ApprovalTimeoutError, LocalApprovalGate


def test_local_approval_requires_private_browser_click() -> None:
    def approve(url: str) -> None:
        approval_url = url.replace("/?token=", "/approve?token=")
        with urlopen(approval_url, timeout=2) as response:  # noqa: S310 - loopback test
            assert response.status == 200

    assert LocalApprovalGate(timeout_seconds=2, opener=approve).confirm_budget_increase(
        "request-1",
        "15",
    )


def test_local_approval_fails_closed_on_timeout() -> None:
    gate = LocalApprovalGate(timeout_seconds=0.01, opener=lambda _url: None)

    with pytest.raises(ApprovalTimeoutError):
        gate.confirm_budget_increase("request-1", "15")


def test_local_approval_rejection_fails_closed() -> None:
    def reject(url: str) -> None:
        rejection_url = url.replace("/?token=", "/reject?token=")
        with urlopen(rejection_url, timeout=2) as response:  # noqa: S310 - loopback test
            assert response.status == 200

    assert not LocalApprovalGate(timeout_seconds=2, opener=reject).confirm_budget_increase(
        "request-1",
        "15",
    )
