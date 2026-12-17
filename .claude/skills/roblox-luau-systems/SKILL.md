---
name: roblox-luau-systems
description: Server-authoritative Luau game architecture, reusable roblox-kit modules, ModuleScript cache busting, and zero-warning static analysis.
---

# Roblox Luau Systems Engineering Skill

Use this skill whenever writing, refactoring, or debugging `Script`, `LocalScript`, or `ModuleScript` code.

## Standard Container Layout
- `ReplicatedStorage.Shared` — Shared `ModuleScript`s (`Maid`, `Signal`, `SpringUI`, `StateStore`, `Assets`, config/types)
- `ReplicatedStorage.Events` — All `RemoteEvent`s and `RemoteFunction`s
- `ServerScriptService` — Single server bootstrap `Script` + domain service `ModuleScript`s
- `ServerStorage` — Server-only templates, loot tables, and sensitive logic (never replicated to clients)
- `StarterPlayer.StarterPlayerScripts` — Client bootstrap `LocalScript` + UI/input controllers

## Install Verified Foundation Modules in One Call
Instead of rewriting boilerplate every session, call `install_kit_module(module="all", parent="ReplicatedStorage.Shared")` to install:
- `Maid` — Deterministic cleanup for connections, instances, threads, and sub-components
- `Signal` — Fast pure-Luau custom events (`Connect`, `Once`, `Fire`, `Wait`)
- `NetGuard` — Server Remote rate-limiter + `NaN`/`Inf`/bounds sanitizer
- `TagBinder` — `CollectionService` component lifecycle manager (`bind(tag, Class)`)
- `SpringUI` — Tactile hover/press `UIScale` tweens and pop reveals
- `StateStore` — Observable state dictionary (`Get`, `Set`, `Increment`, `Observe`)
- `Assets` — Auto-maintained map of imported repo image URIs (`Assets.Images.<key>`)

## Luau Reference and Compiler Updates
- Read [`docs/LUAU_AGENT_GUIDE.md`](../../../docs/LUAU_AGENT_GUIDE.md) for project conventions, strict typing, remotes/security, native-codegen cautions, and current type-solver guidance.
- Roblox's New Type Solver reached general release in November 2025; the offline analyzer and Studio configuration can differ. Report exact toolchain availability and do not infer runtime correctness from compilation.
- Official Luau 0.748 installers are checksum-pinned: `roblox-bridge/tools/install_luau_linux.sh` and `install_luau_windows.ps1`. Only run the platform installer with operator approval because it replaces local compiler binaries.

## Critical Luau Safety Rules
1. **Always run `luau_check` first**: Catch syntax errors, non-strict undefined globals (e.g. a renamed helper function), and unused variables offline before pushing to Studio.
2. **Bust cached `ModuleScript`s**: Luau caches `require(module)` once per DataModel lifetime. Pass `replaceInstance: true` on `write_script` / `multi_edit`, or test isolated changes via `require_fresh`.
3. **Never write mixed array+dict tables for JSON**: `HttpService:JSONEncode` silently drops string keys if array indices also exist in the same table.
4. **Never trust client arguments**: Validate every parameter in `OnServerEvent` / `OnServerInvoke` with `typeof(...)` and `NetGuard.isFiniteNumber(...)`.

## Verification

- Run `luau_check` on changed files and `tools/check_globals.sh` for the kit, then test the actual server/client paths in Studio. For changed ModuleScripts, use `replaceInstance=true` or `require_fresh` to avoid a stale `require` cache; inspect both DataModels' output and exercise remote validation where relevant.
- Static compilation/global checks cannot prove Roblox engine behavior, replication, or parity with Studio's configured type solver. Report the analyzer/toolchain used and any runtime path not exercised.
