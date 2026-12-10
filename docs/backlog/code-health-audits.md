# Periodic code-health audits

## What it is

Three passes to repeat every so often. None changes what users see:

- **Duplicated code.** Find places where one small change has to be made in many near-identical spots,
  and merge them before they drift apart.
- **Docs against code.** Check that the code actually does what a topic doc claims, claim by claim, and
  fix whichever side is wrong.
- **Recomputed on every request.** Find what is worked out afresh on each page load or mutation at a cost
  that grows with the ledger, and decide for each whether it should be stored instead.

**Where it stands:** recurring, never finished. Each has a next scope:

| Audit | Next scope |
| --- | --- |
| [Refactor smells](#refactor-smells) (duplication, shotgun surgery) | the **frontend**, a second pass; the backend has had one, and its oversized import function has since been split into phases |
| [Doc conformance](#doc-conformance) (does the code do what a doc says) | **`security-model.md`**, whose defenses are claims about code paths; `data-model.md` is fully covered, and `architecture.md` has had every name checked but its concurrency rules, sync paging and document ordering only by name |
| [Recomputation at volume](#recomputation-at-volume) (derived on every read, cost grows with the ledger) | never run; the **page-load reads** first |

Verify each change with `cd frontend && npm run lint` and `npm run build`, plus
`backend/venv/bin/python -m pytest backend/tests` for backend changes.

## Refactor smells

A small feature change that has to be made in many near-identical places is **shotgun surgery**; its
cousin is **divergent duplication**, the same shape copy-pasted. This audit finds and retires those
patterns before they spread.

### How to run it

Detection is structural: `jscpd` over `frontend/src` or `backend` for copy-paste blocks, and `semgrep`
(or `ripgrep` on a structural signature) to find every copy and see how far a refactor reaches.
Historical co-change is not useful, because commits are batched.

Then a reading pass ranks the candidates by how often they occur and how safe they are to change. The
rule of three and divergence risk decide most cases (`docs/collaboration-notes.md` → *Code Structure
Preferences*). The output is "do it" or "leave it" for each candidate, not raw hits, and a deliberate
"leave it" is worth recording here.

### Backend: left alone on purpose

From the first backend pass. Literal copy-paste was low (81 runs of five or more identical lines in about
79,000), and the repeated decisions it found are merged. The splits of oversized functions and modules
were a separate pass: `run_import_parsed` is now split into phases, as the sync path was. Each of these
was judged not worth a helper or a split:

- **`RuleCreate` repeats `RulePreview`'s 13 fields.** It could inherit from it; do that when the file is
  open anyway.
- **One-line repeats that differ slightly at each site:** "Transaction not found" lookups, loads of a
  batch's saved import settings, the refusal-message extraction in `watch.py`, the duplicate-candidate
  dicts, and the Tasks link dicts.
- **`init_db` (about 1,300 lines) and `load_demo_data` (about 540).** Long, but one is a schema script and
  the other a straight-line demo builder. Splitting them buys little.
- **`routers/import_export/core.py` as a whole.** `architecture.md` → *Module layout* explains why the
  import logic stays together. Batch history and account grouping could leave it.

### Frontend: candidates left open, each with its trigger

- **Row-patch idiom.** `setX(prev => prev.map(t => t.id === id ? { ...t, … } : t))` appears about ten
  times across seven files. A tiny `updateById(list, id, patch)` would do, but each site is already one
  line and some differ. Extract opportunistically.
- **The four drill detail panels** (`CategoryDetail` / `AccountDetail` / `PeriodDetail` / `TagDetail`)
  share a trend chart, drill list, child `TransactionDetail` and bulk skeleton, and `detailShared.jsx`
  already factors the chrome, paging and range. A full merge has high divergence risk (AccountDetail's
  source-account column and filter are different). Keep extracting into `detailShared.jsx` instead of a
  mega-component.
- **Reference-data fetch.** `useState(null)` plus a cancelled-flag `getX()` effect for a whole-list
  lookup (categories, accounts, owners) in `FilterBar`, `Accounts`, `AmazonImportDialog` and several
  pages. Only tags have a cache (`useTags`). Add a `useTags`-style hook for an entity when another surface
  starts refetching it.
- **Dismiss, undo toast and a "N dismissed" list**, on Recurring signals and Tasks. The storage differs by
  design, so only the presentation would unify. Extract the row / footer / toast trio if a third surface
  grows one.
- **Source-account → local-account mapping grid**, in the CSV import's account step (`ImportExport.jsx`)
  and `ConnectionAccountMapDialog`. The logic is shared (`importAccountMatching.js`,
  `PossibleAccountMatchChooserDialog`, `AccountPicker`) and so is the row-state shape; the markup
  around it is duplicated. Extract the row when a third source of accounts needs mapping, or when the two
  grids start to drift in what a row offers.

### `useTags()` consumers not migrated

The shared `useTags()` hook (`frontend/src/lib/useTags.js`) caches the tag list. These still fetch their
own:

- `TransactionRow.jsx` `TransactionAmountCell`: **leave it.** It is per row, and a subscribing hook there
  would mean thousands of listeners; its lazy fetch on open is right.
- `FilterBar.jsx`: fetches tags with the rest of its reference data (see *Reference-data fetch* above).
- `pages/Accounts.jsx`, `pages/ImportRuleSuggestions.jsx`: fetch tags inside a page-init `Promise.all`
  (ImportRuleSuggestions also refetches after rule actions). Migrate only if it simplifies.
- `pages/Categories.jsx`, `components/TagsDialog.jsx`: each manages its own list and calls
  `invalidateTags()` after an edit. Migratable, lower value.
- `components/TransactionDetail.jsx`: has a `providedAvailableTags` override from the host, so a
  migration has to serve both the fed and self-fetched cases. Worth doing; just more branches.

## Doc conformance

Read a topic doc's claims against the code that is supposed to keep them, and classify each one, rather
than hunting for bugs directly. It matters most for a doc whose statements are invariants: a claim the
code has quietly stopped keeping means wrong numbers or a wrong relationship between transactions, with
nothing to notice it.

Findings are fixed, or folded back into the doc as corrections, in the same pass. The point is that the
doc and the code agree afterwards, so there is no standing finding list to carry.

### The method

Per claim, one of five verdicts: **ENFORCED** (name the schema constraint, the validation, or the one
code path that writes the field), **CONVENTION ONLY** (true today; name the write paths that could break
it), **VIOLATED** (name the path, the inputs and what ends up in the database), **DOC STALE** (the code
moved on), **UNVERIFIABLE** (say what would settle it).

- **Rank by what corrupts silently.** VIOLATED before DOC STALE before CONVENTION ONLY, and within those,
  fields where a wrong value changes a total or a cross-transaction relationship without an error.
  ENFORCED claims get a one-line tally per section.
- **Cite file:line for both halves**, the doc claim and the code. A finding that cites only the code is an
  opinion about the code.
- **Never infer from a name.** Build the fixture and run it; that is what separates a real defect from
  several that look identical on a reading.

### Where defects turn up

- **Stale claims cluster where a fact is written in more than one place.** When a docstring beside the
  code also describes it, the copy in the topic doc is the one that goes stale.
- **Code defects are usually a second implementation of a rule stated once**: an open-coded normalizer
  beside the shared one, a second create path with its own existence check, a matcher reading an id from
  only one of the two places it is stored.
- **A mechanism documented as general but gated by a predicate borrowed from one source** silently does
  nothing for the others.
- **A test can encode the defect.** One that asserts the wrong behaviour reads as coverage.

### Obstacles

- **A green suite says nothing about conformance.** Defects sit in paths the tests cover; what is missing
  is a test asserting the *doc's* claim. Expect to write the failing test as part of the finding.
- **The split seam.** `txn_effective_sql` substitutes a split part's `category_id` and `amount` over the
  parent row, so a claim about "the transaction's category" has two readings, and a query written for one
  is wrong for split rows without erroring. Check every per-transaction count for `COUNT(DISTINCT t.id)`
  against the seam. It rarely matters for import counts, which a split does not multiply.
- **A fixture's own premises are the likeliest thing wrong.** A CSV amount cell is in the *file's*
  convention and inverted on import, so a purchase is a negative cell and a positive row. Confirm how a
  value is stored with a throwaway import before asserting against it.
- **The tree moves under a long audit.** Re-grep every doc and code line number against the current tree
  before acting on a finding list, and re-read `git log`.

## Recomputation at volume

Much of the app derives on read rather than storing: a recurring finding, an account group or the owner
lens is worked out when asked for, because a stored copy would go stale with nothing to notice
(`architecture.md`). That is right where the cost is small or follows use. It goes wrong where the cost
grows with the ledger and is paid on every page load for an answer that rarely changes; the balance
history was one, for its flag and for the Balances frame, and is now cached (`scale-and-limits.md` →
*Balance history is read whole once per change*). Nobody has swept for the rest.

### How to run it

- **List what runs per request.** Every endpoint a page calls on load, `/tasks` (fetched on every route
  change and mutation), and the background catch-up. `scripts/query_plan_survey.py --db <ledger>` times
  each statement the suite issues; a `py-spy` profile under `npm run ui:stress` shows which requests take
  the time (`scale-and-limits.md` → *Finding out what is slow*).
- **Measure on a copy of a real ledger, and on a larger one.** The test fixtures cannot show a cost that
  appears only at ledger scale. A synthetic ledger made by duplicating rows flatters anything that
  groups by day, so say which kind of copy a figure comes from.
- **Classify each.** Constant or following use: leave it. Growing with the ledger, but the answer
  changes with most edits: leave it, as the Tasks checks are (`scale-and-limits.md`). Growing with the
  ledger, and the answer rarely changes: cache it behind a column-scoped epoch, the `rule_reach_epoch` and
  `balance_history_epoch` pattern (`db/epochs.py`), whose triggers watch only the columns the answer
  reads, so no write site has to remember to clear it.
- **Record the verdict** in `scale-and-limits.md` beside the existing sections, a deliberate "leave it"
  included, since an unrecorded one gets investigated again.

### Known candidates

- **The Dashboard's Balances frame** reads every group's balance history on each request; the options are
  in `scale-and-limits.md`.
