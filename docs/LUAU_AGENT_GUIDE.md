# Luau guide for scripting agents

This project targets **Luau in Roblox**, not stock Lua 5.1/5.4. Roblox APIs, types, scheduling, security boundaries, and Studio behavior are part of the environment; generic Lua examples may not transfer.

## Required local workflow

1. Read the target script and nearby modules before editing; preserve the existing server/client split and APIs.
2. Prefer `--!strict` for new or substantially changed modules where existing interfaces permit it. Keep annotations truthful; do not add speculative casts or `any` to silence errors.
3. Run the offline `luau_check` MCP tool (or the repository's `tools/luau-compile` and `tools/luau-analyze`) on changed files. Treat syntax/compiler errors and undefined globals as blockers; inspect unused-local diagnostics. Static checks do not execute Roblox APIs and do not prove runtime correctness.
4. Run relevant Luau/TestEZ tests where available; state explicitly when Studio execution was not performed.

## Current type-checker guidance

Roblox announced general release of its New Type Solver in November 2025. In that announcement, Roblox described shared inference across strict and non-strict modes, improved type refinements, read-only inferred/annotated table properties, type functions, and singleton/casting improvements. The same announcement called out solver performance/memory and verbose diagnostics as areas being improved, and stated that the legacy solver would remain available through 2026 during migration. A script can select typechecking mode with `--!strict`, `--!nonstrict`, or `--!nocheck`; do not change a project's mode as a quick way to hide errors.

The bundled offline analyzer is separate from Studio's configured checker. It is useful for syntax, unknown-global and type diagnostics, but versions can differ. Compare important reports with Studio's analyzer when available. Never claim that a local analyzer run proves Studio or live-server behavior.

## Safer Roblox architecture

- Server owns authoritative state: currency, inventory, damage, progression, rewards, permissions, and persistence. Clients request actions; the server validates identity, types, bounds, cooldowns, ownership, and current state.
- Treat every RemoteEvent/RemoteFunction argument as hostile, including values sent by your own UI. Reject NaN/infinity and unreasonable lengths/counts; rate-limit server endpoints.
- Keep secrets and privileged logic in ServerScriptService/ServerStorage. ReplicatedStorage and client scripts are observable by players.
- Use `task.wait`, `task.spawn`, and `task.defer`; avoid legacy `wait`, `spawn`, and `delay`. Avoid long unbounded loops; clean up event connections, instances, and tasks on teardown.
- `require(ModuleScript)` is cached for the DataModel lifetime. During bridge edits, use the documented replacement/fresh-require path where fresh module state is required.
- Do not use `loadstring`, `getfenv`, or `setfenv` for routine application code. Dynamic environments can defeat static reasoning and optimization assumptions.

## Type and API patterns

- Annotate public module boundaries and state records; keep local inference for obvious expressions. Use optional types (`T?`) and refine with explicit nil checks before access.
- Use `typeof(value)` to refine Roblox datatypes and `type(value)` for primitive Lua values. Validate table fields individually; a table annotation is not runtime validation.
- Model finite state with string literal unions where practical, and centralize shared definitions rather than duplicating types.
- Avoid mutating a table through incompatible inferred shapes. Define the record shape first or use a deliberate type alias; prefer read-only interfaces for consumers that should not mutate shared configuration.
- Don't blindly cast through `any`. A false annotation can mislead the analyzer and, in `--!native` code, may cause specialization assumptions to miss and fall back. The Developer Forum discussion is community guidance, not a guarantee of a performance result; benchmark the actual server workload before adopting `--!native`.

## Performance and compiler directives

Use clarity first. Luau's compiler recognizes common table iteration idioms and applies optimizations; rewriting loops based on folklore is not justified without profiling. `--!optimize 2` changes compiler optimization level, but the Developer Forum notes that Studio/live defaults may differ; it is not a universal speed switch. `--!native` is for measured CPU-heavy server functions, not UI, network, or ordinary API-bound code. Type annotations under native codegen must be correct. Never claim an optimization from source appearance alone; profile representative workloads.

## References

- Roblox Developer Forum, **[Luau's New Type Solver — General Release](https://devforum.roblox.com/t/general-release-luau%E2%80%99s-new-type-solver/4084991)** (November 2025): rollout, solver changes, known limitations, and migration guidance.
- Roblox Developer Forum, **[Luau, Optimizations and Using them consciously](https://devforum.roblox.com/t/luau-optimizations-and-using-them-consciously/3631483)** (April 2025): bytecode/compiler-level optimization discussion. Treat benchmarks as context-specific.
- Roblox Developer Forum, **[What are the !native, !optimize and such other lines?](https://devforum.roblox.com/t/what-are-the-native-!optimize-and-such-other-lines/3740028)** (June 2025): community discussion of directives and why optimization claims require measurement.
- Official compiler releases: [Luau 0.748](https://github.com/luau-lang/luau/releases/tag/0.748). Platform installers verify release archive SHA-256 before replacement.
- Repository engineering skill: `.claude/skills/roblox-luau-systems/SKILL.md`.
