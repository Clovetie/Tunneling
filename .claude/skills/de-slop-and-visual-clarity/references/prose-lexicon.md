# Prose Slop Lexicon (Tiered)

Density is the signal, not presence. One "moreover" is human; six tells in
one paragraph is a machine fingerprint. The audit (`de_slop_audit`) scores
pattern density in three tiers — Tier 1 dead giveaways (3 pts), Tier 2
corporate/inflated tells (2 pts), Tier 3 weak signals (1 pt). Fix Tier 1 on
sight, rewrite Tier 2 clusters, and only chase Tier 3 when it piles up.

Phrase lists adapted (MIT) from hardikpandya/stop-slop, the
FeedHive/ai-slop-detector pattern catalogue, and gabelul/slopbuster tiering;
the focal-word list follows Kobak et al.'s excess-word findings (words whose
scientific-prose frequency spiked after LLMs arrived). Examples are ours.

## Tier 1 — dead giveaways

### Sycophancy (praise instead of answering)

- "Great question!" / "Excellent point!" / "Brilliant observation!"
- "You're absolutely right" / "What a thoughtful question"
- "I love this" (as an opener)

Fix: answer the point. Delete the praise; if the idea is good, use it.

### Chatbot residue (the mask slips)

- "I hope this helps!" / "Happy to help" / "I'd be happy to..."
- "Certainly! Here's..." / "As an AI..." / "Let me know if you need anything else"

Fix: end at the last useful sentence. Never apologise for existing.

### Focal words (statistically memorised by models)

- Verbs: delve, delves, delving, underscore(s/d), showcase(s/d)
- Nouns/adjectives: tapestry, realm (as metaphor), meticulously, intricate,
  pivotal, testament

Fix: say the plain thing. "Look at X" beats "underscores the importance of X".
"Kaleidoscope of features" is a wall panel; name the features.

## Tier 2 — corporate & inflated tells

### Corporate verbs → plain verbs

| Avoid | Use instead |
|---|---|
| leverage, utilize | use |
| streamline | simplify, cut |
| elevate, foster, bolster | improve, help, support |
| harness (metaphor) | use |
| navigate (challenges/landscape) | handle, cross |
| deep dive | look, read, check |
| circle back / double down | return to / commit |
| game-changer | what actually changes, with a number |
| seamless | what does it do wrong less often, specifically? |

### Inflated adjectives & significance claims

- seamless, robust, cutting-edge, state-of-the-art, world-class, vibrant,
  crucial/pivotal used as intensifiers instead of facts
- "stands as a testament to", "plays a vital/crucial role", "pivotal moment",
  "rich tapestry", "in today's fast-paced world"
- Copula avoidance: "serves as a bridge" for "is a bridge"; "represents a
  paradigm" for "is a pattern"

Fix: quantify or cut. "Handles 10k players" beats "robust and seamless".

### Throat-clearing openers (announce instead of stating)

- "Here's the thing:", "Here's what/why...", "Let me be clear"
- "It's worth noting that...", "It turns out...", "Needless to say"
- "In conclusion," (usually restates the intro; the sandwich pattern)
- "When it comes to...", "At the end of the day..."

Fix: cut to the point. The sentence after the opener is the sentence.

### Emphasis crutches

- "Let that sink in." / "Make no mistake." / "Full stop."
- "This matters because..." (show the consequence instead)

### Vague attribution & vague declaratives

- "Experts agree", "studies show", "many believe", "research suggests"
  (no source, no number: either cite it or drop the claim)
- "The implications are significant", "The stakes are high",
  "The reasons are structural" (announces importance, names nothing)

Fix: name the specific thing, person, number, or file. If you cannot,
the sentence has no content yet.

## Tier 3 — weak signals (act on clusters)

- Formal transitions: moreover, furthermore, additionally, consequently,
  nevertheless, nonetheless, henceforth. Delete; start with the subject.
- Meta-commentary: "Let me walk you through...", "In this section, we...",
  "As we'll see...", "The rest of this guide explains..."
- Adverb pile-ups: really, just, literally, genuinely, honestly, simply,
  actually, truly, deeply, fundamentally, inherently, inevitably,
  interestingly, importantly, crucially. One is voice; four in a paragraph
  is padding. Cut to the verb.
- Em-dash clusters: one dash is punctuation; three doing different jobs in
  a paragraph is a tell. Period and comma exist.

## What `de_slop_audit` does with this list

- **Report-only analysis** (`analyze_prose_slop`, always on for `texts` and
  Studio strings): every category above with tier, count, line numbers, and
  a one-line fix; plus structural detectors (hedge stacks, binary contrasts,
  participle tails, negative listings, rule-of-three clusters, adverb
  clusters) documented in `structures.md`. Output carries `tierHits`,
  `weightedPoints`, `pointsPer1000Words`, and a verdict (`clean` / `minor`
  / `clustered`). It measures pattern density — never authorship.
- **Safe auto-fixes only** (`sanitize_slop_text`, applied by `autoFix` and
  the UI export de-slop pass): em/en-dashes and double hyphens, the classic
  filler connectors, and leading sycophancy/throat-clearing openers are
  stripped or replaced. Everything else is reported for a human-paced
  rewrite, because deleting a corporate verb mid-sentence needs a verb back.
