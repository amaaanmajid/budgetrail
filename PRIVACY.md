# Privacy

BudgetRail is local-first. Users do not configure a database or observability service.

## Stored locally

- task description and budget totals;
- provider, model, request, response, session, and reservation identifiers;
- timestamps, token categories, tool-use counts, costs, quota percentages, and lifecycle state;
- hashed transcript-path cursor keys and byte offsets.

## Not stored by default

- prompts or model responses;
- source code, filenames discovered by repository estimation, or command output;
- API keys, OAuth tokens, environment variables, or approval-page tokens;
- raw Claude Code or Codex transcripts.

Provider requests sent through the hard-cap gateway are forwarded in memory. Optional Phoenix
telemetry exports only budget identifiers and aggregate accounting metadata. Subscription usage is
reported as an API-equivalent estimate, not as the user's actual subscription bill.

Local records are stored under `~/.budgetrail/` unless `BUDGETRAIL_DATA_DIR` is set. Removing
that directory deletes the local BudgetRail ledger; it does not delete provider billing records
or Claude/Codex session history.
