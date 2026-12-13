"""Tests for the single executable plugin-runtime dispatcher."""

from unittest.mock import patch

import pytest

from budgetrail.runtime import main


def test_runtime_requires_a_component() -> None:
    with pytest.raises(SystemExit) as error:
        main(())

    assert error.value.code == 2


def test_runtime_dispatches_mcp() -> None:
    with patch("budgetrail.mcp_server.main") as mcp_main:
        assert main(("mcp",)) == 0

    mcp_main.assert_called_once_with()


def test_runtime_dispatches_hook_harness() -> None:
    with patch("budgetrail.hook_cli.main", return_value=0) as hook_main:
        assert main(("hook", "--harness", "claude")) == 0

    hook_main.assert_called_once_with(("--harness", "claude"))


def test_runtime_dispatches_gateway_port() -> None:
    with patch("budgetrail.api_server.main", return_value=0) as gateway_main:
        assert main(("gateway", "--port", "9876")) == 0

    gateway_main.assert_called_once_with(("--port", "9876"))
