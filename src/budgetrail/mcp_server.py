"""Local stdio MCP server for Codex and Claude integrations."""

from collections.abc import Callable
from typing import TypeVar

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from budgetrail.approval import LocalApprovalGate
from budgetrail.catalog import LivePricingCatalog
from budgetrail.cli import default_database_path
from budgetrail.mcp_tools import BudgetTools
from budgetrail.repository_estimator import LiveRepositoryTaskEstimator
from budgetrail.storage import BudgetStore

database_path = default_database_path()
tools = BudgetTools(
    BudgetStore(database_path),
    LiveRepositoryTaskEstimator(LivePricingCatalog(database_path.parent / "model-prices.json")),
)
mcp = MCPServer(
    "BudgetRail",
    instructions=(
        "Use these tools to create and monitor task-level coding budgets. "
        "Never claim a hard cap is enforced unless BudgetRail reports hard_cap=true."
    ),
)

ResultT = TypeVar("ResultT")


def _user_call(operation: Callable[[], ResultT]) -> ResultT:
    """Return safe validation details to the MCP client without internal tracebacks."""
    try:
        return operation()
    except (ValueError, LookupError, PermissionError, TimeoutError) as error:
        raise ToolError(str(error)) from None


@mcp.tool(
    annotations=ToolAnnotations(
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
        read_only_hint=False,
    )
)
def set_budget(
    task: str,
    limit_usd: str,
    hook_grant: str | None = None,
) -> dict[str, object]:
    """Create an advisory USD budget for a coding task; limit_usd is a decimal string."""
    return _user_call(lambda: tools.set_budget(task, limit_usd, hook_grant))


@mcp.tool(
    annotations=ToolAnnotations(
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
        read_only_hint=True,
    )
)
def get_budget_status(budget_id: str) -> dict[str, object]:
    """Get spent, reserved, and remaining USD for a task budget."""
    return _user_call(lambda: tools.get_budget_status(budget_id))


@mcp.tool(
    annotations=ToolAnnotations(
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
        read_only_hint=True,
    )
)
def estimate_task(
    budget_id: str,
    model: str,
) -> dict[str, object]:
    """Estimate task cost from repository metadata using the active model's public rate."""
    return _user_call(lambda: tools.estimate_task(budget_id, model))


@mcp.tool(
    annotations=ToolAnnotations(
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
        read_only_hint=True,
    )
)
def checkpoint_budget(
    budget_id: str,
    progress_percent: str,
    estimated_remaining_min_usd: str,
    estimated_remaining_max_usd: str,
) -> dict[str, object]:
    """Report progress, remaining estimates, and the safest next action."""
    return _user_call(
        lambda: tools.checkpoint_budget(
            budget_id,
            progress_percent,
            estimated_remaining_min_usd,
            estimated_remaining_max_usd,
        )
    )


@mcp.tool(
    annotations=ToolAnnotations(
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
        read_only_hint=True,
    )
)
def reduce_scope(
    budget_id: str,
    proposed_scope: str,
    estimated_cost_usd: str,
) -> dict[str, object]:
    """Check whether a proposed smaller scope fits, subject to user acceptance."""
    return _user_call(lambda: tools.reduce_scope(budget_id, proposed_scope, estimated_cost_usd))


@mcp.tool(
    annotations=ToolAnnotations(
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
        read_only_hint=False,
    )
)
def request_more_budget(
    budget_id: str,
    requested_new_limit_usd: str,
) -> dict[str, object]:
    """Prepare a budget-increase request; never changes the limit without approval."""
    return _user_call(lambda: tools.request_more_budget(budget_id, requested_new_limit_usd))


@mcp.tool(
    annotations=ToolAnnotations(
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
        read_only_hint=False,
    )
)
def approve_budget_increase(
    request_id: str,
    approved_new_limit_usd: str,
) -> dict[str, object]:
    """Approve and apply the exact pending limit; this changes the user's spending cap."""

    def approve() -> dict[str, object]:
        if not LocalApprovalGate.from_environment().confirm_budget_increase(
            request_id,
            approved_new_limit_usd,
        ):
            raise PermissionError("The user rejected the budget increase.")
        return tools.approve_budget_increase(request_id, approved_new_limit_usd)

    return _user_call(approve)


@mcp.tool(
    annotations=ToolAnnotations(
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
        read_only_hint=False,
    )
)
def finish_task(
    budget_id: str,
    outcome: str,
    hook_grant: str | None = None,
    recover_crashed_session: bool = False,
) -> dict[str, object]:
    """Finish a task. Use recover_crashed_session only for a user-confirmed crashed session."""
    return _user_call(
        lambda: tools.finish_task(budget_id, outcome, hook_grant, recover_crashed_session)
    )


def main() -> None:
    """Run the MCP server over stdio for a local IDE host."""
    mcp.run()


if __name__ == "__main__":
    main()
