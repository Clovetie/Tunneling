# De-Slop: what it is, how the bridge detects it, how agents fix it

"Slop" is text that is fluent, structured, and empty: predictable AI tells
in place of content. This page is the knowledge base behind the bridge's
de-slop surface — the `de_slop_audit` tool, the
`de-slop-and-visual-clarity` skill, the entry-prompt rules, and the
shipped-UI gate. Read it once; then follow the entry prompt's DE-SLOPPER
section on every piece of prose you deliver.

## Why models produce it (thirty-second version)

Language models predict likely next words, which pulls writing toward the
most common, safest phrasing for any idea. Helpfulness training layers on
a second set of habits: balance, reassurance, tidy previews and recaps.
The result is measurable. Kobak et al. found hundreds of "excess words"
whose frequency spiked in scientific prose after November 2022 (`delves`
at ~28× baseline). Graphite's study (10,000 human vs 90,000 AI articles,
nine models) found nearly 13,000 measurable tells, some 500× more frequent
in AI text. Wikipedia maintains a *Signs of AI writing* guide for editors.
The tells shift between model versions; the underlying habits — vagueness,
formula structures, upbeat non-commitment — are shared. Density is the
signal: one tell is human, a cluster is a fingerprint.

## The three layers here

1. **Detection — `de_slop_audit`.** Tiered, deterministic analysis (below)
   over inline `texts`, live Studio UI strings, and the mesh-ratio check.
   It measures *pattern density*, never authorship.
2. **Knowledge — the skill + this doc.** Phrase/structure lexicons and
   worked rewrites agents load before rewriting:
   `apply_skill {name:"de-slop-and-visual-clarity"}`, then
   `skill_references` for `references/prose-lexicon.md` (tiered phrases),
   `references/structures.md` (formulas), `references/before-after.md`
   (examples), `references/anti-slop-checklist.md` (HUD/visual budgets).
3. **Discipline — entry prompts + gates.** The DE-SLOPPER section in
   `arena_entry` makes audit-then-rewrite the default workflow for any
   shipped prose. `tools/check_ui_slop.py` (`make deslop`) hard-fails the
   repo's own shipped UI on gradients/glow/emoji-banner patterns and on
   em-dashes/filler copy in `static/` — the same rules, enforced on us.

## The tiers (slopbuster-style weighting)

| Tier | Points | What it catches | Examples |
|---|---|---|---|
| 1 — dead giveaways | 3 | Sycophancy, chatbot residue, focal words | "Great question!", "I hope this helps!", delve, tapestry, realm |
| 2 — corporate/inflated | 2 | Corporate verbs, inflated adjectives, throat-clearing, significance inflation, vague attribution, hedge stacks, binary contrasts, participle tails | leverage, seamless, robust, "it's worth noting", "not just X, it's Y", ", highlighting..." |
| 3 — weak signals | 1 | Formal transitions, meta-commentary, copula avoidance, adverb clusters, rule-of-three clusters, em-dash clusters | moreover, furthermore, "serves as", ", and" triads (×3+) |

`de_slop_audit` returns per-text findings with tier hits, a weighted point
total, points per 1,000 words, and a verdict: `clean` (0), `minor` (isolated
hits), `clustered` (any Tier 1 hit, or ≥6 points — rewrite, don't patch).
One isolated hit is minor; clusters are reported clearly. Fix Tier 1 to
zero, rewrite Tier 2 clusters, chase Tier 3 only when it piles up.

## Auto-fix: what is safe to automate, what is not

`sanitize_slop_text` (used by `autoFix:true` on live Studio UI strings and
by the UI-export de-slop pass) applies only mechanical, meaning-preserving
fixes: em/en-dashes and ` -- ` to the HUD middle dot, classic filler
connectors removed, leading sycophancy/throat-clearing openers stripped,
whitespace normalised, over-length HUD text truncated with an ellipsis.
Everything else — corporate verbs, hedge stacks, binary contrasts — is
*reported*, because removing "leverage" mid-sentence requires a human (or
an agent) to put a real verb back. Rewrites are the agent's job; the tool
keeps score.

## The agent workflow (also in the entry prompt)

1. Write plain first: subject, verb, specific thing, number if you have one.
2. Audit drafts before delivering: `de_slop_audit {texts:[...],
   includeStudio:false}` for docs/dialogue/comments/chat; `includeStudio:true`
   for live UI.
3. Load the skill references for anything beyond Tier 1 deletions.
4. Rewrite clusters, not words: a Tier 2 cluster usually means the
   sentence announces instead of stating (see `structures.md`).
5. Re-audit. Tier 1 = 0 and verdict `clean`/`minor` before you send.
6. Self-score 1–10 on Directness, Rhythm, Trust, Authenticity, Density
   (stop-slop's five dimensions). Below 35/50: revise once more.

Hard rules that survive every rewrite: no em-dashes in shipped copy
(period, colon, or middle dot); no throat-clearing; human subject + active
verb; name the specific thing instead of announcing importance; two items
beat three; trust the reader (cut softening and hand-holding).

## UI structure and code (v8.5)

The same audit now covers the two other things agents generate. UI trees
(prefab/Studio node shape, passed as `uiSpecs` or scanned live in
StarterGui) are checked for gradient washes (2+ `UIGradient`), emoji or
placeholder/default copy, contrast below 4.5 (below 3.0 is Tier 1),
rainbow-saturated fills, text over 90 chars, all-caps walls, `TextSize`
under 12, tap targets under 28px, button clusters with no icons, HUDs
over 12 text elements, and hand-placed sprawl with no layout class.
Geometry across viewports remains `audit_ui_layout`'s job; this layer
judges filler. Luau snippets (`codeTexts`, plus live Script/LocalScript/
ModuleScript sources under `scanScripts`, bounded at 40) are checked for
placeholder markers, empty function stubs, `while true` loops with no
yield in the next 12 lines (a freeze risk, Tier 1), 4+ leftover `print(`
calls, emoji, dead `if false/true` branches, comment walls,
commented-out code, lines over 140 chars, nesting over 5, and string
literals repeated 4+ times. Each code analysis carries a `sanity` block
from the Luau checker (syntax, undefined globals, backend); when no
toolchain exists on the machine it says `unavailable` instead of
claiming a pass. Patterns and fixes: the skill reference
`references/ui-and-code-slop.md`.

## False-positive discipline

The detector flags patterns, not people. Legitimate engineering prose
contains "robust", "additionally", and an em-dash now and then; short UI
strings legitimately use triads ("HP · MP · XP"). The cluster rules
(≥2 hedges in one sentence, ≥3 adverbs, ≥3 triads, any Tier 1 hit) exist
so isolated legitimate usage stays `minor` or `clean`. Never accuse a
text's author based on this output, and never rewrite a human's voice into
uniformity to chase Tier 3 points — density is a maintenance signal, not a
verdict on the writer.

## Sources

- hardikpandya/stop-slop (MIT) — core rules, phrase lists, structural
  patterns, five-dimension scoring. Adapted with attribution in the skill
  references.
- FeedHive/ai-slop-detector — 120-pattern catalogue with IDs (V/S/B
  families); its reporting discipline (list pattern + exact text + fix;
  clusters over isolated hits; no authorship guessing) is adopted here.
- gabelul/slopbuster — three-tier weighted scoring and the two-pass idea
  (remove patterns, then restore voice; our pass two is the self-score).
- Kobak et al. (excess words, 2025) and the focal-words follow-up
  (arXiv:2412.11385) — the Tier 1 word list's statistical basis.
- Wikipedia, *Signs of AI writing*; Graphite's AI-tells study (via
  secondary reporting) — structural tells: corrective framing, participle
  tails, sandwich structure, uniform rhythm.
