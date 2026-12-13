# BudgetRail

BudgetRail is a Python package that connects to Codex, Claude Code, and other compatible coding
agents through MCP. A user states a task and budget, such as **"complete this within $10"**, and the
tool tracks usage, reports remaining budget, and—when API traffic is controlled—prevents
overspending.

## Intended Experience

The user installs the BudgetRail plugin from the coding agent's plugin interface. The release
contains its own runtime, so the user does not install Python, run `pip`, or configure a database.
Then, inside the IDE:

```text
Complete this task within a $10 budget.
```

BudgetRail should require no manual database, Phoenix, or infrastructure configuration.

## Development

BudgetRail requires Python 3.11 or newer. Install the current source in editable mode:

```bash
python -m pip install -e '.[dev]'
budgetrail status
pytest
```

Current development commands:

```bash
budgetrail create --task "Implement login" --limit 10
budgetrail status <budget-id>
budgetrail spend <budget-id> --amount 0.25
```

The installed package also exposes a local stdio MCP server:

```bash
budgetrail-mcp
```

Its tools are `set_budget`, `get_budget_status`, `estimate_task`, `checkpoint_budget`,
`reduce_scope`, `request_more_budget`, `approve_budget_increase`, and `finish_task`. Estimates do
not reserve money. A budget increase is applied only after an exact pending request is confirmed on
a loopback-only browser page; an MCP call by itself cannot raise the cap.

`estimate_task` automatically counts repository files, source bytes, and test files without opening
source contents. It combines those aggregates with task complexity and the active model's current
public API rate to produce a conservative, explicitly low-confidence cost range.

Optional Phoenix telemetry can be installed with:

```bash
pip install 'budgetrail[phoenix]'
```

Only budget IDs, lifecycle state, token counts, model/provider names, and costs are exported.
Prompts, task descriptions, and source code are excluded by default.

Import local Claude Code and Codex token/quota metadata with:

```bash
budgetrail scan-sessions
budgetrail usage-history
budgetrail estimate-usage
budgetrail watch-sessions
```

The session watcher reads only usage metadata from local Claude Code and Codex JSONL files. It does
not store prompts, responses, commands, or repository content. `estimate-usage` uses the current
LiteLLM/Phoenix-compatible pricing catalogue and labels subscription figures as API-equivalent.
Lifecycle hooks scan only transcript bytes appended since the previous successful scan. Cursor keys
are hashed, so private transcript paths are not persisted in the usage history.
After each settled tool boundary, hooks automatically inject a warning when 25% or less remains and
stop guidance when 10% or less remains. In observer mode this is guidance rather than a guaranteed
block; controlled API traffic remains the hard-enforcement path.

## Plugin bundle

The `plugin/` directory packages the MCP server, privacy-limited lifecycle hooks, and budget-control
skill for Codex and Claude Code. Installing the plugin through the host's plugin interface configures
those components together. Local hooks still require the host's one-time trust review.

Build a no-Python-required archive for the current operating system and CPU with:

```bash
python -m pip install -e '.[release]'
python scripts/build_plugin.py
```

The archive is written to `dist/budgetrail-plugin-<platform>-<architecture>.zip`. Releases must
be built independently on macOS arm64/x64, Linux arm64/x64, and Windows x64 because a native bundled
runtime is platform-specific.

## Planned Capabilities

- MCP integration with Codex and Claude Code
- Per-task budgets
- Live spend and remaining-budget reporting
- Task feasibility estimates
- Automatic local persistence
- Hard API-cost enforcement where supported
- Graceful scope reduction or stopping
- Final completed/partial-work report

## Accuracy Modes

- **Enforced mode:** API traffic passes through BudgetRail; exact supported-model pricing and a hard cap are available.
- **Observer mode:** subscription usage is read from available telemetry; cost is estimated and a hard USD cap may not be possible.

The enforced API path supports provider-metered OpenAI Responses and Anthropic Messages calls in
both JSON and streaming SSE modes. Bounded Anthropic web search is supported when every search tool
has a positive `max_uses`; its maximum tool charge is reserved before dispatch and actual searches
are settled from provider usage. OpenAI hosted tools currently fail closed because the Responses API
does not expose a per-response maximum tool-call bound. Other unsupported charges also fail closed.

If a dispatched request times out or returns an unverifiable result, its reservation becomes
`uncertain` and remains locked. Budget status reports uncertain count and USD separately. An internal
reconciler settles verified completed usage, releases verified non-billed requests, and keeps unknown
results held. When an OpenAI response ID is available, the gateway automatically retrieves its
provider-reported usage immediately and again before the task's next call. Calls without a
retrievable ID remain held; Anthropic's Usage and Cost API is aggregate and delayed and therefore
cannot prove the outcome of one timed-out message. Such calls remain held rather than being guessed.
It stores only provider/model/event IDs, a generated client request ID, timestamps, token counts,
and cost evidence—not prompts, responses, or credentials.

The bundled runtime also exposes a loopback-only gateway for this controlled path. API clients send
their normal provider request to `/v1/responses` or `/v1/messages`, add an
`X-BudgetRail-Budget-ID` header, and keep using their provider credential. Prompts and credentials
are forwarded in memory and are never written to the BudgetRail database or request logs.

