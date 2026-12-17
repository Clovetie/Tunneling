# AGENTS.md — Roblox Studio MCP, Open-Source UI Kit & Direct Image Pipeline Guide

This repository provides a complete, zero-dependency **Model Context Protocol (MCP) Server, Multi-DataModel Studio Bridge, Open-Source Game UI & Asset Vault, Direct Image Importer, Reusable Luau Kit, Prefab Library, and Agent Skills Pack** for building, styling, and playtesting any Roblox Studio experience.

---

## 1. Repository Layout

| Path | Purpose |
|---|---|
| `roblox-bridge/` | Primary MCP Server (`mcp_server.py`, `mcp_core.py`), HTTP Bridge & Visual Control Center UI (`server.py` v7.0.0), 3D Viewport + HUD Software Rasterizer (`viewport_renderer.py`), 3D Physics/Geometry Auditor (`scene_auditor.py`), Direct Image/Audio Engine (`image_pipeline.py`), `.rbxmx`/`.rbxlx` XML Pipeline (`rbxmx_pipeline.py`), Multi-Device UI Linter (`ui_linter.py`), Studio Plugin (`ArenaBridge.lua` v7.0.0), CLI (`arena_studio.py`, `ab.ps1`), Stateful Simulator (`mock_studio.py`), Test Suite (`test_bridge_mcp.py`), and the v5/v6 Ops Platform (`tunnel_manager.py` supervised tunnel with QUIC→HTTP/2 fallback, `bus_core.py` multi-agent bus, `auth_core.py` scoped tokens, `telemetry.py` metrics/events/audit, multi-Studio fleet routing, dual-era MCP 2026-07-28 / `.well-known` Server Card & RFC 9728 discovery / completions / tasks + the MRTR human-in-the-loop confirmation gate (`confirm_gate.py`) in `server.py` + `mcp_core.py` — see `docs/OPS.md`) |
| `roblox-kit/assets/` | **4,320 licensed assets** recorded per file in `registry.json`: 3,705 raster images (including 300 six-face cube-map PNGs), 50 generated 8-bit LDR skies, 520 3D models (500 pinned Kenney CC0 GLB + 20 `.rbxmx`), and 45 CC0 WAVs. Per-file hashes, source/license, provenance, and thumbnails are checked by `tools/verify_licences.py`; paginated contact sheets are linked from `assets/contact-sheets/index.html`. |
| `roblox-kit/modules/` | **19 compiler-verified Luau `ModuleScript`s** (`StudUI`, `StudMotion`, `CheckUIIcons` [1,022 glossy 3D icons], `ModernUI`, `WidgetKit`, `OverheadHUD`, `MinimapRadar`, `LucideIcons` [1,894 outline icons], `LucideFilledIcons` [1,895 filled icons], `SoundFX`, `FormatNumber`, `DataStoreSafe`, `Maid`, `Signal`, `NetGuard`, `TagBinder`, `SpringUI`, `StateStore`, `Assets`) |
| `roblox-kit/systems/` | **14 production server+shared+client game systems** (`core/{data [ProfileStore], economy, format, remotes}`, `ui/kit`, `liveops/{badges, codes, group-rewards, playtime-gifts, social-prompts}`, `monetization/{gamepasses, offline-earnings, paid-random-items, receipts}`) installed via `install_dropin_system` |
| `roblox-kit/templates/` | **6 complete 1-click UI screen & multi-script economy templates** (`full_stud_ui_suite`, `stud_shop_window`, `stud_hud_shell`, `stud_daily_rewards`, `stud_rebirth_window`, `stud_rarity_index`) installed via `install_template` |
| `roblox-kit/prefabs/` & `models/` | **36 ready-to-spawn JSON prefabs** (`spawn_prefab`) + **20 standalone `.rbxmx` XML models and 500 licensed GLB source models** + full **`.rbxlx` place export/import** (`export_place_rbxlx` / `import_place_rbxlx`) |
| `roblox-bridge/sandbox_up.py` · `roblox-bridge/gh_relay.py` | **Virtual Studio sandbox** (loopback bridge + mock peers, private token, no Roblox install) and a **store-and-forward job relay on a Git branch** for agents whose egress allowlist cannot reach the bridge's tunnel. `make sandbox` runs the former; `make sandbox-test` covers both. See `roblox-bridge/docs/SANDBOX.md`. |
| `.claude/skills/` | **Bundled Roblox Studio agent skills** (automatically exposed as `skill://<name>` MCP resources) |
| `THIRD_PARTY_LICENSES.md` | Full commercial-safe open-source attributions & license texts (CC0 1.0 Public Domain, MIT, ISC & Apache-2.0) |

---

## 2. Core Capabilities Available to Agents (MCP Tools + CLI)

1. **Multimodal 3D Place + HUD Viewport Vision & 3D Scene Physics QA (`capture_viewport`, `render_offline`, `screenshot_gui`, `audit_3d_scene`)**:
   - Call **`capture_viewport`** (`perspective`, `iso_ne`, `iso_nw`, `top_blueprint`, `front`) for an `image/png` MCP block. Depending on the selected mode and available peer, it uses guarded native capture or the deterministic software renderer; `render_offline` also accepts an exported tree without a Studio peer.
   - Call **`audit_3d_scene`** (`autoFixUnanchored=true, snapFloating=true`) to detect and repair unanchored parts, floating geometry gaps, blocked `SpawnLocation` clearance, and Z-fighting coplanar faces.
2. **Triple Cloud Icon Engine (`4,811` Icons) & Multi-Viewport UI Linter (`StudUI`, `ModernUI`, `WidgetKit`, `search_cloud_icons`, `audit_ui_layout`)**:
   - Search **4,811 verified live Roblox `rbxassetid://` icons** across **`stud` (`1,022`)**, **`lucide` (`1,894` outline)**, and **`lucide_fill` (`1,895` filled)** — zero uploads required!
   - Run **`audit_ui_layout`** across **Desktop (`1920x1080`)**, **Tablet (`1024x768`)**, and **Mobile (`844x390`)**.
3. **Standalone `.rbxlx` Place Authoring, Open Cloud API, 14 Drop-In Systems, Images, Audio & `.rbxmx` Models**:
   - Export or generate complete standalone `.rbxlx` place files (`export_place_rbxlx` / `import_place_rbxlx`), publish or query live DataStores/Messaging via `open_cloud_action`, and install any of 14 `ProfileStore`/LiveOps/Monetization systems (`install_dropin_system`). Use `search_assets` for offline, provenance-filtered search of the local registry; `import_image`, `import_audio`, and `import_rbxmx` send selected assets into Studio.
4. **Import UI Directly from the Web & Control Center Dashboard (`import_ui_from_web`, `/api/ui/import-web`, `build_ui`)**:
   - Agents and operators can import UI directly from the Web (HTML/CSS/Tailwind markup, SVG, JSON specs, or template presets) and from the Control Center Dashboard into a responsive Roblox `ScreenGui` hierarchy (`Frame`, `UICorner`, `UIStroke`, `UIListLayout`, `UIGridLayout`, `UIPadding`, `ImageLabel`, `TextLabel`, `TextButton`) with automatic De-Slop sanitization.
5. **3D Mesh Priority (`spawn_kit_mesh`, `import_rbxmx`, `MeshPart`, `SpecialMesh`, 520-Model CC0 Catalog)**:
   - Always prioritize 3D meshes (`MeshPart`, `SpecialMesh`, `.rbxmx` models, and sculpted mesh prefabs) over basic blocky `Part` primitives.
6. **De-Slop & Visual Clarity + Curated VFX/SFX Libraries (`de_slop_audit`, `build_vfx_emitter`, `synthesize_sound_effect`)**:
   - Never use AI-slop artifacts (`—` em-dashes, robotic filler connectors like *Furthermore/Moreover/Delve/Tapestry*, or wall-of-text dumps). Run `de_slop_audit` to enforce visual clarity, concise HUD copy, and iconography. Use `build_vfx_emitter` and `VFXManager.lua` for deterministic `:Emit(n)` particle bursts and `synthesize_sound_effect` / `import_audio` for spatial SFX.
7. **Direct Operator ↔ Agent Live Chat (`operator_chat`, `/api/chat`)**:
   - Unlike `agent_bus` broadcasts that agents might overlook, messages sent by the human operator in the Control Center Direct Live Chat are **automatically injected into the agent's very next MCP tool response** (`operatorLiveChat`). Always reply immediately via `operator_chat(action='reply', message='...')`.
8. **Full Place Exploration, Surgical Editing, Sync & Playtesting**:
   - Multi-DataModel targeting (`dm = "edit" | "server" | "client"`), `survey_place`, `search_game_tree`, `script_read`, `multi_edit`, `script_grep`, `luau_check`, `drift_and_sync`, `manage_snapshots`, and `run_playtest_scenario`.
9. **Web Access for Agents (`web_fetch`, `web_search`, `web_download`)**: Executed on the bridge host, so an agent whose own egress is allowlisted can still read docs and download references. Refuses loopback/private/link-local/cloud-metadata targets and re-validates every redirect hop; GET/HEAD by default, writes and downloads need `BRIDGE_WEB=write` (`--web`), and `BRIDGE_WEB_ALLOW_HOSTS` narrows egress further. See `roblox-bridge/docs/WEB.md`.
10. **Workflow Canvas and Push/Pull Control (`workflow_board`, `workflow_brief`, `/api/workflow`)**:
   - One board of every agent and task: lanes (queued / active / blocked / needs-review / done),
     assignment and dependency edges, KPIs and per-agent scorecard. The dashboard's Workflow section
     (`g` then `w`) draws it; the operator can push work (new task, assignment, directive) and
     pull finished work back for approval.
   - As an agent, read `workflow_board {"action":"board"}` before claiming so you see the same
     snapshot the human does, and treat a pushed task exactly like `task_create`: claim it, do
     it, `task_complete` with artifacts. A `changes_requested` verdict reopens your task as
     `todo`; pick it up again rather than starting a parallel one.
   - `workflow_brief` renders the board as markdown/text/HTML for handoffs. Reads need `read`,
     writes need `write`, and everything is refused under the read-only Inspector.
     See `roblox-bridge/docs/WORKFLOW.md`.

---

## 3. Golden Engineering Rules for Every Agent Session

Use `diagnose_connection` (or CLI `doctor`) to inspect bridge access and peer registry; by default this is registry-only and submits no Studio job. `probeStudio=true` explicitly sends one bounded, read-only ping, while `inspectInstalledPlugin=true` checks only the discovered bridge-host plugin version; neither proves broader runtime capabilities, reveals credentials, or writes place content. Its `connected` status is not proof of runtime capabilities. Use `search_tools` for offline catalog discovery; annotations are hints, not authorization or peer availability. For task-specific guidance, use `search_skills` with relevant keywords, then `apply_skill` with a result’s exact directory name. Read and apply the returned instructions where appropriate; the tool loads guidance into context rather than changing the agent or Studio. Both tools work without a Studio peer. Use `includeReferences=true` when relevant guidance may be in reference Markdown, check the scan completeness report, and use `skill_references` to read matched files; it does not execute them.

1. **Ground truth first**: Call `get_studio_state` and `survey_place(includeSource=false)` before creating or editing instances.
2. **Pre-flight every script**: Use `luau_check` before Studio writes and inspect `checksPerformed` and warnings; it never submits a Studio job. Missing tools mean checks were not performed. Write-capable tools have separate parser fallback behavior; syntax errors block those writes, while unavailable validation can produce a warning.
3. **Persist edits in `dm="edit"`**: Edits made in `dm="server"` or `dm="client"` during Play Solo are runtime-only and disappear on Stop.
4. **Bust cached `ModuleScript`s**: Pass `replaceInstance=true` when updating already-required `ModuleScript`s, or test isolated module logic with `require_fresh`.
5. **Verify in Play Mode**: Run `run_playtest_scenario` and check `get_console_output` before finishing a feature.
6. **Respect peer gating**: Studio-dependent tools fail fast with `no_peer`; do not retry or report success without a connected peer. `self_test` marks Studio-only checks as `no_peer` skips and performs the write/read/delete smoke cycle only when an edit peer is available.
7. **Verify assets before use or release**: Run `python3 -B tools/verify_licences.py`. A `content-hash-match` is exact upstream Git blob evidence; `pack-license-attestation` is a weaker, explicit pack-level declaration and must not be described as a byte match. Do not add unclear, NC, ND, or SA assets.
8. **Probe mesh support instead of assuming it**: `generate_mesh` builds deterministic prop geometry and needs `AssetService:CreateEditableMesh` + `CreateMeshPartAsync` for the Studio sink (it degrades to OBJ + preview and says so). Use `mesh_capabilities` against the target Studio peer. It reports the Studio version, MeshPart class creation, and an attempted transient EditableMesh creation/cleanup. A version string by itself never proves feature support; no Studio 0.744 support claim is authorized without a successful runtime probe.
9. **Document fallback defaults**: `capture_viewport.includeHud` defaults to `false`; offline rendering is peer-free. Luau syntax fallback is warning-only only when all optional validation backends are unavailable, never when syntax errors were detected.
10. **Run this repo's gates before declaring work done** — `make ci` runs all of them, and each is also a plain local command that CI runs verbatim: `python3 -B roblox-bridge/test_bridge_mcp.py` (373 tests, ~368 s), `bash tools/check_lint.sh` (ruff + the blind-except ratchet; exit 2 means ruff is not installed, not that the code is clean), `bash roblox-bridge/tools/check_globals.sh roblox-bridge`, `python3 -B tools/verify_licences.py`, `python3 roblox-bridge/image_pipeline.py --check`, `node roblox-bridge/tools/dashboard_harness.js`. Then `python3 -B tools/emit_facts.py --check` (docs must agree with the tree — regenerate `docs/FACTS.md` with `make facts` if a count legitimately changed) and `bash tools/check_secrets.sh`. Afterwards `git status --porcelain roblox-kit/` must be empty: the suite can regenerate kit assets, and kit churn is never committed.
