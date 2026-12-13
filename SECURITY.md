# Security

## Security boundary

BudgetRail enforces supported API budgets outside the model. Provider requests are admitted only
after an atomic maximum-cost reservation. Unknown post-dispatch outcomes remain reserved.

Budget increases require two independent checks:

1. the MCP tool is explicitly annotated as a destructive write so compatible hosts request approval;
2. the local runtime opens a loopback-only page with a random one-time token and changes the limit
   only after the user clicks Approve.

The approval server binds to `127.0.0.1`, does not log URLs, sends `Cache-Control: no-store`, and
stops after one decision or timeout.

## Data and credentials

- Provider credentials and request bodies remain in memory and are never written by the gateway.
- SQLite stores IDs, aggregate tokens, costs, lifecycle state, and hashed transcript cursor keys.
- Hooks ignore sessions until `set_budget` creates an authenticated, single-use session grant.
- Local HTTP services bind only to loopback.
- Unknown, unsupported, or unbounded charges fail closed.

## Reporting vulnerabilities

Do not include API keys, prompts, source code, database files, or session transcripts in a report.
Until a public security contact is configured, open a private GitHub security advisory in the
project repository rather than a public issue.

## Release checks

Every release must pass Ruff, strict mypy, the complete test suite, dependency auditing, package
metadata checks, standalone-runtime smoke tests, and a search confirming private fixture values were
not persisted.
