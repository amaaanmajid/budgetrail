# Changelog

All notable changes to BudgetRail will be documented here.

## 0.2.2 - 2026-12-21

- Ship the Codex beta with a local marketplace in each ZIP and check installation on clean
  Linux and macOS runners. Apple Developer ID signing and notarization are pending.

- Record observed Codex/Claude usage even when its API-equivalent estimate exceeds the task limit,
  and stop recommending new work after the overrun.
- Fail closed when a completed model call cannot be priced, while clearly marking the final cost as
  incomplete.
- Recover a budget left linked by a crashed coding session when a different trusted session
  explicitly finishes the task.
- Return useful validation errors through MCP instead of generic internal-tool failures.
- Bundle a trusted CA source for first-run pricing downloads in standalone desktop builds.
- Restrict local data directories and SQLite ledgers to the current OS user.
- Use Codex's supported three-second `SessionEnd` timeout without a startup warning.

## 0.2.1 - 2026-12-16

- Package the desktop runtime as a fast-starting directory bundle so lifecycle hooks do not
  repeatedly unpack a one-file executable or exceed their timeout.
- Validate the installed plugin through the real Codex plugin flow instead of repository imports.
- Use Codex-compatible contained MCP executable paths and match the real `set_budget` tool name so
  installed sessions are linked and settled automatically.
- Keep linked tasks in `finishing` until session-end settlement completes, and prevent finished tasks
  from recommending new work.
- Detect Codex child transcripts at session end and preserve their subagent classification.

## 0.2.0 - 2026-12-13

- Added a stable privacy-safe synthetic event ID for unusual Claude transcript records that omit
  request, message, and record identifiers, preventing accidental call deduplication.
- Added secure budget-increase approval using an exact pending-request match, atomic update, MCP
  write annotations, and a loopback-only one-time human confirmation page.
- Added provider-native SSE streaming for OpenAI Responses and Anthropic Messages with immediate
  relay, final-event settlement, and fail-closed uncertain reservations after interrupted streams.
- Added bounded Anthropic web-search reservations and actual per-search settlement; unbounded hosted
  tools fail closed.
- Added Codex `PostModelRequest` settlement hooks while retaining public lifecycle-boundary fallbacks
  for Claude Code.
- Added current plugin manifests, marketplace metadata, CI/release workflows, security/privacy
  policies, dependency auditing, package validation, and standalone-runtime release checks.
- Documented that Anthropic's aggregate delayed Usage and Cost API cannot reconcile one ambiguous
  message, so those reservations remain held.

- Defined initial product requirements, architecture, development rules, and roadmap.
- Added the initial Python package, CLI entry point, and CLI tests.
- Added the core budget model with precise decimal arithmetic and overspend protection.
- Added automatic SQLite persistence for creating, loading, and safely updating budgets.
- Added CLI commands for creating, inspecting, and charging task budgets.
- Added configurable model pricing, token usage, and precise USD cost calculations.
- Added vendor-neutral usage reports that prefer provider or Phoenix costs over local calculation.
- Added an idempotent usage-event ledger that atomically charges the associated task budget.
- Added budget reservation, release, and settlement rules for pre-request enforcement.
- Added persistent reservation IDs and atomic settlement into usage events.
- Defined fail-closed hard-budget behavior and reservation-aware call queuing.
- Added an admission controller that waits for active reservations and denies unsafe calls.
- Added the initial MCP v2 stdio server and IDE-facing budget tools.
- Prevented final reports with active reservations and labeled the current build ledger-only.
- Reworked finishing into an active/finishing/finished lifecycle finalized after settlement.
- Added a real optional Phoenix OpenTelemetry adapter for privacy-safe usage and budget spans.
- Added live Claude Code/Codex session readers, quota history, pricing-catalog sync, and scanning CLI.
- Added idempotent continuous session scanning and conservative Codex quota admission.
- Added API-equivalent subscription estimates using a live LiteLLM/Phoenix-compatible catalogue.
- Changed Phoenix telemetry to send raw model/token facts for independent Phoenix costing.
- Added provider-aware reasoning and Anthropic 5-minute/1-hour cache token normalization.
- Added automatic SQLite migrations for the expanded token categories.
- Added lifecycle-hook session registration and exact session-to-budget mapping.
- Added expiring, single-use hook grants to prevent spoofed session IDs and replay.
- Connected linked Claude/Codex session calls to budget usage events and API-equivalent charges.
- Added timestamp-aware link resolution, idempotent charging, and explicit over-budget outcomes.
- Limited hook session persistence to sessions that explicitly invoke `set_budget`.
- Added an installable Codex/Claude plugin bundle containing MCP, hook, and budget-control skill
  configuration.
- Added platform-specific standalone plugin builds containing a single MCP/hook runtime, removing
  the end user's Python and PIP dependency.
- Added hook-driven usage settlement for tool, stop, subagent, and session-end lifecycle boundaries.
- Added privacy-safe incremental JSONL cursors with rotation, partial-line, concurrency, and Codex
  parser-state handling.
- Added a fail-closed OpenAI Responses and Anthropic Messages API control path using provider token
  counts, atomic reservations, provider usage settlement, and ambiguous-dispatch holds.
- Added task estimation and checkpoint MCP tools that compare cost ranges with available budget
  without reserving money.
- Added user-gated scope-reduction proposals and persistent pending budget-increase requests that
  cannot change task scope or limits automatically.
- Added reservation-aware budget health thresholds and automatic post-settlement warning/stop
  guidance for budgeted Claude Code and Codex sessions.
- Added privacy-safe local repository reconnaissance and automatic model-priced task ranges without
  reading or storing source contents.
- Added persistent uncertain reservations, client request correlation, idempotent verified-evidence
  reconciliation, and separate uncertain-money reporting in MCP budget status.
- Added automatic OpenAI response-ID retrieval that settles verified uncertain usage immediately or
  before the next task call while retaining unverifiable and Anthropic calls fail-closed.

