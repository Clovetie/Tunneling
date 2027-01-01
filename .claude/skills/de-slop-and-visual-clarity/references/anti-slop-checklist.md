# Anti-Slop & Visual Clarity Audit Checklist

## 1. Banned AI Punctuation & Connector Tokens (Flagged by `de_slop_audit`)

| Slop Category | Banned Tokens / Patterns | Clean Game-Ready Replacement |
|---|---|---|
| **Em-Dashes** | `—` (`\u2014`), `–` (`\u2013`), ` -- ` | Use `·` for HUD badges, `:` for key/value, or `.` for sentences |
| **Academic Connectors** | `Moreover`, `Furthermore`, `Additionally`, `Consequently`, `Nevertheless`, `Nonetheless`, `Henceforth` | Delete entirely; start directly with the verb or noun |
| **LLM Cliché Nouns/Verbs** | `delve`, `tapestry`, `testament`, `symbiotic`, `kaleidoscope`, `beacon of`, `embark on a journey`, `unleash your` | Concrete nouns & verbs (`open`, `strike`, `unlock`, `craft`, `survive`) |
| **Rhetorical Framing** | `"It's not just X, it's Y"`, `"Whether you're a X or a Y"`, `"Let's dive in"` | State the mechanic or reward directly |

## 2. Visual Hierarchy & HUD Density Targets

| Metric | Target | Why |
|---|---|---|
| **Max words on a `TextButton`** | `1–3 words` | Players scan buttons in `< 150ms`; sentences slow reaction time |
| **Max characters on a `TextLabel` (HUD)** | `<= 65 chars` | Prevents `TextScaled` from shrinking font below readable `11px` on mobile |
| **Icon-to-Button Ratio** | `>= 1 icon per primary action` | Icons communicate action category before text is read |
| **3D Mesh Ratio (`MeshPart` / Props)** | Prioritize `spawn_kit_mesh` / `.rbxmx` | Eliminates "AI greybox block-slop" in 3D environments |

## 3. UI Structure (flagged by `de_slop_audit` `uiSpecs` / live StarterGui scan)

| Slop Pattern | Threshold | Clean Replacement |
|---|---|---|
| **Gradient washes** | 2+ `UIGradient` in one tree | Flat surface + `UIStroke` separator |
| **Emoji / placeholder copy** | Any emoji in `Text`; "Lorem ipsum" or untouched "TextLabel" defaults | Icon child + real words |
| **Contrast** | Text/background below 4.5 (below 3.0 is unreadable) | Raise luminance distance; verify with `audit_ui_layout` |
| **Rainbow fills** | Saturation and value both maxed | A theme hue |
| **Tap targets / text size** | Button under 28px offset; `TextSize` under 12 | 44px targets; 12px floor or `UIScale` |
| **HUD density / sprawl** | 12+ text elements per ScreenGui; 6+ children, no layout class | 4 data points on HUD; `UIListLayout` + `UIScale` |

## 4. Code (flagged by `de_slop_audit` `codeTexts` / Studio script scan)

| Slop Pattern | Threshold | Clean Replacement |
|---|---|---|
| **Placeholders & stubs** | "TODO: implement", "Not implemented", `function f() end` | Write the logic or cut the feature |
| **Busy loop** | `while true do` with no yield in the next 12 lines | `task.wait` loop or an event connection |
| **Debug prints** | 4+ `print(` calls | Delete, or one logger behind a flag |
| **Emoji / dead branches** | Emoji anywhere; `if false then` wrappers | Plain comments; delete the dead side |
| **Walls** | Comments over 35% of file; commented-out code blocks; lines over 140 chars | Explain why, not what; history keeps old code |
| **Magic strings** | Same literal 4+ times; nesting over 5 deep | Named constant; early returns and helpers |
