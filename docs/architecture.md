# Architecture

How Luma is built: its structure, its data flow, and the contracts between subsystems.

This is one of a set of documents that describe Luma. The others include:

- [`data-model.md`](data-model.md) — what each field and state means, and the invariants between them
- [`security-model.md`](security-model.md) — what the security design defends, what it deliberately does
  not, and why
- [`operations.md`](operations.md) — deploying and running an instance
- [`releasing.md`](releasing.md) — building the downloadable artifacts and cutting a release
- [`building-a-connector.md`](building-a-connector.md) — guide to adding a new data source
- [`ui-patterns.md`](ui-patterns.md) — user interface conventions shared across screens

## Contents

- [High-level shape](#high-level-shape)
- [Backend structure](#backend-structure)
- [Frontend structure](#frontend-structure)
- [First run and demo data](#first-run-and-demo-data)
- [Data flow](#data-flow)
  - [How a transaction is added to the ledger](#how-a-transaction-is-added-to-the-ledger)
- [Major subsystems](#major-subsystems)
  - [Transactions and summaries](#transactions-and-summaries)
  - [Rules and categorization](#rules-and-categorization)
  - [Transaction tags](#transaction-tags)
  - [Attached documents](#attached-documents)
  - [Multi-payment purchases](#multi-payment-purchases)
  - [Recurring series](#recurring-series)
  - [Import / export](#import--export)
  - [Detail panels](#detail-panels)
  - [Configuration layers](#configuration-layers)
  - [Identity, access & deployment model](#identity-access--deployment-model)
  - [Token vault & transport security](#token-vault--transport-security)
  - [Data providers (the aggregator seam)](#data-providers-the-aggregator-seam)
  - [Database concurrency](#database-concurrency)
  - [Storage layers](#storage-layers)
- [Cross-platform approach](#cross-platform-approach)
  - [Standalone and server mode](#standalone-and-server-mode)
  - [Stopping](#stopping)
  - [Liveness in the browser](#liveness-in-the-browser)
  - [Packaged builds](#packaged-builds)
  - [Distribution forms and the build stamp](#distribution-forms-and-the-build-stamp)
  - [macOS packaging](#macos-packaging)
  - [License](#license)
  - [Checking for a new version](#checking-for-a-new-version)
  - [The data-location line](#the-data-location-line)
- [Where to change things](#where-to-change-things)
- [Open](#open)

## High-level shape

Luma is a local-first web application with:

- a **FastAPI** backend in `backend/`
- a **React + Vite** frontend in `frontend/`
- **SQLite** as the persistent store

The browser talks only to the local backend API. Application data and persistence are local; external
network dependencies are limited to optional integrations such as Plaid and SimpleFIN Bridge.

**One origin in every topology.** The SPA and the API always share an origin: the Vite dev server
proxies `/api` in development, and a downloaded build or the container image has the backend serve the
built frontend itself (`backend/spa.py`), so one process is a whole application. `CORS_ORIGINS`
therefore defaults to empty, since no shipped topology makes a cross-origin call.

Every response passes the hardening middlewares in `backend/http_hardening.py`; what each defends is in
`security-model.md` → *Other websites in the same browser*.

## Backend structure

- **`backend/main.py`:** bootstrap, middleware and router registration
- **`backend/db/`:** connections, schema, migrations and the epochs
- **`backend/routers/`:** feature-oriented API endpoints
- **`backend/services/`:** logic shared between routers, such as categorization and the crypto helpers
- **`backend/desktop.py`:** the standalone entry point (*Standalone and server mode*)

The backend uses explicit SQL and feature-oriented router modules rather than an ORM.

## Frontend structure

- **`frontend/src/App.jsx`:** the app shell — navigation, bootstrap, and everything drawn around the page
- **`frontend/src/AppRoutes.jsx`:** the route table, kept apart from the shell so it can be mounted, and
  tested, without the shell's bootstrap
- **`frontend/src/pages/`:** top-level screens
- **`frontend/src/components/`** and **`frontend/src/lib/`:** shared UI, hooks and state
- **`frontend/src/help/`:** the help topics, one registry behind both the in-page explainers and the
  Help pages

`lib/api.js` is the one API wrapper the frontend uses, and `lib/filterParams.js` the one translation of
the filter chips into API parameters (`data-model.md` → *Filter facets*).

Before building a piece of UI, look it up in [`shared-components.md`](shared-components.md): it lists,
by job (filtering, transaction lists, dialogs, pickers, charts and more), which shared component to use
and where it lives. The conventions those components follow are in [`ui-patterns.md`](ui-patterns.md),
and how a component works is in the header comment of its own file.

## First run and demo data

- **Local-mode onboarding** is part of the shell's bootstrap: with sign-in off and no identity yet, a
  welcome flow creates the first identity and sends it once to a chosen starting point (import, connect,
  the demo, or an empty app).

- **The demo dataset is built through the real pipelines**, the imports and the same services the
  endpoints call, so a demo ledger cannot reach a state the app could not have produced.

- **While demo data is loaded, nothing else can enter the ledger.** Clearing the demo wipes the tenant
  data database, which is safe only because everything in it is the demo's. So every path that adds
  ledger rows or connections refuses while the demo is loaded (`services/demo_gate.py`), and **a new
  path that brings data in must take this gate.** Attaching a document is not gated: a document belongs
  to a transaction, every transaction is the demo's, and the clear sweeps the files.

- **Clearing touches only the tenant data database**, and refuses unless the demo marker is present;
  identities and credentials are untouched.

- **Loading and clearing are sign-in-protection-off actions; the status is not.** Turning protection on
  leaves loaded demo data in place, still gated, so the status answers in both modes and the banner
  still shows.

## Data flow

1. A page reads global filters from `FilterContext`
2. The page calls `api.js`
3. A FastAPI router executes SQL against SQLite
4. The JSON response returns to the page
5. Local state updates

For many inline edits the UI updates first and the API call is fire-and-forget. The backend remains the
durable source of truth and concurrent editing is rare, so responsiveness is preferred over confirming
each write. When two people edit the same field of one transaction, the last write wins. Each edit writes only
its own field, so edits to different fields do not overwrite each other.

**A change made elsewhere reaches an open page through an epoch.** A tablet keeps a backgrounded page
alive for days, and nothing pushes the server's writes to it. Instead, counters in `db_meta` are moved by
triggers on the tables a page or a cache reads (`db/epochs.py`). The background catch-up (`App.jsx`)
compares the ledger epoch with the last value the page knew and, if it moved, has the open pages
re-query in place. The page's writes are absorbed by re-reading the epoch after each one, so it never
reloads to show its own edit. The derived caches have epochs apart from the ledger's, each shared by the
caches that read much the same columns and moved only by writes to those columns, so the most frequent
edits (categorizing, tagging) leave the expensive caches alone.

**Nothing acts on the data while Luma is not running**: there is no external job such as a cron task.
Background work runs inside the app, started today by a page's catch-up.

**The derived caches are filled ahead of the pages that read them.** A start makes them stale, and a read
that finds one stale runs the whole computation (seconds at ledger scale), so the catch-up ends by
warming them, not awaited. Readers that find the same cache stale share one computation
(`services/cache_fill.py`).

**What an account's settings decided at ingest is re-derived when they change.** A rule category and a
wallet pairing are worked out from the account's type, owner or match text when a row arrives, and
stored. Every write that changes those settings calls `settle_account_change`
(`services/account_settings_followups.py`) after its commit, and anything stored that reads them is
re-derived there or worked out when read.

**Preferences ride the same catch-up** but have no epoch: the read is small, and a preference change has
no page to re-query.

### How a transaction is added to the ledger

```mermaid
flowchart TD
    file["File imported by hand"] --> usable
    watched["File in a watched folder"] --> proven{"Can it run<br/>unattended?"}
    proven -- "no" --> parked["Parked until someone acts"]
    proven -- "yes" --> usable
    sync["Sync from a connection"] --> usable
    usable{"Usable row for a<br/>mapped account?"} -- "no" --> out["Left out"]
    usable -- "yes" --> held{"Already in<br/>the ledger?"}
    held -- "yes, unchanged" --> refused["Refused"]
    held -- "yes, now posted or<br/>its amount revised" --> updated["Existing transaction updated"]
    held -- "no, or not certain" --> rules["Categorized"]
    hand["Entered by hand"] --> rules
    rules --> ledger[("Ledger")]
    ledger -- "imported and synced rows,<br/>after the commit" --> checks["Possible duplicates flagged,<br/>Amazon orders linked,<br/>wallet payments paired"]
```

- **Files and syncs run the same duplicate rules**, and only a certain match is refused. A possible one enters
  the ledger and is flagged by the checks that follow (`data-model.md` → *Duplicate detection*).
- **The checks run after the commit** because they read across the ledger, and doing that inside it would
  block every other write. One that fails never undoes the import or sync, and is made again later
  (`data-model.md` → *Checks owed to new rows*).
- **A transaction entered by hand is not checked for duplicates**, though one that arrives later can be flagged
  against it. The rules run only if it was entered without a category.
- **Amazon order files are not shown.** They have their own pipeline
  ([Amazon order import contract](#amazon-order-import-contract)).

What sets the category is in `data-model.md` → *Categorization at import*, and what parks a file is in
*Watched import folders* there.

## Major subsystems

### Transactions and summaries

- **Uncategorized contract:** `category_id = NULL` is one stored state. Summaries and tree surfaces may
  expose separate synthetic expense and income buckets for it, so uncategorized credits are not counted
  as expense activity.

- **A category edit answers with the row's resolved tags**, because tags inherited from the category,
  its group and the account can only be resolved on the server (`data-model.md` → *Tags*). The client
  patches the edited row in place. A write that moves a row's category as a side effect (a split, an
  amount edit that re-runs the rules) has the client re-query the list instead.

- **Each summary figure means what the list behind it shows.** Totals are signed, so a refund in an
  expense scope is a negative contribution (`data-model.md` → *Reporting assumptions*). A trend bar over
  a range equals what selecting that range lists. A cash-flow month's inflow and outflow are the sides of
  that month's Sankey, because both split on a leaf category's net for the month rather than on each
  transaction's sign. A drill from a cash-flow node lists the rows its figure came from.

- **Bulk edit acts on what the filter matches, not on what was loaded.** A filter selection is resolved
  on the server through the same filter the list feed uses, so "select all matching" covers rows the
  client never loaded. An unrecognized filter key is refused, never dropped, because every filter narrows
  and a dropped key widens the set the actions run against.

### Rules and categorization

- **Behavior:** rules are ordered by specificity, after one term the user sets, a rule's priority
  (`data-model.md` → *Precedence*). A rule can assign a category, rename a merchant, add tags and raise
  an alert, scoped by owner, account or account type. Manually overridden categories are preserved.

- **Shared filter facets:** every axis the FilterBar exposes is declared once and consumed by every
  faceted endpoint (`services/transaction_facets.py`; `data-model.md` → *Filter
  facets*).

- **Owner lens** (`data-model.md` → *Owner lens*): transaction reads narrow on the server. A list a page
  holds whole is narrowed on the client by the owners each item reaches, while the recurring signals and
  Tasks narrow on the server so their counts follow.

- **Applying a match is shared per action.** Every path that runs rules (import, sync, recategorize and
  its preview count) matches through `categorize_transaction` and applies each action through one shared
  point, so the paths cannot diverge and a new rule action is a one-place change. Which category *source*
  wins stays site-specific.

- **An alert is raised only by arriving rows.** Each ingest path records the rows it added inside its own
  transaction, and no re-apply path does, so a new alert rule does not report history
  (`data-model.md` → *Rule alerts*).

- **Re-running the rules never strips a category or rule tag** (`data-model.md` → *How an existing
  transaction's category can change*), and the starter categories and rules are opt-in
  (`data-model.md` → *Seeding*).

### Transaction tags

- **Effective tags** come from four sources: direct, the leaf category, its group and the effective
  account; a block on one row hides a tag whatever its source (`data-model.md` → *Tags*).

- **Two chokepoints:** `services/transaction_tags.py` computes a row's live tags, and
  `tag_filter_membership_sql` builds the tag filter for the list feed, summaries and export, so every
  surface resolves sources and blocks the same way.

### Attached documents

- **One ingestion seam.** File drop, file picker, clipboard paste and a saved email all arrive as the same
  upload of bytes, media type and filename, so a new way of choosing a file does not reach the backend.

- **The bytes are files, not rows**, so file and row cannot share a transaction; the order of the two
  writes is the contract (`data-model.md` → *Attached documents*). Every destructive path deletes rows and
  then, once committed, sweeps the files the ledger no longer references.

- **Serving returns bytes a user supplied**, so it sends the media type recorded at ingest,
  `X-Content-Type-Options: nosniff`, and a sandbox CSP, because a PDF viewer is a scripting host.

### Multi-payment purchases

Several transactions that are one purchase are grouped through `txn_link`. The link changes nothing on
the member rows, so no reporting surface knows it exists (`data-model.md` → *Multi-payment purchases*).

### Recurring series

- **A write owes a rescan of what it touched.** An import, a sync, a transaction edit or a rule apply
  records the payees it touched inside its own write transaction, and the rescan settles them after the
  commit, so a failed rescan is retried rather than lost (`data-model.md` → *When a scan runs*).

- **A money movement between two tracked accounts is one series that owns both legs**
  (`data-model.md` → *Money movement and transfer pairs*), and a rule flagged recurring owns its series
  (`data-model.md` → *Rule-backed series*).

- **Signals are derived on read** (`services/recurring_signals.py`), and Tasks reads the same counts.

- **A series' members are read through the transactions endpoint**, so the drill-down is the shared
  transaction list.

### Import / export

#### Module layout

The import workflow is concentrated in `routers/import_export/core.py` on purpose: preview, saved
profiles, history, undo, duplicate handling, category application and rule learning have to agree, so
that logic stays together. Separable concerns are leaf modules that depend on `core`, never the reverse.

#### Preview contract

The mapping table shows the amounts the import's own parser produces (`preview.py`), because a preview
has to show what the import will do.

#### Batches, history and saved data sources

The workspace that organizes imported categories into groups keeps its draft as shared tenant state,
since it stages the one shared category tree. Saves are revisioned, so a stale save is refused rather
than overwriting another's, and Apply is one transaction.

#### Duplicate detection

All verdict logic is in `backend/services/duplicate_detection.py`, whose docstring has the rule ladder;
what each state and field means is in `data-model.md` → *Duplicate detection*.

- **The service asks the user whether two accounts are the same; it does not infer it.**
- **A verdict lasts as long as its premise.** A row rejected against an import is judged again when that
  import leaves the ledger or the account holding its match is deleted, and a flag that depended on two
  accounts being separate is revisited when they are merged or detached. Every path that removes a premise takes part.

#### Mapping-time distinctness

Giving a source account its own account in the mapping grid also asserts it is none of the accounts it
might have been, so the cross-account sweep does not ask again per transaction. **An assertion may only
cover what the user was shown**, so creating a new account goes through a chooser whenever candidates
exist.

#### Amazon order import contract

The Amazon import has its own pipeline, folded into the same import-batch and undo contracts as a CSV
(`services/amazon_import.py`, `routers/import_export/amazon.py`; meaning in `data-model.md` →
*Transaction links and Amazon order import*). Its attention count is cached on the batch and made stale
by `recon_epoch` (*Data flow*), because the import history and Tasks read it on every load and computing
it runs the whole reconciliation.

Adding another marketplace vendor: `building-a-connector.md` → *Adding a marketplace importer*.

#### Watched import folders

A data source may name a directory on the server, and a file that appears there is imported as an
ordinary batch (`watch.py`; rules in `data-model.md` → *Watched import folders*). Naming a directory is
a statement about the server's filesystem, so the settings are admin-gated, and an installation other
devices can reach watches only inside its allowed roots (`security-model.md` → *Reading and deleting
outside the data directory*; `operations.md` → *Watched folders on a server*).

### Detail panels

Detail panels and dashboard summaries include every matching row for the selected slice and use the net
amount, so a refund in an expense category offsets the expense (`data-model.md` → *Reporting
assumptions*).

### Configuration layers

Every setting resolves through three layers, highest wins:

```text
hardcoded default  <  control-DB `app_setting` row  <  environment variable
```

**An ordinary install needs no configuration file.** Defaults cover the common case, so `.env` is an
override and its absence is normal. The registry in `backend/app_config.py` declares each setting once.

**The environment layer wins** so an operator can force a value from outside the app; a broken stored
setting would otherwise be unreachable. Because an override is invisible from inside the app, the
Settings → Startup configuration report names the layer each value came from.

**`.env` is loaded by an import every entry point makes first** (`backend/load_env_file.py`), because
the database modules read their locations from the environment once, at first import.

**Some settings exist only in the environment:** those needed before the app exists (the ports), before
the database can be found (its location), or that gate destructive tooling. The registry marks them.

### Identity, access & deployment model

The shape is **one shared workspace with multiple login identities**: every member shares the one data
database the configuration names. Nothing in the control database says where the data database is,
because a location written into one file goes stale the moment the files are copied or moved (*The two
databases, and what separates them*). Why the perimeter has this shape is in `security-model.md` →
*Identity and the network perimeter*.

- **Login is an authentication perimeter, not an authorization system.** Every user sees and edits the
  same data, and no data route checks role. Admin gates the install and the perimeter, not the ledger
  (`backend/authorization.py`).
- **Whether the admin surfaces are shown is decided once on each side**: `useShowsAdminFeatures` for what
  the client lists, `shows_admin_features` for the reminders and counts the server sends. Neither is a
  guard; `canAdminister` and `require_admin_or_local` still decide what works.
- **One identity concept, `user_account`.** With sign-in off and on, the same rows serve; the sign-in
  flag decides only whether the password is verified, and it is a workspace setting, never per user,
  because the data is shared.
- **A session ends on the server** (`services/sign_in_sessions.py`), and every sign-in path starts one
  through the same call.
- **Every route that checks a typed secret goes through the attempt limiter**
  (`services/attempt_limiter.py`); what is left out, and why, is in `security-model.md` → *Identity and
  the network perimeter*.
- **A 401 is answered by the shell.** The API wrapper signals a lost session and the shell drops back to
  sign-in or the identity chooser, so a lapsed session is handled the same way from any screen.
- **A passkey is an additional sign-in credential, never a replacement for the password**, and shares no
  storage, endpoint or ceremony with the vault's passkeys (`services/app_passkey.py`; `security-model.md`
  → *Passkeys and the second factor*).

Provider-token protection is independent of this perimeter: the vault secret is per user, so an install
with sign-in off can still hold vault-encrypted tokens.

### Token vault & transport security

Provider secrets are encrypted at rest by the vault (`backend/services/crypto_service.py`, whose
docstring has the mechanism; why it has this shape is `security-model.md` → *Secret custody*). One
workspace key encrypts every per-connection and app-level provider secret. The ciphertext travels with
the data database and its backups, the key material stays in the control database, and the ledger itself
is plaintext.

- **Every encrypted column is registered** in `crypto_service.ENCRYPTED_COLUMNS`, which rotation and
  reset walk, and a test fails if an encrypted column is added without being listed.
- **An unlock belongs to the browser session that made it**, held on the server and never in the cookie,
  and ends after a few minutes without use (`security-model.md` → *An unlock lasts one task*).
- **Connect and sync need an open vault**; a backup and its restore copy ciphertext and need none. A credential that cannot be decrypted during a sync is
  `reauth_required`, because retrying cannot fix it.
- **Transport is a property of the topology, detected per request** (`backend/transport.py`): the backend
  always speaks HTTP, and a networked deployment terminates TLS at a reverse proxy. What is enforced and
  what is advice is in `security-model.md` → *Transport security*.

### Data providers (the aggregator seam)

Data-source aggregators reach the app through one provider-neutral seam, so adding a provider is an
adapter and not a change to the connect and sync callers. `building-a-connector.md` is the guide to
writing one.

**One sync writes to three stores, chosen by who may lose the fact:** durable connection status on
`connection` / `connection_account`; a disposable diagnostic history in `connection_sync_log`, which
nothing user-facing derives from; and the transactions received, on import batches that behave like a
CSV import card (`data-model.md` → *Three stores describe a sync*).

- **A `connection` row is the credential boundary**: the provider, the provider's handle for it, and its
  credential encrypted under the vault. Accounts link to it and keep their rows when it is removed.
- **Capabilities are declared, not branched on by provider name** (`building-a-connector.md` →
  *Capability declarations*).
- **App-level credentials are read from the saved configuration** (`providers.config.resolve_app_config`)
  and passed to every adapter method, so no adapter reads the environment.
- **One connect flow, two entry points.** Everything after the handshake is `providers.establish_connection`;
  a Link-style provider reaches it through its widget's callback route, every other provider through
  the generic connect route.
- **A mapping step runs before the first backfill**, so the first rows are deduplicated against what the
  mapped accounts already hold (`services/connection_mapping.py`). An account the provider adds later is
  discovered by a sync and recorded as unmapped, never mapped by it.
- **Each page is applied and committed before the next is fetched**, so no write transaction spans a
  provider call (*Database concurrency*).
- **The caller owns history state, per account.** The sync decides which accounts want older data and
  the adapter reports how far it reached, so a first backfill, a deepening pull and a late-arriving
  account differ only in which accounts are asked for. A provider with a change feed sends
  each transaction once, so a late-arriving account's history is asked for by date instead (`data-model.md` →
  *History and coverage*).
- **The ledger's currency is a setting adapters are told** (`services/ledger_currency.py`); the adapter
  drops rows in another currency and reports them.
- **Data problems are checked after the sync's rows have committed** (`services/connection_checks.py`),
  because the vault is open then. A check that fails is logged and never fails the sync.
- **`reauth_required` is separate from "syncing failed" because only it is actionable.** An adapter
  raises `ProviderCredentialRejected` when the provider stops accepting the credential, and the flag
  stays until a pull succeeds.
- **Everything that needs an open vault goes through one gate hosted by the app shell**
  (`contexts/VaultGateContext.jsx`), because the sync control in the navigation starts gated work from any
  page.
- **Removing what a connection synced goes through the same undo as a file's**, and resets the
  connection's cursor and coverage, since a cursor left past deleted rows makes them unreachable.
- **Captured fields are declared by the adapter**; those duplicate detection depends on cannot be turned
  off, and they are stored in the shape a CSV import writes.
- **Disconnect** revokes at the provider where the adapter can, and always offers to remove without
  revoking (`security-model.md` → *Revocation*).

### Database concurrency

**The backend is multi-threaded.** FastAPI runs plain `def` endpoints in a worker threadpool, so several
requests execute at once. An `async def` endpoint runs on the event loop instead, where anything
synchronous holds every other request until it returns, so an endpoint is `async def` only to await its
upload and hands everything after that to `run_in_threadpool`. `backend/tests/test_async_routes.py`
checks every route.

**Nothing is shared between those threads.** `get_db()` opens a fresh `sqlite3` connection per call and
closes it at the end of the block; there is no pool. The concurrency that matters is SQLite's.

**WAL: readers never block, writers serialize.** A blocked writer waits out `BUSY_TIMEOUT_SECONDS` and
then fails with `database is locked`.

**A write transaction takes the lock when it opens.** SQLite will not let a transaction that has already
read wait for the write lock, so behind a deferred `BEGIN` a read before the first write turns another
request's brief write into an immediate failure that skips the busy wait.
`backend/tests/test_write_transactions.py` pins it.

**A write transaction contains only the work it exists to do.** Gather what the update needs before
opening it, write, commit, then continue. Anything else held inside makes every other writing request
wait or fail for its duration. In particular:

- **No provider call inside a write transaction.** Sync fetches with nothing open, applies, commits, and
  repeats per page.
- **A write and the analysis after it are separate stages, divided at the commit.** The duplicate
  sweep, the recurring rescan and the wallet pairing each run after the ingest commit, in their own
  connections, guarded so a failure cannot fail the ingest. Where the analysis is owed (the recurring
  rescan, and the checks that look only at the rows an ingest brought, `data-model.md` → *Checks owed to
  new rows*), the debt is recorded inside the write so a failure does not lose it. A long read inside a
  write transaction blocks writers too, because the lock is held from the first write to the commit.
  There are two exceptions. Merging accounts and changing a connection's mapping compare the accounts' rows
  for duplicates inside the write, so the accounts are never joined with that comparison missing. It covers
  only the groups involved. An Amazon import matches its orders to card charges inside its write, so its
  result can say how many matched and the orders are never in the ledger without their links. That matching
  is most of the time the import holds the lock.
- **A read endpoint never holds the write lock past its own write.** SQLite takes the lock for a DELETE
  or UPDATE even when it matches nothing, and the caller's transaction then holds it until the block
  ends. So a read path's maintenance write runs only when a read has found something to change, a cache
  it writes commits at once, and that write degrades under contention instead of returning 500.

**A file import holds its write transaction from first row to commit**: there is nothing to fetch
between rows, and a failed import leaves nothing behind. Its progress therefore cannot be read from the
database, so a CSV import, the one that can run long enough to need it, reports into an in-memory registry
(`services/import_progress.py`) that the browser polls.

**A request-driven catch-up claims itself before its long work** (`single_runner`,
`backend/db/database.py`). The background catch-up, a second tab and a page mount can each ask for the
same work, and each would read "due" before the other stamps it, so two folder scans would import one
file twice. A read-only due check answers the common case without the write lock; only work that is due
takes a claim, and a claim left by a process that died lapses after its lease.

**Every request shares one interpreter lock.** Python lets only one thread run Python code at a time;
the lock that enforces this is the GIL. The `sqlite3` module lets go of it while SQLite works and has to
take it back afterwards, once for each call and once for each row it fetches. While other requests are
busy in Python, each of those take-backs waits its turn, so a request that fetches thousands of rows can
take many times longer than it does alone, even when the machine and the database are mostly idle. The
effect grows with the number of requests in flight (`scale-and-limits.md` → *Many sessions on one
server*). So a request should make few calls and fetch few rows:

- **Let SQL do the counting and filtering.** Ask for `COUNT`, `SUM`, a `WHERE` clause or a `LIMIT`
  rather than fetching rows to count or filter them in Python.
- **One query for a set, never one per item.** Load what a list of rows needs with `IN (…)` in a single
  query, not in a loop that queries for each row. A loop of queries grows with the data and goes
  unnoticed on a small ledger; `backend/tests/test_query_budget.py` is there to catch it.
- **Work every page triggers must stay cheap.** The Tasks poll runs on every page change and after every
  edit. Anything it computes should cost about the same on a large ledger as on a small one. Where that
  is impossible, compute it once and keep the result until the data changes.

**An expression in a predicate needs an index on that same expression.** SQLite matches the expression
textually, so a function around a column opts the query out of every index on the column.
`idx_txn_amount_round` exists because the cross-account duplicate sweep joins on `ROUND(amount, 2)`. A
lookup of one amount near one date writes its window as a range on the bare `date` column, which the index's
second column serves; a window written as `ABS(julianday(t.date) - julianday(?))` is a function too, and
reads every row of the amount in the ledger's history. The sweep reads that much by design: a pair may match
on the transaction date or the posted date, and no single range covers both. So its cost grows with how often
an amount recurs in the whole history.

**Commits are durable and cheap.** No `PRAGMA synchronous` is set, so it is `FULL`: each commit fsyncs
the WAL. That is why the sync path commits per page.

### Storage layers

#### Browser-local storage

`localStorage` (survives reloads on one browser profile) and `sessionStorage` (one tab) hold the
remembered identity selection (a convenience; the session cookie is the source of truth), import draft
state, and other browser-local UI state that is not shared preference data. A preference is cached in the
browser so it is not fetched on every read, but each change is written back to the server.

#### The two databases, and what separates them

The split is by **whose data it is**. Everything the user puts into the app — transactions, accounts,
owners, categories, rules, tags, import history, UI preferences — lives in the **data** database
(`luma-data.db`), so a data backup carries all of it. What the application needs in order to run —
identities, the vault key slots — lives in the **control** database (`luma-control.db`), which is not
part of a data backup and can be created fresh beside existing data.

**Data-connection secrets sit in the data database**, encrypted, while the key that opens them stays in
the control database. Both files are needed to reach a live credential.

**Two control tables describe the installation itself**, and neither is a user's data. `tenant` holds the workspace,
one row whose id is the workspace id, and every user belongs to it. `app_setting` holds the operator's settings and
the app's own secrets, as keys and values. A setting of the ledger goes in the data database instead
(`data-model.md` → *Preferences*). A backup carries neither, apart from the settings that control sign-in.

**The two files carry the same workspace id, and a startup checks it before opening the data
database** (`control_database.pairing_problem`). A mismatched pair would run one installation's sign-ins
and vault against another's ledger, and a path naming nothing would have SQLite create an empty ledger
that looks like total data loss. So a startup that finds no ledger, a ledger with no id, or one with a
different id finishes without opening it and answers every request with the explanation
(`backend/pairing_lock.py`). `operations.md` → *When the two databases do not belong together* has the
cases and the way back from each.

- **A control database with no workspace yet adopts the ledger beside it**, which is what lets a lost
  control database be replaced by a fresh one.
- **The id never changes and never travels.** It is not in a backup and a restore does not wipe it, so
  restoring another system's file keeps this pair together. Unlike `instance_id`, which a restore
  replaces on purpose (`data-model.md` → *The compatibility guard*).
- **Re-pairing is a console action** (`--adopt-ledger`), because whoever can run it can already read both
  files, while anyone who can reach the server must not be able to choose which ledger its sign-ins open.

`data-model.md` is authoritative on tables and fields.

## Cross-platform approach

Luma runs on Windows, Linux, macOS, and Raspberry Pi / ARM Linux. `operations.md` has the operator's
view of each topology and `releasing.md` the build.

### Standalone and server mode

`python -m backend.desktop` serves the SPA and the API from one process on loopback and opens a browser
at it. Its decisions (binding an address but handing out the `localhost` name, a preferred rather than
required port, a second launch joining the first) are in `backend/desktop.py`'s docstring. **Server
mode** is the same process without the desktop conveniences — no browser, no in-app stop, no joining a
running instance — and with the port required, because a reverse proxy is configured with it.

### Stopping

- **The app can stop itself only where the launcher started it.** A desktop user needs it, because a
  macOS bundle's Dock Quit is an Apple Event the Python process cannot answer; on a supervised server it
  would let one user stop the service for everyone, so a deployment started with plain uvicorn has no
  shutdown handler, the route refuses and the control is not drawn.
- **Every way of stopping takes uvicorn's graceful path**, so in-flight requests finish and the lockfile
  is released. The signal handlers that make that true are in `backend/desktop.py`.

### Liveness in the browser

Every open tab learns that the backend has stopped without polling (`frontend/src/lib/backendLiveness.js`).
**The stopped state latches, and coming back is a reload**, because a restart may be on a different
port, session or database. Route chunks load outside the API wrapper, so the lazy loaders report failures
into the same watch.

### Packaged builds

**A packaged build has two roots.** `runtime_config.bundle_root()` is where resources shipped inside the
app live (the built frontend); in a PyInstaller onefile build that is a temporary directory deleted on
exit. `runtime_config.install_root()` is where the executable sits, where a portable copy keeps its
databases and optional `.env`. A checkout has one directory serving as both, and a relative data path is
resolved against the install root only in a packaged build, so a portable copy behaves the same however
it is launched.

A packaged build verifies certificates against the operating system's trust store
(`truststore.inject_into_ssl()` in `backend/main.py`), because a frozen macOS build would otherwise
carry no usable one.

### Distribution forms and the build stamp

**Where writable data defaults to follows from how a copy was distributed** (`releasing.md` → *The two
distribution forms*). The two forms are the same binary, so the build writes the form into the bundle
and `runtime_config.distribution_form()` reads it; the build stamp travels the same way (`releasing.md`
→ *What identifies a build*).

### macOS packaging

macOS gets a onedir build inside a `Luma.app` bundle, around a native wrapper (`macos/main.swift`),
because LaunchServices expects an application to check in with the window server and a Python process
does not. The wrapper is the application and the server is its child, and **each watches the other**:
the child sees the wrapper go when its stdin closes, including after SIGKILL, and the wrapper quits when
the server exits. Onedir, because a onefile bootloader forks and the wrapper's quit signal would reach the
wrong process.

### License

A binary is a conveyed copy, so the AGPL text travels with it: inside the bundle, served to a user of a
hosted instance, and beside the executable in each archive for someone who never runs it. The About page
shows one license link, preferring the local copy, and fetches nothing until it is clicked.

### Checking for a new version

The check is the one outbound request no click directly causes, so it is opt-in. It sends nothing about
the install and takes only a version number from the reply (`services/update_check.py`).

### The data-location line

The navigation pane can show which database this copy is open on. **The paths go only to an
administrator or a local session**, gated on the server, and the switch for the line appears only when
they are present. **The server's name goes to everyone**, because which copy this is matters to every
user of two copies.

## Where to change things

- **Schema changes:** update `init_db` in `backend/db/database.py` **and** register a `@migration(N)`
  (plus a `POST_RESTORE_DATA_INIT[N]` step when the migration derives data from existing rows) in
  `backend/db/migrations.py` — see `data-model.md` → *Schema evolution*

- **User-facing setup or behavior changes:** `README.md`, and an entry under `[Unreleased]` in
  `CHANGELOG.md` when the change is notable (see `AGENTS.md` → *Documentation Consistency*)

- **Version bump:** `APP_VERSION` in `backend/runtime_config.py` is authoritative. `frontend/package.json`
  and `backend/pyproject.toml` carry their own copy because npm and Python packaging read theirs before
  any app code runs; `backend/version_sources.py` names all three, and `scripts/release.py --set-version`
  rewrites them.

## Open

- **Dependency-based query-cache invalidation**, replacing the hand-wired refresh map.
  → [`backlog/query-cache-invalidation.md`](backlog/query-cache-invalidation.md)
