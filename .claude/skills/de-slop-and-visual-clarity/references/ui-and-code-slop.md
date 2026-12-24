# UI Structure & Code Slop

Prose slop is words. This reference covers the other two surfaces agents
generate: Roblox UI structure and Luau code. `de_slop_audit` checks both
with the same tiered reporting (Tier 1 = fix before shipping, Tier 2 =
rewrite the cluster, Tier 3 = weak signal, act on piles). Geometry across
viewports stays with `audit_ui_layout`; compiler sanity stays with
`luau_check`. This layer judges whether a human would call the result
generated filler.

## UI structure patterns

Run an inline spec before building it: `de_slop_audit {uiSpecs:[<tree>],
includeStudio:false}`. Tree shape matches prefabs and Studio trees
(`{className, name, properties, children}`). `includeStudio:true` also
runs the same checks over the live StarterGui tree.

| Pattern | Tier | Threshold | Fix |
|---|---|---|---|
| `emoji_in_ui_text` | 1 | Any emoji in `Text` | Icon child (`ImageLabel`) or plain words. Emoji render differently per device and read as decoration, not meaning |
| `placeholder_copy` / `default_placeholder_text` | 1 | "Lorem ipsum", "Sample Text", or untouched defaults ("TextLabel", "TextButton") | Write the real words; an untouched default is proof nobody looked |
| `unreadable_contrast` | 1 | Text vs background contrast below 3.0 | Raise luminance distance; check with `audit_ui_layout` too |
| `gradient_wash` | 2 | 2 or more `UIGradient` instances in one tree | One gradient is a design choice. Walls of them are slop: flat surface, `UIStroke`, done |
| `low_contrast_text` | 2 | Contrast 3.0 to 4.5 | Dim text on dark UI fails outdoors and on cheap screens; lift the color |
| `rainbow_neon_color` | 2 | Fully saturated rainbow hues (saturation and value both maxed) on fills or text | Pick a hue from the theme; pure rainbow reads as a placeholder palette |
| `oversized_ui_text` | 3 | `Text` over 90 chars on one label | Split into short lines or move copy to a tooltip/objective (75 char budget) |
| `all_caps_shouting` | 3 | 12+ letters, all caps | Sentence case with a bigger `TextSize` or bold weight |
| `tiny_text` | 3 | `TextSize` under 12 without `TextScaled` | 12px is the floor on mobile; scale with `UIScale` instead |
| `tiny_tap_target` | 3 | Button under 28x28 offset pixels | 44px minimum touch target; grow the hit area, keep the visual pill small if needed |
| `icon_free_buttons` | 3 | 3+ buttons, none with an icon child | One icon per primary action (`ImageLabel` badge) |
| `hud_dense` | 3 | 12+ text-bearing elements under one ScreenGui | HUD budget is 4 data points; move the rest to menus |
| `absolute_position_sprawl` | 3 | 6+ direct children, no layout class anywhere in the subtree | `UIListLayout`/`UIGridLayout` plus `UIScale`; hand-placed pixels break at other resolutions |

Contrast is only judged when both colors are present and the background is
mostly opaque. Transparent panels over gameplay are the game's problem to
solve with a scrim, and the audit says so by staying silent.

## Code patterns

Run every generated snippet before `write_script`/`execute_luau`:
`de_slop_audit {codeTexts:[<source>], includeStudio:false}`. With
`includeStudio:true` (default `scanScripts:true`), Script, LocalScript,
and ModuleScript sources in ServerScriptService and StarterPlayer get the
same pass, bounded at 40 scripts.

| Pattern | Tier | Signal | Fix |
|---|---|---|---|
| `placeholder_code` | 1 | "Lorem ipsum", "TODO: implement", "your code here", "Not implemented" | Write the logic or cut the feature; a shipped stub is a lie in code form |
| `empty_function_stub` | 1 | `function f() end` one-liners | Implement it or delete it and its call sites |
| `busy_loop_no_yield` | 1 | `while true do` with no `task.wait`/`wait`/heartbeat in the next 12 lines | A yielded loop or an event connection. An unyielded infinite loop freezes the frame |
| `leftover_debug_prints` | 2 | 4+ `print(` calls | Delete debug prints, or route through one logger behind a flag |
| `emoji_in_code` | 2 | Emoji in comments, strings, names | Plain comments. Emoji in code reads as generated decoration and breaks text tooling |
| `dead_branch` | 2 | `if false then` / `if true then` wrappers | Delete the dead side; version control remembers the rest |
| `comment_wall` | 3 | Comment lines over 35% of a 20+ line file | Comments explain why. Narrating what (restating the next line) is noise |
| `commented_out_code` | 3 | Block comments or comment runs holding 5+ lines of code | Delete; git history is the archive |
| `overlong_line` | 3 | Lines over 140 chars | Wrap or extract a helper; reviewers cannot read a banner ad |
| `deep_nesting` | 3 | Indent depth over 5 levels | Early returns and helper functions flatten the pyramid |
| `repeated_magic_string` | 3 | Same literal 4+ times | One `local` constant at the top names it once |

## Sanity checks (always on for code)

Every code analysis carries a `sanity` block from `check_luau_source`:
compiler syntax result, undefined globals, and whether the toolchain ran
(`backend`). When no Luau binary is available the block says so plainly
instead of pretending the check passed. Pattern checks above are pure
Python and always run.

## Workflow

1. Before `build_tree`/`spawn_prefab`/`generate_ui_theme_pack` output ships:
   `de_slop_audit {uiSpecs:[<tree>], includeStudio:false}`, then
   `audit_ui_layout` for geometry.
2. Before `write_script`/`execute_luau`: `luau_check` for syntax, then
   `de_slop_audit {codeTexts:[<source>], includeStudio:false}` for slop.
3. After building in Studio: `de_slop_audit {includeStudio:true}` re-checks
   the live tree and script sources.
4. Tier 1 to zero before the build counts as done. Tier 2 clusters get a
   rewrite pass, not deletions alone.
