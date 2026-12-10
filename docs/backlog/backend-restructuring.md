# Splitting the backend's oversized functions and modules

## What it is

No change users can see. The backend survey (`code-health-audits.md` → *Refactor smells*) cleared the
duplication; what remains is size. The two ingest paths were each one function of over a thousand
lines; the sync path has been split, and the import path has not. That makes a change to imports slower
and riskier than it should be. The item:

- **Split `run_import_parsed` into phases** (`routers/import_export/core.py`, about 1,120 lines, almost
  all one body).

**Where it stands:** ready to build, one phase per change; run the whole gate after each one
(`docs/agent-profile.md` → *Verification And Tests*). The item is deleted from this file when it ships.

**Done when:**

- Each item is either done or recorded here as deliberately left, with the reason.
- No behaviour changes. The backend suite, lint and the browser suite pass after each item, with no
  test edited except to follow a moved name.
- `docs/architecture.md` names the new modules wherever it names the old locations.

## The items, in order

### 1. `run_import_parsed`

Split along the phases the body already runs through: resolving accounts and the batch, the row loop
(validation, footer detection, dedupe, insert), settling the batch, and the work after the transaction
(duplicate sweep, marketplace linking, refund and wallet pairing). The work after the transaction must
stay outside the import transaction (see `sweep_import_suspects`). The sync path was split
the same way (`routers/sync.py`: per-run and per-connection state objects, one helper per row outcome).

## Left alone on purpose

- **`init_db` (about 1,300 lines) and `load_demo_data` (about 540):** long, but one is a schema script and
  the other a straight-line demo builder. Splitting them buys little.
- **`core.py` as a whole:** `architecture.md` → *Module layout* explains why the import logic stays
  together. Batch history and account grouping could leave it, but only once item 1 shows what the
  remaining module looks like.
