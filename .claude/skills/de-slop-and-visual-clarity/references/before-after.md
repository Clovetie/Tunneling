# De-Slop: Before / After (worked examples)

Each example: the slop version, what the audit flags, the rewrite, and why
the rewrite wins. Pattern: audit first (`de_slop_audit {texts:[...],
includeStudio:false}`), fix Tier 1, rewrite Tier 2 clusters, re-audit.

## 1. NPC quest dialogue (in-game UI text)

**Before:**
> "Furthermore, the generator — a vital beacon of hope in this seamless
> realm — requires your immediate attention! It's not just a machine,
> it's the heartbeat of our colony. Let that sink in."

Audit: `formal_transition` (Furthermore), `em_dash` ×2, `focal_word`
(realm), `inflated_term` (seamless), `binary_contrast` (not just... it's),
`emphasis_crutch` (Let that sink in). Verdict: clustered.

**After:**
> "Generator 2 is offline. Flip the basement breaker, then hold the
> starter for three seconds."

Why: facts a player can act on. Character budget respected; zero tells.

## 2. HUD tooltip

**Before:**
> "Stamina: delve into the depths of your endurance with this robust and
> comprehensive overview of regeneration mechanics, highlighting its
> seamless integration."

Audit: `focal_word` (delve), `inflated_term` (robust, seamless),
`participial_tail` (highlighting...), wall-of-text (>90 chars).

**After:**
> "Stamina regenerates at 12/s. Sprint drains 8/s."

Why: numbers, not adjectives. Fits the tooltip budget.

## 3. Documentation paragraph

**Before:**
> "It's worth noting that the bridge leverages a robust architecture to
> seamlessly facilitate communication between agents and Studio. Studies
> show this may potentially help teams collaborate more effectively,
> underscoring the importance of structured coordination. In conclusion,
> this serves as a testament to modern tooling. I hope this helps!"

Audit: `throat_clearing` (it's worth noting, in conclusion),
`corporate_verb` (leverage, facilitate-class), `inflated_term` (robust,
seamless), `vague_attribution` (studies show), `hedge_stack`
(may + potentially), `participial_tail` (underscoring...),
`copula_avoidance` (serves as), `significance_inflation` (testament to),
`chatbot_residue` (I hope this helps). Tier 1 + Tier 2 cluster.

**After:**
> "The bridge is one HTTP server (`server.py`) plus one stdio server
> (`mcp_server.py`) over a shared job queue. Agents enqueue jobs; the
> Studio plugin polls, executes one job per ChangeHistoryService
> recording, and posts results back. Two agents can share one Studio:
> the queue hands each job to exactly one poller."

Why: named files, named mechanisms, a checkable claim. Every sentence has
a subject doing something.

## 4. Commit / PR message

**Before:**
> "This change delves into the realm of performance, leveraging a
> seamless pipeline to robustly streamline asset handling. It's not just
> an optimization — it's a paradigm shift. Buckle up!"

Audit: `focal_word`, `corporate_verb`, `inflated_term`, `binary_contrast`,
`em_dash`, exhortation ("Buckle up").

**After:**
> "Cache `tools/list` on the bridge and gzip responses over 4KB.
> Measured: 47KB on the wire instead of ~195KB. No schema change."

Why: the number is the argument. A reviewer can verify it in one command.

## 5. Chat reply to the operator

**Before:**
> "Great question! You're absolutely right to push back on this. Let me
> walk you through the tapestry of trade-offs here — it's worth noting
> that both approaches have merit..."

Audit: `sycophancy` ×2, `meta_commentary`, `focal_word`,
`throat_clearing`.

**After:**
> "Pushback noted. Option A keeps the queue in memory (simpler, lost on
> restart). Option B writes `jobs.json` atomically (survives restarts,
> +200ms per claim). I recommend B; say the word and I'll switch."

Why: answers the point, names the trade-off with its cost, ends with a
decision for the operator. No praise needed.

## The five-dimension self-score (before you send)

Rate your rewrite 1–10 on each; below 35/50 total, revise once more:

| Dimension | Question |
|---|---|
| Directness | Statements, or announcements? |
| Rhythm | Varied, or metronomic? |
| Trust | Does it respect the reader's intelligence? |
| Authenticity | Does it sound like a person wrote it? |
| Density | Is anything left that could be cut? |
