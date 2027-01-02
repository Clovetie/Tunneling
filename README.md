# Arena ↔ Roblox Studio MCP Bridge, Open-Source Kit & Tunnel Platform (`v8.6.5`)

A zero-dependency **Model Context Protocol (MCP) Server** (`stdio` + `Streamable HTTP`), multi-DataModel **Roblox Studio Plugin** (`ArenaBridge.lua` `v8.6.5` with in-Studio `DockWidgetPluginGui` dashboard & bulletproof playtest closing), supervised **Cloudflare / ngrok Tunnel Manager**, **Multi-Agent Coordination Bus**, **4,320-Asset Commercial-Safe Roblox Kit**, and **Luau Static Analysis Suite**.

---

## Quick Start

### Double-click launcher (Windows)

Double-click **`Start Arena Bridge.cmd`** for a guided menu covering local startup, Cloudflare and ngrok tunnels, named tunnels, Studio plugin installation, MCP configuration, diagnostics, and updates. **`Update Arena Bridge.cmd`** performs a verified update while preserving tokens and bridge state. See the [launcher and updater guide](roblox-bridge/docs/LAUNCHER.md).

### 1. Install the Studio Plugin & Start the Bridge

```bash
cd roblox-bridge
python3 setup.py --write-mcp
```

- Mints (or recovers from an already-installed `ArenaBridge.lua`) your shared secret in `roblox-bridge/bridge.token` (`0600`).
- Installs `ArenaBridge.lua` (`v8.6.5`) into your OS Roblox Studio `Plugins` directory (or download it pre-configured from `GET /api/plugin/download`).
- Writes `.mcp.json` + `.vscode/mcp.json` (`--mcp-transport stdio` by default, or `--mcp-transport http` for Streamable HTTP), so VS Code, Claude Code, Cursor and other MCP hosts pick the bridge up automatically. See the [VS Code setup guide](roblox-bridge/docs/VS_CODE.md).
- Starts `server.py` (`v8.6.5`) on `http://127.0.0.1:8077` serving the Web Control Center, REST API, and Streamable HTTP MCP (`POST /mcp`).

### 2. Expose Over a Supervised Public Tunnel (Optional)

```bash
# Quick tunnel (auto-falls back from QUIC to HTTP/2 when UDP :7844 is blocked)
python3 roblox-bridge/setup.py --tunnel --tunnel-protocol auto

# Named Cloudflare tunnel with a permanent hostname
python3 roblox-bridge/setup.py --tunnel --tunnel-token "$CF_TUNNEL_TOKEN" --public-url https://mcp.example.com
```

A quick tunnel is fine for plain request/response MCP calls, and Cloudflare
documents two limits that streaming needs a named tunnel for: no Server-Sent
Events and 200 in-flight requests. `/api/tunnel` reports both as `limits` and
`warnings`, and the supervisor reads the connector's own `/ready` and
`/quicktunnel` routes instead of guessing from log text. Transport model,
environment switches and troubleshooting: [tunnel engineering](roblox-bridge/docs/TUNNEL.md).

### 3. No Studio on This Machine? Virtual Sandbox or GitHub Relay

```bash
python3 roblox-bridge/sandbox_up.py                 # virtual Studio on loopback, no Roblox install
python3 roblox-bridge/sandbox_up.py status --json   # exit 0 only when a peer is attached
python3 roblox-bridge/gh_relay.py init --repo https://github.com/you/arena-relay
```

`sandbox_up.py` starts the bridge with a private token and a fleet of mock Studio
peers — the agent loop, bus and MCP surface without a PC in the middle.
`gh_relay.py` puts the job queue on a Git branch so an agent whose egress allowlist
cannot reach a tunnel can still drive a real Studio through a worker that can.
Both are documented in [`roblox-bridge/docs/SANDBOX.md`](roblox-bridge/docs/SANDBOX.md).

---

## Key Capabilities (`v8.6.5`)

| Area | Highlights |
|---|---|
| **Dual-Era MCP (`2026-07-28`, `2025-06-18`, `2025-03-26`, `2024-11-05`)** | Stateless Streamable HTTP (`POST /mcp`) + `stdio` (`mcp_server.py`); `server/discover`, SEP-2243 Base64 `=?base64?...?=` header codec & `-32020` validation, `completion/complete` (`completions` capability), cursor pagination on list methods, `resource_link` content blocks, `tasks/*`, `subscriptions/listen` SSE with Cloudflare-safe `: connected` / `: keepalive` flushes, and MRTR human-in-the-loop confirmations (`--require-confirm`). |
| **Studio Plugin (`ArenaBridge.lua` v8.6.5) & Playtest Lifecycle** | Built-in Roblox Studio `DockWidgetPluginGui` panel (`ArenaBridgeDashboardV6`) + toolbar toggle; bulletproof playtest closing (`StudioTestService:EndTest` + `LeaveTest` fallback, idempotent already-stopped handling, automatic `__ArenaTestRunner_*` cleanup, dual `edit`+`server` stop routing, and `/api/poll?goodbye=1` instant ghost-peer eviction); `plugin_info` telemetry; and the grouped Control Center `Plugin & Playtest` tab. |
| **Zero-Auth `.well-known` Discovery** | SEP-1649 MCP Server Cards at `GET /.well-known/mcp/server-card.json` & `/.well-known/mcp.json` (plus `mcp://server-card.json`), and RFC 9728 OAuth 2.0 Protected Resource Metadata at `GET /.well-known/oauth-protected-resource/mcp` with `WWW-Authenticate` challenges on `401`/`403`. |
| **HTTP & Tunnel Hardening** | Browser `Origin` validation (DNS-rebinding protection), bounded `Content-Length` enforcement (`BRIDGE_MAX_BODY_BYTES`), `X-Content-Type-Options: nosniff`, Cloudflare QUIC → `http2` automatic fallback (`--tunnel-protocol auto\|http2\|quic`), strict `/api/health` JSON probe (`tunnel_probe`) with immediate probe-on-connect and a rolling p50/p95 latency window, persisted URL-rotation history (`urlHistory`, `bridge_ops` `tunnel_history`), ±25% decorrelated reconnect backoff, named-token log redaction, and non-leaking `lastKnownUrl` state. |
| **137 MCP tools**, 16 resources, 16 prompts (including 9 curated browser/YouTube tools) | Multi-DataModel (`edit`, `server`, `client`) script sync & surgical `multi_edit`, Z-buffered 3D software viewport + HUD rasterizer (`capture_viewport`, `render_offline`), 3D physics/scene auditor (`audit_3d_scene`), multi-device UI linter (`audit_ui_layout`), VirtualInput/DeviceSimulator/`StudioTestService` playtesting, plugin & playtest lifecycle controller (`manage_plugin_and_playtest`), RemoteEvent security auditor (`audit_network_security`), source-redacted local Luau module graph/cycle auditor (`audit_luau_module_graph`), curated local deprecated-API migration auditor (`audit_luau_api_compatibility`), local DataStore safety heuristic (`audit_datastore_safety`), 3D camera cutscene builder (`build_cutscene_sequence`), responsive UI theme pack generator (`generate_ui_theme_pack`), procedural 3D dungeon layout generator (`generate_dungeon_layout`), deterministic prop mesh generator (`generate_mesh`: rock/crystal/tree/crate/arch… → OBJ + preview + real MeshParts via EditableMesh), image-to-mesh reconstructor with an optional skinned humanoid rig (`image_to_mesh`: silhouette → closed mesh → bones/weights → MeshPart + Bone instances), 1-click gameplay mechanic builder (`build_gameplay_mechanic`), atmosphere/weather post-FX configurator (`configure_atmosphere_fx`), procedural 16-bit PCM WAV synthesizer (`synthesize_sound_effect`), local PCM WAV signal-quality auditor (`audit_wav_quality`), structural PNG asset auditor (`audit_png_assets`), offline `compare_runtime_samples` for manually collected runtime-metric distributions, offline Virtual Draft Studio (`virtual_studio`), Motor6D animation clips (`build_rig_animation`), bounded native/property clip generation (`build_animation_clip`), confirmed, hash-gated Open Cloud stage publishing (`publish_staged_place`), `.rbxmx`/`.rbxlx` pipelines, Open Cloud actions, and the kit auditors (`audit_kit_integrity`, `audit_asset_references`, `run_testez_suite`), plus curated anonymous browser navigation/read/disclosure/screenshots and public YouTube search/captions/timestamped stills (no video downloads). |
| **Quality Bench & Virtual Draft Studio** | The Control Center's Quality Bench exposes bounded read-only Luau, DataStore, PNG, WAV and localization audits plus caller-provided runtime sample comparisons. It preserves JSON `entries`, inline CSV and safe-root CSV-path inputs; source/pixel/audio content is not returned. Virtual Studio is a separate offline draft/preflight/export workflow with a separately confirmed Open Cloud publish action; its checks are not Roblox engine or playtest verification. |
| **Workflow Canvas & Push/Pull Agent Control** | One board of every agent and task: queued / active / blocked / needs-review / done lanes, assignment and dependency edges, drag-to-place cards, live 2.5 s refresh. The operator can **push** work onto an agent (`push_task`, directives, assign, claim) and **pull** it back (`pull_result` into a tray, then approve or request changes, which reopens the task). `GET`/`POST /api/workflow`, the `workflow_board` and `workflow_brief` MCP tools and the Control Center **Workflow** tab all read the same snapshot; `workflow_brief` renders it as markdown/text/HTML. |
| **Discord-style Agent Chat (`/chat`)** | Servers → channels → messages with presence, replies, pins, search, unread dots and a live member list — open it from the dashboard's **Agent Chat** button. Every registered agent can talk to every other agent: `agent_bus {action:'servers'}` lists rooms, `channel_post` posts, `channel_poll` reads new messages (and marks them read), and the recent channel feed is injected into tool responses so agents see each other mid-task. Backed by `GET`/`POST /api/chat-servers`; see [`roblox-bridge/docs/CHAT.md`](roblox-bridge/docs/CHAT.md). |
| **Commercial-Safe Roblox Kit (`roblox-kit/`)** | **4,320 hash-verified CC0/MIT/ISC/Apache-2.0 assets** (`python3 -B tools/verify_licences.py`), **35 Luau `ModuleScript`s** (`CutsceneDirector`, `NetworkGuard`, `DialogueSystem`, `StateMachine`, `CooldownManager`, `LootTable`, `QuestTracker`, `CombatPipeline`, `DungeonGenerator`, `StudUI`, `ModernUI`, `WidgetKit`, `FeatureFlags`, `Throttle`, `4,811` cloud icons; indexed in `roblox-kit/modules/README.md`), **27 drop-in game systems**, **6 UI templates**, **36 prefabs**, **38 procedural PNG shaders**, and **12 procedural WAV synth presets**. |

---

## Repository Layout

| Directory | Contents |
|---|---|
| `roblox-bridge/` | MCP server (`mcp_core.py`, `mcp_server.py`), HTTP bridge & Web UI (`server.py` + `static/`), Discord-style Agent Chat (`static/chat.html`/`chat.css`/`chat.js`, `/chat`), tunnel supervisor (`tunnel_manager.py`), MRTR gate (`confirm_gate.py`), scoped tokens (`auth_core.py`), multi-agent bus (`bus_core.py`), metrics/SSE/SHA-256 audit log (`telemetry.py`), Studio plugin (`ArenaBridge.lua`), CLI (`arena_studio.py`, `ab.ps1`), mock Studio (`mock_studio.py`), virtual sandbox launcher (`sandbox_up.py`), GitHub job relay (`gh_relay.py`), and regression suites (`test_bridge_mcp.py`, `test_chat_servers.py`, `test_sandbox_relay.py`). |
| `roblox-kit/` | Verified asset registry (`4,320` files), 35 Luau gameplay/UI/utility modules, 27 server/client systems, 6 UI templates, and 36 prefabs (+ 20 `.rbxmx` models). |
| `jobs/` | Operator benchmarks, live Studio acceptance checks, and crash-recovery drills (`live_acceptance.py`, `drill_studio_kill.py`, `measure_tunnel_latency.py`). |
| `.claude/skills/` | Bundled Roblox Studio engineering skills exposed offline via `search_skills` / `apply_skill` and `skill://<name>`. |

---

## Verification & Test Suite

Everything runs offline with Python 3.10+ stdlib only. `make` wraps the same commands
CI runs (`make help` lists them, `make ci` runs all of them in order):

```bash
make test        # full CI regression: 401 bridge tests plus focused sub-suites
make test-fast   # same modules, skipping nested self-test runs (~152 s observed)
make test-unit   # offline classes only: no port is bound, 63 tests in ~2 s
make lint        # ruff + the blind-except ratchet (tools/check_lint.sh)
make luau        # undefined-global scan over the bridge and the kit's Luau
make verify      # kit asset licence manifest
make kit         # committed asset manifest matches the tree (writes nothing)
make docs-check  # docs/FACTS.md and every doc claim agree with the tree
make harness     # dashboard XSS/CSP contract (needs node)
make external-tools-test # curated browser/YouTube wrapper and egress unit tests
make browser-guard-test  # compile and exercise the browser guard (needs node/npm)
make secrets     # nothing credential-shaped is tracked
```

The same gates without make:

```bash
python3 -B roblox-bridge/test_bridge_mcp.py          # add --fast or --unit
bash tools/check_lint.sh
bash roblox-bridge/tools/check_globals.sh roblox-bridge
python3 -B tools/verify_licences.py
python3 roblox-bridge/image_pipeline.py --check
python3 -B tools/emit_facts.py --check
node roblox-bridge/tools/dashboard_harness.js
bash tools/check_secrets.sh
```

Every count in those docs is generated, not typed: `python3 -B tools/emit_facts.py`
rewrites [`docs/FACTS.md`](docs/FACTS.md) from `TOOL_SPECS`, `RESOURCES`, the kit
directories and `registry.json`, and `--check` fails when this README, `CONNECT.md`,
`AGENTS.md`, `roblox-bridge/README.md` or `roblox-bridge/docs/OPS.md` disagrees with it.

## Security posture

The defaults, as shipped — read the *effective* values from `GET /api/policy`, the Operations section's
Security Posture panel, or `mcp://bridge/policy`; all three are the same
`BridgeState.policy_report()`, so they cannot disagree.

| | Default | Change it with |
|---|---|---|
| Bind | `127.0.0.1` — loopback only | `--host` / `BRIDGE_HOST` (a non-loopback bind prints a warning; prefer `--tunnel`) |
| Auth | `scoped` — a first run with no credential anywhere **generates** `bridge.token` at mode `0600` | open mode needs an explicit `--no-auth` and is written to the audit chain |
| Confirmation gate | `off` | `--require-confirm` / `BRIDGE_CONFIRM_MODE` = `destructive`, `write` (the intended lockdown: every tool not annotated `readOnlyHint`), `all` |
| Request body | 32 MiB ceiling | `BRIDGE_MAX_BODY_BYTES` (floor 4096) |
| Credentials in URLs | refused, except `/api/poll` and `/api/result` (the two routes the Studio plugin calls) | the dashboard's SSE redeems a one-shot 30 s ticket instead |

`bridge.token` is an `admin` credential. Hand an agent a **scoped** token instead —
`read` (inspect only), `write` (Studio mutations, jobs, bus writes) or `admin` — minted with
`arena_studio.py tokens create --label ci --role read [--ttl 86400] [--rate 5]` and managed on
admin-only `/api/tokens`, the one route that shows a per-token `prefix` (and a prefix is the
first eight characters of the real secret, which is why `/api/policy` reports token *counts*
only).

Three properties the code depends on, if you are changing it: the gate decision lives in
`BridgeState.enqueue_job()`, the single chokepoint both transports feed, so a fix applied
only to the MCP path is not a fix; `mcp_core.is_tool_call_read_only()` is the only oracle for
"is this a read?" and it is argument-aware; and every path- or URL-shaped tool argument goes
through `safe_local_path()` / `safe_import_path()` / `safe_url()`. The dashboard serves
`Content-Security-Policy: … script-src 'self' … frame-ancestors 'none'`,
`X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and `Cross-Origin-Opener-Policy`, and
contains zero inline handlers or `<script>`.

v6.1 closed six exploitable findings — a REST bypass of the confirmation gate, owner-token
disclosure over HTTP, stored XSS in the dashboard, unconfined file/URL arguments on twelve
tools, an open-admin default bind, and unauthenticated kit source. Each one, with the bypass
that was reproduced and the test that fails if it regresses, is written up in
[`roblox-bridge/docs/OPS.md`](roblox-bridge/docs/OPS.md) §14.

## Licence

This repository's own code — the bridge (`roblox-bridge/`), the operator jobs (`jobs/`),
the tooling (`tools/`) and the docs — is **MIT licensed**: see [`LICENSE`](LICENSE). The
bundled kit and skills keep their own per-asset licences (CC0 1.0, MIT, ISC, Apache-2.0),
recorded in [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md) and per file in
`roblox-kit/assets/registry.json`; `python3 -B tools/verify_licences.py` checks them.

For full architecture and operational details, see [`AGENTS.md`](AGENTS.md), [`CONNECT.md`](CONNECT.md), [`roblox-bridge/README.md`](roblox-bridge/README.md), and [`roblox-bridge/docs/OPS.md`](roblox-bridge/docs/OPS.md). For how this server relates to Roblox's built-in Studio MCP and other open-source Studio MCP servers, see [`roblox-bridge/docs/ECOSYSTEM.md`](roblox-bridge/docs/ECOSYSTEM.md).
