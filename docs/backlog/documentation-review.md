# Reference docs that state intent, not a retelling of the code

## What it is

A review of the reference docs in `docs/` against one question: does each passage say something the code
cannot? The code is the source of truth for what it does. A reference doc earns its text by stating what
the code is for and what it must not break:

- the goal, and what the code is trying to accomplish
- what it is concerned about: the failure that would go unnoticed, the case that looks fine and is not
- decisions about behavior ("a `DR` / `CR` suffix wins over a sign", "a malformed cell is refused, never
  guessed", "lateness is measured against data freshness"). The code carries each one out, but it cannot
  say the choice was deliberate, and one decision often governs several code paths. Kept as a list a
  reader can go through, a decision that is wrong is visible as something to fix
- contracts a caller or a callee relies on, and invariants the data must keep
- a design pattern being followed, and why it makes the result better

Anything else is a copy of the code that goes stale without anyone noticing. Checking a doc against the
code then becomes checking that the code keeps the doc's expectations, not that the doc still describes
it.

The case for it, from the doc-conformance pass on `building-a-connector.md`: of the eight mismatches it
found, one came from a stated goal and caught a real defect (a dropped foreign-currency row reported
nowhere), one from a contract, and six from passages retelling the code. None of those six mattered to a
caller, because the contract each one illustrated still held.

**Where it stands:** `architecture.md` and `scale-and-limits.md` have been through all four steps of the
method below: rewritten, with what they moved now in code comments and the citations to them repointed.
`data-model.md` is being taken next, ahead of `security-model.md`, a section at a time: *Core hierarchy*,
*Owners*, *Accounts*, *Transactions*, *Categories* and *Filtering transactions* are done. *Rules* has been through
step 3: it is rewritten, with the approved moves made, and waits for the user's review.

## Scope

The reference docs, which describe code that exists: `architecture.md` (taken first, as the one likeliest
to have drifted into retelling), then `scale-and-limits.md`, `security-model.md` and `data-model.md`.
`data-model.md` (about 40,000 words) goes a section at a time.

Every other doc is outside this review. A manual for building something new (`building-a-connector.md`)
or for running an instance (`operations.md`, `releasing.md`) is read by someone who acts without the code
at hand, so its rules and procedures are its content, not a copy of the code; nor are the agent-guidance
docs or the indexes reviewed here.

## The questions, as they stand

A first statement, refined by a trial on three `data-model.md` sections (*Amount and sign*, *Rule hygiene
columns*, *Signals*), a step-1 pass on `building-a-connector.md` that showed a manual needs a different
test, and the step-1 pass on `architecture.md` (maps, generated lists, a decision held in two docs).
Expected to change again over the first few docs.

The questions apply to claims about the system. A reader aid (contents, a table of which sections apply
where) is not a claim; it stays while it is accurate.

A map of the code is a reader aid too: it guides someone deciding where something new should live. Keep
one, at the level of a subsystem and its entry module or directory, and write it as a guide (examples,
general terms), never as an inventory: it may happen to list everything, but nothing should rely on it
doing so. The per-subsystem file bullets (*Backend:*, *Frontend:*, *Storage:*) go; a line that states a
rule ("`api.js` is the one API wrapper"; a schema change touches `init_db` and registers a migration)
stays as the rule.

1. **If the code changed what this passage says, would that be a bug or a refactor?** A bug: it is a
   decision, contract or invariant. A refactor: it retells the code, and it goes.
2. **Does the rule reach beyond one module?** If not, its home is the comment at that code
   (`code-commenting-style.md`: the module's system comment, or the routine's), with its reason, and the
   doc at most names it and points there. The doc holds the larger pattern the code is part of and a
   concern that shows only across modules. A doc copy of a one-module rule goes once anything only the doc
   said is in the comment.
3. **Does a retelling carry a contract?** Rewrite it as the contract rather than cutting it. "Every
   apply site and the seed attribute a row through `effect_rule_ids` and `bump_rule_effect_dates`" (as
   `data-model.md` once put it) is the duty that a new apply site credit the rule; "restore refuses with a 409" is "restore never creates a
   second live rule for a matcher", and the status code is the retelling.
4. **Is an identifier a pointer or the content?** One name per claim, to find where the code keeps it,
   stays. Functions walked through in order, column lists, file paths for each step and which stage does
   a step go. A number that is a setting goes ("within two days"); a number that is the reason stays (a
   commit costs ~1 ms against a ~1 s request; a guide said 90 days and the server allows 45).
5. **Is an example evidence, or a pointer to code?** An example from one source stays when it shows a rule
   is real or how its failure looks (SimpleFIN's required `posted` reading `0` and landing in 1970); it
   goes when it only shows which code does the work.
6. **Is it a list the code generates?** The doc states the purpose or rule and any deliberate exception,
   and the members are the code's. The demo gate's purpose is that nothing non-demo enters the ledger
   while demo data is loaded, so every path that brings data in takes it, a new one included; which paths
   do today is not listed. Attaching a document is not gated, and says why, because an unrecorded
   exception reads as a gap.
7. **Does it belong here, or somewhere else?** Each decision has one definitive home, in another doc or
   under another heading of the same one. Another place may repeat it where it helps the reader there, citing
   the home; a repeat without a citation is what drifts.
8. **Is a measurement the reason for a decision?** Keep the decision, the figure that justifies it, and
   what would reopen it. How the figure was reached, and what it was before a fix, go.

9. **Could someone break this rule without noticing?** That is likely where the rule spans several places, or
   holds a list that a new feature has to join. A test that fails on omission holds it better than the text
   does, since nobody has to remember to check. Name the test beside the rule. Where there is none, propose
   one at step 2, or say why a test cannot judge it. `services/rule_fields.py` and its test are the model.
10. **Is it an alternative that was turned down?** It goes, unless it belongs to a policy choice that reasonable
   people would make differently. Then the options and the case for each stay beside the rule in force, because
   a later reversal starts from them (`collaboration-notes.md` → *Working on the Code*). *Rules and hand edits*
   is the model.

### Coverage

`data-model.md` is also checked the other way: is every table that exists described? For each table, in it
or in the doc it points to:

- what a row is
- the relationships with other tables that matter
- the access patterns that matter: an order that has to be kept, a write that has to go through one
  function
- the query patterns that matter, where the obvious form misses an index or gets a poor plan
- whether it is the source of truth or derived, and whether a backup carries it
- a rule the schema cannot enforce

This is a minimum. A column is described only where its name does not make it obvious, including what NULL
means where that is not evident. A JSON column's contents count as columns.

### Wording

Data and code do not talk or decide. Use the literal verb: "nobody has set an owner", not "nobody has said";
"tests whether two owners are compatible", not "asks whether"; a type "indicates" a wallet, it does not
"decide" it. The later `data-model.md` sections still have wording of this kind to fix as each is rewritten.

A heading names its subject and nothing more: "Attributes", not "Attributes — filtering by what a row is"; "Filter
facets", not "One facet registry, both halves". Repoint the citations when one is renamed.

### Rules: the result of step 1

The input to step 2, which shows the user the proposed text before anything is rewritten. Delete this section
when *Rules* is done.

**Moves the user approved:**

- *Concurrent writes* goes to `architecture.md`, beside the passage on inline edits being fire-and-forget,
  cut to the point that the last write to one field wins.
- *How an existing transaction's category can change* goes to *Transactions*, after *Category provenance*. The
  heading stays the same, because code and `architecture.md` cite it by name.
- *Tags* becomes a top-level section of `data-model.md`, since categories and accounts give tags too. It needs
  a line in *Contents* and in `docs/README.md`.

**By subsection:**

| Subsection | Keep | Goes, or moves to a comment |
| --- | --- | --- |
| *Introduction* | what a rule is; every condition and action declared once in `services/rule_fields.py`, with a test that fails on omission | |
| *The matcher* | matching only the names as they arrived; every alternative sharing the filters; refusing an over-long list; failing closed on an older build; a rule with no text needing a scope; account type rather than `source_kind` | the JSON shapes and parsing, already in `categorizer.py`; re-applying after an account change becomes a pointer to *Changing an account's settings* |
| *One rule per matcher* | the invariant and why; duplicate, mergeable, conflict; a merge keeping the survivor's priority and moving the series | parameter names, what the callers do |
| *Precedence* | the order and the reason for each term; a priority change applying at once | the SQL expressions, the list of users of the ordering |
| *How matching rules combine* | nearly all of it | function names beyond one pointer |
| *Rules and hand edits* | the policy and its alternatives (question 10) | the list of apply paths |
| *Rule checkup* | what makes a pair arbitrary; a priority settling it; what can be dismissed and when that lapses; when a rule may be offered for deletion; a recorded conflict being tested again on read | the account of each kind of finding, already in the `rule_overlaps.py` docstring |
| *Rule alerts* | an arrival and not a match; turning it off forgets; a rule edit does not; why hits are backed up | the list of ingest paths, reworded as the duty a new one has |
| *Rule hygiene columns* | the effect date being the transaction's and only moving forward; what counts as use; what the trash keeps | the 409, the endpoint; the active-category rule becomes a pointer to *Categories* |
| *How rules come into being* | every path going through the matcher check; bulk creation being reviewed first | "Four paths", which leaves out the rule editor |
| *Concurrent writes* | last write wins on one field | the rest; it moves, as above |
| *How an existing transaction's category can change* | the table; rows a link holds; why `import` is not locked; `cleared`; retain and reconcile | the walk through endpoints and functions; it moves, as above |
| *Tags* | the sources, blocks, a merged account's tags lying dormant | the paragraph on endpoints, already in `architecture.md`; it moves, as above |

**Stale, to cut without choosing a side:** "Every path that applies the rules credits the rules it applied,
through `RulePass`". A single-rule apply credits its rule directly, for every row it matches, including one
where another rule wins.

**Not said, to add:** what `rule_tag` and `tag` hold; that rules and their tags are the source of truth and
backed up; that the schema does not enforce one live rule per matcher, so every write that could break it calls
`live_rule_with_matcher`.

**Citations to repoint** are found by searching code and docs for each heading by name. The help pages have
anchors with some of the same names (`how-rules-come-into-being`, `rule-alerts`), which are not these.

### Found so far, for later sections of data-model.md

Noticed while working on earlier sections. Check each against the code when its section comes up.

- **Tables not described:** `restore_state` (written in the same transaction as the restored ledger, and never
  backed up), `sign_in_session`, `vault_slot`, `app_setting`, `tenant`. `db_meta` and
  `import_workflow_state` are named but never said to hold what. The login and vault tables may belong in
  `security-model.md`, with a pointer.
- **Columns to judge in their sections,** because the name may not be enough:
  `recurring_series.expected_amount`, `connection.captured_fields`, `connection.realtime_balances`,
  `csv_import_profile.amount_convention`, `enrich_from_source`, and the `watch_purge_*` columns.
- **JSON columns** (`column_map`, `config_snapshot` and the rest) have not been checked for described contents.
- ***Rule-backed series*** (Recurring series): a rule-backed series holding a charge counts as its rule being used
  (`last_effect_date`), which only *Rule use, trash and cleanup* says.
- ***Signals*** says `recurring_signal_dismissal` is the signals' only stored state. The table also holds
  dismissals of the rule checks and of balance findings, which *Balance reconciliation* says.
- ***Rule suggestions*:** whether a merchant is split by owner is worked out partly from existing rules, and
  that query (`_generate_rule_suggestions`) also reads rules in the trash. Ask the user whether it should.

To repeat the coverage check, create an empty ledger and control database in a scratch directory with
`init_db` and `init_control_db`, list the tables and columns, and search the docs for each name.

Moving a retelling to a comment happens only when it would pass `code-commenting-style.md` at that site,
after checking the code and its callers agree with it; otherwise it is deleted.

The trial suggests `data-model.md`, mostly decisions already, will lose less than its size implies; the
work there is more rewording than cutting.

## Method

Per doc, the clean-up procedure already used on several docs, each step waiting for a go:

1. Read the whole doc and classify each passage by the questions above, without writing.
2. Show what would stay, what is reworded as a contract, what goes and what moves to a code comment.
3. Rewrite the doc, then stop for review.
4. Move what step 2 rehomed to its new place, fix citations in code and docs, and fix any instruction
   wording that fed the bloat.

**For the first few docs, step 1 also refines the questions.** Where a question cannot decide a passage,
or the user's verdict differs from its answer, revise the question here before step 2, and re-check the
earlier verdicts against the revision. The questions are written down as settled only once a doc goes
through without changing them.

**A mismatch between a doc and the code** goes to the user as usual (`AGENTS.md` → *When the docs and the
code disagree*) when question 1 says the passage was a decision. Only a passage it calls a retelling is
cut without choosing a side.

## Owed

- **When the review is done,** move the settled questions into the repo beside the other agent guidance
  as a reusable review prompt, so the next pass over a doc starts from them.
