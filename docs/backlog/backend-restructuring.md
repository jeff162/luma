# Splitting the backend's oversized functions and modules

## What it is

No change users can see. The backend survey (`code-health-audits.md` → *Refactor smells*) cleared the
duplication; what remains is size. Two functions of over a thousand lines hold the two ingest paths, and
a few modules have grown past one subject. Each makes a change in that area slower and riskier than it
should be. The items:

- **Lift `_run_sync`'s nested helpers out** (`routers/sync.py`, about 1,080 lines). The bulk is seven
  nested functions that share its local state.
- **Split `run_import_parsed` into phases** (`routers/import_export/core.py`, about 1,120 lines, almost
  all one body).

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

### 1. `_run_sync`

Lift the nested helpers to module level, one or two per change, passing the shared state explicitly.
Group that state in a small per-run context object, not a growing parameter list. `_account_for`,
`_checkpoint_budget` and the card resolver (`_SyncCards`) are out. Next, introduce that context with the
counters and `touched_ids`, and lift `_apply_modified` and `_apply_removed` with it;
`_refresh_provider_fields` goes in the same change, since `_apply_modified` calls it. Then
`_discover_new_provider_accounts` and `_record`. `_insert_added` (about 280 lines) goes last, and is
then split itself. The after-sync passes at the end of the function (duplicate sweep, marketplace
linking, wallet pairing, recurring rescan) are already separate calls, and their order is a contract:
marketplace linking runs ahead of the PayPal and wallet pairings
(`routers/import_export/marketplaces.py`). The sync tests run against `tests/_fake_adapter.py`.

### 2. `run_import_parsed`

Split along the phases the body already runs through: resolving accounts and the batch, the row loop
(validation, footer detection, dedupe, insert), settling the batch, and the work after the transaction
(duplicate sweep, marketplace linking, refund and wallet pairing). The work after the transaction must
stay outside the import transaction (see `sweep_import_suspects`). Highest risk, so it goes last, one
phase per change.

## Left alone on purpose

- **`init_db` (about 1,300 lines) and `load_demo_data` (about 540):** long, but one is a schema script and
  the other a straight-line demo builder. Splitting them buys little.
- **`core.py` as a whole:** `architecture.md` → *Module layout* explains why the import logic stays
  together. Batch history and account grouping could leave it, but only once item 2 shows what the
  remaining module looks like.
