# Roblox Studio MCP ecosystem

This repo is one MCP server among several. This page records what the other
servers do, which of their patterns this repo has adopted, and which it has
deliberately not adopted. Patterns were reimplemented here in stdlib-only
Python and Luau. No upstream code was copied; each project's license stays
with its authors.

Last checked: 2026-12-24.

## The landscape

| Project | Status | License | Notable patterns |
|---|---|---|---|
| Roblox Studio built-in MCP (`StudioMCP.exe`, Assistant > Manage MCP Servers) | Supported by Roblox | Proprietary, ships with Studio | Canonical tool surface: `script_read`, `multi_edit`, `search_game_tree`, `inspect_instance`, `execute_luau` with `datamodel_type` Edit/Client/Server, `screen_capture`, input simulation, cloud generation tools other servers cannot offer |
| [Roblox/studio-rust-mcp-server](https://github.com/Roblox/studio-rust-mcp-server) | Archived 2026-04-03; Roblox points users to the built-in server | MIT | One ChangeHistoryService recording per tool call, so every agent edit is one Ctrl+Z step in Studio |
| [boshyxd/robloxstudio-mcp](https://github.com/boshyxd/robloxstudio-mcp) | Archived 2026-06-06; points users to the Chrrxs fork | MIT | Read-only Inspector edition beside the full server, bulk property operations with typed value conversion |
| [Chrrxs/robloxstudio-mcp](https://github.com/Chrrxs/robloxstudio-mcp) | Active fork of boshyxd | MIT | `--compact` output mode, `--defer-tools` on-demand tool loading, live server/client eval, multiplayer playtest routing, profiler and memory captures, permission-enforced read-only |
| [EL4CTEO/rbx-studio-mcp](https://github.com/EL4CTEO/rbx-studio-mcp) | Active | MIT | Push-based bridge, editor-safe script writes with stale-revision refusal, engine-checked property names with suggestions, per-game permission groups (`allow <group>`) |
| [Justice219/roblox-studio-mcp](https://github.com/Justice219/roblox-studio-mcp) | Active | MIT | Small 14-tool surface, loopback-only HTTP bridge, every write wrapped in ChangeHistoryService |
| WEPPY Roblox MCP | Active, free Basic tier plus paid Pro | WEPPY Software License | Web dashboard, VS Code explorer, fewer grouped action tools, Luau syntax validation after writes |
| Tufan-Blox-Bridge | Active | MIT | Snapshots with disk mirror and history, git integration, backdoor scanning, Luau linting |
| [gjlmotea/roblox-mcp](https://github.com/gjlmotea/roblox-mcp) | Active | MIT (see upstream) | Companion-not-replacement design: only adds what the built-in server structurally cannot do, including a place guard before writes and chunked place extraction with byte verification |

## What this repo adopted

- **Built-in tool naming.** The core tools use the same names as Roblox's
  built-in server where they do the same job: `script_read`, `multi_edit`,
  `search_game_tree`, `inspect_instance`, `execute_luau`, `get_studio_state`,
  `start_stop_play`. Peer addressing differs (`dm` / peer id here,
  `studio_id` there), so do not mix the two servers' arguments. This repo
  exposes `list_studios`; the built-in server calls the equivalent
  `list_roblox_studios`.
- **One undo step per mutating job.** The Studio plugin wraps every
  Edit-mode mutating job in `ChangeHistoryService:TryBeginRecording` /
  `FinishRecording` (the Roblox-rust and Justice219 pattern), so agent edits
  undo cleanly with Ctrl+Z. Recording is attempted, not guaranteed: if Studio
  refuses a recording the job still runs and the result says so.
- **Read-only Inspector edition.** `--read-only` (Chrrxs/boshyxd pattern):
  write tools are hidden from `tools/list` and blocked at dispatch, mixed
  tools keep only their safe actions, and the dashboard shows a
  Read-Only Inspector badge. Scoped tokens (`read` / `write` / `admin`) and
  the human confirmation gate (`--require-confirm`) cover the
  permission-group idea at the bridge level instead of per game.
- **`--compact` mode.** `mcp_server.py --compact`, `server.py --compact`, or
  `BRIDGE_COMPACT=1` (Chrrxs pattern). Tool-result *text* is shortened:
  strings over 400 chars are capped with an omission marker, lists over 100
  items are capped, JSON is emitted without indentation. `structuredContent`
  always carries the complete result, and image blocks are never touched.
  Compact output is a rendering choice, not a data change.
- **Tool discovery without a Studio connection, plus deferred loading.**
  `search_tools` searches the catalog offline (Inspector filtering applies),
  and `--defer-tools` (`mcp_server.py`, `server.py`, or `BRIDGE_DEFER_TOOLS=1`;
  Chrrxs pattern) makes it protocol-level: `tools/list` starts with the core
  tool set, a `search_tools` call reveals the specialized tools it found for
  that process, and a `notifications/tools/list_changed` tells clients to
  re-list for full schemas. Hidden tools stay callable by name; deferral is a
  listing choice, not authorization. Clients that ignore list-changed should
  run without the flag.
- **Property-name suggestions (partial).** `set_properties`,
  `mass_set_properties`, and `clone_instance` failures now carry a
  `propertySuggestions` map ("Anchorred" -> "Anchored") computed in Python
  from a curated vocabulary. EL4CTEO validates against the engine per class;
  this bridge cannot enumerate a live instance's properties, so suggestions
  cover common misspellings and case errors only. The plugin's `clone_instance`
  now also returns `propertyFailures` instead of discarding them.
- **Tunnel doctor.** `GET /api/tunnel` and `GET /api/ops` carry a `doctor`
  checklist (credential configured, tunnel binary present, named-token shape,
  public `/api/health` verification, CORS allowlist, confirmation-gate
  posture, public bind) with pass/warn/fail per item and a `publicReady`
  summary. The Operations panel shows the worst finding, offers an explicit
  Probe action, and lets the operator pick the Cloudflare edge protocol
  (auto/http2/quic) for start/restart. Checks are secret-free by construction:
  counts and booleans only.
- **Editor-safe script writes.** Script sync goes through
  `ScriptEditorService` with CRLF normalization instead of raw `.Source`
  assignment, and `multi_edit` validates its edits before any write, which
  covers the stale-edit concern in a different shape than revision tokens.
- **Snapshots and offline audits** cover part of the Tufan-Blox-Bridge
  surface: durable script snapshots with rollback, `luau_check`, backdoor and
  RemoteEvent security audits, DataStore safety heuristics. There is no git
  disk mirror of the place and no automatic backdoor scan after every write.
- **Place guard.** `--place-id` / `BRIDGE_PLACE_ID` restricts writes to one
  place, and the confirmation gate can require a human answer for write or
  destructive tools, following the gjlmotea companion principle that guard
  rails belong around writes, not around exploration.

## v8.0.0 alignment (2026-12-24)

- **Protocol.** The bridge speaks both MCP eras: 2026-07-28 (stateless,
  `server/discover`, per-request `_meta`, `resultType`) and the legacy
  handshake era. Long-running tools return Tasks-extension handles
  (`io.modelcontextprotocol/tasks`: `tasks/get|update|cancel`) on the modern
  era; confirmations use MRTR `input_required` + signed `requestState` as
  well as the dashboard gate. This matches the spec's direction (SEP-2663,
  SEP-2322) without dropping older clients.
- **save_place parity.** Built-in `save_place` (with version-history notes)
  arrived Nov 2026; ours is probe-first through the plugin with the same
  status vocabulary (Saved/NotNeeded/NeedsUserAction/Busy/Failed) and an
  optional note. The built-in's headless-Studio flow (`open_place` /
  `close_place`, Early Access Dec 2026) has no plugin equivalent: plugins
  cannot open/close places, so that lifecycle stays with the built-in
  server and headless Studio processes.
- **Motion capture.** Built-in `video_capture` records native mp4 during a
  playtest. The plugin has no video encoder, so `record_playtest_frames`
  captures a bounded offline-rendered frame sequence (Edit or live Client
  tree) with timestamps/hashes and a saved manifest. Trust it for
  stutter/flicker/timing questions; use the built-in for true native video.
- **Operator webhooks.** Bus task lifecycle and tunnel-online events can be
  POSTed (HMAC-signed) to operator systems via `bridge_ops` webhook actions,
  a pattern borrowed from chat-ops integrations around other MCP servers.

## Built-in Studio MCP parity matrix (checked 2026-12-24)

Diffed against the current Creator Hub page *Connect to the Roblox Studio MCP
server* (33 documented tools plus platform features). Verdicts:

- **Have** — same job, same or better surface here.
- **Partial** — a real equivalent exists but a named part of the official
  behaviour is missing; the missing part is stated, not smoothed over.
- **Missing (official-only)** — requires Roblox's own server process, the
  Studio session's user auth, a cloud AI service, or a plugin API that does
  not exist. Noted so nobody re-derives it.

| Official tool / feature | This bridge | Verdict |
|---|---|---|
| `script_read` (line ranges) | `script_read` | Have |
| `multi_edit` (creates missing script; Edit DM) | `multi_edit` (+`createIfMissing`) | Have |
| `script_search`, `script_grep` | same names | Have |
| `execute_luau` (`datamodel_type`) | `execute_luau` (`dm`: edit/server/client) | Have |
| `search_game_tree`, `inspect_instance` | same names (+`survey_place`, attributes/tags) | Have |
| `get_studio_state`, `start_stop_play`, `get_console_output` | same names; console has a `sinceIndex` cursor | Have |
| `save_place` (version note; never publishes) | `save_place` with note + Saved/NotNeeded/NeedsUserAction/Busy/Failed statuses (v8.0.0) | Have |
| `list_roblox_studios` | `list_studios` (peer + DataModel registry, place IDs) | Have |
| `skill` | `search_skills` / `apply_skill` / `skill://{name}` (35 bundled skills) | Have |
| `studio_id` on every call | `dm` + `peerId` per call | Have (different parameter names; do not mix servers' arguments) |
| `character_navigation` (MoveTo + speed multiplier) | `character_navigation` (v8.2.0) | Have |
| `screen_capture` (native viewport PNG; playtest video) | `capture_viewport` (software render + native host capture) and `record_playtest_frames` (bounded frame sequence + SHA-256 manifest). True native mp4 video is missing: the plugin has no video encoder. | Partial |
| `user_keyboard_input`, `user_mouse_input` | `simulate_input` (VirtualInput steps: press/keydown/keyup/type, mouse move/click/drag/wheel, touch) | Have (different step vocabulary) |
| `http_get` (docs-allowlisted fetch + keyword search) | `http_get` (v8.3.0): HTTPS-only `create.roblox.com`/`developer.roblox.com`, keyword excerpts or capped full text over the SSRF-guarded fetch path (`webtools.fetch`); `web_fetch` remains the general-web tool | Have |
| `insert_asset` (numeric ID; models/meshes/images/audio/video/animations/packages) | `insert_asset` by numeric ID, script-stripping by default | Have |
| `upload_image` (URL batch → asset-ID map, no API key) | `upload_image` (v8.3.0): URL batch (1–10) through the `import_image` pipeline with per-item failure isolation and a URL→result map. Cloud `rbxassetid://` publishing needs an Open Cloud API key (or live Studio `CreateAssetAsync`); the built-in's session-auth upload remains the difference | Have (key caveat) |
| `store_image` (local file → URI for generation tools) | `import_image` returns usable URIs, but no AI generation tool here consumes reference URIs | Partial |
| `search_asset` (Creator Store + user/group/universe inventory; type/price/tags/scope filters) | `search_asset` (v8.3.0): remote Creator Store search via `POST /toolbox-service/v2/assets:search` with the documented request shape (asset type/categoryPath, user/group scope, tags, price cents, sort category, paging), trimmed response shaping; `search_assets` remains the offline no-key kit search. An Open Cloud API key is required (the built-in brokers Studio sign-in instead) | Have (key caveat) |
| `generate_mesh` (text prompt → textured AI mesh) | `generate_mesh` is deterministic and seed-based (12 prop kinds, offline, EditableMesh in Studio); no text prompt or AI texture | Partial |
| `generate_animation` (text prompt → R15 Animation asset; R6→R15 convert; ≤10s) | `build_rig_animation` authors Motor6D keyframe code (explicitly not an uploaded Animation asset); no prompt generation or R6→R15 conversion | Partial |
| `wait_job_finished` (procedural-model job) | MCP Tasks extension (`tasks/get|update|cancel`) polls any long tool; there is no procedural-generation job to wait on | Partial |
| `subagent` (explore/playtest autonomous subagents) | `agent_bus` + `workflow_board` coordinate many already-running agents (push/pull/claim/review); a bridge cannot spawn LLM subagents — the MCP client does that spawning | Partial |
| `submit_feedback` (to Roblox; never includes source/credentials) | `bridge_ops` feedback files a report into operator chat + audit. Destination differs by design: ours goes to the operator, theirs to the Roblox team; no public endpoint exists to replicate theirs | Partial |
| `generate_material` (AI material variants) | — | Missing (official-only cloud AI) |
| `generate_procedural_model` (primitive assemblies from prompts/reference images/custom schemas) | Nearest neighbours are `build_tree`, `spawn_prefab`, and seeded `generate_mesh`; the ProceduralModel generation service is not reachable from a plugin | Missing (official-only) |
| `generate_avatar` (prompt → rigged R15 avatar + clothing) | `image_to_mesh` builds an image-driven humanoid rig mesh; it is not avatar generation | Missing (official-only) |
| `list_place` (start-page lists: recents, owned, group, shared, templates, local files) | `list_studios` lists *open* instances/peers only; enumerating start-page places needs the built-in server process and user auth | Missing (official-only) |
| `open_place`, `close_place` | Plugins cannot open/close places (see v8.0.0 alignment above); headless Studio is the route | Missing (official-only) |
| Open Cloud calls without an API key (via Studio MCP) | `open_cloud_action` / `publish_staged_place` require `ROBLOX_OPEN_CLOUD_API_KEY`; the built-in server brokers the Studio session's own auth | Missing (official-only) |
| Quick connect + connected-client indicator | Built-in Assistant UI; ours is the launcher menu + Control Center (different server, different surface) | N/A |
| Teleport playtest automation (teleport mid-playtest, read destination output, fix issues) | No dedicated tool or flow; not attempted via `execute_luau` either — Studio teleport testing has its own documented limits | Missing |

The three candidates named at audit time — remote `search_asset`,
URL-batch `upload_image`, and docs-scoped `http_get` — shipped in v8.3.0
(each with its API-key caveat stated in the row above). What remains
partial is official-only by construction: AI generation, native video,
`submit_feedback` destination, subagent spawning, and the place-listing /
open / close lifecycle. Those rows stay closed unless Roblox exposes a
plugin-reachable API.

## What this repo deliberately does not do

- **Replace the built-in server.** Roblox's cloud generation tools
  (mesh/material/procedural model generation), inventory-permission asset
  tools, native video encoding, and virtual input tools exist only in
  the built-in server. Run both servers side by side and pick per task:
  built-in for native capture, input, and Roblox AI generation; this bridge
  for supervised tunnels, multi-agent chat and workflow, the licensed asset
  kit, offline audits, the virtual sandbox, and the GitHub relay.
- **Loopback-only binding as the only mode.** Justice219 binds 127.0.0.1
  only. This bridge defaults to loopback too, but supervised Cloudflare/ngrok
  tunnels are a core feature, so exposure is an explicit, authenticated,
  revocable choice reported by `GET /api/policy`.
- **Profiler capture.** CPU/MicroProfiler capture and breakpoint tooling from
  the Chrrxs server are not implemented. `compare_runtime_samples` only
  compares samples the caller collected elsewhere.
- **Per-game permission groups in the plugin UI.** Permission groups here are
  bridge-level (token scopes, confirmation modes, Inspector mode), not
  per-place grants typed into a Studio panel.
- **Engine-checked property names.** EL4CTEO validates property names against
  the live instance class. This bridge only suggests corrections from a
  curated vocabulary (see the partial adoption above); a name that is valid on
  another class still fails in the plugin without a class-aware hint.

## Verification limits

Adoption claims above describe this repo's code and offline/mock tests. The
plugin-side behaviors (undo recording, dashboard rendering) need a real
Studio session to verify visually, which CI cannot do. See
[OVERHAUL.md](OVERHAUL.md) for the tranche log and its stated limits.
