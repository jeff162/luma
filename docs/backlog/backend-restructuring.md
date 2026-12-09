# Splitting the backend's oversized functions and modules

## What it is

No change users can see. The backend survey (`code-health-audits.md` → *Refactor smells*) cleared the
duplication; what remains is size. Two functions of over a thousand lines hold the two ingest paths, and
a few modules have grown past one subject. Each makes a change in that area slower and riskier than it
should be. The items:

- **Lift `_run_sync`'s nested helpers out** (`routers/sync.py`, about 1,080 lines). The bulk is ten nested
  functions that share its local state.
- **Split `run_import_parsed` into phases** (`routers/import_export/core.py`, about 1,120 lines, almost
  all one body).
- **Move the summary endpoints out of `routers/transactions.py`** into a router of their own.
- **Move the vault endpoints out of `routers/auth.py`**, away from sign-in, 2FA and passkeys.
- **Move the migrations and epoch triggers out of `db/database.py`**, leaving the schema there.
- **Split `scan_and_store`** (`services/recurring_detection.py`, about 240 lines).

**Where it stands:** ready to build, one item at a time. Each item is its own change, small enough to
review alone; run the whole gate after each one (`docs/agent-profile.md` → *Verification And Tests*). The
order below puts the mechanical moves first and the risky ingest splits last. An item that ships is
deleted from this file, so the next one to do is always the first listed.

**Done when:**

- Each item is either done or recorded here as deliberately left, with the reason.
- No behaviour changes. The backend suite, lint and the browser suite pass after each item, with no
  test edited except to follow a moved name.
- `docs/architecture.md` names the new modules wherever it names the old locations.

## The items, in order

### 1. Summary endpoints out of `transactions.py`

The `/summary/*` routes and their helpers (`_summary_scope`, `_trend_scope`, `_summary_*_sql`,
`_append_summary_filters`) move to `routers/transaction_summaries.py`. The new router mounts at the same
prefix, so no URL changes. `_append_date_window` and `_append_single_account_filter` are shared with the
list feed and stay where both can import them. Tests that import the endpoint functions directly
follow the new module. Mechanical.

### 2. Vault endpoints out of `auth.py`

The `/vault/*` routes (passphrase setup and change, unlock and lock, recovery, the vault passkey) move
to their own router. Before moving
anything, check `docs/security-model.md` and `architecture.md` → *Token vault & transport security* for
anything that depends on these routes being registered with the auth router (every route under `/vault`
carries a `transport` dependency, which must move with it). Mechanical, once that is checked.

### 3. Migrations and epoch triggers out of `database.py`

The `@migration` functions and their registry go to `db/migrations.py`. The four epoch mechanisms and
their trigger builders go to `db/epochs.py`. `CURRENT_VERSION` and `POST_RESTORE_DATA_INIT` move with the
migrations. `AGENTS.md`, `architecture.md` and `data-model.md` name them, so check those references.
Activation order is unchanged (`init_db` still runs migrations, then the deferred post-migration
block). Mechanical, but the change is large, so it is worth a careful read of the diff.

### 4. `scan_and_store`

Lift its three nested helpers (`_rule_series_due`, `_in_scope`, `_covered_by_owned`) to module level,
then split the body into its phases: choosing the payee groups to scan, detection, and storing or
reconciling series. The rules a split must keep are in `data-model.md` → *Recurring series*: user-owned
series, scoped against full scans, and cadence never re-derived.

### 5. `_run_sync`

Lift the nested helpers to module level, one or two per change, passing the shared state explicitly.
Group that state in a small per-run context object, not a growing parameter list. Start with the
leaves: `_account_for`, `_get_card`, `_apply_modified`, `_apply_removed`, `_checkpoint_budget`. Then
`_discover_new_provider_accounts`, `_refresh_provider_fields` and `_record`. `_insert_added` (about 280
lines) goes last, and is then split itself. The after-sync passes at the end of the function (duplicate
sweep, marketplace linking, wallet pairing, recurring rescan) are already separate calls, and their
order is a contract: marketplace linking runs ahead of the PayPal and wallet pairings
(`routers/import_export/marketplaces.py`). The sync tests run against `tests/_fake_adapter.py`.

### 6. `run_import_parsed`

Split along the phases the body already runs through: resolving accounts and the batch, the row loop
(validation, footer detection, dedupe, insert), settling the batch, and the work after the transaction
(duplicate sweep, marketplace linking, refund and wallet pairing). The work after the transaction must
stay outside the import transaction (see `sweep_import_suspects`). Highest risk, so it goes last, one
phase per change.

## Left alone on purpose

- **`init_db` (about 1,300 lines) and `load_demo_data` (about 540):** long, but one is a schema script and
  the other a straight-line demo builder. Splitting them buys little.
- **`core.py` as a whole:** `architecture.md` → *Module layout* explains why the import logic stays
  together. Batch history and account grouping could leave it, but only once item 6 shows what the
  remaining module looks like.
