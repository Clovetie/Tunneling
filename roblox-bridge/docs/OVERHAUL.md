# Connector overhaul

This is an incremental plan, not a statement that the whole connector has been audited or polished.

## First tranche

- **Discovery:** `search_tools` searches the visible catalog without a Studio connection; `tools/list` remains the authoritative schema. Inspector visibility and mixed-action restrictions still apply.
- **Less context overhead:** `skill_references` can return a 1-based inclusive line range while preserving full reads for existing clients.
- **Performance workflow:** `roblox-performance-profiling` guides baseline collection, cautious changes, and repeat measurements. `perf_audit` is a structural estimate, not a profiler; the new offline `compare_runtime_samples` summarizes caller-collected runtime samples and refuses obvious cross-context comparisons, but does not capture or authenticate them. See [PERFORMANCE_SAMPLES.md](PERFORMANCE_SAMPLES.md).
- **Control Center / Quality Bench:** grouped keyboard-operable navigation, searchable tool catalog, responsive page layouts, current kit/tool counts, and a dedicated UI for local Luau/DataStore/PNG/WAV/localization audits plus caller-supplied runtime-sample comparison. Source/pixel/audio payloads remain excluded, scan bounds are still enforced server-side, and every offline result carries its verification limit.
- **Documentation polish:** remove stale fixed tool counts and numbered-tab references from the guide/dashboard and document these workflows.

## Connection diagnostics tranche

- Added `diagnose_connection` and `arena_studio.py doctor`: registry-only by default, with actionable status codes, version comparison and redacted errors. A connected registry entry is not a runtime probe; the later opt-in ping and local plugin check are documented separately below.
- Tested no-peer, reachability, authentication, malformed registry, version warnings, Inspector mode and mock-connected paths. Actual Studio/plugin/device checks remain separate and require permission.

## Action-safety tranche

- Corrected mixed-action classifications for bus operations, self-test, editor tabs, UI simulator sweeps and file-saving renderers. `require_fresh` is write-capable because cloned module initialization and probe code may have side effects. Read-only sub-actions remain usable.
- Enforced the same bus action checks on GET and POST REST routes; read-only self-test requests skip the live scratch cycle. Corrected write-scoped MCP authorization, Inspector visibility annotations and local confirmation control ordering.
- Added mock and HTTP tests for scope, Inspector, confirmation gates, no-file-write behavior and safe sub-actions. This is a targeted audit, not an exhaustive security review.
- Bound HTTP task and in-band confirmation identity to authenticated token IDs, including batches; isolated task operations and lists by caller. Plugin polling now requires write scope because it registers peers and claims jobs. Read-token plugin installations need a write-scoped replacement; setup normally uses the primary token. Shared tokens and auth-disabled mode still share an identity, and write-scoped operator confirmation controls remain a separate trust boundary. Regression coverage is HTTP/mock only; real plugin compatibility has not been verified.

## V7.5 preparation: Virtual Studio release workflow

- Added a bounded, read-only `virtual_studio(action="diff")` path for comparing local drafts before preflight/export/publish. It reports service and hierarchy changes, property/attribute hashes, tags, sibling order, and source hashes with duplicate-name-disambiguated paths. Nodes match by name plus same-name sibling occurrence; without authored IDs, reordering duplicate names can appear as field edits. Source text is never returned; small property/attribute values require the explicit `includeValues=true` opt-in.
- Added `clone` to fork draft content without carrying stale preflight/export receipts, and `restore` to copy a chosen baseline into a target only with explicit confirmation and matching target plus baseline content hashes. Changed content invalidates old receipts; a same-content restore is a no-op.
- Added read-only `manifest` to produce a source-free `arena-virtual-studio-manifest/1` report with a canonical JSON digest (manifest fields excluding `manifestSha256` and the MCP `ok` wrapper). Added `save_manifest` and `verify_manifest` for mode-0600 local persistence, digest/draft identity validation, and current-content freshness checks. The checksum is not a signature or attestation.
- Added `verify_export` to read back a recorded RBXLX under the draft workspace or an allowed import root and verify receipt size/SHA-256 without returning the file path. Added value-free instance inventory with service/class/name/tag filters, and a paginated, source-free script inventory (stable duplicate-name paths, source sizes and hashes). `dependency_audit` resolves simple staged `ModuleScript` requires and labels ambiguous, unresolved, non-module, external and dynamic references under script/time/source/reference budgets; results never contain script text. Also added an offline staged asset-reference audit against the kit manifest and `security_audit` with 20 bounded source-pattern checks (for example dynamic code, embedded credentials, remote handlers, network requests and unbounded loops). These are local heuristics, not a Luau parser, exploit proof, or Studio acceptance.
- The dashboard supports baseline selection, Compare drafts, Fork selected draft, explicit Restore, Build/Save/Verify manifest, and export byte verification. Dashboard restore requires a diff of the selected pair first, then pins target and baseline hashes from that report; the MCP action also requires explicit confirmation. Diff/restore operate on staged JSON only; external edits can invoke integrity repair and invalidate receipts. These features are not live DataModel diffs, engine checks, publish approval, or replacements for opening the RBXLX in Studio and private playtesting.
- Added the independent read-only `audit_luau_module_graph` tool for local source directories. It resolves bounded script-relative `require` paths, reports unresolved/ambiguous/dynamic edges and ModuleScript cycles, omits source and absolute paths, skips symlinks, and signals incomplete coverage. Limits and parser caveats are documented in [SANDBOX.md](SANDBOX.md); it is not compilation or runtime validation.
- Added `audit_luau_api_compatibility` as a separate read-only local source audit with curated migration checks for deprecated scheduler, Model pivot, ray/Region3, raycast filter enum, and selected BodyMover APIs. Findings include line/column locations and suggested replacements, never source text; bounded coverage and a narrow-ruleset disclaimer prevent it from being mistaken for a full engine API database or compatibility guarantee.
- Added independent `audit_wav_quality` for bounded local PCM WAV signal metrics: peak/RMS dBFS, clipping, per-channel DC offset, duration and edge silence. The tool is read-only, redacts audio bytes and absolute paths, and labels unsupported/compressed formats rather than claiming to decode them.
- Added `audit_png_assets` for a bounded, read-only local PNG container audit. It verifies chunk CRCs and zlib/scanline framing, reports image dimensions and encoding metadata, and labels dimension thresholds as review signals—not engine limits. It never returns image bytes or absolute paths and reports interlaced or animated rasters as unsupported.
- Added `audit_datastore_safety`, a bounded, read-only source audit for selected direct DataStore call patterns. It checks syntactic `pcall`/`xpcall` containment and flags `SetAsync` for concurrency review; type aliases, wrappers, session ownership and lifecycle guarantees remain outside its scope.

## Optional connection diagnostics

- Kept `diagnose_connection` registry-only by default. Explicit `probeStudio=true` sends one bounded, non-mutating ping to the selected DataModel peer; `inspectInstalledPlugin=true` checks only the locally discovered `ArenaBridge.lua` version on supported host platforms.
- The optional check reports no plugin path, source, credentials, peer ID or place name. The CLI exposes `doctor --probe-studio` and `doctor --inspect-installed-plugin`; both remain opt-in. Read-only/Inspector classifications are preserved, and probe timeouts are clamped by validation to 1–30 seconds.
- Mock tests cover no-probe defaults, success, timeout/error redaction and local plugin version parsing. A real Studio response and Windows/macOS plugin-folder discovery have not been verified in this sandbox.

## Targeted edit validation

- MCP `multi_edit` validates nonempty edits, text and line forms, numeric line bounds and `replaceAll` before confirmation, task creation or job submission. Regression tests cover malformed and supported insertion forms without Studio. This is targeted validation rather than complete schema enforcement; direct REST/plugin jobs do not pass through it.
- Clarified that syntax validation occurs after the source write and that `createIfMissing` can create a script before a later plugin-side check fails. Real Studio undo, rollback and failure behavior still require an authorized test.

## Batch-write preflight

- MCP validates every batch entry before gating, tasks, parser fallback or Studio jobs, and advertises entry fields in the schema. Empty batches and malformed entries now fail rather than risking a partial batch. Direct REST/plugin jobs bypass this preflight.
- Corrected the rollback guarantee: the plugin attempts an Edit-mode ChangeHistory recording but can execute when no recording is available. The mock models rollback and cannot prove real Studio behavior. Script writes can replace a same-named non-script, which `expectedHash` does not protect. Real rollback, collisions and parser-fallback behavior require an authorized Studio test.

## Instance-operation preflight

- MCP rejects malformed or empty instance path lists, no-op property/reparent requests, multi-target renames the plugin would ignore, and invalid clone count/offset before gating, tasks or jobs. Existing clients sending these malformed forms now receive an invalid-parameters error. Direct REST/plugin jobs bypass the MCP checks.
- Corrected descriptions that implied guaranteed atomic deletion: missing targets and property errors can produce partial success, and plugin ChangeHistory recording is not guaranteed. Inspect result details and retain backups; real Studio behavior has not been verified.

## Camera defaults and validation

- MCP camera reads now dispatch an explicit `get`, matching both the advertised default and Inspector bridge job checks. HTTP read-scope and Inspector regression tests use a mocked job result; actual camera inspection needs a Studio peer.
- MCP preflight rejects malformed focus and set inputs, including invalid coordinates and FOV, before a plugin can partially apply them. Direct REST/plugin jobs remain outside this validation. Existing clients sending malformed camera writes may receive invalid-parameters errors.

## Inspector job boundary

- Replaced the Inspector bridge job denylist with an explicit read-only allowlist plus classified mixed-action reads. `batch_write`, `scatter_props`, unknown/future jobs and other writes now fail closed before queuing; these known mutations are also included in job audit classification. Non-Inspector custom job behavior is unchanged. Custom read jobs need review and allowlisting before Inspector use.
- HTTP regression tests exercise denied and allowed jobs without Studio. `mesh_capabilities` remains allowed as an existing diagnostic and attempts temporary-object cleanup; this is not proof of zero side effects or cleanup success in Studio. A read-only stdio client does not put a separately running bridge into Inspector mode.

## Local dashboard and asset boundary

- Restricted loopback token bootstrap and anonymous loopback discovery to local Host/port and same-origin browser requests. Cross-origin, forwarded and non-local Host requests no longer receive those privileges. Explicit token authentication and normal local dashboard access remain available; this does not protect against untrusted local processes or all proxy configurations.
- Fixed image/audio asset path containment to use path components rather than string prefixes, including symlink escape rejection. HTTP regression tests use local temporary fixtures, not a deployed tunnel or browser.

## Onboarding guidance and Inspector REST parity

- Added `roblox-onboarding-progression` and a reference milestone matrix for first-session objectives, player agency, authority, recovery, measurement and test planning. Discovery and reference reads are offline; actual comprehension, devices, persistence and multi-client behavior need authorized live testing.
- Blocked snapshot saving and fleet pin/label mutations through the Inspector bridge REST and direct dispatch paths while retaining reads. This does not make privileged operational controls or the host filesystem a general-purpose read-only sandbox.

## Offline onboarding plan audit

- Added read-only `audit_onboarding_plan` for supplied milestone descriptions: bounded missing-field, duplicate, prerequisite and cycle checks with deterministic issue pagination. Duplicate IDs are excluded from cycle analysis. It does not read Studio or validate whether described behavior is real or effective.
- Unit, read-scoped HTTP and Inspector stdio tests cover the offline path; actual tutorial comprehension, device accessibility, authority and persistence still require authorized live tests.

## Offline Luau checking boundary

- `luau_check` no longer silently submits `run_luau` as a fallback when local binaries are unavailable. It reports unavailable checks instead; this is a compatibility change for clients relying on the implicit Studio parser. Tool discovery no longer changes binary execute permissions. Write-capable tools retain their separate parser fallback.
- Per-file `checksPerformed` and warnings distinguish compiler-only runs from global/unused-local analysis. `ok` is not proof of runtime behavior or checks not performed. Mocked missing-toolchain tests and scoped HTTP tests confirm no Studio job; real Studio fallback behavior for write tools remains unverified.

## Large-world guidance

- Added `roblox-world-streaming` and a reference matrix for instance availability, lifecycle cleanup, server-validated traversal and multi-client/device verification. Guidance points to Roblox Creator Docs and does not change settings or simulate streaming.
- Offline skill discovery, reference search and Inspector stdio access are tested; no actual Studio streaming, physical-device or multi-client test has been performed.

## Ready-to-use source distribution

- Added a curated ZIP builder and installation guide. The archive includes connector, plugin source, skills, kit assets, licenses, self-test dependencies and per-file SHA-256 manifest, but excludes tokens, runtime state, local configuration and unrelated place dumps. The `.sha256` file detects corruption but is not a signature.
- The Linux Luau binaries are not portable; tool discovery now skips incompatible ELF/Windows executables when looking for native tools. Windows/macOS Studio, devices and live networking remain untested. A source distribution requires Python and user-side plugin installation.

## UI de-slop and ecosystem tranche (2026-12-24)

- **Web Control Center and Agent Chat restyled flat.** Removed the animated aurora/grid page backgrounds, spinning conic logo, gradient headline text, glass blur surfaces, hover lift/glow cards, and gradient buttons/toasts. Both stylesheets now use one solid neutral palette with a single blue accent; semantic green/red/amber stays reserved for status. Entrance animations are gone; the live status pulse and facility motion remain, and the existing `prefers-reduced-motion` blocks still disable them. Every test-pinned selector, the hero image reference, and the hidden-attribute guards are unchanged; `tools/dashboard_harness.js` passes all 39 checks.
- **Copy de-slopped in shipped UI.** Hero marketing copy replaced with a plain heading, the stale "120 MCP tools" dashboard text corrected to the generated count (129, see `docs/FACTS.md`), em-dashes removed from toasts, prompts, tips, and chat strings, and emoji in agent-facing live-chat banners replaced with plain text. The two dashboard.js lines that teach the de-slop rule by example (and the `de_slop_audit` demo fixture) keep their banned tokens on purpose.
- **Plugin dashboard flattened.** `ArenaBridge.lua` dashboard section: all `UIGradient` washes removed, cards and pills are solid neutral surfaces, button hover no longer scales the button (stroke highlight only), subtitle reads "Roblox Studio plugin", and the toggle button is solid blue/green by state. Verified with `luau-compile`, the undefined-global scan, and the offline Luau checker's unused-variable assertion; no real Studio visual check was performed.
- **Slop gate.** New `tools/check_ui_slop.py` (`make deslop`, part of `make ci` and the `kit-and-docs` CI job) fails on gradient/glow CSS tokens, em-dashes, or banned filler words in the shipped web UI and plugin dashboard. A negative control (appending a conic-gradient rule) confirms it fails when slop returns.
- **`--compact` mode.** Adopted from Chrrxs/robloxstudio-mcp: `mcp_server.py --compact`, `server.py --compact`, or `BRIDGE_COMPACT=1` shortens tool-result text (long strings/lists capped, JSON unindented, omission markers included). `structuredContent` and image blocks are never altered. Covered by `test_compact_mode.py` (10 tests: dispatcher, local-ops path, env fallback, BridgeState plumbing) in `make test`.
- **Ecosystem map.** New [ECOSYSTEM.md](ECOSYSTEM.md) records the Roblox Studio MCP landscape (built-in server, archived Roblox-rust and boshyxd servers, Chrrxs fork, EL4CTEO, Justice219, WEPPY, Tufan-Blox-Bridge, gjlmotea companion) and which patterns this repo adopted, partially adopted, or deliberately skipped, with verification limits stated.


## Research tranche 2: deferral, property hints, tunnel doctor (2026-12-24)

- **`--defer-tools` (protocol-level).** `mcp_server.py --defer-tools`, `server.py --defer-tools`, or `BRIDGE_DEFER_TOOLS=1` (Chrrxs pattern): `tools/list` advertises the 24-tool core set plus whatever `search_tools` has revealed in that process; a reveal emits `notifications/tools/list_changed` on the stdio sink and to opted-in subscriptions, and the legacy-era capability now advertises `listChanged` while deferral is on. Hidden tools remain callable by name (listing is not authorization), Inspector filtering still intersects, and discovery is per-process. Covered by `test_research_upgrades.py` (19 tests with the items below) in `make test`.
- **Property-name suggestions.** `set_properties`/`mass_set_properties` results (and `clone_instance`'s new `propertyFailures` field in the plugin) are annotated in Python with `propertySuggestions` from a curated vocabulary: case fixes plus close matches, e.g. `Anchorred -> Anchored`. This is a hint layer, not engine validation; valid obscure properties are never rejected for being absent from the vocabulary.
- **Tunnel doctor + controls.** `BridgeState.tunnel_report()` now attaches a `doctor` checklist (credential, binary, named token, public health, CORS, gate posture, bind) with pass/warn/fail and `publicReady`; `/api/ops` serves the same report instead of raw manager status, so the panel, CLI, and API cannot disagree. The Operations tunnel card gains a Probe button and an Auto/HTTP/2/QUIC protocol select for start/restart, and its meta line surfaces the worst doctor finding. No token material appears in any doctor field.
- Limits: deferral reveal is per-dispatcher-process (a stdio client and the HTTP bridge keep separate revealed sets); clients that ignore `tools/list_changed` need the flag off. Property suggestions are offline vocabulary matching, verified with stub jobs, not against a live Studio class. The tunnel doctor's public-health item trusts the supervisor's existing verified-URL probe; no new network call was added.

## Research tranche 3: token economics, parity probes, visual pack (2026-12-24)

Implemented from the roadmap below (operator authorized all bundles):

- **Bundle B, token economics.** `--toolsets core,studio,build,qa,media,ops,web` (comma-separated, `BRIDGE_TOOLSETS` env too) on both servers intersects with Inspector mode and `--defer-tools`; unknown presets fail startup. `MCPDispatcher.tool_list_estimate()` reports advertised size, surfaced in `server/discover` (`toolList`), in `/api/policy` + `/api/ops` (`mcpTools`), and in the dashboard's MCP Setup cost card. The four largest descriptions were compressed without dropping action names or caveats. Full catalog measured live: 200,531 chars (~50k tokens) advertised, 130 tools.
- **Launch presets.** `--preset safe|balanced|full` (built-in MCP pattern) maps onto the existing Inspector + confirmation gate: safe = read-only + gate `all`, balanced = token + gate `destructive`, full = gate off. Explicit `--read-only`/`--require-confirm` flags win. Documented in the dashboard policy panel.
- **Bundle C, parity.** New `save_place` tool (the surface is now 130 tools): probe-first plugin handler that only calls a save API when the Studio build exposes one, else returns `save_place_unsupported` with what was probed; confirm-gated; mock-verified end-to-end. Tunnel doctor gained a `urlStability` check (quick-tunnel URLs rotate on restart; named tunnels keep a stable hostname). Open Cloud write actions (`publish_place`, `datastore_set`, `messaging_publish`) now return `outcome: "unknown"` with `retryAfterSeconds` on timeout/5xx instead of a bare error (Chrrxs `create_outcome_unknown` pattern); confirmed rejections still raise.
- **Bundle A, visual pack.** Monitor pane leads with a KPI card row (peers, tools, queued, completed, failed, snapshots, tunnel state) above the hero; `font-variant-numeric: tabular-nums`; 10px type floor across dashboard/chat/plugin labels; `scroll-margin-top` under the sticky header, an explicit label + text alternative for the dungeon canvas, 36-40px coarse-pointer targets, and a `forced-colors` block in both stylesheets.
- **Inline-style budget.** `tools/check_ui_slop.py` now fails if `style=` counts in the shipped HTML exceed the tranche-3 baseline (index.html 189, chat.html 0).
- **Plugin poll backoff.** Idle polls back off exponentially (0.5s to 5s cap) with jitter; a completed job resets the cadence immediately.
- **Version single-sourcing.** `_version.py` is the one Python stamp; `server`, `mcp_core`, `tunnel_manager`, `auth_core`, `bus_core`, `confirm_gate`, `telemetry` import aliases from it. `emit_facts.py` and `arena_launcher.py` read `_version.py` first (launcher falls back to the legacy literal for older staged trees). The Luau plugin keeps its standalone literal; the agreement test still ties the surfaces.
- Deferred with intent: wholesale CSS deduplication (74 repeated selectors) and migrating `dashboard.js`'s 36 `innerHTML` sinks. Both are high-risk without a browser harness; the type floor, budget gate, and accessibility pack landed instead, and the sinks stay behind the existing escaping helpers. Monolith splits (`execute_tool`, `make_http_handler`) remain out of scope for the same reason.
- Verification: `test_research_upgrades.py` 31 tests (toolsets, presets, save_place, outcome-unknown, URL stability, single-source version); full `make test-fast`, `lint` (BLE 62/62), `luau`, `harness` (39/39), `deslop`, and `docs-check` green; live demo verified 130 advertised tools, `save_place` round-trip, and the doctor's `urlStability` item.

## v8.0.0 tranche: webhooks, motion capture, palette, protocol alignment (2026-12-24)

Researched against the Dec 2026 ecosystem (built-in MCP `video_capture`/`save_place` notes + headless Studio EA; MCP 2026-07-28 Tasks extension SEP-2663 / MRTR SEP-2322) and shipped as the 8.0.0 major release. The bridge already spoke the Tasks extension and MRTR gate (v7), so v8 invests elsewhere:

- **Outbound webhooks.** `task_created/task_claimed/task_completed/tunnel_online` events POSTed HMAC-signed to operator URLs, managed via `bridge_ops` (`webhooks`, `webhook_add/remove/test`) and `/api/webhooks` (read/write scoped; secrets never leave the state file). Delivery on one daemon thread, retries 0s/2s/8s. Covered by `TestWebhooksV8` + the security route sweep.
- **`record_playtest_frames`** (131st tool): bounded frame-sequence capture with SHA-256 manifest — the offline-render equivalent of built-in `video_capture`. Honest limits: software renders, not native pixels; no plugin video encoder exists. Dynamic long-running estimate feeds the Tasks path.
- **`save_place` notes/statuses**: optional version-history note passed through probe variants; official status vocabulary alongside the probe trail.
- **`bridge_ops` feedback**: built-in `submit_feedback` parity into operator chat.
- **Perf**: gzip + compact-separator JSON in the single `_send` choke point. Measured: dashboard assets 573KB → ~146KB gzipped; tools/list −4.8% separators, ~−85% gzipped. tools/list serialization measured ~1.5ms, so a risky payload cache was deliberately skipped.
- **Visuals**: Ctrl/Cmd+K command palette (sections + ops, fuzzy ranked, textContent-built), density + accent view preferences persisted locally; harness 40/40 with a dedicated palette check.
- **Release mechanics:** 8.0.0 across `_version.py`, Lua, mock, facility, launcher/workflow stamps, docs current-claims, CONNECT v8 note, CHANGELOG. Historical dated notes retained. `docs/FACTS.md` regenerated (131 tools).
- Deferred: `open_place`/`close_place` (no plugin API exists; headless Studio only), CSS dedup + dashboard innerHTML migration (unchanged from tranche 3 rationale), MCP Apps host-rendered UI (the Control Center is the UI).

## v8.1.0 tranche: MCP Apps views, CSS dedupe, chat DOM migration (2026-12-24)

- **MCP Apps (SEP-1865).** `capture_viewport`, `record_playtest_frames`, and `workflow_board` declare `_meta.ui.resourceUri`; two self-contained `ui://arena/*.html` views (mime `text/html;profile=mcp-app`) render images/board snapshots in Apps-capable hosts and refresh through the host's JSON-RPC bridge. The `io.modelcontextprotocol/ui` extension is advertised in `server/discover` + modern capabilities. Non-Apps clients are unaffected (metadata ignored; standard content returned). Templates contain no external references and set all dynamic text via `textContent`. Resources 14 → 16.
- **CSS exact-duplicate dedupe.** A depth-aware scan found 11 top-level rules duplicated verbatim (including the second `:root`). Removing the *earlier* copy of an exact duplicate is cascade-identical by construction (the later identical rule still wins), so those were deleted; near-duplicates with different declarations and rules inside `@media`/`@keyframes` were left untouched. Brace balance and the deslop/harness gates verify the result; no browser visual check exists in this environment, which is why only the provably-safe subset was taken.
- **innerHTML audit + chat migration.** The five highest-risk sinks (asset gallery, cloud icons, peers table, jobs table, bus tasks/agents) were audited line-by-line: every interpolation of bridge/peer data already goes through `esc()` or `actData()` JSON encoding, so no live hole was found. The direct-chat renderer (free text from any agent/operator) was migrated to DOM building with `textContent`, preserving structure/classes/styles; remaining sinks stay behind the escaping helpers.
- **Release mechanics:** 8.1.0 across all stamps (same single-source + targeted-Lua process as 8.0.0), CONNECT v8.1 note, CHANGELOG entry, FACTS regenerated (131 tools / 16 resources).

## v8.5.0 tranche: De-Slopper grows to UI structure + code (2026-12-24)

- **Ask:** stop slop in AI-generated UI and code too, with humane (human-readable, accessibility-aware) and sanity checks, not prose only.
- **UI structure (`analyze_ui_structure`):** gradient washes (2+), emoji/placeholder/default copy, WCAG contrast (<3.0 Tier 1 unreadable, <4.5 Tier 2), rainbow-saturated colors, oversized/all-caps/tiny text, tiny tap targets, icon-free button clusters, HUD density (>12 text elements per ScreenGui), absolute-position sprawl (6+ children, no layout class). Runs on inline `uiSpecs` (prefab `__t`/`v` typed values parsed defensively; plain list/dict color and UDim2 shapes also accepted) and on the live StarterGui tree. Geometry stays with `audit_ui_layout`; the shipped `hud_modern_shell` prefab audits clean and is test-guarded.
- **Code (`analyze_code_slop`):** Tier 1 placeholder markers, empty function stubs (one-liner and multi-line; calibration caught and fixed the anonymous-only `function(` regex), unyielded `while true` loops; Tier 2 debug-print clusters (4+), emoji anywhere including comments, dead branches; Tier 3 comment walls, commented-out code, overlong lines, deep nesting, repeated magic strings. Sanity block reuses `check_luau_source` and reports the backend honestly (`unavailable`, or `skipped-bulk-scan` for the bounded Studio sweep: 40 scripts, 60k chars each, ServerScriptService + StarterPlayer).
- **Knowledge/wiring:** `references/ui-and-code-slop.md`, SKILL.md section 5, checklist sections 3-4, DE_SLOP.md UI/code section, entry-prompt pre-flight rules for UI trees and Luau. 8 new research tests (81 total), lint clean at BLE 62/62. Tools stay 135; stamps 8.5.0.

## v8.4.0 tranche: the De-Slopper + knowledge resources (2026-12-24)

- **Researched from the public slop literature:** stop-slop's core rules/phrase lists/structural patterns (MIT, adapted with attribution), the ai-slop-detector 120-pattern catalogue (report pattern + exact text + fix; clusters over isolated hits; never guess authorship), slopbuster's three-tier weighting, and Kobak et al.'s excess-word findings (the Tier 1 focal-word list). Finding that shaped the design: diction is only half the tell; the other half is scaffolding (binary contrasts, false agency, participle tails, rule-of-three, sandwich rhythm).
- **Detection (`de_slop_audit`):** new `analyze_prose_slop` runs over inline texts and live Studio UI strings — Tier 1 (3 pts: sycophancy, chatbot residue, focal words), Tier 2 (2 pts: corporate verbs, inflated terms, throat-clearing, emphasis crutches, significance inflation, vague attribution/declaratives, hedge stacks, binary contrasts, participle tails), Tier 3 (1 pt: formal transitions, meta-commentary, copula avoidance, adverb clusters ≥3, rule-of-three clusters ≥3, negative listings, em-dashes). Weighted points, points-per-1,000-words, and a clean/minor/clustered verdict surface in `proseSummary`; cluster rules (≥2 hedges per sentence, ≥3 adverbs/triads) keep legitimate isolated usage minor. `sanitize_slop_text` additionally strips leading sycophancy/throat-clearing openers (`openersStripped`); the safe auto-fixes stay mechanical, prose rewrites stay the agent's job.
- **Knowledge surface:** `docs/DE_SLOP.md` plus three skill references (`prose-lexicon.md`, `structures.md`, `before-after.md`) extend the existing `de-slop-and-visual-clarity` skill; SKILL.md gains the prose workflow (audit → fix Tier 1 → rewrite Tier 2 clusters → re-audit → five-dimension self-score). The `arena_entry`/`build_entry` DE-SLOPPER section makes it the default for every shipped word. Covered by 7 new research tests (73 total). Tools stay 135; stamps 8.4.0.

## v8.3.0 tranche: closing the implementable parity rows (2026-12-24)

- **`search_asset`** — remote Creator Store search against the documented Open Cloud shape (`POST /toolbox-service/v2/assets:search`: assetType/categoryPath, user/group scope, tags/facets, price cents, sortCategory enum, paging), responses trimmed to bounded shapes. API key required (stated plainly in spec + error); the offline `search_assets` remains the no-key path.
- **`upload_image`** — URL batch (1–10) over the existing `import_image` pipeline with per-item failure isolation, stem de-duplication, URL→result map, and env-aware `publishVia` default. Confirmation-gated like `import_image`.
- **`http_get`** — docs-scoped fetch (HTTPS `create.roblox.com`/`developer.roblox.com` only) over `webtools.fetch`, with keyword excerpts or capped full text; read-only in the tool oracle by explicit case.
- All three registered in toolsets (build/media/web), named in the entry brief (test-enforced), and covered by 14 new research tests with stubbed transports (no network in gates). Matrix rows in ECOSYSTEM.md updated Partial → Have with key caveats recorded. Tools 132 → 135; stamps 8.3.0.

## v8.2.0 tranche: built-in parity audit + character_navigation (2026-12-24)

- **Parity audit against the official page.** Every tool/feature on *Connect to the Roblox Studio MCP server* (33 tools) was diffed against the 131-tool surface with evidence from code, and recorded as a have / partial / missing-official-only matrix in ECOSYSTEM.md. Headline: core scripting/exploration/playtest/save/feedback surface is at parity; the gaps are (a) official-only by construction (cloud AI generation, `list_place`, `open_place`/`close_place`, keyless Open Cloud — all need the StudioMCP process or a plugin API that does not exist), and (b) partials with named missing pieces (native mp4 video, URL-batch `upload_image`, remote `search_asset`, docs-scoped `http_get`, destination of `submit_feedback`).
- **`character_navigation` implemented** (the one genuinely missing, fully implementable official tool): plugin job drives the Client Humanoid's `MoveTo` to a position or instance path with a clamped WalkSpeed multiplier that is always restored; arrives/death/timeout receipt with distance and duration; honest `not_playing` in Edit mode. Mirrors the `virtual_input` handler + mock patterns; confirmation-gated with `simulate_input`; `studio` toolset. Tools 131 → 132.
- **Release mechanics:** 8.2.0 across all stamps, CONNECT v8.2 note, CHANGELOG entry, FACTS regenerated (132 tools).

## Post-8.1.0 fix: VS Code dual-format MCP config (2026-12-24)

- `setup.py --write-mcp` previously wrote only the Claude/Cursor-dialect `.mcp.json` (`mcpServers`). Current VS Code (Copilot harness) prefers that file, but older VS Code reads only its native `.vscode/mcp.json` (`servers`, typed entries). The writer now emits both from one source of truth (`build_mcp_json_config` / `build_vscode_mcp_config`, merged into existing files without clobbering other servers), and the stdio entry carries `--auto-install-plugin` so an editor launch bootstraps plugin + bridge itself. Both generated files are gitignored (the HTTP variant embeds the Bearer token). `docs/VS_CODE.md` is the operator walkthrough, including the honest split between "the AI inside your VS Code gets full Studio access" (stdio, same machine) and "the Arena cloud agent" (tunnel / GitHub relay / HANDS MODE, bounded by sandbox egress).

## Next candidates (research pass, 2026-12-24)

Ordered by evidence from the repo audit and the current MCP/Roblox ecosystem.
Effort: S = hours, M = a day-scale change with tests, L = multi-day refactor.

### Systematic

1. **Named toolsets + a published token budget (M).** Measured `tools/list`
   payload: 129 tools = 200,110 chars (~50k tokens by chars/4), of which
   descriptions are 47,391 chars and input schemas 123,364. `--defer-tools`
   core is 39,937 chars (~10k tokens); Inspector is 148,685. Next step is the
   GitHub-server pattern: `--toolsets` presets (core/studio/build/qa/web/
   media/ops) intersecting like Inspector filtering, an estimated
   `toolListTokens` in `server/discover`, a cost readout in the MCP Setup
   pane, and a description diet for the largest specs (`agent_bus` 7,384
   chars JSON, `workflow_board` 5,901, `virtual_studio` 5,545).
2. **Permission presets (S-M).** Roblox's built-in server now ships per-game
   Safe/Balanced/Full presets (Dec 2026). Map the same three bundles onto
   machinery that already exists here: Safe = Inspector read-only + gate
   `all`, Balanced = scoped tokens + gate `destructive`, Full = gate `off`
   with the existing loud warnings. Ship as `setup.py`/server launch presets
   and dashboard policy actions, not a new policy engine.
3. **`save_place` tool, probe-first (M).** The built-in server added
   `save_place` (Nov 2026); this bridge has no equivalent. Follow the
   `playtest_capabilities` pattern: probe whether the plugin's DataModel
   exposes a save call in this Studio build, expose the tool only behind
   that probe, and classify it like other writes. Built-in-only neighbors
   (`submit_feedback`, generation tools) stay out of scope.
4. **Unknown-outcome semantics for cloud writes (M).** Chrrxs' monetization
   tools return `create_outcome_unknown` + `retry_after` when a create times
   out, instead of inviting a duplicate retry. Apply the same contract to
   `open_cloud_action` publish/upload paths and image publishing: idempotency
   keys where the API allows, unique artifact filenames on collision (the
   profiler-capture lesson), and a structured `outcome` field on partial
   failures.
5. **Single-source Python version stamps (M).** `7.5.0` appears 75 times
   across 20 files; the agreement test catches drift but every bump is a
   20-file edit. Centralize Python modules on one `_version.py` import; keep
   the Lua plugin and docs stamped (the plugin ships standalone) and keep
   the agreement test over those surfaces.
6. **Plugin poll backoff (S).** The plugin long-polls at a fixed 0.5 s idle
   interval (8 s server wait, capped 15 s). Add idle backoff with jitter so
   an idle Studio does not spin requests, mirroring the tunnel supervisor's
   decorrelated backoff. Push transports remain gated on Studio networking
   capabilities; probe before promising.
7. **Decompose the two monoliths (L).** `execute_tool` is 1,125 lines;
   `make_http_handler` is 1,828 (with `do_GET`/`do_POST` at 615/528), and
   `test_bridge_mcp.py` is 13,236 lines. Extract per-domain dispatch tables
   and split the test file by domain behind the same `make` targets; add a
   CI coverage ratchet with a dev-only coverage tool (runtime stays
   stdlib-only). No behavior change is the acceptance bar.
8. **Tunnel doctor: URL stability item (S).** Quick tunnels rotate URLs on
   restart; the doctor should say so explicitly (flavor + named vs quick)
   next to the existing checks, so an MCP config handed to a remote agent
   does not silently point at a dead hostname.

### Visual

1. **Overview KPI top zone (S-M).** Dashboard best practice is a 5-second
   test: headline status first, detail below. The Overview pane leads with
   product copy; put four KPI cards first (peers online, queue depth,
   tunnel doctor worst item, jobs/errors) with tabular numbers, demote the
   hero copy under them. `font-variant-numeric: tabular-nums` exists in 4
   dashboard rules and 0 chat rules; apply it to every metric.
2. **Type scale tokens (M).** `dashboard.css` uses 30 distinct font sizes
   including 7 px (`.facility-history-result`) and 8-9 px facility labels.
   Collapse to a token scale (11/12.5/14/18/24), floor labels at 10 px, and
   run the same pass over `chat.css` (13 sizes) and the plugin DockWidget
   (8-9 px metric titles).
3. **Accessibility pack (S).** Contrast already passes WCAG AA on the token
   pairs measured (muted on panel 6.9:1, red 4.85:1). Remaining gaps:
   `scroll-margin-top` for focus targets under the sticky header (WCAG 2.2
   focus-not-obscured; currently 0 usages), `role="img"` + label + text
   alternative for the dungeon `canvas` (workflow cards already carry
   aria-labels), 36 px minimum targets under `pointer: coarse` (sm buttons
   are 29 px desktop / 32 px mobile; WCAG AA floor is 24 px), and a
   `forced-colors` block for Windows High Contrast.
4. **CSS consolidation, opportunistic (L).** `:root` is defined twice
   (lines 1 and 563), base rules repeat in late override layers (`button`
   at lines 52 and 899), and 13 distinct `max-width` breakpoints are in use.
   Consolidate pane-by-pane behind the harness, keeping every pinned
   selector and media string; do not attempt a big-bang rewrite.
5. **Inline-style budget + innerHTML migration (M).** 188 `style="`
   attributes in `index.html`: add a must-not-grow budget to
   `check_ui_slop.py`, then migrate panes opportunistically. `dashboard.js`
   still has 36 `innerHTML` sinks while `facility.js`, `chat.js`, and
   `workflow_canvas.js` are at zero; migrate the remaining dashboard sinks
   to textContent/DOM building pane-by-pane with harness coverage.
6. **Plugin DockWidget legibility (S).** Metric titles at 8 px and
   subtitles at 9 px are below comfortable Studio-panel sizes; raise to a
   10 px floor and keep the 36-40 px action heights. Compile/globals
   verified only, as before.

### Kept separate

- Live acceptance with the user's permission: representative Studio
  versions, device inputs, multi-client behavior, tunnel latency, and
  rollback. Offline and mock tests do not establish those results.
- Deliberate non-goals remain as recorded in ECOSYSTEM.md (replacing the
  built-in server, profiler capture, git place mirror) unless a future
  probe changes the evidence.

For every phase: retain MCP protocol compatibility, read-only enforcement, confirmation gates, peer routing, test coverage and clear rollback. Never edit a live place or production data without authorization.
