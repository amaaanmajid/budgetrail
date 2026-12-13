"""Command-line interface for BudgetRail."""

import argparse
import os
import time
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path

from budgetrail import __version__
from budgetrail.budget import BudgetExceededError, InvalidBudgetError
from budgetrail.catalog import LivePricingCatalog
from budgetrail.estimation import estimate_api_equivalent_cost
from budgetrail.history import UsageHistoryStore
from budgetrail.quota import QuotaEstimator, SubscriptionQuotaGuard
from budgetrail.scanner import SessionScanner, build_session_scanner
from budgetrail.storage import BudgetNotFoundError, BudgetStore


def default_database_path() -> Path:
    """Return the default location for BudgetRail's local database."""
    configured_directory = os.environ.get("BUDGETRAIL_DATA_DIR")
    if configured_directory:
        return Path(configured_directory).expanduser() / "budgetrail.db"
    return Path.home() / ".budgetrail" / "budgetrail.db"


def decimal_amount(value: str) -> Decimal:
    """Convert a command-line value into a valid decimal amount."""
    try:
        return Decimal(value)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError(f"{value!r} is not a valid amount.") from error


def build_parser() -> argparse.ArgumentParser:
    """Build and return the command-line argument parser."""
    parser = argparse.ArgumentParser(
        prog="budgetrail",
        description="Control budgets for AI coding agents.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command")
    status_parser = subparsers.add_parser(
        "status",
        help="Show the current budget status.",
    )
    status_parser.add_argument("budget_id", nargs="?", help="ID of the budget to display.")

    create_parser = subparsers.add_parser("create", help="Create a task budget.")
    create_parser.add_argument("--task", required=True, help="Description of the coding task.")
    create_parser.add_argument(
        "--limit",
        required=True,
        type=decimal_amount,
        help="Maximum task cost in USD.",
    )

    spend_parser = subparsers.add_parser("spend", help="Record a charge against a budget.")
    spend_parser.add_argument("budget_id", help="ID of the budget to charge.")
    spend_parser.add_argument(
        "--amount",
        required=True,
        type=decimal_amount,
        help="Charge amount in USD.",
    )
    subparsers.add_parser(
        "scan-sessions",
        help="Import privacy-safe Claude Code and Codex usage metadata.",
    )
    watch_parser = subparsers.add_parser(
        "watch-sessions",
        help="Continuously import new Claude Code and Codex usage metadata.",
    )
    watch_parser.add_argument(
        "--interval",
        type=float,
        default=5.0,
        help="Seconds between scans (default: 5).",
    )
    subparsers.add_parser(
        "usage-history",
        help="Show imported model-call and quota-snapshot counts.",
    )
    estimate_parser = subparsers.add_parser(
        "estimate-usage",
        help="Estimate API-equivalent cost and current Codex quota safety.",
    )
    estimate_parser.add_argument(
        "--stop-at",
        type=decimal_amount,
        default=Decimal("90"),
        help="Stop threshold for subscription quota percentage (default: 90).",
    )
    return parser


def main(argv: Sequence[str] | None = None, store: BudgetStore | None = None) -> int:
    """Run the BudgetRail command-line interface."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    if args.command in {
        "scan-sessions",
        "watch-sessions",
        "usage-history",
        "estimate-usage",
    }:
        history_store = UsageHistoryStore(default_database_path())
        history_store.initialize()
        scanner: SessionScanner | None = None
        if args.command in {"scan-sessions", "watch-sessions"}:
            scanner = build_session_scanner(default_database_path())
        if args.command == "scan-sessions":
            assert scanner is not None
            result = scanner.scan()
            print(f"Files scanned: {result.files}")
            print(f"New model calls: {result.new_calls}")
            print(f"New quota snapshots: {result.new_quota_snapshots}")
            print(f"New budget charges: {result.accounting.settled}")
            print(f"Linked calls blocked by budget: {result.accounting.over_budget}")
            return 0
        if args.command == "watch-sessions":
            if args.interval <= 0:
                parser.error("Watch interval must be greater than zero.")
            assert scanner is not None
            print("Watching local Claude Code and Codex sessions. Press Ctrl-C to stop.")
            try:
                while True:
                    result = scanner.scan()
                    if result.new_calls or result.new_quota_snapshots:
                        print(
                            f"Imported {result.new_calls} calls and "
                            f"{result.new_quota_snapshots} quota snapshots; "
                            f"charged {result.accounting.settled} linked calls.",
                            flush=True,
                        )
                    time.sleep(args.interval)
            except KeyboardInterrupt:
                print("Session watcher stopped.")
                return 0
        if args.command == "usage-history":
            counts = history_store.counts()
            print(f"Model calls: {counts['calls']}")
            print(f"Quota snapshots: {counts['quota_snapshots']}")
            return 0
        return _print_usage_estimate(history_store, args.stop_at)

    budget_store = store or BudgetStore(default_database_path())
    budget_store.initialize()

    if args.command == "create":
        try:
            created = budget_store.create(args.task, args.limit)
        except (InvalidBudgetError, ValueError) as error:
            parser.error(str(error))
        print(f"Budget created: {created.id}")
        _print_budget(created.task, created.budget.limit_usd, created.budget.spent_usd)
        return 0

    if args.command == "status":
        if args.budget_id is None:
            print("Provide a budget ID: budgetrail status <budget-id>")
            return 0
        try:
            stored = budget_store.get(args.budget_id)
        except BudgetNotFoundError as error:
            print(f"Error: {error}")
            return 1
        _print_budget(stored.task, stored.budget.limit_usd, stored.budget.spent_usd)
        return 0

    if args.command == "spend":
        try:
            stored = budget_store.record_spend(args.budget_id, args.amount)
        except (BudgetNotFoundError, BudgetExceededError, InvalidBudgetError) as error:
            print(f"Error: {error}")
            return 1
        print("Charge recorded.")
        _print_budget(stored.task, stored.budget.limit_usd, stored.budget.spent_usd)
        return 0

    return 1


def _print_budget(task: str, limit_usd: Decimal, spent_usd: Decimal) -> None:
    """Print a consistent human-readable budget summary."""
    remaining_usd = limit_usd - spent_usd
    print(f"Task: {task}")
    print(f"Limit: ${limit_usd:.2f}")
    print(f"Spent: ${spent_usd:.2f}")
    print(f"Remaining: ${remaining_usd:.2f}")


def _print_usage_estimate(store: UsageHistoryStore, stop_at: Decimal) -> int:
    """Print current API-equivalent cost and quota safety without private content."""
    catalog = LivePricingCatalog(Path.home() / ".budgetrail" / "model-prices.json")
    try:
        catalog.refresh_if_stale()
        pricing = catalog.load_registry()
        guard = SubscriptionQuotaGuard(stop_at_percent=stop_at)
    except (OSError, ValueError) as error:
        print(f"Error: pricing or quota configuration unavailable: {error}")
        return 1

    calls = store.list_calls()
    report = estimate_api_equivalent_cost(calls, pricing)
    for summary in report.summaries:
        print(
            f"{summary.harness} / {summary.model}: "
            f"{summary.calls} calls, ${summary.cost_usd:.4f} API-equivalent"
        )
    print(f"Total API-equivalent: ${report.total_cost_usd:.4f}")
    print(f"Unpriced internal/unknown calls: {sum(report.unpriced_calls.values())}")

    codex_calls = [call for call in calls if call.harness == "codex"]
    snapshots = store.list_snapshots("codex")
    if not codex_calls or not snapshots:
        print("Codex quota: insufficient local data")
        return 0
    latest_call = codex_calls[-1]
    estimates = QuotaEstimator(pricing).estimate(
        snapshots,
        "openai",
        latest_call.model,
        latest_call.tokens,
    )
    decision = guard.evaluate(snapshots, estimates)
    for window, projected in sorted(decision.projected_percent_by_window.items()):
        print(f"Projected {window} after a similar call: {projected:.2f}%")
    print(f"Codex quota admission: {'allow' if decision.allowed else 'stop'}")
    return 0
