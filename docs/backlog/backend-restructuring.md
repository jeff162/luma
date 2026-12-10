# Splitting the backend's oversized functions and modules

## What it is

No change users can see. The backend survey (`code-health-audits.md` → *Refactor smells*) cleared the
duplication; what remains is size. The two ingest paths were each one function of over a thousand
lines; the sync path is now mostly split, and the import path is not. Each makes a change in that area
slower and riskier than it should be. The items:

- **Split `_insert_added`** (`routers/sync.py`, about 280 lines), the last long piece of the sync path.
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

Its helpers are module-level now, with the per-run state in `_SyncRun`, each connection's in
`_ConnectionPull` and the categorization inputs in `_SyncRules`; `_run_sync` is about 540 lines. What is
left is splitting `_insert_added`, along the outcomes it already returns early on: no local account,
refused zero amount, pending advanced in place, already held, duplicate refused, inserted. The
after-sync passes at the end of the function (duplicate sweep, marketplace linking, wallet pairing,
recurring rescan) are already separate calls, and their order is a contract: marketplace linking runs
ahead of the PayPal and wallet pairings (`routers/import_export/marketplaces.py`). The sync tests run
against `tests/_fake_adapter.py`.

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
