# V7 implementation status

V7 is in progress and not ready. This document tracks implemented work, verified behavior, and remaining blockers against the V7 work order. It does not substitute for live Roblox Studio validation.

## Implemented in this branch

- Workflow board supports lane/status filters, bounded server-side search, and bounded offset pagination. Filtering occurs before limiting/pagination; response metadata includes offset, next offset, filtered total, and truncation status. Existing MCP/REST contracts were extended compatibly with optional parameters.
- Workflow orchestration includes templates, criteria/dependency validation, claim leases, push/pull/review actions, and targeted operator directives. Targeted delivery persists across reload and only the recipient can receive/acknowledge it; legacy broadcast/operator-chat behavior remains covered.
- Work packages use `arena-work-package/1`, bounded export/import, validation, common credential-pattern redaction, dry-run default, and reference-only dependency/artifact handling; import does not execute work.
- State restore remains dry-run by default. An applied restore now preserves any existing target to a mode-0600 `.pre-restore` rollback file, refuses to overwrite an existing rollback file, and reports its path. `bus-backup rollback` has dry-run and explicit `--apply` recovery; it keeps the current state as `.post-rollback` before consuming the rollback file. Stop the bridge before either operation. This covers local bus state only, not Studio or DataStore state.
- `arena_studio.py doctor` reports human-readable diagnostics by default; `--json` preserves machine-readable output. Local Python/storage observations are reported without mutation. Tunnel status is explicitly untested; no tunnel probing is done.
- Facility and Workflow Canvas are distinct dashboard tabs sharing the workflow bus. Facility motion is decorative only. `agent_bus` action `public_intent` requires a registered agent identity and stores explicit authored-intent metadata; the Facility only labels these messages as public intent. Timeline entries now show timestamps and the board's result preview; accessible directional pan controls use the map's scroll viewport. Operator text remains a directive.
- Entry briefs are shared in `entry_prompts.py`; participation instructions use implemented tool/action names and have rendering/delivery/acknowledgement tests.

## Verification so far

- Baseline before edits: `make test-unit` passed (119 tests); `make harness` passed (20 checks); `make docs-check` passed; `make verify` passed (4,320 locally registered assets); `make secrets` passed. Ruff was installed outside the repository under `/tmp` for lint verification.
- Current focused checks: workflow suite passed (36 tests), including filter-before-limit, search, pagination, work packages, HTTP/MCP paths, lease expiry at its deadline, and explicit public-intent authorship/identity validation. Connection diagnostic tests passed (3), including human and JSON CLI output and redaction.
- `make test-fast` passed after the latest pagination and doctor updates. It runs all component suites in fast mode, skipping two nested self-test suite runs.
- Dashboard harness passed (23 checks); docs check, Ruff plus BLE001 ratchet, Python compilation, JavaScript syntax checks, and `git diff --check` passed. Backup suite passed after rollback-copy changes (5 tests); entry-prompt suite passed (21 tests) with each brief using the dedicated public-intent action.
- These are offline/unit and dashboard-harness checks. No live Studio or real-place validation has been performed.

## Not implemented / release blockers

The following acceptance work remains incomplete or unverified: lease expiry/recovery under contention and high-volume performance; full backup restore operator review and live-operator rollback exercise (local rollback path now has automated tests); independent full security audit; complete Facility public-intent timeline and end-to-end delivery-state UI; dashboard authorization/XSS validation; polished Canvas overhaul/minimap/layout import-export; safe Studio change planning; consolidated quality reports and structured playtest sessions; gameplay-loop content and complementary kit modules; expanded skills/offline walkthrough; and complete release docs, migration/rollback procedure, and release checklist. Facility pan controls are implemented but have harness-only verification; dependency/result/review click-through is not implemented or verified. No DataStore, multiplayer, asset publishing, performance, security-proof, or real Studio behavior is claimed.

Do not bump version identifiers or represent this branch as ready for V7 until remaining acceptance criteria are implemented, applicable gates pass, and operator-run Studio checks are documented.
