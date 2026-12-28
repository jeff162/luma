# Reviewing a Reference Doc

How to review a reference doc in `docs/` so that it states what the system is for and what must hold,
rather than retelling the code. For whoever is asked to review one, and useful when writing a new section.

It applies to the docs that describe code that exists: `architecture.md`, `data-model.md`,
`security-model.md` and `scale-and-limits.md`. A manual (`building-a-connector.md`, `operations.md`,
`releasing.md`) is read by someone acting without the code at hand, so its rules and procedures are its
content and not a copy of the code. Agent guidance and indexes are outside it too.

## Contents

- [What a reference doc is for](#what-a-reference-doc-is-for)
- [The questions](#the-questions)
- [Coverage](#coverage)
- [Wording](#wording)
- [Method](#method)

---

## What a reference doc is for

The code is the source of truth for what it does. A doc earns its text by stating what the code cannot:

- the goal, and what the code is trying to accomplish
- what it is concerned about: the failure that would go unnoticed, the case that looks fine and is not
- decisions about behavior ("a `DR` / `CR` suffix wins over a sign", "a malformed cell is refused, never
  guessed"). The code carries each one out, but cannot show that the choice was deliberate, and one decision
  often governs several code paths. Kept as a list a reader can go through, a wrong decision is visible as
  something to fix
- contracts a caller or a callee relies on, and invariants the data must keep
- a design pattern being followed, and why it makes the result better

Anything else is a copy of the code that goes stale without anyone noticing. With the copies gone, checking a
doc against the code means checking that the code keeps the doc's expectations.

## The questions

They apply to claims about the system. A reader aid (contents, a table of which sections apply where) is not a
claim, and stays while it is accurate.

A map of the code is a reader aid too: it guides someone deciding where something new should live. Keep one
at the level of a subsystem and its entry module or directory, written as a guide with examples, never as an
inventory. Lists of the files behind each subsystem go; a line that states a rule ("`api.js` is the one API
wrapper") stays as the rule.

1. **If the code changed what this passage says, would that be a bug or a refactor?** A bug: it is a
   decision, contract or invariant. A refactor: it retells the code, and it goes. A deliberate absence
   ("HSTS is not sent", "the ledger is not encrypted") has no code to compare with: an accepted risk or a
   deliberate omission stays, with its reason and what would reopen it.
2. **Does the rule reach beyond one module?** If not, its home is the comment at that code, with its reason
   (`code-commenting-style.md`), and the doc at most names it and points there. The doc holds the larger
   pattern the code is part of and a concern that shows only across modules. The exception is a one-module
   rule that a promise made in the doc rests on, such as a passkey requiring user verification: the doc keeps
   one sentence with the property and a pointer, and the mechanism stays in the comment.
3. **Does a retelling carry a contract?** Rewrite it as the contract rather than cutting it. "Restore refuses
   with a 409" is "restore never creates a second live rule for a matcher"; the status code is the retelling.
4. **Is an identifier a pointer or the content?** One name per claim, to find where the code keeps it,
   stays. Functions walked through in order, column lists and file paths for each step go. A number that is a
   setting goes ("within two days"); a number that is the reason stays (a commit costs about 1 ms against a
   1 s request).
5. **Is an example evidence, or a pointer to code?** An example from one source stays when it shows a rule
   is real or how its failure looks (SimpleFIN's required `posted` reading `0` and landing in 1970). It goes
   when it only shows which code does the work.
6. **Is it a list the code generates?** The doc states the purpose or rule and any deliberate exception,
   and the members are the code's. Nothing non-demo enters the ledger while demo data is loaded, so every path
   that brings data in takes the demo gate; which paths do today is not listed. An exception is listed with
   its reason, because an unrecorded one reads as a gap.
7. **Does it belong here, or somewhere else?** Each decision has one definitive home, in another doc or
   under another heading of the same one. Another place may repeat it where it helps the reader there, citing
   the home; a repeat without a citation is what drifts.
8. **Is a measurement the reason for a decision?** Keep the decision, the figure that justifies it, and
   what would reopen it. How the figure was reached, and what it was before a fix, go.
9. **Could someone break this rule without noticing?** That is likely where the rule spans several places, or
   holds a list that a new feature has to join. A test that fails on omission holds it better than the text
   does, since nobody has to remember to check. Name the test beside the rule. Where there is none, propose
   one, or give the reason a test cannot judge it. `services/rule_fields.py` and its test are the model.
10. **Is it an alternative that was turned down?** It goes, unless it belongs to a policy choice that
    reasonable people would make differently (`AGENTS.md` → *Obstacles and owed decisions*).

## Coverage

A review also looks for what is missing. For `data-model.md` that means every table that exists, described in
it or in the doc it points to:

- what a row is
- the relationships with other tables that matter
- the access patterns that matter: an order that has to be kept, a write that has to go through one
  function
- the query patterns that matter, where the obvious form misses an index or gets a poor plan
- whether it is the source of truth or derived, and whether a backup carries it
- a rule the schema cannot enforce

This is a minimum. A column is described only where its name does not make it obvious, including what NULL
means where that is not evident. A JSON column's contents count as columns.

To check, create an empty ledger and control database in a scratch directory with `init_db` and
`init_control_db`, list the tables and columns, and search the docs for each name.

## Wording

Data and code do not talk or decide. Use the literal verb: "nobody has set an owner", not "nobody has said";
"tests whether two owners are compatible", not "asks whether"; a type "indicates" a wallet, it does not
"decide" it.

A heading names its subject and nothing more: "Attributes", not "Attributes — filtering by what a row is".

## Method

Each step waits for a go. A long doc goes a section at a time.

1. **Read the whole doc and classify each passage** by the questions, without writing. Check its claims
   against the code.
2. **Show the outcome before writing:** what stays, what is reworded as a contract, what goes, what moves to a
   code comment, and any test proposed.
3. **Rewrite the doc, then stop for review.**
4. **Finish what the rewrite touched.** Move the rehomed text, repoint every citation in code and docs, and fix
   any instruction wording that fed the bloat. Then run `node scripts/check-doc-contents.js --write` and
   `npm run lint` from `frontend/`.

**A mismatch between the doc and the code** goes to the user (`AGENTS.md` → *When the docs and the code
disagree*) when question 1 makes the passage a decision. Only a passage it makes a retelling is cut without
choosing a side.

**Before moving a retelling to a comment**, look for it there, since it usually already is. Move it only when it
passes `code-commenting-style.md` at that site and the code and its callers agree with it; otherwise delete it.

**When a question cannot decide a passage**, or the user's verdict differs from its answer, propose the change
to the question at step 1 and update it here.
