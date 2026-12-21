---
name: budget-control
description: Create and monitor a BudgetRail task budget when a user gives a specific monetary limit for coding work. Do not activate for general pricing questions without a task budget.
---

# Budget Control

When the user assigns a specific USD limit to the current coding task, call the BudgetRail
`set_budget` MCP tool before starting further implementation work. Use the exact amount and a concise
description of the requested task. Keep the returned `budget_id` for this task.

Use `estimate_task` before a large implementation phase, supplying the exact active model name.
BudgetRail derives a low-confidence range from privacy-safe repository metadata and current
public API rates; do not invent the USD range. This is planning only and does not reserve money.
Use `checkpoint_budget` at meaningful progress boundaries. If it returns `may_fit`, propose a
smaller scope and validate it with `reduce_scope`; do not change scope without user acceptance. If
it returns `does_not_fit`, stop with useful partial work or call `request_more_budget`. A request
never changes the limit and must be shown to the user as awaiting explicit approval.

When `request_more_budget` returns a pending request, show the exact requested limit to the user.
Call `approve_budget_increase` only after the user explicitly asks to approve it. The tool is marked
destructive and also opens a private localhost confirmation page; never attempt to bypass that page.

Use `get_budget_status` before starting an expensive new phase and whenever exact current ledger
values are needed.

Only set `recover_crashed_session=true` when the user confirms all other linked sessions crashed.
Warn that missing usage may make recovered totals incomplete.
Call `finish_task` when no more work should be started. If it returns `summary_final: false` or a
`finishing` task status, say that final lifecycle usage is still settling and do not label its cost as
the final total. A later `get_budget_status` returns the settled total after the coding session ends.
Report subscription figures as API-equivalent estimates. Never describe the budget as a guaranteed
hard cap unless the tool response explicitly returns `hard_cap: true`.
