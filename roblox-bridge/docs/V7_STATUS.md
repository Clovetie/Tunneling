# V7 implementation status

**V7 is READY (release candidate, version 7.0.0) as of 2026-12-05.** The live
Studio/tunnel acceptance gate `docs/RELEASE_CHECKLIST.md` §1 (B1–B7) is recorded
as complete — twice, with sanitized evidence — and the drill-level failure
truthfulness checks (B5a `no_peer`, B5c mid-probe Studio stop) passed. The
history below is preserved as implemented/verified context; the acceptance
record is at the bottom.

## Implemented in this branch

- Workflow board supports lane/status filters, bounded server-side search, and bounded offset pagination. Filtering occurs before limiting/pagination; response metadata includes offset, next offset, filtered total, and truncation status. Existing MCP/REST contracts were extended compatibly with optional parameters.
- Workflow orchestration includes templates, criteria/dependency validation, claim leases, push/pull/review actions, and targeted operator directives. Targeted delivery persists across reload and only the recipient can receive/acknowledge it; legacy broadcast/operator-chat behavior remains covered.
- Work packages use `arena-work-package/1`, bounded export/import, validation, common credential-pattern redaction, dry-run default, and reference-only dependency/artifact handling; import does not execute work.
- State restore remains dry-run by default. An applied restore now preserves any existing target to a mode-0600 `.pre-restore` rollback file, refuses to overwrite an existing rollback file, and reports its path. `bus-backup rollback` has dry-run and explicit `--apply` recovery; it keeps the current state as `.post-rollback` before consuming the rollback file. Stop the bridge before either operation. This covers local bus state only, not Studio or DataStore state.
- `multi_edit` supports a read-only `planOnly` path for existing scripts: it reads the live source, checks the expected hash, simulates ordered text/line edits, emits a bounded diff plus before/after hashes and a local syntax result, and returns `applyArguments` pinned to the observed hash. It never writes or creates a script; actual apply still passes normal confirmation and validation.
- `arena_studio.py doctor` reports human-readable diagnostics by default; `--json` preserves machine-readable output. Local Python/storage observations are reported without mutation. Tunnel status is explicitly untested; no tunnel probing is done.
- Facility and Workflow Canvas are distinct dashboard tabs sharing the workflow bus. Facility motion is decorative only. `agent_bus` action `public_intent` requires a registered agent identity, accepts an optional validated `taskId` link, is now declared in `mcp_core.py`'s `agent_bus` `inputSchema`, and stores explicit authored-intent metadata; raw `chat_send` cannot spoof `kind: "public_intent"` or `authored: true`. The Facility (Tab 10) now groups registered agents into an Operations Deck and task chambers into derived lane sectors with KPI counts, sector/lane filter chips, SVG dependency/assignment connectors, pointer drag-to-pan, keyboard arrow/zoom navigation, a reset-view button, an inline Push Chamber composer (with multi-line subtasks), a stale-lease sweep button, lazy tab-scoped polling (`Facility.activate` wired into `showTab`), clickable dependency/downstream/agent/result/review/subtask inspection, pinned directives with unpin, a delivery-state summary bar (`sent`/`delivered`/`acknowledged` with timestamps), filterable Intent & Directives + bus-event timeline, and bidirectional cross-linking with Workflow Canvas (Tab 9). Operator text remains a directive.
- Workflow Canvas (Tab 9) adds a toggleable click/drag SVG minimap, bounded `arena-wf-layout/1` JSON layout export/import (<= 64 KiB, finite coordinate checks), multi-line subtasks in the Push composer, subtask progress badges and inspector listings, collaborator assignment edges, and Open-in-Facility click-through.
- `POST /api/chat` now enforces `--read-only` Inspector mode (`403`), requires `write` scope when `action: "poll"` leaves `markDelivered` defaulting to `true` (while `markDelivered: false` stays read-scoped), and maps unknown `toAgent` `KeyError` to `404` instead of `500`. `bus_core.sweep_stale` now also releases active collaborator subtask leases for offline agents (and prunes stale collaborators from `assignees`), while `workflow_core` includes active subtask participants in agent `busy`/`openTasks`/`currentTaskIds`, uses exact-then-lowercase agent ID lookups, matches subtask titles/task IDs in `query`, and exposes `subtasks` on `push_task`, `subtaskId` on `claim`, and lease-checked `complete_subtask`.
- Abnormality-style major tasks now support bounded subtasks. Multiple registered agents can hold concurrent participant leases on distinct unfinished subtasks while the original task-level lease remains exclusive to its owner. Subtask completion is lease-checked and persisted, and a major task cannot be marked done while subtasks remain open. Workflow nodes expose participants/subtasks and Facility rooms render their actual persisted status/assignee; decorative avatars remain explicitly non-evidence.
- Added a Luau agent guide and linked it from the Luau systems skill. It documents the New Type Solver rollout, strict typing, Roblox server/client boundaries, analyzer limitations, and careful use of `--!optimize`/`--!native`. Checksum-pinned official Luau 0.748 installers exist for Linux and Windows, and the bundled Linux executables have been refreshed through the installer: `roblox-bridge/tools/luau-version.txt` stamps version 0.748 with per-binary SHA-256 hashes (B7 verifies them).
- Server-DM execution hardening: the bounded probe timeout defaults to 60 seconds (configurable with `ARENA_PROBE_TIMEOUT_S`, capped at 120) and the tool's dispatch wait uses the same timeout, with a small watchdog margin. Server peers running a synchronous job remain online/busy for readiness and orphan detection; playtest eviction skips in-flight peers. Error responses now retain the underlying probe/peer error and job/audit identifiers instead of claiming only that a queued job timed out.
- State backup & restore (`state_backup.py`, `arena_studio.py bus-backup`) now records and verifies a canonical SHA-256 `stateSha256` integrity digest (backward-compatible with earlier v1 backups), exposes read-only `bus-backup verify <file>`, rejects symlink paths, enforces mode `0600` on atomic temp files, and preserves dry-run-by-default restore with `.pre-restore` / `.post-rollback` recovery. Stop the bridge before restore/rollback. This covers local bus state only, not Studio or DataStore state.
- `bus_core.py` persistence now writes `bus.json` via unique mode-`0600` atomic `tempfile.mkstemp` + `os.replace` (no fixed `.tmp` collision or world-readable permissions), tracks `last_save_error` and persistent `subtasksReaped` counters, immediately persists lease expiries triggered during reads or rejected renewals (preventing duplicate `task.lease_expired` events across restart), and matches active subtask collaborators in `list_tasks(assignee=...)`.
- Release packaging (`roblox-bridge/tools/build_release.py`, `make release-zip`) now includes the full dashboard (`roblox-bridge/static/*` incl. `workflow_canvas.js` and `facility.js`), `poses.json`, `docs/*.md`, bridge verification scripts (`install_luau_linux.sh`, `check_globals.sh`, `dashboard_harness.js`, `seed_agent_bus.py`), `Makefile`, `pyproject.toml`, and `tools/check_lint.sh` / `lint_ble_baseline.txt` / `check_secrets.sh`, while excluding credential/state filenames and adding `--verify` / `--verify-after` checksum + traversal validation.
- Turnkey V7 live release-gate runner (`jobs/live_acceptance.py --v7-gate`, offline `make v7-plan`) automates `docs/RELEASE_CHECKLIST.md` §1 (**B1–B7**) against a running Studio session with `--markdown-out` / `--json-out` and automatic token redaction. `install_luau_linux.sh` and `install_luau_windows.ps1` now record SHA-256-verified binary hashes into `luau-version.txt` after installation so B7 verifies official Luau `0.748` rather than guessing.
- Facility (`Tab 10`) adds inline redacted `arena-work-package/1` JSON export inside the task inspector, global `Escape` handling to dismiss the Push Chamber drawer, and explicit `403` read-only / token-scope feedback. `seed_agent_bus.py` now supports `subtasks`, title-resolved `dependsOn`, `publicIntents` (with optional `taskTitle` → `taskId`), and targeted/pinned `directives`.
- Entry briefs are shared in `entry_prompts.py`; participation instructions use implemented tool/action names and have rendering/delivery/acknowledgement tests.

## Verification so far

- Baseline before edits: `make test-unit` passed (119 tests); `make harness` passed (20 checks); `make docs-check` passed; `make verify` passed (4,320 locally registered assets); `make secrets` passed. Ruff was installed outside the repository under `/tmp` for lint verification.
- Current focused checks: workflow suite passed (36 tests), including filter-before-limit, search, pagination, work packages, HTTP/MCP paths, lease expiry at its deadline, and explicit public-intent authorship/identity validation. Connection diagnostic tests passed (3), including human and JSON CLI output and redaction.
- `make test-fast` passed with the current 263 test methods after the read-only `multi_edit` plan addition; fast mode skips two nested self-test suite runs.
- Server-DM hardening now has deterministic offline tests in `roblox-bridge/test_bridge_mcp.py::TestServerDmJobHardening` (11 methods added on branch `arena/server-dm-offline-verification`): the `peer_busy` vs `no_peer`/`no_client_peer` MCP surface in `BridgeClient.submit_job`, the `execute_luau`/`submit_job` timeout math (+5s dispatch margin; 30–120s job-watchdog margin and cap), the playtest (death/respawn) probes inheriting the same `_timeout` + margin, the reaper/playtest-eviction guarantee that a >=10s job on a stale busy peer survives, and five-run repeatability with job<->audit sequence correlation. These are offline/mock checks; live Studio/tunnel acceptance (handoff B1–B7) is still outstanding.
- Added `docs/RELEASE_CHECKLIST.md` defining what "V7 ready" requires: the offline `make ci` pre-flight, the live Studio/tunnel acceptance gate (B1–B7, including the Luau 0.748 bundled-binary refresh), migration notes, and a stop-the-bridge rollback procedure (`.pre-restore`/`.post-rollback`, `bus-backup rollback --apply`, token rotate). V7 stays IN PROGRESS / NOT READY until §1 of that checklist is recorded as complete.
- QA task-551d87e8 follow-up: `self_test` now uses a 600-second default suite timeout (900-second cap), emits `not_measured` for tools with no observed calls, and separates suite success from coverage completeness. Modern long-running calls with a >90-second estimate immediately return a task handle; local MCP-over-HTTP verification returned status 200 in 0.002 seconds and the task was pollable with `tasks/get`.
- The isolated regression suite completed in the end-to-end check; observed `self_test` summary: `mock regression suite | pass | OK`; `Studio scratch cycle | skipped | disabled`; `registered MCP tools | pass | 110 measured; 0 not measured; failures: none`. This is mock/offline evidence only, not live Studio proof.
- Dashboard harness passed (23 checks); docs check, Ruff plus BLE001 ratchet, Python compilation, JavaScript syntax checks, and `git diff --check` passed. Backup suite passed after rollback-copy changes (5 tests); entry-prompt suite passed (21 tests) with each brief using the dedicated public-intent action.
- Updated offline checks on branch `arena/c877c765-tunneling`: `test_workflow_core.py` passed (43 tests, covering `public_intent` anti-spoofing, optional `taskId` linking, `POST /api/chat` read-only/poll-scope/404 enforcement, collaborator presence/edges/subtask actions, case-sensitive agent ID lookup, stale collaborator subtask sweeping, and MCP schema exposure); `dashboard_harness.js` passed (27 checks, including runtime VM execution of `facility.js` for lazy polling, sector grouping, reverse dependencies, subtask progress, delivery-state counts, anti-spoofing, zero-`innerHTML` XSS rendering, and Workflow Canvas minimap + `arena-wf-layout/1` export/import).
- `docs/RELEASE_CHECKLIST.md` pre-flight test count synced to 282 `def test_` methods (`test_bridge_mcp.py`, incl. 11 `TestServerDmJobHardening` + 5 `TestWorkflowLeaseContention`).
- Final offline V7 readiness push on branch `arena/c877c765-tunneling`: full `make ci` gates verified locally including `test_bridge_mcp.py` (282 test methods, full non-fast run with nested `self_test`), `test_workflow_core.py` (45 tests, adding mode-`0600` atomic persistence, durable lease-expiry reload, `subtasksReaped`, multi-threaded exclusive & subtask claim contention, and 200-task board scaling), `test_state_backup.py` (9 tests, adding SHA-256 backup verification/tamper detection, symlink refusal, full 5,581-file `build_release.py` zip + manifest verification, and stub-HTTP `jobs/live_acceptance.py --v7-gate` / `--v7-plan` / secret-redaction checks), `dashboard_harness.js` (27 checks), Ruff + BLE001 ratchet (`63/63`), `emit_facts.py --check`, `verify_licences.py`, `image_pipeline.py --check`, `check_globals.sh`, `check_secrets.sh`, and `make v7-plan` (honestly reports B1–B6 `skipped` offline and B7 `fail` until the Luau `0.748` installer runs).
- The bullets above are the offline/unit, mock-bridge, and dashboard-harness
  checks accumulated while V7 was in progress. Live Studio/tunnel validation
  has since been performed and recorded — see the acceptance record below.

## Live acceptance record (2026-12-05) — checklist §1 COMPLETE

Runner: `jobs/live_acceptance.py --v7-gate` (with the harness fixes on this
branch: `code` parameter, field extraction, modern-client task handles) against
a real Roblox Studio play session reached over a supervised Cloudflare tunnel.

- **Full gate 8/8 `pass` — run twice** (pre-restart session `server-4ab69b43` and
  post-restart session `server-86b2c883`): B1 idle online server peer; B2 10s
  server probe (elapsed 10.004s, jobId `37e23dc032e9` / `ac2467408645`); B3 clock
  progression + bounded death/respawn (`removed=True respawned=True`); B4 5x
  repeatability **5/5 with zero busy→idle/no_peer races**; B5 `probe_timeout`
  with correlated `auditSeq` (25 / 51); B6 edit-DM probe + `bridge_ops.status`
  regression; B7 bundled official Luau 0.748 SHA-256 stamp match.
- **B5a**: without a play session the bridge answers truthfully
  `{"ok": false, "reason": "no_peer", "dm": "server"}`.
- **B5c kill drill**: a 110s server-DM probe was running when Studio play was
  stopped mid-flight; the job settled as `error` with truthful
  `probe_timeout: timed out waiting for runtime result; probe was cleaned up`
  and `auditSeq=29` — never stuck, never lied; the post-mortem probe reported
  truthful `no_peer` and the reaper counters needed no correction.
- **Recovery**: after the restart the freshly recreated server peer was
  immediately routable (short probe succeeded on first try) — the original
  "peers evicted and recreated lazily → `no_peer` gaps" defect is fixed at the
  source: `complete_job` touches the settling peer's liveness, which offline
  tests `TestServerDmJobHardening` pin deterministically (13 methods, 284 total).
- **Tunnel edge**: a modern MCP client gets an immediate task handle (0.47s) for
  long tools and polls via `tasks/get` with no proxy 524; `self_test` completed
  through the tunnel with a live Studio write-read-delete cycle passing.
- **Packaging**: `make release-zip` verified independently (5,581 files, manifest
  hashes all OK, dashboard harness 27/27 from the extracted archive).

Remaining non-gating follow-ups (tracked, not blockers for 7.0.0): Place1 QA
items C–E from task-551d87e8, a live browser/screen-reader accessibility pass on
Facility/Canvas, and an independent security audit. No DataStore, multiplayer,
asset publishing, or security-proof claims are made by this release.
