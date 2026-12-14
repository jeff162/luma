# Scale, limits and behavior at volume

Which caps exist on purpose, what each costs, and when to revisit it. A personal ledger accumulates for
years, so the question about any cost is what it is proportional to.

The mechanism behind each bound is owned elsewhere:

| Bound | Owned by |
| --- | --- |
| Database concurrency, and why a write transaction contains only its own work | `architecture.md` → *Database concurrency* |
| Provider request budgets, pacing and pausing | `building-a-connector.md` → *Request budgets and pausing* |
| Backup/restore streaming and the NDJSON layout | `data-model.md` → *Backups* |
| The list `limit` contract | `data-model.md` → *Totals come from the server* |
| Windowing and paging rules for a list | `ui-patterns.md` → *Tables and lists* |

## Contents

- [Three independent bounds, and the rule they share](#three-independent-bounds-and-the-rule-they-share)
- [Fetch limits, and the caps that remain on purpose](#fetch-limits-and-the-caps-that-remain-on-purpose)
- [Render windowing: the one list left unwindowed](#render-windowing-the-one-list-left-unwindowed)
- [Import history: retention](#import-history-retention)
- [A watched folder is listed often and read rarely](#a-watched-folder-is-listed-often-and-read-rarely)
- [Bulk operations must not accumulate](#bulk-operations-must-not-accumulate)
- [The rule co-match scan reads the whole ledger](#the-rule-co-match-scan-reads-the-whole-ledger)
- [The rule-suggestions page matches the whole ledger on every visit](#the-rule-suggestions-page-matches-the-whole-ledger-on-every-visit)
- [Dashboard summaries grow with the ledger and are recomputed](#dashboard-summaries-grow-with-the-ledger-and-are-recomputed)
- [The Tasks list is recomputed on every mutation](#the-tasks-list-is-recomputed-on-every-mutation)
- [Balance history is read whole once per change](#balance-history-is-read-whole-once-per-change)
- [The background catch-up is a set of due checks](#the-background-catch-up-is-a-set-of-due-checks)
- [The passes after an import or a sync](#the-passes-after-an-import-or-a-sync)
- [Many sessions on one server](#many-sessions-on-one-server)
- [Measuring performance](#measuring-performance)
- [Obstacles](#obstacles)
- [Open](#open)

---

## Three independent bounds, and the rule they share

A dataset can overwhelm the app in three places, and bounding one does nothing for the others:

- **The fetch**: how many rows leave the database. Bounded by pagination with server-side sort.
- **The DOM**: how many rows become real nodes. Bounded by render windowing.
- **Working memory**: how much a bulk operation holds at once. Bounded by streaming.

> **Nothing may accumulate a whole dataset**: not as a SQL result, not as DOM nodes, not as a Python
> list, and not as a stored per-row record that grows with the ledger.

## Fetch limits, and the caps that remain on purpose

`/transactions` returns a bounded default page because `txn` has no inherent size bound; `limit=0` is
the explicit opt-in for a scope known to be small. `getTransactions` (`lib/api.js`) warns in development
when a call that omitted `limit` comes back truncated, so no periodic audit of callers is owed.

Each cap below truncates something on purpose.

| Cap | What it costs | Revisit when |
| --- | --- | --- |
| Category detail drawer: the trend window `CategoryDetail` requests | With no date filter from the page, the drawer's *All time* range is that many months ending at the category's latest activity, and its footer count and total cover only that window. The transaction list pages the same window. | Someone reads *All time* as lifetime and is misled. Lifetime aggregates cost a full-history scan. |
| The `months` ceiling on `monthly-by-group` | The endpoint always applies its rolling window, so the Trends view reaches back no further than the ceiling. | A ledger outgrows the ceiling. |
| The `months` ceiling on `monthly-trend` and `monthly-cash-flow` | It bounds only the rolling window, which applies when a request has no dates. An explicit date range bypasses it, and `monthly-trend` also skips it for an account or payee scope. | A view needs an undated trend longer than the ceiling. |
| Money-movement Type preview: the limit `MoneyMovementTypeReportPanel` passes | An account with more rows of one type than the limit shows an undercount in the preview. The preview does not perform the recategorization. | It is reported. Paginate, or compute the affected and not-affected split on the server. |
| Trash: the default `limit` of `list_trashed_transactions`, per section | A larger section lists only its most recently trashed rows. The heading states the whole count and the list says it is partial. | Low stakes. Paginate or add "load more". |

## Render windowing: the one list left unwindowed

The transaction lists, the Rules page and the match reports render through `WindowedRows`. The lists
that do not are capped or small, except `ImportRuleSuggestionReview`. Windowing it is a restructure and
not a drop-in, for four reasons:

- its items are grouped and heterogeneous, and range from about 80px to over 1500px
- it scrolls with the page and has no bounded viewport of its own, which is the structural blocker
- it reads its own rows out of the DOM to restore scroll position
- its cards change height in place as their primary interaction

If the list gets slow, memoize the card render first, so that one edit stops re-rendering every card.

## Import history: retention

- **The history fetch is unbounded** (`list_batches`). That is tolerable because cardinality is one row
  per imported file, not per transaction.
- **A card's counts are taken for the whole history at once**: a few grouped queries, the ones over
  `txn` reading only flagged rows through partial indexes, so an old import with nothing left to look at
  costs next to nothing. A marketplace card adds a few lookups of its own (an Amazon card reads its
  cached reconciliation count, its newest date and its account name), per file rather than per transaction.
- **A page that needs only a total gets its own endpoint** rather than summing the history: the Rules
  page's rule-suggestion count reads `GET /import-export/rule-suggestion-work`.
- **The rendered history is bounded per source**: an expanded data source shows its recent cards and
  files the rest into a by-year archive (`lib/importExport/importHistoryWindow.js`). The window is per
  source because a global one lets an actively fed source push a quiet one's cards out of view.
- **The reconcile pass on the same endpoint is capped to recent batches**, because it writes on every
  load and running it over all history would rewrite every batch on each call.
- **Duplicate reports are the largest thing the history stores.** Two things hold them down. A source
  restating its own earlier import is counted and not recorded (`data-model.md` → *What a batch
  counts*). And Settings → *Database* → *Import storage* clears a card's stored detail on request (`data-model.md` →
  *Clearing a card's stored detail*).
- **Nothing sweeps stored detail on a schedule.** The clearing cannot be undone, so it is always a
  selection someone made on that screen.
- **Rejected rows are capped per batch** (`MAX_STORED_REJECTED_ROWS`), since one wrong column choice
  refuses every row of a file. The cap is safe because the exact counts survive it and the report says
  it is showing a slice (`data-model.md` → *Rejected rows*).

Revisit the unbounded fetch when watched folders are in real use: unattended imports add cards at a
rate no longer limited by how often someone sits down to import. Measured 2026-10-24 on a real ledger
with no watched folders: 59 cards from four months of imports, about 9 ms per load, and a response that
grows by about 2.3 KB per card.

## A watched folder is listed often and read rarely

A scan lists the folder and opens only the entries whose `(size, mtime)` moved; the mechanism is in
`architecture.md` → *Watched import folders*. Two bounds belong here:

- **The nav badge and the Tasks list never touch the filesystem.** Both read the persisted count in
  `import_watch_file`, because a network share is slower and less predictable than the database and
  these are read on every page load.
- **An import has a file-size ceiling** (`MAX_IMPORT_FILE_BYTES`), whether the file was dropped on the
  Import page or found in a watched folder. Every importer reads its file into memory whole. A watched
  file over it is parked; an upload over it is refused having held no more than the ceiling in memory,
  though the server has by then received the whole upload into a temporary file.

## Bulk operations must not accumulate

Backup export and restore stream in both directions, and neither holds rows as a list. The Python
structure is the dominant memory term, larger than the serialized JSON and the zip together, so
streaming only the output to a file recovers about a third of the peak. The cost of getting it wrong is
an operation that dies on a small machine.

## The rule co-match scan reads the whole ledger

`services/rule_overlaps.py` answers every finding from `category_rule` except one. Whether two matchers
that neither repeat nor contain each other ever land in the same merchant name is a fact about the
transactions, so that finding takes a scan, and the scan is **deliberately unwindowed** where the
sibling check (`rule_range_drift`, 90 days) is not: range drift asks whether a recent charge was
misfiled, while this asks whether two rules are ambiguous — a property of the rule set that a collision
from years ago still demonstrates, with both rules still live to fire on the next import.

Two things keep it affordable, and both are load-bearing rather than tuning:

- **Row-major, not pair-major.** The natural shape — for each candidate pair, look for a row they share
  — does not work here, because almost no pair can be excluded from the rules alone: most rules carry
  neither a scope nor an amount range, so a real rule set offers ~20k candidate pairs against ~19k rows.
  Matching each *rule* against each row once and reading the pairs off each row's match list is
  rules × rows, and it discovers the pairs that collide instead of testing a hypothesis about each of
  twenty thousand. Pairwise would be ~360M evaluations against ~4M.
- **Each row's haystacks are derived once** (`categorizer.row_match_texts`), not once per rule. That is
  a 2.4× difference on its own, and it is why `rule_matches_row` is a wrapper over a prepared form.

Measured at ~200 rules against ~19k transactions: about a second and a half, on demand behind a
button. The panel re-runs it only for a change that can alter findings (an edited, deleted or widened
rule); a dismissal, a restore and *Show dismissed* are drawn from the result already in hand. It grows
linearly in ledger size. `MAX_RULES_PER_ROW` bounds the O(k²) pair enumeration on any one row; three is
the most observed. If this ever crosses a couple of seconds, the dial is a window on the scan, and the
larger lever is multi-pattern search (one pass per row finding all keywords) rather than a faster set
representation — the cost is finding the matches, not combining them.

## The rule-suggestions page matches the whole ledger on every visit

It makes two reads on open, and both grow with the ledger:

- **The pending count on *Categorize*** (`preview_recategorize_count`) runs the rules over every
  transaction, as the run it predicts does: about 1.5 s on a copy of a real ledger at ~22k transactions,
  and 3.5 s on a copy with ten times its history. That second figure is low, because the added rows carry
  no import text and so cost nothing for the rules that match it. **Left uncached on purpose.** The page
  asks again after each accepted suggestion, which changes the rules, so a stored count would rarely be
  reused where the cost is paid. An epoch for it would have to watch the rules, rule and transaction tags,
  accounts, categories and a dozen transaction columns. The page never waits for the count, which loads on
  its own. If it has to get faster, the lever is the co-match scan's: finding every keyword in one pass per
  row.
- **The suggestions** are built from the rows of files trusted for categories: about 140 ms on that
  ledger and 1.0 s at ten times its history, and their answer changes with most edits, so they are
  recomputed. Deciding which suggestions make others redundant compares only those that take the same
  action over the same rows; comparing every pair was quadratic, and took two thirds of a 3 s load at ten
  times the history.

## Dashboard summaries grow with the ledger and are recomputed

The Dashboard trends (35 ms on the ~22k-row copy, 230 ms at ten times its history) and the category usage
summary (33 ms and 215 ms) read every transaction in their range. Their answer changes with most edits,
so a cache would rarely be reused; leave them as they are unless they cross a few hundred milliseconds on
a real ledger. The other page loads stay small or follow use: balance totals, the rules list and the
amount checks are small, and the transactions list is paged.

## The Tasks list is recomputed on every mutation

`/tasks` has no timer. It is fetched on every route change, on every successful write anywhere in
the app that changes data (the `luma:data-mutated` broadcast, which a saved preference does not raise:
`signalDataMutated` in `lib/api.js`), and on each background catch-up (`architecture.md` →
*Data flow*), so each of its conditions runs at that cadence. Those that do work that is not
constant-time fall into three kinds, by what keeps them affordable:

- **Cached against an epoch, so recomputed only after a write they depend on.** Amazon reconciliation
  runs a whole report per completed Amazon batch, and the wallet reconciliation one analysis for every
  wallet, which also gives the import history its per-file counts; both are cached against `recon_epoch`
  (`services/reconciliation_attention.py`). A transaction edit moves that epoch only for the columns the
  reports read (`db/epochs.py`), so categorizing, marking reviewed and notes leave the counts alone, while
  an import, a trash, a rename or an amount edit recomputes all of them. The balance reconciliation is
  cached against `balance_history_epoch` (below).
- **Windowed, so the cost follows recent activity.** The rule amount checks read the last 90 days
  (`services/rule_range_drift.py`), and the transfer ties the recurring detection window.
- **Recomputed whole on every check.** The recurring charge findings read every series and its members,
  and date each account by its newest row, which `idx_txn_account_date` finds with one seek per account;
  read as one grouped scan, that date was nearly all of their cost and grew with the ledger. Reimbursement reminders load the whole outstanding report: every transaction holding money in the
  receivable group, and the reimbursement records those rows belong to, read in a fixed number of
  queries.

The recomputed and windowed checks are not cached because every edit changes the data and is followed by
a check, so a cached result would rarely be reused. Measured on a copy of a real ledger at ~22k
transactions: about 7 ms for the recurring findings and 24 ms for the transfer ties, 10 ms for the
reminders, 7 ms for the amount checks; the cached ones cost under a millisecond once filled. On a copy
with ten times its history the recurring findings took 19 ms and the transfer ties stayed at 24 ms.

The owner lens recounts the shown tasks for its owners, and the nav badge sends the lens on every page,
so that recount runs at the same cadence. It narrows the recurring findings the build worked out rather
than working them out again; the rest of the recount took about 10 ms on the real ledger and 25 ms at ten
times its history.

Recomputing the reconciliation counts is the costly step, and it grows with the ledger. Measured
2026-12-11, the first Tasks read after an amount edit took about 0.9 s on that ledger and 3.8 s on a copy
with ten times its history; after a categorize, 90 ms and 420 ms. The largest part is the Amazon
reports, run without the per-charge suggestions the report page shows. What keeps the wallet analysis linear is
that a wallet row is compared only with the bank and card rows of an amount it could pair with
(`wallet_pairs._Ledger`).

A risk not measured on real data: on a synthetic ledger built by repeating every row nine times, one to
nine days later, the Amazon counts did not finish in five minutes. Many charges of one amount a few days
apart seem to be what the Amazon matcher does not handle at scale.

Someone who does not use reimbursements pays a few small lookups, because the receivable group ships
empty and `outstanding` returns before touching `txn`. Keep that property when extending that condition:
the cost should follow use, not ledger size.

The transactions holding receivable money include the members of completed reimbursements, which stay
in the group. Their records are loaded and summarized with the open ones and dropped afterwards; only the
pass over unclaimed money skips them. Revisit if that shows up in a mutation's latency; the fix is a
due-query that never assembles the report.

## Balance history is read whole once per change

`load_group_balances` (`services/balance_totals.py`) works each group's balance on any date from every
live, posted row of every group that has stated a balance, summed by group and posting day. That read is
cached in the server process, stamped with `balance_history_epoch`, which triggers move only on writes to
the columns it reads, so the Balances frame's requests and the history flags (which the Accounts list and
the account report show) pay it once after a write they depend on (an import, a stated balance, an
account's grouping or settings) and are served from memory after that. Categorizing and tagging leave it
alone. What each request still does is work its dates from the cached days, a few milliseconds.

The balance reconciliation (`services/balance_reconciliation.py`) reads the same rows again one by one,
since a day's rows are tried in combination, and caches what it finds in `db_meta` against the same epoch,
so it too is paid once per change; about 60 ms on a ~22k-row ledger with a few hundred stated balances.

The read itself, measured on a copy of a real ledger with stated balances added: about 40 ms at ~19.5k
transactions and roughly 250–400 ms at ~195k, linear in row count. Most of it is SQLite reading the rows,
not the Python over them, so summing by day in the query took only ~5% off at real scale. The flag
itself, once the rows are loaded, is under a millisecond per group.

If the first read after a write becomes the cost, two levers narrow it:

- **Checkpoint the flag.** Store per group the anchor (first stated balance's date), a checkpoint day,
  the worked-back balance there, and the lowest and highest worked-back points before it relative to that
  balance. A change between the checkpoint and the anchor shifts every older day by the same amount, so
  the stored extremes still answer it; only the rows after the checkpoint are read. Cleared by a write to
  the group's rows before the checkpoint (a backfilled file, a trashed duplicate, an edit, a merge), an
  earlier stated balance, a type change or a new start date. A checkpoint is a stored calculation, never a
  sign-off; accepting a history is what a dismissal already does.
- **Roll up closed months.** Per-account monthly sums, maintained by triggers on `txn` and keyed by
  account so a merge never rewrites them, turn the read into a few hundred rows. Month ends serve the
  trends directly; the flag's worst day, an arbitrary period date and a mid-month stated balance still
  need the partial month at day grain, so it is a hybrid. Sums kept incrementally over `REAL` amounts
  drift, so they are stored in cents or rounded on read.

The checkpoint and the rollup read a date range per group, which needs an index on the posting day
(`COALESCE(posted_date, date)`): `idx_txn_date` serves only a range on `date`, and a margin for posting
lag is not safe in a correctness check, because nothing bounds that lag. Check any of these plans on a
real ledger (`scripts/query_plan_survey.py`), since the planner picks differently without statistics.

## The background catch-up is a set of due checks

The catch-up (`architecture.md` → *Data flow*) runs on load, on each return to the foreground and on the
first input after two idle minutes. Each step first asks whether it has anything to do, and the asking
costs about a millisecond at any ledger size: the ledger epoch, the update check's switch, the watched
folders, the recurring scan's watermark and the duplicate matcher's version. Measured 2026-12-13 on a copy
of a real ledger at ~22k transactions and on a copy with ten times its history.

What runs when a step is due:

- **The recurring scan, at most once per 20 hours**, and sooner when an owed rescan is overdue. It reads
  the detection window, so it follows recent activity rather than history: about 250 ms on that ledger
  and 370–550 ms at ten times its history. Left as it is.
- **The cache warm, after a start and after a write the caches depend on.** With the caches current it is
  a few lookups, 2–4 ms. Cold, on the real ledger with the owner lens on, it took about 1.5 s, and 13 s
  at ten times its history:
  - **The Amazon reports**, 0.6 s, are one report per completed Amazon import, so their cost follows the
    number of Amazon files kept rather than the ledger: about 0.3 s each for the largest, whatever the
    history. Most of that is the split-charge suggestion search. Each charge lookup seeks its amount and
    a few days around the order (`idx_txn_amount_round` holds the date too); read by amount alone, it
    took every row of that amount in the ledger's history.
  - **The wallet analysis**, 0.2 s and 1.3 s at ten times the history, is linear. The import cards' share
    of it is worked out in one pass over the rows for every card at once; a pass per card had made it
    grow with imports times history.
  - **The rule reach**, 0.7 s, reads the whole ledger and grows linearly with it (3.8 s at ten times
    its history). It is left as it is: it is filled only for a viewer whose lens is on, and its epoch
    watches only the columns the matcher reads, so categorizing and tagging leave it alone.
- **The whole-ledger duplicate scan, after a release changes the duplicate matcher.** It is also what a
  merge and a connection's account mapping run over the group's accounts. It compares rows of one amount
  only within the date window, walking each amount's rows in date order. Comparing every pair of the
  amount had made it grow with the square of the history: a charge of a fixed amount every month for
  years. About 0.8 s on the real ledger and 6 s at ten times its history.

## The passes after an import or a sync

Once an import or a sync has committed, the request runs its analysis before it answers
(`architecture.md` → *Database concurrency*): the duplicate sweep, marketplace linking, refund pairing
(imports only), wallet pairing, the recurring rescan the write owes and the planner statistics. Most
transaction edits run the recurring rescan the same way. Measured 2026-12-13 on a copy of a real ledger
at ~22k transactions and on a copy with ten times its history.

Three follow the rows they are given:

- **The recurring rescan of a few payees**, about 140 ms for one edited row at either size. It reads the
  detection window once and takes its payees from it, since a payee key is worked out in Python and
  cannot be put to SQL. A row's exclusion as a second record is tested through that row's own link
  memberships. Built as a list from every link in history, it had grown the rescan to 550 ms at ten
  times the history.
- **The duplicate sweep**, 10 ms and 22 ms for a sync card that got two rows. The links and orders its
  never-pair test reads are read only for the candidate rows.
- **Wallet pairing**, 50 ms and 0.6 s, following the wallets' rows and the rows that name a wallet. Those
  are found through `txn_wallet_mention` (`data-model.md` → *Type*), kept by triggers as rows are
  written; it had been a text search over every row, and the pass took 110 ms and 1.2 s. The Tasks
  review reads the same load, 60 ms and 0.8 s. Storing the mentions costs about 10 µs a written row, and
  a wallet given text the table has not seen searches every row once, 30 ms and 0.3 s.

The rest are linear in the ledger:

- **Refund pairing**, 27 ms and 270 ms. It first heals pairings that lost a row and then looks at every
  unpaired refund, wherever the refund is. Left as it is.
- **The planner statistics**, 18 ms and 100 ms. A full count, for the reason given under *Obstacles*.
  Left as it is.

## Many sessions on one server

When many sessions use one Luma server at the same time, pages can load slowly or stop loading
altogether, even though the computer is mostly idle and the database answers quickly. One person barely
notices it. Ten sessions at once, as the browser tests can run, turn a transaction list that loads in a
fraction of a second into one that takes 10 to 16 seconds.

### Why it happens

The server is a single Python program, and Python runs only one piece of Python code at a time. However
many requests arrive together, they take turns. The lock that enforces the turns is called the GIL
(Global Interpreter Lock).

SQLite is not bound by that lock, so the database itself does work in parallel. But each time Python
hands a query to SQLite, and each time it takes the next row of the answer, it gives up its turn and has
to wait for it again before carrying on. A request that reads many rows waits many times. When nothing
else is busy, getting the turn back is instant. When other requests are busy running Python, each wait
can take several milliseconds, and those add up row by row.

Measured on the demo ledger, reading 200 rows took:

| Other requests busy at the same time | Time to read the rows |
| --- | --- |
| none | 4 ms |
| one | 144 ms |
| two | 1.3 s |

With one person, a page asks for about 27 things at once and the effect is small: the transaction list
takes about 150 ms instead of 63 ms on a ledger of 20,000 transactions. It grows quickly with the number
of sessions, which is how ten sessions turn it into seconds.

A different database would not remove it. The waiting happens in Python, not in SQLite, and SQLite
suits a program that runs on a single machine with its data in one file.

### What makes it worse

Code makes it worse in two ways: by holding the database's write lock longer than its write needs, so
every other change waits, and by issuing queries whose number grows with the ledger. The rules against
the first are in `architecture.md` → *Database concurrency*; the query budget below checks the second.

### What guards against it now

- **The browser tests run three sessions at a time** (`frontend/playwright.config.js`). Past about three,
  requests slow each other down enough to make tests fail for reasons unrelated to the change being
  tested. Three take about the same overall time as ten, because the extra sessions only waited on each
  other.
- **The requests every page makes may not issue more queries as the ledger grows**
  (`backend/tests/test_query_budget.py`). Each is run against a small ledger and one ten times larger,
  and both must take the same number of queries.
- **A GET request may not keep the write lock past its own write, nor write again with nothing changed**
  (`backend/tests/test_read_path_write_lock.py`). Every GET route runs twice against the demo ledger with
  each connection traced; the exceptions are listed in the test with their reasons.
- **`npm run ui:stress` runs the browser tests with ten sessions** and reports how the server held up.
  It is a measurement, not a pass or fail check, and some tests are expected to fail along the way. Run
  it before a release and after changing anything every page asks for, Tasks above all, or how the
  server uses the database. The whole run is kept in `data/stress-logs/`.

### Reading the stress report

Figures from a typical run on 2026-10-15, on a machine with 20 cores:

| Report line | Figure | What it says |
| --- | --- | --- |
| Specs failed | 2, and 22 did not run | Ten sessions are past what the tests can absorb. A run with none failing is good news, not the expected result. |
| `database is locked` errors | 0 | A write waited the full 15 seconds for the lock. Anything above zero means something holds the lock too long again. |
| Longest single write | 2.9 s | Mostly time spent waiting for the lock. |
| Requests over a second | 168, 543 s in total | The overall amount of waiting. |
| Slowest request | `GET /api/transactions`, 13 s | The transaction list suffers most, because it reads the most rows. |
| Slowest connections | about 13 s, nearly all in database calls | Time in database calls includes each row's wait for Python's turn, so a long one is either slow SQL or a queue behind other requests. Timing the same request on its own tells which. |

Runs vary a lot from one to the next, by several hundred seconds of waiting, so compare a couple of runs
rather than one. A figure far worse than these, or `database is locked` appearing at all, is worth
investigating.

### Finding out what is slow

The report says which requests were slow, not why. A profiler shows where the time goes inside the
server. With `TRACE_DB_CONTENTION` set, as `ui:stress` sets it, the server allows a profiler from
another window to attach to it:

1. Start `npm run ui:stress`.
2. Once the tests are running, find the server's process: `ss -ltnp | grep :8099`.
3. Record it with py-spy (`pip install py-spy` into any Python environment):
   `py-spy record --pid <pid> --idle --threads --nonblocking --format raw --duration 55 -o profile.txt`.
   `--idle` includes requests that are waiting; `--gil` instead of `--idle` shows only what was running
   Python at each moment, which is what the waiting requests were waiting for.
4. Each line of `profile.txt` is one call stack and how often it was seen; group them by the endpoint in
   each stack to see which requests take the time.

In a profile of that run, the Tasks check is the largest single user of Python's turn, about 40%, mostly
the recurring charge findings and the rule amount checks (*The Tasks list is recomputed on every
mutation* says why neither is cached).

## Measuring performance

Take a baseline on a production build with the React DevTools Components panel closed. A development
build and the DevTools hook each inflate render cost enough to change which cost looks largest.

---

## Obstacles

- **True incremental backup needs `updated_at` on every table plus delete tombstones**, with every write
  site maintaining them. The decomposition that avoids it: the ledger is mutable anywhere in history but
  small once zipped, so it is always sent in full; documents are immutable once written but grow
  forever, so only they need a delta, and "which files does the target lack" is answerable by id alone.
  Both prerequisites, id-addressed members and a digest per document, exist.
- **Restore is wipe-and-rebuild with no merge mode**, so a chain of incremental files restores only where
  one file decides what belongs and the rest are a store to draw from. Documents fit that; the ledger
  does not.
- **Filtering by an account group on a joined account reads the whole table.** `COALESCE(a.parent_account_id,
  a.id) = ?` can only be tested after the join, so SQLite walks every transaction to test it, and the cost
  grows with the ledger rather than with the group. Selecting the rows by their own account id reads only
  the group's rows, provided the ids are bound as values: `group_account_ids` (`services/account_groups.py`)
  reads them first. SQLite costs `t.account_id IN (SELECT …)` as a couple of dozen values whatever the
  subquery returns, so with accurate statistics, once each account holds more than a few percent of the
  ledger, that form reads every row. The transaction facets keep the subquery form (`group_accounts_sql`),
  because their filter builder has no connection; on a copy with ten times a real ledger's history their
  reads took no longer that way.
- **Selecting a source's rows through their import batches is written as `import_batch b CROSS JOIN txn t`**
  (`oldest_held_pending_date`, `profile_account_ids`), which SQLite takes as a fixed order: the batches
  first, then their rows through the batch index. Left to choose, the planner started from the date or
  account index and read every transaction, under sampled and full statistics alike: rows per batch vary
  too widely for an average to estimate a source by. Binding the batch ids as values does not avoid it;
  on a copy of a real ledger a source with 23 batches already tipped that estimate to the full read.
- **The query planner needs statistics, and SQLite never gathers them itself.** Without `sqlite_stat1` it
  reads a whole-ledger query through the partial amount index, a lookup per row and several times slower
  than reading the table straight through, and it passes over the account and import-batch indexes where a
  join could start from them. `refresh_planner_statistics` (`db/database.py`) re-counts them at startup,
  after an import, a sync, a demo load and a restore. The count is full, not sampled: a sampled ANALYZE
  reports about as many rows per key as it read, whatever the ledger's size, so as history grew the
  account index looked more selective than a date range and windowed reads walked every account's whole
  history. A backup leaves the statistics out with SQLite's other `sqlite_%` tables, so a restored ledger
  relies on that refresh. `PRAGMA optimize` is not enough before SQLite 3.46, where it analyzes only the
  tables the same connection has already queried.
- **`LIKE` on a date reads every row.** No index serves `LIKE 'YYYY-MM%'` on a column that is not
  `NOCASE`, so a month is selected as a range of dates.
- **A bound is safe only once what falls outside it is reachable.** Paging a list before its archive
  exists hides rows with no way back to them.
- **Paging `GET /import-export/batches` breaks the callers that read it as an aggregate over all
  history.** Each would answer from the first page: the Connections tab's per-connection rollup, the import-storage dialog's per-source attribution, the
  rule-suggestions page's lookup of a batch and its source's other batches, and the data-source
  manager's per-source totals and known template hashes. The hash set guards against re-importing a
  file, so it would become wrong and not merely stale. Each needs its own endpoint first.
- **The browser holds a whole backup while saving it.** `downloadUrl` (`lib/api.js`) fetches into a Blob
  so that an error stays in the app. That is irrelevant for a ledger-only backup and binds once
  documents dominate the size. The way out is to preflight what the endpoint can fail on and then
  navigate, letting the browser stream to disk, or to pipe the body through the File System Access API,
  which is Chromium-only.

## Open

- **Re-bounding the import-history fetch**, which means moving the aggregate consumers above off the
  whole-list payload first.
  → [`backlog/import-history-paging.md`](backlog/import-history-paging.md)
- **Incremental backups for attached documents**, once the backup history shows documents as the bulk
  of a backup. The ledger half needs nothing.
  → [`backlog/document-incremental-backups.md`](backlog/document-incremental-backups.md)
- **Dependency-based cache invalidation**, if transaction-derived views proliferate enough that the
  hand-maintained refresh set hurts. → [`backlog/query-cache-invalidation.md`](backlog/query-cache-invalidation.md)
- **A structural database check does not answer whether the data is coherent**: a cursor ahead of a
  restored ledger, a coverage claim disagreeing with its rows and a mapping pointing at a merged account
  all read as `ok`. What a semantic checker should assert is unstarted design.
  → [`backlog/data-consistency-checker.md`](backlog/data-consistency-checker.md)
