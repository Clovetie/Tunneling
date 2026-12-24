# Structural Slop Patterns

Words are half the tell; the other half is scaffolding. These shapes are
what models reach for when they have fluency but nothing specific to say.
Adapted from hardikpandya/stop-slop's structural rules (MIT) and the
public signs-of-AI-writing literature (Graphite's 10k-human vs 90k-AI
study; Wikipedia's AI-writing guide); examples are ours, in game/docs voice.

## Binary contrast ("not X, it's Y")

- "It's not just a tool. It's a mindset." / "The answer isn't X. It's Y."
- "Not because the code is slow. Because nobody profiled it."

Problem: telegraphed reversal. The negation argues against a claim nobody
made, then dramatises the real one. Fix: state Y directly. "The server is
the problem." If the contrast carries real information (this, not that),
keep one instance per piece, maximum.

Detector: `binary_contrast` (Tier 2) — `not just ... it's`, `isn't ... it's`,
`not because ... because`, `doesn't mean ... but actually`.

## Negative listing

- "Not a bug. Not a feature. A checkpoint."
- "It wasn't pressure. It wasn't luck. It was the second controller."

Fix: state the last item. The runway adds no information.

Detector: `negative_listing` (Tier 3).

## Dramatic fragmentation

- "Fast. Simple. Effective." / "You run in. Silence. Then the alarm."

Fragments manufacture profundity. One fragment for rhythm is voice; a
staccato stack is a tell. Fix: complete sentences, varied lengths.

## Rhetorical setups & the colon reveal

- "What if I told you...?" / "Think about it:" / "Here's the secret? ..."
- "And that's okay." (permission nobody asked for)

Fix: make the point. Let the reader conclude.

## False agency (inanimate things doing human verbs)

- "The decision emerges." / "The complaint becomes a fix."
- "The data tells us." / "The culture shifts." / "The market rewards..."

People act; objects sit there. Fix: name the human (or "you"). "Maya cut
the scope on Tuesday" beats "the project evolved". In game terms: "the
quest updates" is fine for a UI label; in prose, say who updates it.

## Passive voice with hidden actor

- "Mistakes were made." / "The feature was shipped." / "It is believed that..."

Sometimes passive is correct (the actor is genuinely unknown or irrelevant).
As a default it drains energy and hides responsibility. Fix: actor first.
Detector note: the audit does not flag passive voice (too many false
positives in technical prose); this is a self-review rule.

## Narrator-from-a-distance

- "Nobody designed this." / "People tend to..." / "This happens because..."

Floating lecturer voice. Fix: put the reader in the room. "You don't sit
down and decide to ship a broken elevator."

## The participial tail

- "..., highlighting its commitment to quality."
- "..., underscoring the importance of testing."
- "..., marking a pivotal moment in the journey."

A tacked-on `-ing` clause that interprets the sentence you just wrote. It
adds analysis-flavoured words and zero facts. Fix: delete it, or replace
it with the fact it gestures at (the number, the name, the date).

Detector: `participial_tail` (Tier 2).

## Hedge stacks & hedge-and-reassure

- "This may potentially help to some extent improve results."
- "While this may vary, generally speaking, in most cases it's worth
  noting that the cache usually expires."

One hedge is honesty. Two or three before the verb is fear of being wrong.
Fix: pick the confidence level the evidence supports, state it once.

Detector: `hedge_stack` (Tier 2) — two or more hedge markers in one sentence.

## Rule of three (the reflex triad)

- "Fast, simple, and powerful." / "Clarity, consistency, and connection."
- Three reasons, three adjectives, three clauses, every single time.

Three is a real rhetorical device; as a default it flattens. Fix: use the
number of items the content actually has (two or four break the spell),
and keep only the adjective that is provable.

Detector: `rule_of_three` (Tier 3) fires on clusters (3+ triads), not
isolated lists.

## Uniform rhythm & the sandwich

- Every paragraph three to four sentences, every sentence ~18 words.
- Intro previews the body; body repeats it; "In conclusion" repeats both.

Fix: vary paragraph length aggressively. Cut the preview and the recap;
let headings and transitions do that work. Detector note: rhythm is
self-scored (see SKILL.md's five dimensions), not machine-flagged.

## Sentence-level tells (self-review)

- Wh-openers as a crutch: "What makes this hard is..." → name the constraint.
- Paragraphs starting with "So" / sentences starting with "Look,".
- Lazy extremes: every, always, never, everyone, nobody, used as vague
  authority. Replace with the specific count or case.
- Quotables: if a sentence sounds like a pull-quote ("And that's when
  everything changed."), rewrite it plain. Quotables are where models
  perform profundity instead of delivering content.
