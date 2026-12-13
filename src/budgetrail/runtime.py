"""Single executable entry point used by self-contained plugin releases."""

import argparse
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch the bundled executable to its MCP or lifecycle-hook role."""
    parser = argparse.ArgumentParser(prog="budgetrail-runtime")
    subparsers = parser.add_subparsers(dest="component", required=True)
    subparsers.add_parser("mcp", help="Run the local MCP server over stdio.")
    hook_parser = subparsers.add_parser("hook", help="Process one lifecycle-hook event.")
    hook_parser.add_argument("--harness", required=True, choices=("claude", "codex"))
    gateway_parser = subparsers.add_parser(
        "gateway", help="Run the localhost hard-cap API gateway."
    )
    gateway_parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)

    if args.component == "mcp":
        from budgetrail.mcp_server import main as mcp_main

        mcp_main()
        return 0

    if args.component == "gateway":
        from budgetrail.api_server import main as gateway_main

        return gateway_main(("--port", str(args.port)))

    from budgetrail.hook_cli import main as hook_main

    return hook_main(("--harness", args.harness))


if __name__ == "__main__":
    raise SystemExit(main())
