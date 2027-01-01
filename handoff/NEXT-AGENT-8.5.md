# Handoff: Arena Bridge maintenance + roadmap suggestions (2026-12-27)

**From:** Arena session on branch `arena/39462892-tunneling` (HEAD `547920f`)
**For:** the next agent/engineer taking over `Clovetie/Tunneling`
**Tree:** bridge + plugin **8.5.0**, 135 tools / 16 resources / 3 templates /
16 prompts / 35 skills, **389 tests** (`roblox-bridge/test_bridge_mcp.py`)

§1 is the paste-ready handoff prompt. §2 is the research-grounded suggestion
list (features → improvements → ambitious concepts). §3 is the ecosystem
context those suggestions come from.

---

## §1. Paste-ready handoff prompt

> You are taking over maintenance of **Arena Bridge** (`Clovetie/Tunneling`):
> a zero-dependency Python MCP server + HTTP bridge that lets AI agents drive
> Roblox Studio, a Luau Studio plugin, a live dashboard, and a
> Cloudflare/ngrok tunnel supervisor. Read `AGENTS.md` (§3 golden rules),
> `CONNECT.md` (§7 plugin + token trap), and `roblox-bridge/docs/OPS.md`
> before changing anything. Work only on the session branch you were given.
>
> **Ground truth (verified 2026-12-27):** bridge/plugin v8.5.0; 135 MCP
> tools, 16 resources (incl. `ui://arena/viewport.html`,
> `ui://arena/workflow.html`), 3 templates, 16 prompts, 35 skills; 389 tests
> in `roblox-bridge/test_bridge_mcp.py` (`--fast` ≈110 s green, full ≈390 s).
> Python is **stdlib-only** — the one hard rule (optional imports need
> try/fallback). Bind is `127.0.0.1:8077`. The plugin long-polls
> `GET /api/poll` (8 s server hold, `lastPoll` refreshed every 0.5 s during
> the hold; `PEER_ONLINE_WINDOW = 20.0` in `mcp_core.py`).
>
> **Layout:** `roblox-bridge/server.py` (HTTP + MCP transport, `BridgeState`,
> `BoundedThreadingHTTPServer` 64-slot, fleet pinning, confirm-gate wiring),
> `mcp_core.py` (`BridgeClient`, `MCPDispatcher`, all tools,
> `diagnose_connection_helper`, single-flight self-test),
> `tunnel_manager.py` (probe-gated URL publication — a scraped URL is never
> shown until a public `/api/health` probe verifies the exact bridge version;
> QUIC→HTTP/2 fallback), `ArenaBridge.lua` (~5,200 lines; poll loop with
> exponential failure backoff; DockWidget), `static/dashboard.js`,
> `setup.py` (bakes `bridge.token` into the installed plugin),
> `arena_studio.py`/`ab.ps1` (CLI), `mock_studio.py` + `sandbox_up.py`
> (peerless dev), `roblox-kit/` (modules/systems/assets — never commit kit
> churn produced by test runs).
>
> **Recent fixes — do not regress (Dec 2026):**
> - `_send` swallows socket `OSError` incl. Windows 10053; `handle_error`
>   stays quiet for disconnects only, still reports real handler bugs.
> - `server_bind` skips `socket.getfqdn` (reverse-DNS stall before
>   `listen()`); handler uses numeric `server_port`, never the FQDN.
> - Self-test is single-flight: concurrent callers share one run; a
>   same-thread re-entrant call gets a suppressed stub, not a deadlock.
> - Plugin link logging is honest: `polling … waiting for the bridge to
>   answer` at startup, `bridge link OK` on first answered poll,
>   `bridge link restored` after failures; HTTP 401/403 gets a dedicated
>   token diagnostic; widget pill reads CONNECTING / ONLINE / POLL FAILING
>   from actual poll outcomes, with a red token-rejected line.
> - The bridge counts rejected plugin polls (`plugin_auth_rejections`,
>   counted **before** `_send` in `_require` so health reads never race it)
>   → `pluginAuth` in `/api/health`, `/api/state`, `list_studios`;
>   `diagnose_connection` emits a `plugin_auth_rejected` error when no peer
>   is online and rejections exist.
> - Dashboard status pill distinguishes never-polled from stale
>   (`Waiting for Studio · last seen Ns ago`) with title hints.
>
> **Operator reality (user's Windows machine, Python 3.14):** multiple
> checkouts exist on the machine (incl. a Downloads copy). Each folder has
> its own `bridge.token` — the #1 recurring failure is a plugin installed by
> folder A's `setup.py` polling folder B's bridge (401 forever, `peers: []`).
> One folder end-to-end: run `setup.py` from the folder whose bridge is
> running, restart Studio. The plugin always stays at
> `http://127.0.0.1:8077` — never the tunnel/`wss://` URL (that is for remote
> agents only; `HttpService` cannot speak `wss`). When reports say "Studio
> offline": check `/api/health` `pluginAuth` first, then
> `diagnose_connection`. `peers: []` + rejections > 0 = token mismatch, not
> a closed Studio. A remote agent saw 173 tools via the tunnel vs this
> tree's 135 — verify which folder/build actually serves the tunnel before
> debugging anything downstream of that.
>
> **Open threads:**
> - Live-Studio acceptance B1–B7 (`server-dm-jobs-diagnostic-report.md` §4)
>   still needs operator-run verification (10 s server-DM probes ×5,
>   death/respawn, failure taxonomy). Offline tests simulate; they are not
>   live proof — say so plainly.
> - Bundled Luau 0.748 binary refresh blocked by sandbox egress
>   (release-asset redirect host not allowlisted) — do not claim 0.748.
> - Jan 2027 platform deadlines for the kit: non-sequential Game IDs
>   (2027-01-14), `PlayerOwnsBundleAsync` server enforcement (2027-01-15),
>   `MarketplaceService:GetProductInfoAsync` stops populating `ProductId`
>   (2027-01-21). Audit `roblox-kit/` for reliance.
> - `GET /api/self-test` still holds one request for minutes (single-flight
>   mitigates pile-ups; an async task endpoint is the natural next step).
>
> **Verify every change (repo gates):**
> - Iterate: `cd roblox-bridge && python3 -B -m unittest <classes>`.
>   Full: `python3 -B test_bridge_mcp.py --fast` → 389 OK expected. The full
>   non-fast run has one known *environmental* failure in sandboxed CI
>   (`test_02` tool-coverage needs networked delegate suites) — confirm
>   against the clean tree (`git stash`) before blaming your change.
> - `node roblox-bridge/tools/dashboard_harness.js` (40 checks)
> - `RUFF_BIN=<ruff> bash tools/check_lint.sh` (BLE001 baseline 62 — never
>   raise it; exit 2 alone means ruff is not installed, not "clean")
> - `bash roblox-bridge/tools/check_globals.sh roblox-bridge`
> - `python3 -B tools/emit_facts.py --check` (when test/tool counts change:
>   update the claims in `README.md`, `AGENTS.md`,
>   `roblox-bridge/docs/OPS.md`, then regenerate `docs/FACTS.md`)
> - `bash tools/check_secrets.sh`; `git status --porcelain roblox-kit/`
>   must be empty.
>
> **Conventions:** comments explain WHY with dates — the codebase carries its
> incident history inline; match that. Never bump versions casually (stamps
> live in `_version.py`, `ArenaBridge.lua`, `mock_studio.py` + docs). De-slop
> UI copy rules in `AGENTS.md` §2.6. Never print or commit `bridge.token`.
> Golden rules: ground truth first (`get_studio_state`, `survey_place`),
> `luau_check` before Studio writes, persist in `dm="edit"`, honest
> `no_peer`/`peer_busy` failures — never fake success without a peer.
>
> **First moves:** 1) `diagnose_connection` + `/api/health` `pluginAuth` for
> current peer/auth state. 2) Confirm which checkout serves the tunnel
> (tools/list count + version). 3) Pick from §2 of
> `handoff/NEXT-AGENT-8.5.md`.

---

## §2. Suggestions

### Features (build next, sized to existing architecture)

- **F1. Token-fingerprint diagnostics.** Plugin sends
  `tf=<sha256(token)[:8]>` on every poll. On *rejected* polls the bridge
  compares it against fingerprints of its own accepted tokens and surfaces
  `plugin presents ⟨x⟩ ≠ bridge expects ⟨y⟩ — wrong folder's setup.py` in
  the dashboard pill + `diagnose_connection`. Diagnostic only — never an
  auth input (the fingerprint must not become a credential). Small, and it
  closes the multi-checkout trap that caused this session's incident.
- **F2. Async self-test via Tasks.** Server-directed tasks
  (`tasks/get|update|cancel`) for `self_test` / `run_studio_tests`, plus a
  REST `202 + poll` for the dashboard button, replacing the minutes-long
  held request. Builds directly on the new single-flight guard. (MCP Tasks
  is a Beta extension, polling by default.)
- **F3. ScriptDebuggerService toolset (beta).** Conditional breakpoints,
  logpoints (print without pausing or editing scripts), exception break
  mode with frame/variable dump, paused-frame eval — as MCP tools beside
  the playtest surface. Probe capability first (`playtest_caps` pattern).
  Caveats from the beta: variables inspectable when the DataModel is
  stopped; yielding threads don't resume while paused; breaks only in
  Studio, not live clients.
- **F4. `CreatePlatformContentAsync` publishing.** Upgrade
  `publish_staged_place` / kit publishing to the GA asset-creation APIs:
  unified create+version, structured errors (`Code`, `RetryAfter`), nested
  content auto-upload (EditableMesh/Image, unions), 300 uploads/min. Probe
  the "Allow Local Plugins To Create Assets" setting before assuming.
- **F5. Playtest matrix runner.** Extend `run_playtest_scenario` into a
  matrix: device profiles × orientations × join/leave stress, with
  screenshot (and video where the official server offers it) comparison per
  cell. `StudioDeviceSimulatorService`, `StudioTestService` (≤8 clients)
  and VirtualInput are already wrapped individually in this repo.
- **F6. Open Cloud memory-store tools.** Hash maps (CRUD + batchGet up to
  200/call, etag compare-and-set) alongside sorted maps/queues, mirroring
  `datastore_auditor`. Live data only, API-key scopes
  (`memory-store.hash-map:read/write`), no OAuth. Inspect/fix live session
  and matchmaking state without joining a server.
- **F7. Analytics resources.** Read-only MCP tools over the Analytics Query
  API (`universe.analytics:read`, async submit→poll): DAU/revenue/retention
  with platform/country/age breakdowns, surfaced on the workflow board as
  liveops context. Performance metrics retain 28 days; standard metrics 4
  years.
- **F8. MCP Apps + cache completeness.** Declare the existing
  `ui://arena/viewport.html` / `workflow.html` templates as tool UI
  templates (e.g. `capture_viewport`, workflow readback) so hosts prefetch
  and render them; add `ttlMs`/`cacheScope` to list results and audit
  `resultType` presence on legacy-era paths. MCP Apps is the only Stable
  extension; this repo already ships the resources.

### Improvements (polish and debt, small-to-medium)

- **I1. Post-response side-effect audit.** This session found a race class:
  state mutated *after* `_send` flushes lets clients observe stale reads.
  Grep for `_send` followed by state mutation across handlers; hoist the
  mutations before the flush where ordering matters.
- **I2. Dashboard identity card.** Header shows checkout path, bind
  port/host, bridge version, token fingerprint (F1), and tunnel origin —
  kills multi-copy confusion at a glance ("which folder am I running?").
- **I3. `setup.py --fix` / `doctor --fix`.** Scan common locations for
  sibling checkouts and `bridge.token` files, compare fingerprints against
  the running bridge, and offer the one-command reinstall. Directly
  targets the recurring incident; pairs with F1.
- **I4. Kit deadline sweep (Jan 2027).** `GetProductInfoAsync` `ProductId`
  removal (2027-01-21), `PlayerOwnsBundleAsync` server enforcement
  (2027-01-15), non-sequential Game IDs (2027-01-14). Grep `roblox-kit/`
  for reliance, fix, and add a lint/checklist entry. Bonus:
  `SerializationService:SerializeValue` replaces hand-written encoders.
- **I5. `SceneAnalysisService` probe.** Adopt official scene sweeps
  (render/memory hotspots, Luau heap, leaked instances) behind a
  capability probe next to the custom auditor; keep the software renderer
  as fallback. Probe-don't-assume, per repo rules.
- **I6. Script Sync drift surfacing.** Studio Script Sync is GA (external
  editors, bidirectional). Detect hash/mtime drift so `script_read` /
  `drift_and_sync` can warn instead of silently overwriting external edits.
- **I7. Fleet rejection badge.** The dashboard pill title names rejected
  polls; extend the same signal to the fleet/peer rows and the Ops summary
  so it is visible without hovering.

### Ambitious concepts (bigger bets, pieces mostly exist)

- **A1. Sketch-to-place approval loop.** Operator chat → editable plan
  (workflow board / `workflow_brief` markdown, mirroring Assistant Planning
  Mode) → offline Virtual Draft diff-preview against the live place →
  MRTR confirm gate → write + playtest verification. Chat injection,
  workflow board, offline viewport, snapshots, and the confirm gate all
  exist; this assembles them into one guided flow.
- **A2. Recorded-session replay CI.** Opt-in recorder for a real plugin's
  poll/job/result stream; replay fixtures against `mock_studio` in CI so
  protocol changes get offline regression proof instead of "operator-only,
  unverified". Turns the B1–B7 live-acceptance burden into reproducible
  fixtures over time.
- **A3. Place-as-code PR previews.** Export `.rbxlx` to a git branch (the
  `gh_relay` transport already moves jobs this way), and render viewport
  thumbnails + structural diffs as PR comments. Review places like code.
- **A4. Control tower.** Aggregate several bridges/machines (AgentBus +
  workflow over the relay) into one board with cross-machine task routing.
  Per-bridge fleet pinning exists; this is multi-bridge fleet.
- **A5. Headless execution lane.** Adopt the beta Game Server APIs /
  headless Studio: ephemeral Team Test/Team Create servers driven from MCP
  (Luau in, logs out, teardown) for agent-only places and CI, complementing
  plugin peers. Early-access churn expected — isolate behind capability
  probes.
- **A6. Official MCP conformance lane.** Run
  `@modelcontextprotocol/conformance` (2026-07-28 requirement set, 37
  scored server scenarios, frozen per-revision baselines) in CI and publish
  the score in the Server Card. Dual-era surface makes this meaty; another
  project found two real removed-method defects this way (modern peers must
  get method-not-found for removed methods like `ping`, legacy peers must
  still be served).

---

## §3. Ecosystem context (late 2026, why §2 looks like this)

- **Roblox official agent stack:** built-in Studio MCP server (edit during
  playtests, permission requests, plugin building, video `screen_capture`,
  `save_place`); Assistant with Planning Mode (editable markdown plans,
  explicit Build approval, checkpoints), a playtesting agent, and Skills
  (Device Simulation, Scene Analysis, Docs Search); Headless Studio Early
  Access + beta Game Server APIs (start Team Test/Team Create servers
  without the UI). Arena Bridge differentiators to protect: multi-DataModel
  fleet routing, tunnel/remote access, confirm gate, workflow board, kit.
  Tool-name collisions with the official server (e.g. `execute_luau`) are
  worth a `docs/PLUGIN_INTEROP.md` note.
- **ScriptDebuggerService (beta):** programmatic conditional breakpoints /
  logpoints, stack + variable inspection, paused-frame eval, exception
  break modes — from plugins and from Assistant's debugging Skill.
- **Asset creation GA:** `CreatePlatformContentAsync` (+ `CreateAssetAsync`
  / `CreateAssetVersionAsync` kept), nested-content publishing, structured
  errors; local plugins need the explicit asset-creation setting.
- **Open Cloud expansion:** 350+ endpoints / 20+ categories; Memory Store
  Hash Maps (batchGet 200, etag CAS); Analytics Query API (async,
  breakdowns); ServerRestartScheduled with custom JSON payloads.
- **MCP 2026-07-28 (stable):** stateless core (`_meta` per request, no
  handshake/sessions, `server/discover` MUST, `resultType` required,
  `ttlMs`/`cacheScope` on list results, SEP-2243 headers), MRTR
  (`InputRequiredResult` + `inputResponses` + signed `requestState`)
  replacing server-initiated elicitation/sampling/roots, `subscriptions/listen`
  replacing the GET stream, Tasks moved to a Beta extension
  (`tasks/get|update|cancel`, no `tasks/list`), MCP Apps the only Stable
  extension, Skills/Server Cards Beta, Roots/Sampling/Logging deprecated
  (removal eligible ≥2027-07-28). This repo already implements most of the
  2026-07-28 surface (dual-era, `.well-known` Server Card, MRTR confirm
  gate, `ui://` resources) — A6/F8 close the remaining conformance gaps.
- **Deadlines to design around:** Jan 2027 Roblox changes (see §1 open
  threads / I4); MCP deprecated features eligible for removal from
  2027-07-28.

## Sources

- Roblox Creator Updates changelog —
  https://create.roblox.com/updates
- [Beta] Studio Debugger Luau API —
  https://devforum.roblox.com/t/beta-studio-debugger-luau-api/4691312
- New Studio Testing APIs and Assistant Improvements —
  https://devforum.roblox.com/t/new-studio-testing-apis-and-assistant-improvements/4657854
- [Full Release] Luau Asset Creation APIs for Plugins, MCP, Open-Cloud —
  https://devforum.roblox.com/t/full-release-luau-asset-creation-apis-for-plugins-mcp-open-cloud/5035325
- Weekly Recap: June 15–18, 2026 (Script Sync GA, Planning Mode) —
  https://devforum.roblox.com/t/weekly-recap-june-15-june-18-2026/4691531
- Roblox Studio is Going Agentic —
  https://about.roblox.com/newsroom/2026/04/roblox-studio-going-agentic
- How to use Roblox Studio's MCP server and AI Assistant (2026) —
  https://www.aigamer.gg/guides/roblox-ai-studio-assistant-mcp
- Open Cloud memory store hash maps —
  https://create.roblox.com/docs/cloud/guides/memory-stores/hash-map
- Open Cloud Memory Stores: Hash Map Is Now Available —
  https://devforum.roblox.com/t/open-cloud-memory-stores-hash-map-is-now-available/5025268
- Analytics Query API —
  https://create.roblox.com/docs/cloud/guides/analytics
- New OpenCloud APIs for Analytics, Events, Experiments —
  https://devforum.roblox.com/t/new-opencloud-apis-for-analytics-events-experiments-and-thumbnail-personalization/4828676
- MCP 2026-07-28 changelog —
  https://modelcontextprotocol.io/specification/2026-07-28/changelog
- The 2026-07-28 MCP Specification Release Candidate —
  https://blog.modelcontextprotocol.io/posts/2026-07-28-release-candidate/
- The real map of MCP extensions (Dec 2026) —
  https://dev.to/agentiknet/the-real-map-of-mcp-extensions-4-december-2026-5agd
- SEP-2484: Require Conformance Tests for Standards Track SEPs —
  https://mcp.mintlify.app/seps/2484-conformance-tests-required-for-final-seps
- mcpx conformance-defect fixes (worked example) —
  https://github.com/dezren39/nix/pull/250
