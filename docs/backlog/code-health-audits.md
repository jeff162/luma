# Periodic code-health audits

## What it is

Three passes to repeat every so often. None changes what users see:

- **Duplicated code.** Find places where one small change has to be made in many near-identical spots,
  and merge them before they drift apart.
- **Docs against code.** Check that the code actually does what a topic doc claims, claim by claim: a
  passage that only retells the code is cut, and a broken goal or contract is a question for the user.
- **Recomputed on every request.** Find what is worked out afresh on each page load or mutation at a cost
  that grows with the ledger, and decide for each whether it should be stored instead.

**Where it stands:** recurring, never finished. Each has a next scope:

| Audit | Next scope |
| --- | --- |
| [Refactor smells](#refactor-smells) (duplication, shotgun surgery) | each side has had two passes; next, whichever has changed more since |
| [Doc conformance](#doc-conformance) (does the code do what a doc says) | every topic doc has had one pass (`architecture.md`, `data-model.md`, `security-model.md`, `scale-and-limits.md`, `building-a-connector.md`, `operations.md`), and the read-path lock rule is held by a test over every GET route; next, a second pass on each reference doc once it has had its [documentation review](documentation-review.md), so no claim is checked that the review would cut |
| [Recomputation at volume](#recomputation-at-volume) (derived on every read, cost grows with the ledger) | the page-load reads, `/tasks`, the background catch-up and the passes after an import or a sync are done, with their verdicts in `scale-and-limits.md`; next, the [known candidates](#known-candidates) |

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

From two passes. Literal copy-paste is low: the second (jscpd: 34 clones, 0.33% of about 80,000 lines)
merged the category delete and its preview's refusals, the batch and data-source money-movement applies,
and the batch and profile imported-category settings updates. jscpd skips a file over 1,000 lines by
default, which is every large router and service here, so run it with `--max-lines 100000 --max-size
20mb`. The splits of oversized functions and modules were a separate pass: `run_import_parsed` is now
split into phases, as the sync path was. Each of these was judged not worth a helper or a split:

- **The 423 `vault_locked` refusal**, about fifteen sites in five routers, each with its own message. It is
  one instance of the `{code, message}` detail used across the routers, and a shared helper could not
  live in `routers/vault.py`, which `backup.py` cannot import without a cycle through `auth.py`.
- **Two copies, each of which would be a third-copy extraction:** the rule-finding panels' rules map
  (overlaps, range drift); the order-keeping id de-dupe in `purchase_links.py` and `reimbursements.py`.
- **The summary endpoints' repeated scope parameters** (month, date range, account, facets, amount). They
  are the endpoints' signatures; bundling them into a dependency would change every direct caller.
- **One-line repeats that differ slightly at each site:** "Transaction not found" lookups, loads of a
  batch's saved import settings, the refusal-message extraction in `watch.py`, the duplicate-candidate
  dicts, and the Tasks link dicts.
- **`init_db` (about 1,300 lines) and `load_demo_data` (about 540).** Long, but one is a schema script and
  the other a straight-line demo builder. Splitting them buys little.
- **`routers/import_export/core.py` as a whole.** `architecture.md` → *Module layout* explains why the
  import logic stays together. Batch history and account grouping could leave it.

### Frontend: candidates left open, each with its trigger

From two passes. The second (jscpd: 53 clones, 1.25% of lines) merged the detail panels' trend section
and total footer, the header of the minimizable reports, and the Settings list sections, and replaced
the per-surface category and tag fetches with one shared list each (`lib/referenceLists.js`).

- **Row-patch idiom.** `setX(prev => prev.map(t => t.id === id ? { ...t, … } : t))` appears about ten
  times across seven files. A tiny `updateById(list, id, patch)` would do, but each site is already one
  line and some differ. Extract opportunistically.
- **Two copies, each of which would be a third-copy extraction:** the duplicate report's `ConflictSetCard`
  and its Settled header; the inline pill rename in `TagsDialog` and the backup recipients, which differ
  in whether a save can fail; the sync log's `EventRow` and `SyncRow`.
- **`CategoryImportWorkspace`'s Minimize** sits in a different button group from the other report
  headers, so `ReportPanelHeader` does not fit it.
- **`AccountSecuritySection`'s literal `#ef4444`**, the one hard-coded danger colour; change it when the
  file is open.
- **The four drill detail panels** (`CategoryDetail` / `AccountDetail` / `PeriodDetail` / `TagDetail`)
  share a trend chart, drill list, child `TransactionDetail` and bulk skeleton, and `detailShared.jsx`
  already factors the chrome, paging and range. A full merge has high divergence risk (AccountDetail's
  source-account column and filter are different). Keep extracting into `detailShared.jsx` instead of a
  mega-component.
- **Reference-data fetch for accounts and owners.** Categories and tags are shared lists now; accounts
  and owners are still fetched per surface (`FilterBar` and several pages). Give one a list from
  `createReferenceList`, with a source table added to `reference_epoch`, when another surface starts
  refetching it.
- **Dismiss, undo toast and a "N dismissed" list**, on Recurring signals and Tasks. The storage differs by
  design, so only the presentation would unify. Extract the row / footer / toast trio if a third surface
  grows one.
- **Source-account → local-account mapping grid**, in the CSV import's account step (`ImportExport.jsx`)
  and `ConnectionAccountMapDialog`. The logic is shared (`importAccountMatching.js`,
  `PossibleAccountMatchChooserDialog`, `AccountPicker`) and so is the row-state shape; the markup
  around it is duplicated. Extract the row when a third source of accounts needs mapping, or when the two
  grids start to drift in what a row offers.

### Fetches of the category and tag lists left on purpose

- `TransactionRow.jsx` `TransactionAmountCell` fetches tags lazily on open: it is per row, and a
  subscribing hook there would mean thousands of listeners.
- `TagsDialog` loads its own list: it is the tag manager, and its edits move `reference_epoch` anyway.
- `lib/savedFilters.js` asks the server whether a saved filter's categories and tags still exist, so it
  reads the tables rather than a cache.

## Doc conformance

Read a topic doc's claims against the code that is supposed to keep them, and classify each one, rather
than hunting for bugs directly. It matters most for a doc whose statements are invariants: a claim the
code has quietly stopped keeping means wrong numbers or a wrong relationship between transactions, with
nothing to notice it.

**Only a statement of intent is checked.** A doc earns its text with the goal, a concern, a decision about
behavior, a contract or invariant, or a design pattern and why it helps
([`documentation-review.md`](documentation-review.md)).
A passage that only retells the code (names walked through in order, column lists, counts, thresholds,
which stage does a step) is not checked: it is cut, or moved to a comment at the code site once the code
and its callers are confirmed to agree with it.

**Mismatches go to the user, collected and asked once** (`AGENTS.md` → *When the docs and the code
disagree*), and the agreed fixes are made in the same pass. The point is that the doc and the code agree
afterwards, so there is no standing finding list to carry.

### The method

Per claim, one of five verdicts: **ENFORCED** (name the schema constraint, the validation, or the one
code path that writes the field), **CONVENTION ONLY** (true today; name the write paths that could break
it), **VIOLATED** (name the path, the inputs and what ends up in the database), **DOC STALE** (the code
moved on from a stated goal or contract; ask which side to keep), **UNVERIFIABLE** (say what would settle it).

- **Rank by what corrupts silently.** VIOLATED before DOC STALE before CONVENTION ONLY, and within those,
  fields where a wrong value changes a total or a cross-transaction relationship without an error.
  ENFORCED claims get a one-line tally per section.
- **Cite file:line for both halves**, the doc claim and the code. A finding that cites only the code is an
  opinion about the code.
- **Never infer from a name.** Build the fixture and run it; that is what separates a real defect from
  several that look identical on a reading.
- **A claim about every route is checked over every route.** A syntax-tree walk of the routers finds
  shapes (an `async def` that works on the event loop, a swallowed exception on a caller's connection),
  and tracing each connection while every GET route runs against the demo ledger settles a claim about
  what a request does with the write lock (`backend/tests/test_read_path_write_lock.py` does this for the
  read-path rule, and its tracer is the one to reuse).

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

What the page-load sweep showed about running it:

- **A copy of a real ledger must not watch folders.** A watched folder's purge setting can delete the
  user's files, so check that every profile on the copy has watching off before starting a server on
  it, and don't call the watch scan. A copy cannot sync either, since its vault is not open.
- **Time in process where possible.** A script that imports `backend.load_env_file` first, with
  `LUMA_ENV_FILE` pointing at an env file whose `DATA_DIR` is the copy, can call a route function or a
  service directly. Assert that the resolved `DB_PATH` is the copy before doing anything; a script that
  skips the import silently opens the default database. The dev server runs every page read twice under
  React's StrictMode, which is not a finding.
- **Find what an answer reads with SQLite's authorizer** (`conn.set_authorizer`), not by reading the
  code. It reports every table and column the statements touch, which is what a column-scoped epoch has
  to list; a traceback in the callback shows which reads are only for display.
- **Compare old and new output under a fixed `PYTHONHASHSEED`.** Some outputs follow a set's iteration
  order, which changes between processes. Run the code before the change from `git archive HEAD backend`
  unpacked elsewhere, against a second copy of the same database.
- **A cost that grows where the logic is windowed is a query plan.** Compare `EXPLAIN QUERY PLAN` on the
  two copies before reading the code: the transfer ties grew fourfold over rows outside their window
  because the planner had switched indexes, misled by sampled statistics.
- **The larger ledger that worked** repeats every row nine times, each copy shifted back 13 years, then
  runs `ANALYZE`. Repeating rows a few days apart makes near-identical charges the real ledger never
  has, and stalled the Amazon matcher (the risk recorded in `scale-and-limits.md` → *The Tasks list is
  recomputed on every mutation*). Copy the import batches, splits, links and link members with the rows,
  under mapped ids: with the batches shared, each batch holds ten times its rows and per-batch costs read
  wrong, and without the links the wallet rows have no pairings. Judged pairs (`suspect_pair_distinct`)
  are not copied, so a duplicate scan on it flags pairs the user has already dismissed.
- **Profile a cost that grows faster than the ledger before classifying it.** `cProfile` sorted by own
  time names the loop; in this sweep each superlinear cost was a loop over one set nested in a loop over
  another (cards × rows, same-amount pairs across all history).

### Known candidates

- **The Dashboard's Balances frame** reads every group's balance history on each request; the options are
  in `scale-and-limits.md`.
- **Wallet pairing reads every row that names a wallet after every import and sync.** `pair_after_ingest`
  (`services/wallet_pairs.py`) builds the whole `_Ledger`: 130 ms on a copy of a real ledger, 1.2–1.5 s at
  ten times its history. Nearly all of it is the load. The largest query finds the rows that name a
  wallet with a `LIKE` over every row not on a wallet account (57 ms, 570 ms), then come the wallet rows
  and the links. The analysis is the rest (about 20 ms, and 0.3 s at ten times the history), and it only
  decides for the unpaired wallet rows (387 of 818 on the real ledger) and the rows they could pair
  with. Two levers, smallest first:
  - Skip the pass when the write brought nothing that could pair: no row on a wallet account, no row
    whose text names a wallet, and no removed row for the heal to settle. Most small syncs would then
    cost nothing. Settings changes already run the pass through `settle_account_change`.
  - Give the pass a load of its own: the unpaired wallet rows, and for each the rows of a matching
    amount inside the pair window, sought through `idx_txn_amount_round`, with the wallet-name test in
    Python. Its cost then follows the unpaired wallet rows. The review keeps the full load, since its
    unaccounted rows are every row naming a wallet.
