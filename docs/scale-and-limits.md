# Scale, limits and behavior at volume

Which caps exist on purpose, what each costs, and when to revisit it. A personal ledger accumulates for
years, so the question about any cost is what it is proportional to.

The mechanism behind each bound is owned elsewhere:

| Bound | Owned by |
| --- | --- |
| Database concurrency, and why a write transaction contains only its own work | `architecture.md` → *Database concurrency* |
| Provider request budgets, pacing and pausing | `building-a-connector.md` → *Request budgets and pausing* |
| Backup/restore streaming | `data-model.md` → *Backups* |
| The list `limit` contract | `data-model.md` → *Totals in the client* |
| Windowing and paging rules for a list | `ui-patterns.md` → *Tables and lists* |

## Contents

- [Three independent bounds, and the rule they share](#three-independent-bounds-and-the-rule-they-share)
- [Fetch limits, and the caps that remain on purpose](#fetch-limits-and-the-caps-that-remain-on-purpose)
- [Render windowing: the lists left unwindowed](#render-windowing-the-lists-left-unwindowed)
- [Import history: retention](#import-history-retention)
- [A watched folder is listed often and read rarely](#a-watched-folder-is-listed-often-and-read-rarely)
- [Bulk operations must not accumulate](#bulk-operations-must-not-accumulate)
- [Work that grows with the ledger](#work-that-grows-with-the-ledger)
- [The Tasks list is recomputed on every mutation](#the-tasks-list-is-recomputed-on-every-mutation)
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
| The `months` ceiling on `monthly-by-group` | The Trends view reaches back no further than the ceiling. | A ledger outgrows the ceiling. |
| The `months` ceiling on `monthly-cash-flow` | The Cash flow view's trends reach back no further than the ceiling. | A ledger outgrows the ceiling. |
| The `months` ceiling on `monthly-trend` | It bounds only a trend requested without dates. | A view needs an undated trend longer than the ceiling. |
| A rule's matching transactions, and the rule editor's preview of what would change (`_RULE_MATCHES_ROW_LIMIT`) | A broad rule lists only its newest rows. The count is of all of them, and the dialog says the list is partial. | Someone needs to go through the older rows. Paginate. |
| Money-movement Type preview: the limit `MoneyMovementTypeReportPanel` passes | An account with more rows of one type than the limit shows an undercount in the preview. The preview does not perform the recategorization. | It is reported. Paginate, or compute the affected and not-affected split on the server. |
| Trash: the default `limit` of `list_trashed_transactions`, per section | A larger section lists only its most recently trashed rows. The heading states the whole count and the list says it is partial. | Low stakes. Paginate or add "load more". |

## Render windowing: the lists left unwindowed

Long lists render through `WindowedRows`, and a list that does not is capped or small. Two are left out on
purpose:

- **`ImportRuleSuggestionReview`** scrolls with the page, and windowing needs a bounded viewport to work
  from. Its header comment has the other reasons.
- **`EditedTransactionsWarning`**, the edited transactions an undo would delete, can run to hundreds of rows.
  Each is three plain cells, shown once while the user confirms.

## Import history: retention

- **The history fetch is unbounded** (`list_batches`). That is tolerable because it returns one row per
  imported file, not per transaction. Revisit it when watched folders are in real use, since unattended
  imports add cards at a rate no longer limited by how often someone sits down to import. Four months of
  imports on a real ledger with no watched folders made 59 cards, about 9 ms per load, and each card adds
  about 2.3 KB to the response.
- **The rendered history is bounded per source**: an expanded data source shows its recent cards and
  files the rest into a by-year archive (`lib/importExport/importHistoryWindow.js`). A global window
  would let an actively fed source push a quiet one's cards out of view.
- **Duplicate reports are the largest thing the history stores.** Two things hold them down. A source
  restating its own earlier import is counted and not recorded (`data-model.md` → *Restatements of
  an earlier import*), and Settings → *Database* → *Import storage* clears a card's stored detail on request
  (`data-model.md` → *Clearing a card's stored detail*).
- **Nothing sweeps stored detail on a schedule.** The clearing cannot be undone, so it is always a
  selection someone made on that screen.
- **Rejected rows are capped per batch** (`MAX_STORED_REJECTED_ROWS`), since one wrong column choice
  refuses every row of a file. The cap is safe because the exact counts survive it and the report says
  it is showing a slice (`data-model.md` → *Rejected rows*).

## A watched folder is listed often and read rarely

A scan opens only the files that changed since the last one, and the ones waiting on something outside the
file, such as a missing account or a permission, since fixing that leaves the file unchanged
(`routers/import_export/watch.py`). Two bounds apply beyond that module:

- **The nav badge and the Tasks list never touch the filesystem.** Both read the persisted count in
  `import_watch_file`, because a network share is slower and less predictable than the database and
  these are read on every page load.
- **An import has a file-size ceiling** (`MAX_IMPORT_FILE_BYTES`), however the file arrives, because every
  importer reads its file into memory whole.

## Bulk operations must not accumulate

Backup export and restore stream in both directions, and neither holds rows as a list. The Python
structure takes more memory than the serialized JSON and the zip together, so streaming only the output
is not enough. The cost of getting it wrong is an operation that dies on a small machine. The exception is
restoring a backup from before the archive format, which is one JSON object and is read whole.

## Work that grows with the ledger

Each of these reads more as the ledger grows, and has been measured and left as it is. The times are for
a copy of a real ledger of about 20,000 transactions, and for a copy with ten times its history.

| Work | Real ledger | 10× history | Why it is left | If it gets slow |
| --- | --- | --- | --- | --- |
| Rule co-match scan (`services/rule_overlaps.py`) | 1.5 s | not measured | It runs on demand. It has no date window because a collision from years ago still shows that two rules conflict. | Find every keyword in one pass per row, or add a window. |
| Pending count on *Categorize* (`preview_recategorize_count`) | 1.5 s | 3.5 s, an underestimate: the added rows had no import text to match | Each accepted suggestion changes the rules, so a cached count would rarely be reused. The page does not wait for it. | Find every keyword in one pass per row. |
| Rule suggestions | 140 ms | 1.0 s | The answer changes with most edits. | |
| Dashboard trends and category usage | 35 ms each | 230 ms each | The answer changes with most edits. | Revisit at a few hundred milliseconds on a real ledger. |
| Reconciliation counts, on the first Tasks read after an amount edit | 0.9 s | 3.8 s | Cached until a write changes something the reports read, which categorizing, notes and marking reviewed do not. | Start with the Amazon reports, the largest part. |
| Balance history (`services/balance_totals.py`) | 40 ms | 250–400 ms | Cached, so it is read once per change to a balance or an amount. | Store a checkpoint for the history flag, or roll up closed months. |
| Full recurring scan | 180 ms | 190 ms | It runs about once a day and reads only recent activity. | |
| Recurring rescan of one payee, after an edit | 70 ms | 80 ms | It reads all recent activity, because a payee's rows cannot be selected in SQL. Not noticeable yet. | Store the payee key on `txn`, with an index. |
| Filling every derived cache after a start | 1.5 s | 13 s | It runs in the background, and nothing waits for it unless it needs the same cache. | |
| Whole-ledger duplicate scan | 0.8 s | 6 s | It runs only after a release changes the matcher. A merge or an account mapping runs it over one group. | |
| Wallet pairing, after an import or a sync | 50 ms | 0.6 s | It follows the wallets' rows and the rows that name a wallet. | |
| Refund pairing, after an import | 27 ms | 270 ms | Small beside the import it follows. | |
| Planner statistics, after an import or a sync | 18 ms | 100 ms | A sampled count is cheaper but misleads the planner (*Obstacles*). | |

What runs most often stays cheap at any size: asking whether the background catch-up has anything to do
takes about a millisecond, and the duplicate sweep looks only at the rows that arrived. The recurring rescan
reads all recent activity whatever was touched, so its cost follows how busy the ledger is and not how long its
history is.

## The Tasks list is recomputed on every mutation

`/tasks` is fetched on every page change, after every write that changes data and on each background
catch-up, so each of its conditions runs at that cadence. A condition keeps its cost down in one of three
ways, and a new one needs one of them:

- **Cached against an epoch**, where the work is expensive and most edits do not change the answer, as
  with the reconciliation counts (`architecture.md` → *Data flow*).
- **Windowed**, so the cost follows recent activity, as with the rule amount checks.
- **Recomputed whole**, where the cost follows the rows the condition is about and not the size of the
  ledger, as with the recurring findings, the reimbursement reminders and the uncategorized count. Caching
  them would gain nothing, because most edits that prompt a check also change the data they read. An index has
  to find those rows: `backend/tests/test_query_budget.py` fails when a check reads every transaction.

Someone who does not use reimbursements pays only a few small lookups for them. Keep that property when
extending the condition. The reminders also load completed reimbursements and drop them afterwards; if
that shows up in the time an edit takes, the fix is a query for what is due that never builds the report.

## Many sessions on one server

When many sessions use one Luma server at the same time, pages can load slowly or stop loading
altogether, even though the computer is mostly idle and the database answers quickly. One person barely
notices it. Ten sessions at once, as the browser tests can run, turn a transaction list that loads in a
fraction of a second into one that takes 10 to 16 seconds.

The requests are waiting for each other: Python runs one piece of Python code at a time, and a request
waits for its turn again after every row it reads (`architecture.md` → *Database concurrency*, which has
the rules that keep this small). A different database would not remove it, because the waiting happens in
Python and not in SQLite.

### What guards against it now

- **The browser tests run three sessions at a time** (`frontend/playwright.config.js`). Past about three,
  requests slow each other down enough to make tests fail for reasons unrelated to the change being
  tested. Three take about the same overall time as ten, because the extra sessions only waited on each
  other.
- **The requests every page makes may not issue more queries as the ledger grows**
  (`backend/tests/test_query_budget.py`).
- **A GET request may not keep the write lock past its own write, nor write again with nothing changed**
  (`backend/tests/test_read_path_write_lock.py`). The exceptions are listed in the test with their
  reasons.
- **`npm run ui:stress` runs the browser tests with ten sessions** and reports how the server held up.
  It is a measurement, not a pass or fail check, and some tests are expected to fail along the way. Run
  it before a release and after changing anything every page asks for, Tasks above all, or how the
  server uses the database. The whole run is kept in `data/stress-logs/`.

### Reading the stress report

Figures from a typical run on 2026-10-15, on a machine with 20 cores:

| Report line | Figure | What it says |
| --- | --- | --- |
| Specs failed | 2, and 22 did not run | Ten sessions are past what the tests can absorb. A run with none failing is good news, not the expected result. |
| `database is locked` errors | 0 | A write waited out the whole lock timeout. Anything above zero means something holds the lock too long. |
| Longest single write | 2.9 s | Mostly time spent waiting for the lock. |
| Requests over a second | 168, 543 s in total | The overall amount of waiting. |
| Slowest request | `GET /api/transactions`, 13 s | The transaction list suffers most, because it reads the most rows. |
| Slowest connections | about 13 s, nearly all in database calls | Time in database calls includes each row's wait for Python's turn, so a long one is either slow SQL or a queue behind other requests. Timing the same request on its own tells which. |

Runs vary by several hundred seconds of waiting, so compare a couple of runs rather than one. A figure far
worse than these, or `database is locked` appearing at all, is worth investigating.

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

## Measuring performance

- **Measure a query or a pass on a copy of a real ledger, and on a larger one**
  (`scripts/query_plan_survey.py`), because the test fixtures are too small to show a cost that grows.
- **Measure rendering on a production build with the React DevTools Components panel closed.** A
  development build and the DevTools hook each inflate render cost enough to change which cost looks
  largest.

---

## Obstacles

- **True incremental backup needs `updated_at` on every table plus delete tombstones**, with every write
  site maintaining them. What avoids it is treating the two halves differently. The ledger can change
  anywhere in its history but is small once zipped, so it is always sent in full. Documents never change
  once written but grow forever, so only they need a delta, and comparing ids is enough to find it.
- **Restore is wipe-and-rebuild with no merge mode**, so a chain of incremental files restores only where
  one file decides what belongs and the rest are a store to draw from. Documents fit that; the ledger
  does not.
- **SQLite can read the whole ledger for a query that needs a few rows of it**, and nothing shows it on a
  small one. The forms that avoid it:
  - Where the account group is what narrows a query, select its rows by account ids bound as values, never by
    comparing a joined account's root (`group_account_ids`, `services/account_groups.py`). Comparing the root
    is fine once an amount or a date has narrowed the rows. The transaction filters are the exception: they
    are built without a connection, so they use a subquery (`group_accounts_sql`, which has what that costs).
  - Select a source's rows through its import batches with the join order fixed by `CROSS JOIN`
    (`oldest_held_pending_date`, `services/pending_supersession.py`).
  - Select a month or a year as a range of dates, never with `LIKE`, which no index on the column serves. A
    quick filter for a date with no year ("9/29") matches every year, so it has no range and uses `LIKE`.
  - Keep the planner's statistics current and counted in full, since SQLite never gathers them itself and
    a sampled count misleads it (`refresh_planner_statistics`, `db/database.py`).
- **A bound is safe only once what falls outside it is reachable.** Paging a list before its archive
  exists hides rows with no way back to them.
- **Paging `GET /import-export/batches` breaks the callers that read it as an aggregate over all
  history.** Each would answer from the first page: the Connections tab's per-connection rollup, the
  import-storage dialog's per-source attribution, the rule-suggestions page's lookup of a batch and its
  source's other batches, the Import page's count of pending rule suggestions, and the data-source manager's
  per-source totals and known template hashes. The hashes decide whether to warn that a sample file is not
  one the source has imported, so a partial set would warn about files it has. Each needs its own endpoint
  first.
- **A backup saved as an ordinary download is held whole by the browser.** Where the browser has a save
  picker (Chromium, on localhost or HTTPS) the backup streams to disk. Elsewhere `downloadUrl`
  (`lib/api.js`) fetches it into memory first, so that an error stays in the app. That matters only once
  documents dominate the size. The way out is to check beforehand what the endpoint can fail on, then
  navigate to it and let the browser stream.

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
  restored ledger and a coverage claim disagreeing with its rows both read as `ok`. What a semantic
  checker should assert is unstarted design.
  → [`backlog/data-consistency-checker.md`](backlog/data-consistency-checker.md)
