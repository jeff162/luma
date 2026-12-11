# Topic docs that state intent, not a retelling of the code

## What it is

A review of the topic docs in `docs/` against one question: does each passage say something the code
cannot? The code is the source of truth for what it does. A doc earns its text by stating what the code
is for and what it must not break:

- the goal, and what the code is trying to accomplish
- what it is concerned about: the failure that would go unnoticed, the case that looks fine and is not
- contracts a caller or a callee relies on, and invariants the data must keep
- a design pattern being followed, and why it makes the result better

Anything else (function and constant names walked through in order, column lists, counts, thresholds,
which stage does a step) is a copy of the code that goes stale without anyone noticing. Checking a doc
against the code then becomes checking that the code keeps the doc's expectations, not that the doc still
describes it.

The case for it, from the doc-conformance pass on `building-a-connector.md`: of the eight mismatches it
found, one came from a stated goal and caught a real defect (a dropped foreign-currency row reported
nowhere), one from a contract, and six from passages retelling the code. None of those six mattered to a
caller, because the contract each one illustrated still held.

**Where it stands:** not started. The questions above are a first statement and are expected to be
refined as the review goes. Owed as part of it:

- where the principle is recorded (`docs/README.md`, `AGENTS.md`, each doc's *What belongs here*); the
  *Doc conformance* method in [`code-health-audits.md`](code-health-audits.md) already follows it, and
  a doc's second conformance pass waits for its review here
- which docs to take first, and in what order
- how it changes the handling of a mismatch between a doc and the code (`AGENTS.md` → *When the docs and
  the code disagree*): a mismatch with a stated goal or contract is a question for the user, while a
  stale retelling of the code is a passage to cut rather than a side to choose

**When the review is done,** save the questions it settled on as a reusable review prompt, so the next
pass over a doc starts from them. Where it lives is part of the decision: in the repo beside the other
agent guidance, or under `data/`, which is not tracked.

## Method to start from

The clean-up procedure already used on several docs, each step waiting for a go:

1. Read the whole doc and report what kinds of content it mixes.
2. Show what would stay, what goes and what moves to a code comment, before writing.
3. Rewrite the doc, then stop for review.
4. Move what step 2 rehomed to its new place, fix citations in code and docs, and fix any instruction
   wording that fed the bloat.

Before moving a claim into a comment, check the code at that site and its callers still agree with it.

## Known candidates

- **`building-a-connector.md`** has had a light pass only. Most of it is concerns and contracts; layered
  on top are SimpleFIN and PayPal mechanics, the zero-amount table that copies
  `services/source_capabilities.py`, the pending-pairing thresholds, and the marketplace's file-by-file
  build order. Roughly a quarter to a third of its words.
