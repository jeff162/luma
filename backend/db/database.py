# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Primary application database: schema and seeding for the financial database.

This file owns the durable model the routers and services share. Its key guarantees
are that fresh databases are created directly in the current shape, existing ones are
advanced in place by `run_migrations`, and core invariants like leaf-only transaction
categories and the built-in shared owner are re-established on startup. The migrations
and the schema version live in `db/migrations.py`, the epoch triggers in `db/epochs.py`.
"""

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from backend.app_logging import log_info, log_warning
from backend.db import contention_trace
from backend.db.epochs import install_epochs
from backend.db.migrations import CURRENT_VERSION, get_db_version, run_migrations, set_db_version
from backend.runtime_config import resolve_db_path

DB_PATH = resolve_db_path()
# Every request uses `DB_PATH`, the database the configuration names. The override exists so a caller can
# aim the code at another file for the length of a block, which is how the tests reach a database of their
# own; nothing in the server sets it.
_current_db_path: ContextVar[str | None] = ContextVar("luma_current_db_path", default=None)
SHARED_OWNER_ID = "shared-owner"
SHARED_OWNER_NAME = "shared"
SHARED_OWNER_COLOR = "#6366f1"


def _normalize_db_path(db_path: str | None = None) -> str:
    path = db_path or _current_db_path.get() or DB_PATH
    return str(Path(path))


def current_db_path() -> str:
    """The data DB path in force right now — the override when one is set, otherwise the configured
    database. Callers that need to put a file *beside* the database (a staged backup artifact, say)
    must use this rather than `DB_PATH` or `data_dir()`: `DB_PATH` can point outside the data directory,
    and neither reflects an override."""
    return _normalize_db_path()


def set_current_db_path(db_path: str):
    return _current_db_path.set(_normalize_db_path(db_path))


def reset_current_db_path(token):
    _current_db_path.reset(token)


def get_shared_owner_row(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT id, name, color
        FROM owner
        WHERE LOWER(name) = LOWER(?)
        ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, name
        LIMIT 1
        """,
        (SHARED_OWNER_NAME, SHARED_OWNER_ID),
    ).fetchone()


def get_shared_owner_id(conn: sqlite3.Connection) -> str | None:
    row = get_shared_owner_row(conn)
    return row["id"] if row else None


def ensure_shared_owner(conn: sqlite3.Connection) -> str:
    row = get_shared_owner_row(conn)
    if row:
        if row["name"] != SHARED_OWNER_NAME or row["id"] != SHARED_OWNER_ID:
            conn.execute(
                "UPDATE owner SET name = ?, color = ? WHERE id = ?",
                (SHARED_OWNER_NAME, SHARED_OWNER_COLOR, row["id"]),
            )
        return row["id"]
    conn.execute(
        "INSERT INTO owner (id, name, color, flag_new_for_review, count_uncategorized_in_tasks) VALUES (?, ?, ?, 1, 1)",
        (SHARED_OWNER_ID, SHARED_OWNER_NAME, SHARED_OWNER_COLOR),
    )
    return SHARED_OWNER_ID


# How long a write waits for another writer before giving up with "database is locked".
#
# WAL lets readers run freely but still serializes writers, so this bounds how long one request's write can
# be delayed by another's. Python's default is 5 seconds, which was chosen for neither this workload nor
# any other — it was simply never set.
#
# It is defence in depth rather than the fix. What made contention long enough to matter was a transaction
# held open across work that is not writing: a sync across provider network calls, an edit across the
# recurring rescan it caused, a read endpoint across the listing after its cache write. Each now commits
# before the long part (`docs/architecture.md` → *Database concurrency*), so the window a writer can collide
# with is short. This value covers what remains: a large import or a backup restore writing in bulk while
# someone clicks something. Raising it further would only trade a visible error for an
# invisible stall, which is the worse failure for a request a user is waiting on.
BUSY_TIMEOUT_SECONDS = 15

# How the transaction Python opens before a write begins; why it is IMMEDIATE is on `get_db`.
WRITE_TRANSACTION_ISOLATION = "IMMEDIATE"


@contextmanager
def get_db(db_path: str | None = None, *, handed_between_threads: bool = False):
    """Open a connection for the length of the block, committing on the way out.

    Nothing written inside the block is visible to another request until it exits. A value another request
    has to see while a long operation is still running — a progress marker, a lock, a heartbeat — is
    therefore written through its own short `get_db()` before the long block opens, and cleared in a
    `finally` after it.

    `handed_between_threads` is for a connection held open across the steps of a streamed response body.
    Each step of a sync generator runs on whichever worker thread is free, so the thread that opens the
    connection is not reliably the one that reads the next row or closes it, and sqlite3 refuses a
    connection outside its creating thread unless told otherwise. It is safe only because such a generator
    is advanced one step at a time: the connection changes hands, it is never shared.

    **A transaction starts by taking the write lock** (`WRITE_TRANSACTION_ISOLATION`). Python opens one
    before the first INSERT, UPDATE or DELETE — or an `executemany` of one, even with nothing to insert —
    and a deferred `BEGIN` would let what follows read before writing. SQLite will not let a transaction
    that has read wait for the write lock: if another request holds it, the write fails at once with
    `database is locked` and `BUSY_TIMEOUT_SECONDS` never applies. Preparing a statement can read too
    (a full-text index reads its settings), so no ordering of the caller's own statements avoids it.
    Reads outside a transaction are unaffected; a code path that opens one itself writes `BEGIN IMMEDIATE`.
    """
    resolved_path = _normalize_db_path(db_path)
    Path(resolved_path).parent.mkdir(parents=True, exist_ok=True)
    traced = contention_trace.enabled()
    conn = sqlite3.connect(
        resolved_path, timeout=BUSY_TIMEOUT_SECONDS, check_same_thread=not handed_between_threads,
        isolation_level=WRITE_TRANSACTION_ISOLATION,
        **({"factory": contention_trace.TracedConnection} if traced else {}),
    )
    if traced:
        conn.trace_start(resolved_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    finally:
        if traced:
            conn.trace_finish()
        conn.close()


@contextmanager
def single_runner(name: str, *, lease_seconds: int = 1800, db_path: str | None = None):
    """Yield True to the one caller allowed to run `name` now, False to any other while it runs.

    For a request-driven catch-up that decides whether it is due and then does long work: two callers
    arriving together (app load and a page mount) would otherwise both read "due" before either stamps
    it, and both do the work. The claim is a `db_meta` row written in its own short immediate
    transaction, so the check and the claim cannot interleave, and it is visible to other requests
    while the long block runs (see `get_db`). It is cleared on the way out; `lease_seconds` lets a claim
    left by a process that died mid-run lapse rather than block the work for good.
    """
    key = f"running:{name}"
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        held = conn.execute(
            "SELECT 1 FROM db_meta WHERE key = ? AND (julianday('now') - julianday(value)) * 86400.0 < ?",
            (key, lease_seconds),
        ).fetchone()
        if not held:
            conn.execute(
                "INSERT OR REPLACE INTO db_meta (key, value) VALUES (?, datetime('now'))", (key,),
            )
    if held:
        yield False
        return
    try:
        yield True
    finally:
        with get_db(db_path) as conn:
            conn.execute("DELETE FROM db_meta WHERE key = ?", (key,))


# Compaction rewrites the whole file, so it is worth running unprompted only when what it gives back is large
# both outright and against the file: 10 MB free in a 30 MB ledger, not 10 MB in a 2 GB one. Smaller slack is
# left on the free list, where SQLite reuses it for the next writes anyway.
COMPACT_MIN_FREE_BYTES = 10 * 1024 * 1024
COMPACT_MIN_FREE_FRACTION = 0.2


def _megabytes(byte_count: int) -> str:
    return f"{byte_count / (1024 * 1024):.1f} MB"


def database_bytes(conn) -> int:
    """The size of the database file this connection is on, free pages included."""
    return _free_and_total_bytes(conn)[1]


def _free_and_total_bytes(conn) -> tuple[int, int]:
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    free_pages = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return free_pages * page_size, page_count * page_size


def _on_disk_bytes(db_path: str) -> int:
    """The database file plus its write-ahead log, which is where a rebuild's pages sit until checkpointed."""
    wal = Path(f"{db_path}-wal")
    return Path(db_path).stat().st_size + (wal.stat().st_size if wal.exists() else 0)


def compact_database(db_path: str | None = None, *, reason: str) -> int:
    """Rebuild the file so the pages a deletion freed go back to the filesystem. Returns the bytes
    given back, or 0 if nothing was reclaimed or the rebuild could not run.

    SQLite keeps freed pages on a free list and reuses them, so a large deletion changes nothing a
    user can see: the file stays exactly the size it was. That is fine for a database that will grow
    back into the space, and wrong for a screen whose name is *Free up import space* — someone who
    clears 39 MB, looks at the file and finds it unchanged has been told something untrue.

    It must run on a connection of its own: VACUUM cannot execute inside a transaction, so it cannot
    be appended to the write it follows. It takes a brief exclusive lock (measured at 0.16s on an 88 MB
    database) and needs roughly twice the file's size in free disk while it rebuilds.

    **It is logged to `luma.log` before it starts as well as after**, with `reason` naming what asked
    for it: the lock is the one way it can be noticed, and a stall that coincides with an opening line
    and no closing one is then attributable. The free list it reports up front is a floor on what the
    rebuild gives back, which also packs partly empty pages.

    **The rebuild is checkpointed and the log truncated in the same connection.** VACUUM writes the new
    file through the write-ahead log, and with any other connection open — the normal state of a running
    server — the log is left holding a copy about the size of the rebuilt database, so the file shrinks and
    the disk does not. What it gives back is therefore measured over both files.

    **A failure here is never the caller's failure.** The deletion it follows has already committed;
    this only decides whether the filesystem hears about it today or the next time one runs. So a busy
    database or a full disk is logged and swallowed rather than turned into an error for work that
    actually succeeded.
    """
    resolved_path = _normalize_db_path(db_path)
    try:
        before = _on_disk_bytes(resolved_path)
        with get_db(resolved_path) as conn:
            free_bytes, total_bytes = _free_and_total_bytes(conn)
    except (OSError, sqlite3.Error):
        return 0
    log_info(
        f"[db] compacting {resolved_path} ({reason}): {_megabytes(free_bytes)} of "
        f"{_megabytes(total_bytes)} is on the free list",
        keep_in_file=True,
    )
    started = time.monotonic()
    try:
        with get_db(resolved_path) as conn:
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error as exc:
        log_warning(f"[db] compaction of {resolved_path} did not run: {exc}")
        return 0
    try:
        after = _on_disk_bytes(resolved_path)
    except OSError:
        return 0
    freed = max(0, before - after)
    log_info(
        f"[db] compacted {resolved_path}: freed {_megabytes(freed)} in {time.monotonic() - started:.1f}s, "
        f"now {_megabytes(after)} on disk",
        keep_in_file=True,
    )
    return freed


def compact_if_worthwhile(db_path: str | None = None, *, reason: str) -> int:
    """Compact after a deletion only when the free space clears both thresholds above; otherwise 0.

    For the paths that delete in bulk as a side effect of something else — emptying the trash, undoing
    an import, removing an account or a connection's history, a restore, startup — where the user has
    not asked for space back, so a rebuild that would return a few kilobytes is a lock for nothing. The
    check reads three pragmas and costs nothing. *Free up import space* calls `compact_database`
    directly, because there the space is the point."""
    resolved_path = _normalize_db_path(db_path)
    try:
        Path(resolved_path).stat()
        with get_db(resolved_path) as conn:
            free_bytes, total_bytes = _free_and_total_bytes(conn)
    except (OSError, sqlite3.Error):
        return 0
    if free_bytes < COMPACT_MIN_FREE_BYTES or free_bytes < total_bytes * COMPACT_MIN_FREE_FRACTION:
        return 0
    return compact_database(resolved_path, reason=reason)


def gather_planner_statistics(conn: sqlite3.Connection) -> None:
    """Count every index in full. A sampled ANALYZE (`PRAGMA analysis_limit`) is not a cheaper estimate of
    the same thing: it reports about as many rows per key as it sampled, whatever the ledger's size, so the
    account index read as ~1,000 rows per account at any scale. As history grew that made it look more
    selective than a date range, and windowed reads began walking every account's whole history. A full count is about 90 ms at ~220k transactions, paid only where the
    ledger changes in bulk."""
    conn.execute("ANALYZE")


def refresh_planner_statistics(db_path: str | None = None, *, reason: str) -> None:
    """Re-estimate the table and index sizes SQLite's query planner chooses plans by (`sqlite_stat1`).

    Without them the planner guesses, and on this schema it guesses badly: it reads a whole-ledger query
    through the partial amount index, a lookup per row, and passes over the account and import-batch
    indexes for joins it would otherwise start from them. Run where the ledger changes size in bulk — at
    startup, after an import or a sync, and after a restore — since the estimates only drift with the data.
    `PRAGMA optimize` would be the usual call, but before SQLite 3.46 it re-analyzes only the tables the
    same connection has already queried, which on a fresh connection is none.

    The statistics are a table of SQLite's own, which a backup leaves out (`sqlite_%`), so a restored
    ledger has none until this runs. Like compaction, a failure here is never the caller's failure: the
    work it follows has committed, and stale estimates cost speed, not correctness.
    """
    resolved_path = _normalize_db_path(db_path)
    try:
        with get_db(resolved_path) as conn:
            gather_planner_statistics(conn)
    except sqlite3.Error as exc:
        log_warning(f"[db] planner statistics for {resolved_path} were not refreshed ({reason}): {exc}")


def get_db_instance_id(conn) -> str:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS db_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    row = conn.execute("SELECT value FROM db_meta WHERE key = 'instance_id'").fetchone()
    if row and row["value"]:
        return row["value"]
    return new_db_instance_id(conn)


def new_db_instance_id(conn) -> str:
    """Give the database a fresh `instance_id`, the identifier its backups carry. A restore calls this, so
    a backup made before it reads as another system's (`data-model.md` → *Backups*)."""
    instance_id = str(uuid.uuid4())
    conn.execute(
        "INSERT OR REPLACE INTO db_meta (key, value) VALUES ('instance_id', ?)",
        (instance_id,),
    )
    return instance_id


# Which workspace this financial database belongs to: the id of the control database's one `tenant` row,
# written into both files so a startup can tell whether the two it was configured with belong together
# (`control_database.pairing_problem`). Unlike `instance_id` it never changes, a restore included, and it
# is never carried in a backup: `db_meta` is not exported and a restore does not wipe it.
WORKSPACE_ID_KEY = "workspace_id"


def get_workspace_id(conn) -> str | None:
    """The workspace this database belongs to, or None when it has not been given one. Writes nothing, so
    it is safe on a database that may belong to another installation."""
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'db_meta'"
    ).fetchone()
    if not has_meta:
        return None
    row = conn.execute("SELECT value FROM db_meta WHERE key = ?", (WORKSPACE_ID_KEY,)).fetchone()
    return row[0] if row and row[0] else None


def set_workspace_id(conn, workspace_id: str) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS db_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.execute(
        "INSERT OR REPLACE INTO db_meta (key, value) VALUES (?, ?)", (WORKSPACE_ID_KEY, workspace_id),
    )


def get_tenant_workflow_state(conn, key: str) -> dict:
    """Read a shared (tenant-wide, not per-user) state blob from `import_workflow_state`. This is the
    one place app-wide *data state* lives that is neither a transaction-graph row nor a per-user
    preference — e.g. the demo marker and the category-workspace draft. Returns {} when absent or
    un-parseable."""
    row = conn.execute(
        "SELECT payload_json FROM import_workflow_state WHERE key = ?", (key,)
    ).fetchone()
    if not row:
        return {}
    try:
        value = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def set_tenant_workflow_state(conn, key: str, payload: dict) -> None:
    conn.execute(
        """
        INSERT INTO import_workflow_state (key, payload_json)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET payload_json = excluded.payload_json
        """,
        (key, json.dumps(payload or {})),
    )


def _alphabetize_top_level_category_groups(conn: sqlite3.Connection):
    for category_type in ("income", "expense"):
        rows = conn.execute(
            """
            SELECT id
            FROM category
            WHERE parent_id IS NULL
              AND COALESCE(category_type, 'expense') = ?
            ORDER BY LOWER(name), name, id
            """,
            (category_type,),
        ).fetchall()
        for index, row in enumerate(rows):
            conn.execute(
                "UPDATE category SET sort_order = ? WHERE id = ?",
                (index, row["id"]),
            )


def init_db(db_path: str | None = None):
    resolved_path = _normalize_db_path(db_path)
    migrated_from = None
    with get_db(resolved_path) as conn:
        existing_tables = {
            row["name"]
            for row in conn.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type = 'table'
                  AND name NOT LIKE 'sqlite_%'
                """
            ).fetchall()
        }
        is_fresh_db = len(existing_tables) == 0

        conn.executescript("""
            -- Provider-agnostic data-source connections (Plaid, SimpleFIN, and any adapter after). One row per
            -- linked connection, carrying a `provider` discriminator and the opaque per-connection
            -- credential vault-encrypted under the workspace DEK (`credential_enc`; the plaintext column is
            -- always ''). `external_id` is the provider's stable handle (Plaid's item_id); accounts link
            -- back via account.connection_id (see the account table). The credential store — superseded the
            -- old `plaid_item` table, dropped in migration v20.
            CREATE TABLE IF NOT EXISTS connection (
                id             TEXT PRIMARY KEY,
                provider       TEXT NOT NULL,
                external_id    TEXT,
                credential     TEXT NOT NULL DEFAULT '',
                credential_enc TEXT,
                institution    TEXT,
                -- What the user calls this connection on screen, in place of `institution`. Display only:
                -- `institution` stays the provider's value, which a re-link rewrites and stored labels were
                -- written from (`services/connection_names.py`). NULL when the institution is shown as-is.
                nickname       TEXT,
                created_at     TEXT NOT NULL DEFAULT (datetime('now')),
                -- Cursor for the provider's incremental transaction API (Plaid /transactions/sync). NULL
                -- until the first cursor-based sync; advanced each page. Lets routine syncs pull only deltas.
                transactions_cursor TEXT,
                -- JSON list of the transaction ids the provider has reported removed and the sync has not
                -- yet applied, or NULL when there are none. A pull applies removals after its last page
                -- (`routers/sync.py`), but the cursor commits with each page, and the provider does not send a
                -- removal again once the cursor is past it. So the list is written with the cursor, carried
                -- into the next pull if this one fails, and kept or cleared wherever the cursor is.
                deferred_removals TEXT,
                -- The cursor the unfinished run of pages began from, while one is unfinished (a page answered
                -- `has_more`); NULL otherwise, and '' for a run that began with no cursor. A provider whose
                -- data changes mid-run can only be read again from here (`ProviderFeedChanged`), and a run
                -- can span syncs. Kept, cleared and backed up with the cursor.
                paging_start_cursor TEXT,
                -- 1 once the provider reports the historical backfill is complete (HISTORICAL_UPDATE_COMPLETE).
                -- Rows synced while 0 land on the connection's single "initial import" card; after 1, on the
                -- normal monthly period cards. See routers/sync.py.
                initial_sync_complete INTEGER NOT NULL DEFAULT 0,
                -- JSON list of optional per-transaction capture-field keys the user turned on for this
                -- connection (see ProviderAdapter.capture_fields). NULL = the adapter's defaults. Locked
                -- fields are always captured and never appear here.
                captured_fields TEXT,
                -- 1 = each sync asks the provider for a live balance rather than the copy it last cached,
                -- for an adapter that offers the choice (`ProviderAdapter.offers_realtime_balances`). Off by
                -- default because the provider bills each live request.
                realtime_balances INTEGER NOT NULL DEFAULT 0,
                -- Sync health, so the Connections card can report it without being expanded. These four
                -- describe DIFFERENT things and are deliberately not collapsed into one:
                --   last_synced_at            the last *successful* pull — the freshness of the data, not
                --                             the time of the last attempt, so a failing connection reads
                --                             as stale rather than as recently synced.
                --   last_sync_error(_at)      the most recent failure; cleared by any success.
                --   consecutive_sync_failures how many in a row — what separates a transient blip from a
                --                             connection that has stopped working. Reset (not decremented)
                --                             on success: one good pull settles the question.
                --   last_sync_warnings        JSON list of problems reported by a pull that otherwise
                --                             SUCCEEDED (one bank on a multi-bank credential needing
                --                             re-auth). Replaced each pull, so a fixed bank stops being
                --                             reported without anyone dismissing anything.
                last_synced_at            TEXT,
                last_sync_error           TEXT,
                last_sync_error_at        TEXT,
                consecutive_sync_failures INTEGER NOT NULL DEFAULT 0,
                last_sync_warnings        TEXT,
                -- 1 when the provider has stopped accepting the stored credential and the user must
                -- connect again. Deliberately NOT derived from consecutive_sync_failures: that counts how
                -- long something has been wrong, while this says retrying cannot fix it, and a card should
                -- lead with the second. Sticky until a pull succeeds, so the network errors that follow a
                -- revocation don't bury it. For a provider with no revocation API (SimpleFIN) the user
                -- revokes at the provider's own site, and the refusal recorded here is the ONLY notice
                -- this app ever gets that they did.
                reauth_required           INTEGER NOT NULL DEFAULT 0,
                -- When a sync of this connection started, or NULL when none is running. Written and
                -- cleared **outside** the pull's own transaction (see `_set_sync_running`), because a
                -- marker announcing a sync is worthless if it only becomes visible once that sync has
                -- finished. It exists so the in-progress state outlives the page that started it: the poll
                -- loop lives in component state, so navigating away used to re-enable "Sync now" and invite
                -- a second concurrent pull. Believed only for `_SYNC_MARKER_STALE_AFTER`, so a process that
                -- dies mid-sync cannot leave a connection looking permanently busy.
                sync_started_at           TEXT,
                -- What this connection has already spent against a metered provider's published request
                -- limits, in whatever shape that provider's adapter needs (SimpleFIN keeps refilling token
                -- buckets here; see its module docstring). Opaque to everything but the adapter.
                --
                -- Deliberately NOT part of transactions_cursor, though both are adapter-owned state, because
                -- the two have opposite persistence rules. A cursor is a claim about data held, so it must
                -- roll back with the rows a failed pull never inserted; spending must never roll back, since
                -- the requests were made whatever became of the pull. Sharing one column would force a
                -- single rule on both, and each one's correct rule is the other's bug — a budget that
                -- forgets a failed pull's requests overruns the limit precisely when a user is retrying a
                -- broken connection hardest, and the penalty for overrunning is a disabled token.
                provider_request_budget   TEXT,
                -- Live progress of the sync currently running, as JSON, or NULL when none is. Written at
                -- every page commit and cleared when the run ends, so it is readable by any request while
                -- a pull is still in flight — which is the whole point: a long backfill is one HTTP call,
                -- so its own response says nothing until it is over, and a client that navigated away or
                -- reloaded has nothing to reconnect to. Paired with `sync_started_at`, which says a run
                -- exists; this says how far it has got.
                sync_progress             TEXT,
                -- What the most recent sync of this connection DID, as the connection card reports it:
                -- one outcome word ('ok'/'attention'/'incomplete'/'failed', see `sync_outcome` in
                -- services/providers/config.py) plus a JSON summary of its counts and the per-account
                -- breakdown the card's chips render.
                --
                -- Here rather than derived from `connection_sync_log` on read, because that table is a
                -- diagnostic ring buffer: capped, pruned on every write, and emptied outright by
                -- `DELETE /sync/diagnostics`. A card reading it lost its whole "Last sync" block — on a
                -- perfectly healthy connection — the moment anyone cleared a debugging view. This is the
                -- durable record; the log keeps the diagnostic detail (cursor fingerprints, request
                -- windows, allowance, status sequence) that no card renders. Both are written from the
                -- same assembled facts in one call, so they cannot describe one pull two ways.
                --
                -- NULL means "never synced", which the card reads as "no record yet" rather than as a
                -- zero-count success. Distinct from `last_sync_error`, which says the connection is broken
                -- *right now* and outranks the stored word when the card renders.
                last_sync_outcome         TEXT,
                last_sync_summary         TEXT,
                -- When `provider_request_budget` was last written. The budget belongs to the credential,
                -- not to the machine, so after a restore the copy that matters is whichever was written
                -- last, here or on the system the backup came from; its contents are the adapter's, so
                -- this is what the restore compares. NULL means unknown and loses to any stamped copy.
                provider_request_budget_at TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_connection_provider_external
                ON connection(provider, external_id);

            -- One row per account a connection offers — the connection's *data source* record, and the
            -- durable answer to "what does this provider account map to locally?". It is the direct analog
            -- of a CSV import's account-mapping step: a provider account may be mapped onto an existing
            -- account, created as a new one, grouped under an existing one, or skipped entirely.
            -- Without this the mapping was implicit (one new account per provider
            -- account, no way to revisit) and duplicate detection had no alias to work from.
            --
            -- Two things only this table can hold: a provider account the user chose to SKIP (no local
            -- account row exists to carry that decision, so a refresh would recreate it forever), and the
            -- provider-reported name/mask/type, kept separately so the mapping UI can still show what the
            -- *bank* calls an account after it has been mapped onto a locally-renamed one.
            --
            -- Coverage lives here rather than on a sync's import_batch card because a cursor delta is not a
            -- date range — it is "everything new since a checkpoint", scattered across arbitrary dates. The
            -- *sync chain* is what carries a coverage claim: a range pull establishes coverage_start_date,
            -- each successful delta advances coverage_through_date, a failed sync simply leaves it unmoved,
            -- and a cursor reset clears both. See docs/data-model.md.
            CREATE TABLE IF NOT EXISTS connection_account (
                connection_id       TEXT NOT NULL REFERENCES connection(id) ON DELETE CASCADE,
                external_account_id TEXT NOT NULL,
                -- The local account this provider account feeds. NULL while unmapped, and for 'skip'.
                account_id          TEXT REFERENCES account(id) ON DELETE SET NULL,
                -- NULL = not yet mapped (the UI badges these); otherwise
                -- 'new' | 'existing' | 'group' | 'skip'.
                mapping_mode        TEXT,
                -- The existing account this decision points at, per mode: the account adopted
                -- ('existing') or the parent to nest under ('group'). NULL for 'new' and 'skip'.
                -- Kept on the mapping row rather than
                -- inferred from the resulting account so the decision survives the account being rebuilt
                -- (a restore wipes accounts but not connections), and so re-applying a mapping restores
                -- the same relationship. Only 'existing' feeds the dedupe ladder's explicit-alias
                -- precondition — 'group' is a *different* physical account and must not.
                target_account_id   TEXT REFERENCES account(id) ON DELETE SET NULL,
                provider_name          TEXT,
                provider_official_name TEXT,
                provider_type          TEXT,
                provider_subtype       TEXT,
                provider_mask          TEXT,
                -- The account's denomination as the provider states it, NULL when it states none. The
                -- ledger holds one currency at a time (a user setting; services/ledger_currency.py) and `txn.amount`
                -- carries no denomination beside it, so an account in another currency has its transactions
                -- DISCARDED rather than imported at face value — otherwise its amounts would silently join
                -- every total. Recorded at connect/refresh time, before any mapping decision, so the
                -- mapping UI can warn instead of letting the user create an account that can never fill.
                -- NULL means "not stated", never "not the ledger's": the field is optional in the
                -- protocols, and rejecting an account over a missing field would discard real data.
                provider_currency      TEXT,
                coverage_start_date    TEXT,
                coverage_through_date  TEXT,
                -- How many trailing days of the covered range are treated as SOFT (reconciled one-to-one
                -- rather than blanket-rejected). An aggregator lags the bank by several days, so its most
                -- recent days are incomplete; 7 covers the observed posting lag. See duplicate_detection.
                terminal_window_days   INTEGER NOT NULL DEFAULT 7,
                -- History-fetch state, per account, because that is the level the facts are true at. A
                -- connection's accounts do not advance together: one added on the provider's side later
                -- starts with no history while its siblings are years deep.
                --   history_complete      this account has no OLDER data — a different claim from
                --                         coverage_start_date, which says only how far back we fetched and
                --                         cannot tell "history ran out" from "we stopped where asked" or
                --                         "we ran out of request budget". Only the first may stop a later,
                --                         deeper request from looking again.
                --   history_empty_streak  consecutive empty windows for THIS account, the per-account form
                --                         of the two-empty-windows stop (one empty window is a quiet
                --                         quarter; two is the end of history). Persisted so a walk that
                --                         pauses resumes counting rather than starting the streak over.
                history_complete       INTEGER NOT NULL DEFAULT 0,
                history_empty_streak   INTEGER NOT NULL DEFAULT 0,
                -- The external id of this connection's provider account that took over the local account this
                -- one fed. Set only on a 'skip' row; NULL otherwise. A local account takes one provider
                -- account, so the other is retired rather than left contending for it, and hidden from the
                -- mapping screen (services/connection_mapping.py, `_resolve_shared_claims`).
                replaced_by            TEXT,
                -- The last day a pull's provider listing returned this account whole (`complete_listings`).
                -- NULL for a provider that lists nothing, and until a pull has. It is what tells a provider
                -- account that is still reported from one whose id the provider has since replaced.
                last_listed_at         TEXT,
                created_at          TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at          TEXT,
                PRIMARY KEY (connection_id, external_account_id)
            );
            CREATE INDEX IF NOT EXISTS idx_connection_account_account
                ON connection_account(account_id);

            -- Diagnostic log of provider sync calls (one row per connection per /sync call), captured only
            -- when developer options are enabled. Provider-agnostic by construction: it records the neutral
            -- fields every adapter speaks (see services/providers/base.py), so it serves Plaid today and any
            -- future aggregator unchanged. Its purpose is to explain *why* a sync fetched what it did —
            -- chiefly the historical-backfill readiness: `status_sequence` is the JSON list of the adapter's
            -- update_status signal (Plaid's transactions_update_status today) seen across the drained pages,
            -- and `became_complete` records the call that flipped the connection out of its initial pull.
            -- Cursors are stored only as a short fingerprint (length + prefix), never the full opaque token.
            -- Despite the name it is the log of every data-connection operation, not only syncs: `event`
            -- says which, and a non-sync row fills only the columns that describe it plus `detail`. See
            -- services/connection_log.py. connection_id is NULL only for a connect that failed before the
            -- provider issued a connection, and carries no foreign key: a disconnect deletes the
            -- connection's other rows and keeps its own, under the id of a connection that is gone (see
            -- migration v60). provider/institution are a snapshot that labels a row without a join.
            CREATE TABLE IF NOT EXISTS connection_sync_log (
                id              TEXT PRIMARY KEY,
                connection_id   TEXT,
                provider        TEXT,
                institution     TEXT,
                -- 'sync' | 'connect' | 'reconnect' | 'refresh_accounts' | 'disconnect' | 'reissue' | 'revoke'
                event           TEXT NOT NULL DEFAULT 'sync',
                -- JSON object of the event's own facts for a non-sync row (accounts offered, whether a
                -- disconnect revoked at the provider); NULL for a sync, whose facts have columns.
                detail          TEXT,
                started_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                finished_at     TEXT,
                mode            TEXT,     -- 'initial' (historical backfill) | 'routine' (cursor deltas)
                days_requested  INTEGER,
                cursor_before   TEXT,
                cursor_after    TEXT,
                pages           INTEGER NOT NULL DEFAULT 0,
                added           INTEGER NOT NULL DEFAULT 0,
                updated         INTEGER NOT NULL DEFAULT 0,
                removed         INTEGER NOT NULL DEFAULT 0,
                skipped         INTEGER NOT NULL DEFAULT 0,
                status_sequence TEXT,     -- JSON array of transactions_update_status, one per drained page
                final_status    TEXT,
                became_complete INTEGER NOT NULL DEFAULT 0,
                error           TEXT,
                -- Non-fatal messages from this call, both JSON arrays. `warnings` are the user-actionable
                -- ones (a bank needing re-auth) and mirror what the connection card shows; `advisories`
                -- are [{message, count}] for things nobody can act on — what the provider said about our
                -- own request, and the sync's own "nothing importable because…" notices. The card
                -- deliberately shows only the former; the log keeps both, per call.
                warnings        TEXT,
                advisories      TEXT,
                -- The half of `skipped` that means data was lost (no local account to put a row in) kept
                -- apart from the half that is routine (a row already held — the incremental overlap
                -- re-asks for days on purpose). One number could not be shown anywhere without crying
                -- wolf on every sync; `already_held` on an *initial* pull is separately a contradiction.
                skipped_no_account   INTEGER NOT NULL DEFAULT 0,
                skipped_already_held INTEGER NOT NULL DEFAULT 0,
                -- {provider account id: {added, updated, skipped_*}} for this call. Keyed by the provider's
                -- id, not the local account's, so an account with no local destination still appears —
                -- a breakdown built from what landed can never mention the account that received nothing.
                account_counts  TEXT,
                -- [{card, added}] — which import cards this pull's rows landed on. A sync files each row
                -- under its own transaction month, so one call routinely writes to several cards while
                -- `added` reports a single total; without this the total reconciles against nothing the
                -- Import/Export page shows, and reads as rows having disappeared.
                card_counts     TEXT,
                -- [{start, end}] — the date ranges actually requested, in order. A walking, budgeted
                -- adapter makes many requests per call and can stop partway, so neither the rows returned
                -- nor the resume checkpoint can reconstruct what was looked at. Empty for a cursor
                -- provider, which asks for "everything since this token" and names no window.
                requested_windows TEXT,
                -- Vestigial: the metered allowance a pull left behind, written by older builds. What is
                -- left is now reported on the connection listing, read from
                -- `connection.provider_request_budget`; the log records what a call spent.
                request_allowance TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_connection_sync_log_started
                ON connection_sync_log(started_at);

            -- Wrong data from a source, tracked until the source is right (`docs/data-model.md` → *Data
            -- problems*). `source_id` is the connection or the file source, `connection_id` the first of
            -- those; neither is a foreign key, since a problem outlives its connection.
            CREATE TABLE IF NOT EXISTS data_problem (
                id               TEXT PRIMARY KEY,
                kind             TEXT NOT NULL,   -- 'extra' | 'wrong_date' | 'wrong_amount'
                status           TEXT NOT NULL,   -- 'found' | 'reported' | 'claimed_fixed' | 'fixed'
                source_id        TEXT,
                connection_id    TEXT,
                provider         TEXT,
                source_name      TEXT,
                created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                reported_at      TEXT,            -- a timestamp, or the day alone where the user gave it
                ticket           TEXT,            -- what the source calls the report
                claimed_fixed_at TEXT,
                last_checked_at  TEXT,            -- the last attempt, whatever came of it
                still_wrong_at   TEXT,            -- a check contradicted 'claimed_fixed'
                report_text      TEXT,
                statement_json   TEXT             -- {"filename", "lines": [{"page", "text", "amount"}]}
            );
            -- A problem's transactions: each suspect, and the real row beside it (`suspect_id` names whose).
            -- The values are the ledger row's when it was listed, and the JSON is {"row", "record"}: the
            -- source's record as first received and as last received, with Luma's reading of it.
            CREATE TABLE IF NOT EXISTS data_problem_txn (
                id                      TEXT PRIMARY KEY,
                problem_id              TEXT NOT NULL REFERENCES data_problem(id) ON DELETE CASCADE,
                role                    TEXT NOT NULL,   -- 'suspect' | 'beside'
                suspect_id              TEXT,
                txn_id                  TEXT,
                external_transaction_id TEXT,
                external_account_id     TEXT,
                date                    TEXT,
                posted_date             TEXT,
                amount                  REAL NOT NULL,
                description             TEXT,
                expected_date           TEXT,
                expected_amount         REAL,
                record_json             TEXT,
                latest_json             TEXT,
                result                  TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_data_problem_txn_problem ON data_problem_txn(problem_id);
            -- What outlives a problem: 'settled' rows are not listed again, 'keep_out' rows are not synced
            -- again while unchanged. Keyed by the provider's id, or 'txn:<id>' for a file's row.
            CREATE TABLE IF NOT EXISTS data_problem_mark (
                mark_key    TEXT PRIMARY KEY,
                mark        TEXT NOT NULL,
                txn_id      TEXT,
                amount      REAL,
                posted_date TEXT,
                date        TEXT,
                description TEXT,
                created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            );

            -- App-level provider credentials (one row per provider): the app secret that identifies the
            -- Luma app to the aggregator (Plaid's client_id + secret), moved out of `.env` into the DB.
            -- Only `secret` is sensitive — it is vault-encrypted
            -- under the workspace DEK (`secret_enc`; the plaintext column is always ''); `client_id`/`env`
            -- are semi-public and stored plaintext. Distinct from `connection` (the per-bank credential).
            CREATE TABLE IF NOT EXISTS provider_config (
                provider   TEXT PRIMARY KEY,
                client_id  TEXT NOT NULL DEFAULT '',
                secret     TEXT NOT NULL DEFAULT '',
                secret_enc TEXT,
                env        TEXT NOT NULL DEFAULT 'sandbox',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            -- Two-level category hierarchy: groups (parent_id NULL) and leaves.
            -- Transactions are assigned to leaves only.
            CREATE TABLE IF NOT EXISTS category (
                id                  TEXT PRIMARY KEY,
                parent_id           TEXT REFERENCES category(id) ON DELETE SET NULL,
                name                TEXT NOT NULL,
                category_type       TEXT,
                sort_order          INTEGER NOT NULL DEFAULT 0,
                exclude_from_totals INTEGER NOT NULL DEFAULT 0,
                system_key          TEXT,
                import_source_batch_id TEXT REFERENCES import_batch(id) ON DELETE SET NULL,
                is_active           INTEGER NOT NULL DEFAULT 1,
                set_aside           INTEGER NOT NULL DEFAULT 0,
                import_pending      INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_category_active ON category(is_active);

            -- keyword is matched as a case-insensitive substring of merchant_name or raw_name.
            -- When several rules match a transaction the most specific wins, by the categorizer's
            -- precedence order (owner-scoped, then account-scoped, then longer keyword, then more
            -- conditions — see services/categorizer.load_categorization_rules).
            -- amount_min/amount_max allow the same payee to map to different categories
            -- depending on transaction size (e.g. small Costco = groceries, large = shopping).
            CREATE TABLE IF NOT EXISTS category_rule (
                id           TEXT PRIMARY KEY,
                category_id  TEXT REFERENCES category(id) ON DELETE CASCADE,
                keyword      TEXT NOT NULL,
                amount_min   REAL,
                amount_max   REAL,
                debit_credit TEXT NOT NULL DEFAULT 'both',
                clean_name   TEXT,
                owner_id     TEXT REFERENCES owner(id) ON DELETE SET NULL,
                account_id   TEXT REFERENCES account(id) ON DELETE SET NULL,
                -- Optional scope by account *type* (e.g. 'paypal', 'amazon'): the rule matches only rows
                -- whose effective account is of this type. Parallel to account_id but covers every account
                -- of the type with one rule. Part of the matcher identity; precedence account_id > type.
                account_type TEXT,
                -- 1 = also match the rule's keyword against the row's captured import source text
                -- (description + extra evidence fields like "Original Statement"), not just the
                -- merchant/raw/display name. Opt-in per rule; part of the rule's matcher identity.
                match_source_text INTEGER NOT NULL DEFAULT 0,
                -- Optional merchant matcher (JSON) that supersedes the single-substring `keyword` when
                -- present: filters alone as {"op":"and","clauses":[{"type":"contains","text":"…"}, …]},
                -- or alternatives with filters as {"op":"any_and","any":[…],"all":[…]} — at least one
                -- alternative and every filter must be a substring of the row's name (or source text).
                -- `keyword` mirrors the joined texts so search keeps working; NULL = a plain keyword rule.
                -- See categorizer.build_match_expr for the canonical form.
                match_expr TEXT,
                -- 1 = this rule declares a recurring series: its matches are members of the
                -- recurring_series row that points back here via rule_id (see recurring_series).
                is_recurring INTEGER NOT NULL DEFAULT 0,
                -- The newest transaction *date* this rule has applied a live effect (category/rename/tag) to,
                -- kept as a monotonic-forward max. Powers the stale-rule cleanup + sort. NULL = never applied.
                last_effect_date TEXT,
                -- Soft-delete marker for the rules trash: non-NULL = trashed (recoverable). The categorizer
                -- and matcher-identity ignore trashed rules; the row survives for restore/purge.
                deleted_at TEXT,
                -- Set only on a trashed recurring rule: the series it owned and the transactions removed
                -- from it (JSON, routers/rules.py `_rule_series_snapshot`), so restore brings them back.
                -- Trashing deletes the series itself, so nothing that reads series sees one without a rule.
                trashed_series_json TEXT,
                -- 1 = app-managed rule (auto-created money-movement Type rules); excluded from stale-rule cleanup.
                is_managed INTEGER NOT NULL DEFAULT 0,
                -- The user's precedence term, read before every inferred one (higher wins; levels in
                -- categorizer.RULE_PRIORITY_LEVELS). Not part of the matcher identity. Not named `priority`
                -- because older backups still carry a column of that name with another meaning, and
                -- restore copies any payload column the table has.
                priority_level INTEGER NOT NULL DEFAULT 0,
                -- 1 = a matching transaction that arrives raises a Task (services/rule_alerts.py), titled
                -- with `alert_message` when one is set.
                alert        INTEGER NOT NULL DEFAULT 0,
                alert_message TEXT
            );

            -- `flag_new_for_review`: whether this owner's transactions arrive flagged `needs_review`
            -- (services/review_flagging.py). `count_uncategorized_in_tasks`: whether this owner's
            -- uncategorized transactions count toward the Tasks reminder (routers/tasks.py).
            CREATE TABLE IF NOT EXISTS owner (
                id    TEXT PRIMARY KEY,
                name  TEXT NOT NULL UNIQUE,
                color TEXT NOT NULL DEFAULT '#6366f1',
                flag_new_for_review INTEGER NOT NULL DEFAULT 1,
                count_uncategorized_in_tasks INTEGER NOT NULL DEFAULT 1
            );

            -- `external_account_id` is the provider's stable per-account handle (Plaid's account_id, a
            -- synthetic `csv_{uuid}` for CSV imports, NULL for manual accounts); it's the upsert key on
            -- connect/sync. `connection_id` links to the backing connection (NULL = not backed by a live
            -- connection: CSV/manual accounts, or an account whose connection was disconnected). `provider`
            -- records origin ('plaid'/'csv'/'manual', matching connection.provider when linked).
            CREATE TABLE IF NOT EXISTS account (
                id                  TEXT PRIMARY KEY,
                external_account_id TEXT UNIQUE,
                connection_id       TEXT REFERENCES connection(id) ON DELETE SET NULL,
                provider            TEXT,
                name                TEXT NOT NULL,
                display_name        TEXT NOT NULL,
                institution         TEXT,
                type                TEXT,
                subtype             TEXT,
                mask                TEXT,
                owner_id            TEXT REFERENCES owner(id) ON DELETE SET NULL,
                parent_account_id   TEXT REFERENCES account(id) ON DELETE SET NULL,
                trashed_at          TEXT,
                -- A wallet account's text to find its other side by on a bank or card row
                -- (services/wallet_accounts.py). NULL = never set; '' = the user says none.
                wallet_match_text   TEXT,
                -- 1 = the user keeps this account's balance out of the balance totals. Read from the group
                -- root, and an `other` account is out whatever this says (`docs/data-model.md` -> *Balance
                -- totals*).
                exclude_from_balance_totals INTEGER NOT NULL DEFAULT 0,
                -- The first date the balance totals count the group from, set by the user where its earlier
                -- history cannot be trusted. Read from the group root; NULL counts it from its own history's
                -- start.
                balance_totals_from TEXT,
                -- The last day the account was open; NULL = open. A root's date closes the whole group, a
                -- member's only that account, and the earlier of the two applies to a member's rows. Nothing
                -- dated after it should arrive, and a row that does raises a Task
                -- (`services/closed_accounts.py`).
                closed_on           TEXT,
                -- 1 = the user says the group's transactions cannot account for its stated balances (a feed
                -- that sends only some of them), so they are not reconciled. Read from the group root
                -- (`services/balance_reconciliation.py`).
                skip_balance_reconcile INTEGER NOT NULL DEFAULT 0
            );

            -- Core transaction table. `txn` not `transaction` (SQLite reserved word).
            -- merchant_name is the preserved canonical/original merchant value.
            -- display_name is the user-facing label (may be updated by rules or user edits).
            -- raw_name is the original string from Plaid, never modified.
            -- category_overridden=1 means recategorize should leave this row alone.
            -- category_source records whether the current category came from a rule,
            -- imported categories already present in the data, or explicit user action.
            CREATE TABLE IF NOT EXISTS txn (
                id                   TEXT PRIMARY KEY,
                -- The provider's own id for this transaction, for any data-source provider — the key that
                -- makes a sync idempotent. Named for Plaid when Plaid was the only one (renamed in v26,
                -- following plaid_account_id -> external_account_id in v20); NULL for rows from a file
                -- import or entered by hand.
                external_transaction_id TEXT UNIQUE,
                -- The identifier a *file* source gave this row, where its export carries one. Unlike the
                -- provider id above it is unique only within the data source that issued it, so it is
                -- deliberately not UNIQUE and is only ever matched through the row's batch
                -- (import_batch.profile_id) — see services/source_transaction_ids.py. NULL for synced
                -- and hand-entered rows, and for files whose source names no id column.
                source_transaction_id TEXT,
                account_id           TEXT NOT NULL REFERENCES account(id),
                category_id          TEXT REFERENCES category(id) ON DELETE SET NULL,
                amount               REAL NOT NULL,
                merchant_name        TEXT,
                display_name         TEXT,
                raw_name             TEXT,
                date                 TEXT NOT NULL,
                is_pending           INTEGER NOT NULL DEFAULT 0,
                category_overridden  INTEGER NOT NULL DEFAULT 0,
                category_source      TEXT,
                -- Provenance of display_name, mirroring category_source: 'manual' (a deliberate
                -- rename — protected forever, never overwritten by rules/enrichment), 'rule' (a rule's
                -- clean_name owns the name), 'import' (the imported/synced name), 'enrichment' (a
                -- reconciliation source filled it). NULL = unknown/legacy, treated as non-manual
                -- (can be enriched). This gives display_name the provenance category_source already has.
                display_name_source  TEXT,
                imported_category    TEXT,
                notes                TEXT,
                content_hash         TEXT,
                -- When the charge POSTED, where `date` is when it was made wherever the source says so.
                -- Providers supply both; a CSV usually carries only one, and which one differs by source.
                -- Duplicate detection matches when EITHER date lines up, which is what turns a genuine
                -- cross-source duplicate separated by settlement lag into an exact match rather than a
                -- near-miss. NULL when the source doesn't distinguish them, and while a charge is pending.
                -- Reporting and filtering always use `date`.
                posted_date          TEXT,
                import_evidence_json TEXT,
                import_batch_id      TEXT REFERENCES import_batch(id) ON DELETE SET NULL,
                trashed_at           TEXT,
                suspect_duplicate_of     TEXT,
                suspect_duplicate_reason TEXT,
                suspect_resolved_at      TEXT,
                rejection_reason         TEXT,
                dedupe_resolved_by       TEXT,
                -- 1 = freshly imported/synced and not yet looked over. A user convenience for
                -- reviewing newly arrived transactions; cleared by a manual category edit or an
                -- explicit "mark reviewed". Default 0 keeps existing and hand-created rows out of
                -- the review pool. Not a tag: review is workflow lifecycle, not a reporting label.
                needs_review             INTEGER NOT NULL DEFAULT 0,
                -- Membership link to a detected/confirmed recurring series (see recurring_series).
                -- NULL = not part of any recurring series. Recomputed by the recurring detector on
                -- each scan; a match cache, not user-authored.
                recurring_series_id      TEXT REFERENCES recurring_series(id) ON DELETE SET NULL,
                -- 1 = this transaction's amount is allocated across several categories in `txn_split`
                -- rather than sitting in the single `category_id`. The reporting expansion does not
                -- read it (it left-joins the parts directly); the flag exists for everything that has
                -- to know a row is split *without* reaching for its parts — the ledger's "Split (N)"
                -- rendering, and the guards that make automatic categorization and bulk edits decline
                -- these rows. While it is set, `category_id` retains the pre-split category as the
                -- stashed prior that un-splitting restores.
                is_split                 INTEGER NOT NULL DEFAULT 0
            );

            -- One category allocation of a split transaction's amount. The parts of a split must sum to
            -- the transaction's amount and share its sign; that is enforced on save (see
            -- services/txn_splits.py), not by the DB, because no SQLite constraint can express a
            -- cross-row sum. Several parts may share a category: the parts record *items*, and two
            -- items bought together may classify alike. Summary buckets count DISTINCT transactions
            -- so that costs nothing in reporting.
            CREATE TABLE IF NOT EXISTS txn_split (
                id          TEXT PRIMARY KEY,
                txn_id      TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
                category_id TEXT REFERENCES category(id) ON DELETE SET NULL,
                amount      REAL NOT NULL,
                sort_order  INTEGER NOT NULL DEFAULT 0,
                -- Free text naming what this allocation covers, defaulted from an imported order's
                -- item description and meant to be cut down by the user. Descriptive only: no report,
                -- filter or total reads it, which is why it can be edited freely without any of the
                -- protection the category and amount carry.
                label       TEXT
            );

            -- A receipt or invoice attached to a transaction: the paperwork saying *what was bought*,
            -- which the ledger row itself never records. The bytes are a file under `documents/` beside
            -- this database, not a blob here — see services/documents.py for why, and for the file-first
            -- write order that decides which way a crash can fail.
            --
            -- Several documents may hang off one transaction (a repair arrives as an estimate and then a
            -- final invoice, a scan as two images), so there is deliberately no unique index on txn_id.
            CREATE TABLE IF NOT EXISTS document (
                id          TEXT PRIMARY KEY,
                -- NULL for a *stored* document: kept before the transaction it belongs to has arrived (an
                -- invoice that precedes its charge), and attached later by setting this. Nothing cascades
                -- one away, so every wipe of the ledger has to name this table.
                txn_id      TEXT REFERENCES txn(id) ON DELETE CASCADE,
                -- The upload's own name, kept for display and for the download filename. Never used to
                -- locate the file: the store is keyed by id precisely so a user-supplied name is not
                -- filesystem input.
                filename    TEXT NOT NULL,
                mime_type   TEXT NOT NULL,
                -- Both describe the *stored* bytes rather than the upload, which differ whenever an
                -- oversized image was downscaled at ingest. The digest is load-bearing: it is what tells
                -- a complete file from a torn one when a restore resumes, what extends a backup's
                -- integrity check to cover the files, and how the same receipt attached twice is spotted.
                byte_size   INTEGER NOT NULL,
                sha256      TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                -- Text pulled out of the document, and which tier produced it ('pdf_text' for a digital
                -- PDF's own text layer). NULL means no text was obtained — a photograph before OCR is
                -- offered, or a PDF with no text layer — which is distinct from a document whose text is
                -- genuinely empty. Search reads this; nothing else depends on it, so a document with no
                -- text is fully functional.
                text        TEXT,
                text_source TEXT
            );

            -- One row at most, tracking a restore that is in flight or unfinished. It exists because a
            -- restore spans two things that cannot be one transaction: the ledger, which commits
            -- atomically, and the document files, which do not. A crash between them would otherwise
            -- leave a live ledger whose paperwork is half-written, with nothing recording that.
            --
            -- It lives in the *data* DB rather than the control DB on purpose. The instinct is the
            -- control DB, on the precedent of state that must survive a data restore — but the
            -- requirement here is stronger than survival: the marker must be *atomic with the committed
            -- ledger*. Written inside the restore transaction, it exists exactly when the ledger it
            -- describes exists. A control-DB row could land without the ledger, or the ledger without it.
            --
            -- It is also its own table rather than a key in `import_workflow_state`, which the restore
            -- *wipes* — a marker living there would be inside the blast radius of the operation it
            -- tracks. Staying outside the wipe list also keeps it out of the backup for free: this is
            -- machine-local operational state and must never travel to another install.
            CREATE TABLE IF NOT EXISTS restore_state (
                -- Single-row table; the CHECK is what makes that a schema fact rather than a convention.
                id             INTEGER PRIMARY KEY CHECK (id = 1),
                -- 'staging'           — a restore is running and has NOT committed. Nothing was changed,
                --                       so finding this after an unclean shutdown means report and clear.
                -- 'documents_pending' — the ledger is live and its files are not all there yet, so the
                --                       documents phase can resume. These mean opposite things about the
                --                       data, which is why a phase is recorded rather than a flag.
                phase          TEXT NOT NULL,
                started_at     TEXT NOT NULL,
                -- Where the staged artifact was left. It outlives the ledger commit precisely so a
                -- resume has something to read; it is deleted when the documents phase completes.
                artifact_path  TEXT,
                -- Enough of the backup's identity to recognize it again if the staged file is gone, so a
                -- re-upload can be confirmed as *the same backup* rather than silently filling the
                -- document directory from a different one.
                artifact_id    TEXT
            );

            CREATE TABLE IF NOT EXISTS tag (
                id         TEXT PRIMARY KEY,
                name       TEXT NOT NULL,
                color      TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS rule_tag (
                rule_id TEXT NOT NULL REFERENCES category_rule(id) ON DELETE CASCADE,
                tag_id  TEXT NOT NULL REFERENCES tag(id) ON DELETE CASCADE,
                PRIMARY KEY (rule_id, tag_id)
            );

            CREATE TABLE IF NOT EXISTS txn_tag (
                txn_id       TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
                tag_id       TEXT NOT NULL REFERENCES tag(id) ON DELETE CASCADE,
                rule_present INTEGER NOT NULL DEFAULT 0,
                manual_state INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (txn_id, tag_id)
            );

            -- Category-level tag attachments. A category can be a leaf or a group
            -- (parent_id NULL); transactions inherit additively from their leaf
            -- category and that category's parent group, so a tag on a group
            -- propagates to every leaf under it without per-leaf duplication.
            CREATE TABLE IF NOT EXISTS category_tag (
                category_id TEXT NOT NULL REFERENCES category(id) ON DELETE CASCADE,
                tag_id      TEXT NOT NULL REFERENCES tag(id) ON DELETE CASCADE,
                PRIMARY KEY (category_id, tag_id)
            );

            -- Account-level tag attachments. Transactions inherit their account's tags resolved
            -- through the effective (top-level) account: a top-level account's tags propagate to
            -- its own and its children's transactions; a child's own tags stay dormant while merged.
            CREATE TABLE IF NOT EXISTS account_tag (
                account_id TEXT NOT NULL REFERENCES account(id) ON DELETE CASCADE,
                tag_id     TEXT NOT NULL REFERENCES tag(id) ON DELETE CASCADE,
                PRIMARY KEY (account_id, tag_id)
            );

            -- Balances a source stated for an account (services/account_balances.py). Only stated balances
            -- are stored; a balance on any other date is derived from the nearest one and the ledger.
            -- `balance` is the household's position (held positive, owed negative), whatever the source's
            -- own sign. `source` is 'provider', 'manual' or 'import'. Keyed to the raw account row, since a
            -- balance describes one physical account; a group's balance is read from its members.
            CREATE TABLE IF NOT EXISTS account_balance (
                account_id  TEXT NOT NULL REFERENCES account(id) ON DELETE CASCADE,
                as_of_date  TEXT NOT NULL,
                source      TEXT NOT NULL,
                balance     REAL NOT NULL,
                -- What the source says can be spent now (funds, or remaining credit), as it states it.
                -- Not a position, so it takes no sign. NULL where the source gives none.
                available   REAL,
                recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
                -- The import that stated an 'import' balance, which goes with it; NULL for the other sources.
                import_batch_id TEXT REFERENCES import_batch(id) ON DELETE CASCADE,
                PRIMARY KEY (account_id, as_of_date, source)
            );

            -- Records account pairs the user has declared to be different physical accounts, written
            -- only by an answer about the accounts themselves, never by Keep on a transaction
            -- (suspect_pair_distinct). The cross-account suspect check filters out pairs present
            -- here. Pair is stored sorted (low, high) so each pair has a single row regardless
            -- of which side surfaced first.
            CREATE TABLE IF NOT EXISTS account_pair_distinct (
                account_id_low  TEXT NOT NULL REFERENCES account(id) ON DELETE CASCADE,
                account_id_high TEXT NOT NULL REFERENCES account(id) ON DELETE CASCADE,
                asserted_at     TEXT NOT NULL,
                PRIMARY KEY (account_id_low, account_id_high),
                CHECK (account_id_low < account_id_high)
            );

            CREATE INDEX IF NOT EXISTS idx_account_pair_distinct_high ON account_pair_distinct(account_id_high);

            -- Transaction pairs the user judged "not the same charge" by resolving a soft-flag suspect
            -- with Keep. Keep clears the flag on its row and records `suspect_resolved_at`, but neither
            -- says *which* pair was judged — so a later re-scan could not tell "never examined" from
            -- "examined and kept", and re-raised the finding while erasing the resolution stamp. That was
            -- harmless while an account merge was the only thing that ever re-scanned; it stops being so
            -- once a matcher change does. Same sorted-pair shape as the two tables around it.
            -- `flagged_txn_id` and `reason` are what the flag *was*, kept so undoing the judgement can
            -- put it back exactly rather than re-deriving it: a re-derivation could reach a different
            -- tier (the rules may have moved since) and would restore a finding the user never saw.
            CREATE TABLE IF NOT EXISTS suspect_pair_distinct (
                txn_id_low     TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
                txn_id_high    TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
                flagged_txn_id TEXT,
                reason         TEXT,
                asserted_at    TEXT NOT NULL,
                PRIMARY KEY (txn_id_low, txn_id_high),
                CHECK (txn_id_low < txn_id_high)
            );

            CREATE INDEX IF NOT EXISTS idx_suspect_pair_distinct_high ON suspect_pair_distinct(txn_id_high);

            -- Charge pairs the user declared "not duplicates" on the Amazon reconciliation report's
            -- Unaccounted·duplicate grouping (same account + amount, days apart — but genuinely
            -- distinct purchases). The grouping skips pairs present here, so the assertion sticks
            -- across refreshes. Same sorted-pair shape as account_pair_distinct above.
            CREATE TABLE IF NOT EXISTS amazon_charge_distinct (
                txn_id_low  TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
                txn_id_high TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
                asserted_at TEXT NOT NULL,
                PRIMARY KEY (txn_id_low, txn_id_high),
                CHECK (txn_id_low < txn_id_high)
            );

            CREATE INDEX IF NOT EXISTS idx_amazon_charge_distinct_high ON amazon_charge_distinct(txn_id_high);

            -- Unaccounted charges the user acknowledged ("Mark reviewed") on the Amazon reconciliation
            -- report's reverse-scan bucket: an Amazon-looking ledger charge no order accounts for that the
            -- user has looked at and is fine with. The reconciliation report drops acknowledged charges out
            -- of its attention count (they stay listed), so the informational bucket can be surfaced for a
            -- look without nagging forever. One row per charge; cascades away if the charge is hard-deleted.
            CREATE TABLE IF NOT EXISTS amazon_charge_reviewed (
                txn_id      TEXT PRIMARY KEY REFERENCES txn(id) ON DELETE CASCADE,
                reviewed_at TEXT NOT NULL
            );

            -- Per-item detail from an Amazon items file imported *before* its orders file: parked here
            -- (keyed by order id) instead of being discarded, so importing the matching orders file later
            -- auto-attaches it. `parked_batch_id` ties the row to the orphan import that created it, so
            -- undoing that import removes its parked items. `consumed_batch_id` names the orders import that
            -- attached them (NULL while they wait), so undoing *that* import returns them to waiting. See
            -- routers/import_export/amazon.py.
            CREATE TABLE IF NOT EXISTS amazon_pending_item (
                order_id          TEXT PRIMARY KEY,
                items_json        TEXT NOT NULL,
                source_file       TEXT,
                source_file_hash  TEXT,
                parked_batch_id   TEXT,
                consumed_batch_id TEXT,
                created_at        TEXT NOT NULL DEFAULT (datetime('now'))
            );

            -- Non-sensitive UI/layout preferences, keyed by scope_id (auth user id or local
            -- preference-profile id). Lives in the data DB so it travels with the data it describes
            -- and is captured by data backups; the control DB keeps only identity/secrets.
            CREATE TABLE IF NOT EXISTS ui_preference (
                scope_id   TEXT NOT NULL,
                pref_key   TEXT NOT NULL,
                pref_value TEXT NOT NULL,
                updated_at TEXT,
                PRIMARY KEY (scope_id, pref_key)
            );
            CREATE INDEX IF NOT EXISTS idx_ui_preference_scope ON ui_preference(scope_id);

            CREATE INDEX IF NOT EXISTS idx_txn_date        ON txn(date);
            -- With the date, so "the newest row of each account" is one seek per account rather than a
            -- read of the whole ledger (recurring_signals._load_freshness, on every Tasks check). The
            -- account prefix serves every lookup a single-column account index did.
            CREATE INDEX IF NOT EXISTS idx_txn_account_date ON txn(account_id, date);
            CREATE INDEX IF NOT EXISTS idx_txn_category    ON txn(category_id);
            CREATE INDEX IF NOT EXISTS idx_txn_batch       ON txn(import_batch_id);
            CREATE INDEX IF NOT EXISTS idx_txn_hash        ON txn(content_hash);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_tag_name_unique ON tag(LOWER(TRIM(name)));
            CREATE INDEX IF NOT EXISTS idx_tag_sort_order  ON tag(sort_order);
            CREATE INDEX IF NOT EXISTS idx_rule_category   ON category_rule(category_id);
            CREATE INDEX IF NOT EXISTS idx_rule_keyword    ON category_rule(keyword);
            CREATE INDEX IF NOT EXISTS idx_rule_account    ON category_rule(account_id);
            CREATE INDEX IF NOT EXISTS idx_rule_tag_tag    ON rule_tag(tag_id);
            CREATE INDEX IF NOT EXISTS idx_account_owner   ON account(owner_id);
            CREATE INDEX IF NOT EXISTS idx_txn_tag_tag     ON txn_tag(tag_id);
            CREATE INDEX IF NOT EXISTS idx_category_tag_tag ON category_tag(tag_id);
            CREATE INDEX IF NOT EXISTS idx_account_tag_tag ON account_tag(tag_id);

            CREATE TABLE IF NOT EXISTS csv_import_profile (
                id                   TEXT PRIMARY KEY,
                name                 TEXT NOT NULL,
                filename_pattern     TEXT,
                header_fingerprint   TEXT,
                template_filename    TEXT,
                template_file_hash   TEXT,
                column_map           TEXT NOT NULL DEFAULT '{}',
                account_id           TEXT REFERENCES account(id) ON DELETE SET NULL,
                date_format          TEXT NOT NULL DEFAULT '%Y-%m-%d',
                amount_convention    TEXT NOT NULL DEFAULT 'single_signed',
                -- How the source's files write a number: 'point' (1,234.56) or 'comma' (1.234,56). Read
                -- strictly by services/amount_text.py, so a cell malformed in it is refused, not guessed.
                decimal_separator    TEXT NOT NULL DEFAULT 'point',
                skip_rows            INTEGER NOT NULL DEFAULT 0,
                apply_categorization INTEGER NOT NULL DEFAULT 1,
                enrich_from_source   INTEGER NOT NULL DEFAULT 0,
                use_imported_categories INTEGER NOT NULL DEFAULT 0,
                notes                TEXT,
                source_kind          TEXT,
                -- How many trailing days of this source's exports are treated as SOFT — reconciled
                -- one-to-one instead of blanket-rejected as already-covered. Most sources lag the thing
                -- they describe (an aggregator waits on the bank; a bank waits on its own pending
                -- pipeline), so the default is the lagging case. Lowering it to 1 — just the export
                -- day — is the opt-in for a first-party export (Amazon, PayPal) that publishes its own
                -- records and has no lag. See duplicate_detection.DEFAULT_TERMINAL_WINDOW_DAYS.
                terminal_window_days INTEGER NOT NULL DEFAULT 7,
                -- Watched import folder (see routers/import_export/watch.py). The path is read by the
                -- *server*, so on a LAN server or in a container it names a folder there rather than on
                -- the browser's machine. `watch_enabled` is separate from the path on purpose: a restore
                -- from another instance switches watching off while keeping the path, so the person can
                -- see what it was set to before deciding what it should be here. `watch_notice` is the
                -- source-level "this folder is not there right now", which is a notice rather than an
                -- error because removable media and network shares come and go.
                -- `watch_restore_pending` marks a folder that restore switched off and nobody has yet
                -- said to use here or clear; it is what the Task and the two buttons follow.
                watch_dir            TEXT,
                watch_enabled        INTEGER NOT NULL DEFAULT 0,
                watch_purge_mode     TEXT NOT NULL DEFAULT 'never',
                watch_purge_days     INTEGER NOT NULL DEFAULT 30,
                watch_notice         TEXT,
                watch_restore_pending INTEGER NOT NULL DEFAULT 0,
                watch_last_scan_at   TEXT,
                created_at           TEXT NOT NULL DEFAULT (datetime('now'))
            );

            -- The per-file watermark behind a watched folder, and the record of what each file's scan
            -- decided. `(size, mtime)` is what os.scandir hands back for the cost of the syscall, so an
            -- entry that matches its row is never read, hashed or parsed again; anything else is. The
            -- durable answer to "have we taken this exact file" stays import_batch.file_content_hash —
            -- this table is a cache of the cheap half plus the reason a file is waiting on someone:
            -- `reason` is the sentence shown beside the file, `reason_code` what Tasks groups by.
            CREATE TABLE IF NOT EXISTS import_watch_file (
                id           TEXT PRIMARY KEY,
                profile_id   TEXT NOT NULL REFERENCES csv_import_profile(id) ON DELETE CASCADE,
                filename     TEXT NOT NULL,
                size         INTEGER NOT NULL,
                mtime        REAL NOT NULL,
                state        TEXT NOT NULL,
                reason       TEXT,
                reason_code  TEXT,
                content_hash TEXT,
                batch_id     TEXT,
                resolved_at  TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_import_watch_file_name
                ON import_watch_file(profile_id, filename);
            CREATE INDEX IF NOT EXISTS idx_import_watch_file_state ON import_watch_file(state);

            CREATE TABLE IF NOT EXISTS import_batch (
                id               TEXT PRIMARY KEY,
                profile_id       TEXT REFERENCES csv_import_profile(id) ON DELETE SET NULL,
                filename         TEXT NOT NULL,
                file_content_hash TEXT,
                imported_at      TEXT NOT NULL DEFAULT (datetime('now')),
                row_count        INTEGER NOT NULL DEFAULT 0,
                skipped_count    INTEGER NOT NULL DEFAULT 0,
                deduped_count    INTEGER NOT NULL DEFAULT 0,
                -- Rows that corrected a transaction already held rather than adding one: the source
                -- revised an amount between two exports (see `match_terminal_amount_revision`). Counted
                -- apart from imported and deduped because it is neither — the ledger changed, but no row
                -- was created — and because a silent amount change is exactly what wants reporting.
                updated_count    INTEGER NOT NULL DEFAULT 0,
                -- Rows refused as this source restating its own prior import: counted, but holding no
                -- report row, because the transaction each duplicates is in the ledger and is the record
                -- (see `is_settled_source_restatement`). Kept apart from `deduped_count`, whose contract
                -- is that it counts rows the duplicate report can actually show.
                ignored_count    INTEGER NOT NULL DEFAULT 0,
                status           TEXT NOT NULL DEFAULT 'completed',
                use_imported_categories INTEGER NOT NULL DEFAULT 0,
                config_snapshot  TEXT,
                -- Provenance class of the import, for history grouping. NULL = an ordinary CSV import;
                -- 'marketplace:<vendor>' (e.g. 'marketplace:amazon') marks a dedicated marketplace
                -- importer's batch so the history groups it under that vendor instead of "unknown source";
                -- 'connection_sync' marks a data-source sync's per-(connection, month) period card.
                source_kind      TEXT,
                -- The connection whose sync produced this card (source_kind='connection_sync'); the indexed
                -- key sync uses to resolve the current period's card. NULL for CSV/marketplace batches.
                connection_id    TEXT REFERENCES connection(id) ON DELETE SET NULL,
                -- The provider key of that connection ('plaid', 'simplefin'), written with the card rather
                -- than read through connection_id, which removing the connection nulls. It is what lets a
                -- synced row still name its connection afterwards. NULL for CSV/marketplace batches.
                provider         TEXT,
                -- Cached Amazon reconciliation "attention" count (a duplicate/split to resolve), with the
                -- global recon epoch (db_meta 'recon_epoch') it was computed at. Recomputed lazily only when
                -- the batch's epoch trails the current one; see amazon.reconciliation_attention_count and the
                -- recon-epoch triggers created after run_migrations. NULL = never computed.
                recon_attention_count INTEGER,
                recon_epoch      INTEGER,
                -- The period this card covers and which kind of answer that is ('statement' = a
                -- statement's declared period, 'rows' = the span of the dates its rows carried,
                -- 'items' = a marketplace items-only card's parked items). Written when the card's rows
                -- are, by services/import_batch_totals.refresh_batch_coverage, because it is a fact
                -- about the file rather than about the ledger's current contents. It is what the import
                -- history orders and groups by.
                covers_start     TEXT,
                covers_end       TEXT,
                covers_source    TEXT,
                -- When this card's detail records (its duplicate report and its stored rejected rows)
                -- were cleared by the maintenance screen — see services/import_detail_storage.py. The
                -- card itself stays in the history and says so; what the marker is for is telling a
                -- card that refused nothing from one whose record of refusing has been freed.
                detail_cleared_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_import_batch_file_hash ON import_batch(file_content_hash);

            CREATE TABLE IF NOT EXISTS import_batch_account (
                batch_id    TEXT NOT NULL REFERENCES import_batch(id) ON DELETE CASCADE,
                csv_value   TEXT NOT NULL,
                account_id  TEXT REFERENCES account(id) ON DELETE SET NULL,
                row_count   INTEGER NOT NULL DEFAULT 0,
                was_skipped INTEGER NOT NULL DEFAULT 0,
                coverage_start_date TEXT,
                coverage_end_date   TEXT,
                terminal_date       TEXT,
                PRIMARY KEY (batch_id, csv_value)
            );
            CREATE INDEX IF NOT EXISTS idx_iba_account ON import_batch_account(account_id);
            CREATE INDEX IF NOT EXISTS idx_iba_batch   ON import_batch_account(batch_id);

            CREATE TABLE IF NOT EXISTS import_batch_duplicate (
                batch_id                  TEXT NOT NULL REFERENCES import_batch(id) ON DELETE CASCADE,
                row_number                INTEGER NOT NULL,
                reason                    TEXT NOT NULL,
                values_json               TEXT,
                matched_transaction_json  TEXT,
                txn_payload_json          TEXT,
                reviewed_at               TEXT,
                -- Enrich-on-duplicate outcome (see migration 7): the existing row this duplicate's novel
                -- detail was folded into, exactly what was added (for undo), and when. NULL = not enriched.
                enriched_txn_id           TEXT,
                enriched_delta_json       TEXT,
                enriched_at               TEXT,
                -- Which advisory sub-state this rejection amounts to (see migration 61 and
                -- `services/duplicate_detection.coverage_review_substate`). NULL = a settled rejection,
                -- not an unclassified one: the writer sets it on every row.
                review_substate           TEXT,
                PRIMARY KEY (batch_id, row_number)
            );
            CREATE INDEX IF NOT EXISTS idx_import_batch_duplicate_batch ON import_batch_duplicate(batch_id);

            -- Rows a file offered that the import did not take, other than duplicates (those are
            -- `import_batch_duplicate`, which carries a review state these rows have no use for). The
            -- file is gone as soon as the upload ends, so without this the only record of what was
            -- dropped is a count, and "why is this account short" has no answer a month later.
            --
            -- `kind` is why it was dropped: 'validation_error', 'currency', 'zero_amount',
            -- 'account_skipped' (the user's own choice, so the least diagnostic), or 'trailing_text'
            -- — one synthetic row standing for a whole suspected footer, whose `reason` names the
            -- range, since a hundred rows of address block are one fact rather than a hundred.
            --
            -- **Capped per batch, and deliberately lossy** (`MAX_STORED_REJECTED_ROWS`): a
            -- misconfigured mapping can reject every row of a large file, and this is a diagnostic
            -- record rather than a second ledger. What is stored is filled by kind priority, so the
            -- rows that indicate a problem survive a cap that a deliberate account skip would
            -- otherwise fill. The true totals stay exact in the batch's `import_summary`, which is
            -- what tells a reader the stored set is partial — there is no truncation flag to drift.
            --
            -- `row_date` / `description` / `amount` are the sortable columns, best-effort: a row that
            -- failed to parse keeps whatever the file's cells said, so the column shows the text that
            -- was rejected. `values_json` is always the whole row as written.
            CREATE TABLE IF NOT EXISTS import_batch_rejected_row (
                batch_id    TEXT NOT NULL REFERENCES import_batch(id) ON DELETE CASCADE,
                row_number  INTEGER NOT NULL,
                kind        TEXT NOT NULL,
                reason      TEXT NOT NULL,
                values_json TEXT,
                row_date    TEXT,
                description TEXT,
                amount      REAL,
                PRIMARY KEY (batch_id, row_number)
            );

            CREATE TABLE IF NOT EXISTS backup_recipient (
                id          TEXT PRIMARY KEY,
                label       TEXT NOT NULL,
                public_key  TEXT NOT NULL,
                fingerprint TEXT NOT NULL UNIQUE,
                algorithm   TEXT NOT NULL DEFAULT 'rsa-oaep-sha256',
                enabled     INTEGER NOT NULL DEFAULT 1,
                created_at  TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS import_workflow_state (
                key          TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL DEFAULT '{}'
            );

            -- Recurring transaction series: an ongoing obligation (subscription, bill, tax) whose
            -- charges recur on a cadence. Detected on demand by services/recurring_detection.py and
            -- curated by the user. Identity for the detector is (payee_key, category_id, account_id):
            -- one payee can host several series distinguished by category (e.g. a town billing
            -- property tax quarterly, excise annually, water monthly). `status`/`source`/`confirmed`
            -- record user curation: auto+unconfirmed rows are the detector's to rewrite each scan,
            -- while manual, confirmed, and suppressed rows are user-owned and never overwritten or
            -- re-proposed. amount_min/max/expected describe the observed amount band (a booster and a
            -- forecast hint, not a matching gate — variable bills still recur on schedule).
            CREATE TABLE IF NOT EXISTS recurring_series (
                id                TEXT PRIMARY KEY,
                payee_key         TEXT NOT NULL,
                display_name      TEXT,
                category_id       TEXT REFERENCES category(id) ON DELETE SET NULL,
                account_id        TEXT REFERENCES account(id) ON DELETE SET NULL,
                cadence           TEXT NOT NULL,
                period_days       INTEGER NOT NULL,
                expected_amount   REAL,
                amount_min        REAL,
                amount_max        REAL,
                -- 'variable' (default) or 'fixed'. Fixed means the series' price point is part of its
                -- identity, so it matches only charges near its band — what keeps two same-payee,
                -- same-category subscriptions at different prices from collapsing into one another.
                -- Set by the detector where amount actually discriminates; see recurring_detection.py.
                amount_mode       TEXT NOT NULL DEFAULT 'variable',
                -- The user's pinned expectation band. NULL means "derive it" (the usual case), and the
                -- derived band lives in amount_min/amount_max, which every scan rewrites from the rows
                -- the series owns. They are separate columns precisely so a scan cannot erase a pin:
                -- a derived band self-adjusts and needs no maintenance, a pinned one is a claim the user
                -- made about what this series costs and only the user retracts it.
                expected_min      REAL,
                expected_max      REAL,
                last_txn_date     TEXT,
                next_due_date     TEXT,
                occurrence_count  INTEGER NOT NULL DEFAULT 0,
                confidence        REAL NOT NULL DEFAULT 0,
                status            TEXT NOT NULL DEFAULT 'active',
                -- 'auto' (detector), 'manual' (anchor-created), or 'rule' (rule-backed: membership is
                -- the linked rule's matches rather than the derived payee_key key).
                source            TEXT NOT NULL DEFAULT 'auto',
                -- Set only for source='rule' series: the category_rule whose matches are this series'
                -- members. ON DELETE SET NULL as a safety net; delete_rule drops the series explicitly.
                rule_id           TEXT REFERENCES category_rule(id) ON DELETE SET NULL,
                confirmed         INTEGER NOT NULL DEFAULT 0,
                created_at        TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at        TEXT,
                -- JSON array of the txn ids this series held when it was suppressed, written by the
                -- suppress endpoint just before it nulls their `recurring_series_id`. It exists because
                -- that drop is not reversible by query: membership is the detector's judgement (a
                -- periodicity fit over one charge per date), and re-deriving it from the payee label
                -- disagreed with the stored `occurrence_count` in both directions — too few where the
                -- bank spelled the payee inconsistently, far too many where the same payee also had
                -- unrelated charges. NULL for an unsuppressed series, and for one suppressed before this
                -- column existed; both fall back to matching, and the drill-down reconciles the count it
                -- displays to whatever that actually returns.
                suppressed_member_ids TEXT,
                -- The far account of a two-legged money movement. Set only on a transfer series, where
                -- `account_id` is the paying side and this is the receiving side; NULL on every ordinary
                -- payee series, which is also what tells the two apart everywhere.
                --
                -- A transfer series exists because one movement between two tracked accounts is recorded
                -- twice, once per account, and grouping those rows by payee reads them as two unrelated
                -- things whose descriptors then drift apart independently. Its identity is the pair of
                -- accounts plus the category, so its `payee_key` is a synthetic `transfer:<from>:<to>`
                -- rather than a name, and it owns BOTH legs of every occurrence it claims. See
                -- `services/transfer_pairs.py`.
                counterpart_account_id TEXT REFERENCES account(id) ON DELETE SET NULL,
                -- Set only on a rule-backed series: the rule's matcher as the series was last reconciled
                -- against it. A scoped scan reconciles a rule-backed series only when an edit touches it
                -- or this no longer matches the rule, so a rule edit on any path is picked up without the
                -- path owing it. NULL = never reconciled, which always differs.
                rule_fingerprint TEXT,
                -- Who chose `display_name`: 'detected' (worked out from the charges, and worked out again
                -- by every scan, so it follows a rename of them) or 'user' (typed in the series editor,
                -- never touched by a scan). Only a payee series follows its charges; a rule-backed series
                -- is named from its rule and a transfer from its accounts.
                name_source TEXT NOT NULL DEFAULT 'detected'
            );
            CREATE INDEX IF NOT EXISTS idx_recurring_series_payee ON recurring_series(payee_key);
            -- Payees owed a recurring rescan: recorded in the transaction of the write that made it
            -- necessary, cleared by the scan that settles it (`docs/data-model.md` -> *When a scan runs*).
            -- `generation` moves on each re-owe, so a scan settles only the debt it read. Derived
            -- state: not backed up, and wiped with the ledger it describes.
            CREATE TABLE IF NOT EXISTS recurring_rescan_owed (
                payee_key  TEXT PRIMARY KEY,
                generation INTEGER NOT NULL,
                owed_at    TEXT NOT NULL
            );
            -- The checks an ingest owes the rows it brought (`services/ingest_followups.py`): recorded in the
            -- ingest's transaction, deleted in the transaction of the check that settles it. `check_name`
            -- names the check; `txn_ids` is a JSON list, NULL for every row of `batch_id`; `options` is JSON,
            -- NULL for the check's defaults. Derived state: not backed up, and wiped with the ledger.
            CREATE TABLE IF NOT EXISTS ingest_followup_owed (
                id         INTEGER PRIMARY KEY,
                check_name TEXT NOT NULL,
                batch_id   TEXT REFERENCES import_batch(id) ON DELETE CASCADE,
                txn_ids    TEXT,
                options    TEXT,
                owed_at    TEXT NOT NULL
            );
            -- What the user answered when the pairing pass could not tell which of two transactions
            -- was the other half of a movement. `receiving_txn_id` names the counterpart; NULL is the
            -- dismissal ("this one has none, stop asking") — one column for both answers, because they
            -- answer the same question. Applied ahead of any inference (`services/transfer_pairs.py`):
            -- the pass never learns from a decision it made itself, only from one a person made.
            CREATE TABLE IF NOT EXISTS transfer_pair_decision (
                paying_txn_id    TEXT PRIMARY KEY REFERENCES txn(id) ON DELETE CASCADE,
                receiving_txn_id TEXT REFERENCES txn(id) ON DELETE CASCADE,
                created_at       TEXT NOT NULL DEFAULT (datetime('now'))
            );
            -- Surgical, scan-durable membership corrections layered over the derived/rule matcher:
            -- 'excluded' keeps a matched row out of its series. Reconcile applies these every scan so
            -- they survive a rebuild. A 'pinned' state (forcing a row *in*) existed and was withdrawn:
            -- a series is defined by what recurs, so a charge that merely shares a payee and category
            -- is not part of it, and forcing it in misrepresents the series and every total read from
            -- it. The endpoint rejects the state and reconcile filters on 'excluded', so no row can
            -- carry it; the partial index below is therefore vestigial and kept only because dropping
            -- it would cost a migration for nothing.
            CREATE TABLE IF NOT EXISTS recurring_membership_override (
                txn_id     TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
                series_id  TEXT NOT NULL REFERENCES recurring_series(id) ON DELETE CASCADE,
                state      TEXT NOT NULL,
                PRIMARY KEY (txn_id, series_id)
            );
            -- "I have seen this and it is fine": the user's dismissal of one anomaly signal
            -- (services/recurring_signals.py). Signals themselves are derived on read and never
            -- stored, so this is the whole of their durable state. The key is the signal's own
            -- fingerprint -- a transaction id, or a series' derived identity plus the date concerned --
            -- deliberately NOT a recurring_series id, which an auto series loses on every scan. It is
            -- therefore not a foreign key: a dismissal whose subject is later trashed or deleted simply
            -- stops matching anything, which costs a row and no correctness. `one_off` marks an
            -- Amount changed finding dismissed as "fine this time": the charge is then left out of the
            -- history later charges are judged against, so a repeat of it is reported again.
            CREATE TABLE IF NOT EXISTS recurring_signal_dismissal (
                signal_key   TEXT PRIMARY KEY,
                kind         TEXT NOT NULL,
                one_off      INTEGER NOT NULL DEFAULT 0,
                dismissed_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            -- The same shape for the rule-overlap check (services/rule_overlaps.py): "this pair of rules
            -- is deliberate". Its findings are recomputed from the rules on every run, so these are their
            -- whole durable state. The key is the finding's fingerprint -- the rule pair plus what made
            -- it actionable (the contested amount band, or whether the narrow rule was redundant) -- so an
            -- edit that changes the situation produces a different key and surfaces again rather than
            -- staying acknowledged. Not a foreign key, for the same reason as above: a dismissal whose
            -- pair later dissolves stops matching anything, which costs a row and no correctness.
            CREATE TABLE IF NOT EXISTS rule_overlap_dismissal (
                finding_key  TEXT PRIMARY KEY,
                kind         TEXT NOT NULL,
                dismissed_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            -- Rule pairs a categorization pass caught deciding a transaction arbitrarily
            -- (services/rule_conflicts.py): one row per pair, ids sorted, with the newest transaction that
            -- showed it. A note rather than a verdict -- every read re-tests the pair and drops it when it
            -- no longer holds -- so it is not backed up: the next pass that meets the pair records it again.
            CREATE TABLE IF NOT EXISTS rule_conflict (
                rule_id_low  TEXT NOT NULL REFERENCES category_rule(id) ON DELETE CASCADE,
                rule_id_high TEXT NOT NULL REFERENCES category_rule(id) ON DELETE CASCADE,
                txn_id       TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
                PRIMARY KEY (rule_id_low, rule_id_high)
            );
            -- The transactions a rule's alert caught as they arrived (services/rule_alerts.py). Recorded
            -- only for a row new to the ledger, so nothing re-derives one: it is backed up.
            CREATE TABLE IF NOT EXISTS rule_alert_hit (
                rule_id TEXT NOT NULL REFERENCES category_rule(id) ON DELETE CASCADE,
                txn_id  TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
                PRIMARY KEY (rule_id, txn_id)
            );
            CREATE INDEX IF NOT EXISTS idx_rule_alert_hit_txn ON rule_alert_hit(txn_id);
            -- The backups this system made, and the file its data was last restored from
            -- (services/backup_history.py). Sizes are bytes as stored in the archive; `key_labels` is a
            -- JSON list of the backup keys an encrypted file was sealed to. `restored_at` is set only on the
            -- row for the file a restore came from. `deleted_at` is the history's trash. `database_check` is
            -- how the check of both databases came out as the backup was made: 'passed', 'failed', or NULL
            -- when it was not run (a row older than the check, or the file a restore came from).
            CREATE TABLE IF NOT EXISTS backup_history (
                id                   TEXT PRIMARY KEY,
                made_at              TEXT NOT NULL,
                made_by              TEXT,
                filename             TEXT,
                encrypted            INTEGER,
                key_labels           TEXT,
                credentials_included INTEGER,
                credentials_left_out TEXT,
                total_bytes          INTEGER,
                ledger_bytes         INTEGER,
                accounts_bytes       INTEGER,
                documents_bytes      INTEGER,
                document_count       INTEGER,
                restored_at          TEXT,
                deleted_at           TEXT,
                database_check       TEXT CHECK (database_check IN ('passed', 'failed'))
            );

            -- Typed links between transactions: a general association primitive (services/txn_links.py).
            -- A link groups transactions under a `kind` (e.g. 'amazon_order'), each member carrying a
            -- `role` within the link (e.g. the funding 'charge' vs the 'item' rows it was split into).
            -- `external_ref` is the external entity the link represents (an Amazon order id);
            -- `metadata_json` is kind-specific (e.g. what a reversal must restore). The primitive only
            -- *associates* rows — it never mutates the linked transactions; the owning feature does that.
            CREATE TABLE IF NOT EXISTS txn_link (
                id            TEXT PRIMARY KEY,
                kind          TEXT NOT NULL,
                external_ref  TEXT,
                metadata_json TEXT,
                created_at    TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_txn_link_ref ON txn_link(kind, external_ref);

            CREATE TABLE IF NOT EXISTS txn_link_member (
                link_id TEXT NOT NULL REFERENCES txn_link(id) ON DELETE CASCADE,
                txn_id  TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
                role    TEXT NOT NULL,
                PRIMARY KEY (link_id, txn_id)
            );
            CREATE INDEX IF NOT EXISTS idx_txn_link_member_txn ON txn_link_member(txn_id);

            -- Amazon funding-source → account map (see docs/data-model.md → "Transaction links and
            -- Amazon order import"). Keys an Amazon payment instrument (a card last-4 +
            -- network label) to the system account it charges, so the Amazon importer can constrain its
            -- card-charge search to that account. Three states: a row with funding_account_id set = mapped;
            -- a row with funding_account_id NULL = "untracked" (an explicit "this card isn't an account I
            -- hold" — items count directly, no charge); no row = unmapped (falls to the graceful-last-4
            -- match). amazon_account_id NULL = the global default (applies when importing for any Amazon
            -- account); non-NULL = a per-account override that wins over the global row for that account.
            CREATE TABLE IF NOT EXISTS amazon_funding_map (
                id                 TEXT PRIMARY KEY,
                last4              TEXT NOT NULL,
                network            TEXT,
                amazon_account_id  TEXT REFERENCES account(id) ON DELETE CASCADE,
                funding_account_id TEXT REFERENCES account(id) ON DELETE CASCADE,
                created_at         TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at         TEXT NOT NULL DEFAULT (datetime('now'))
            );
            -- One row per instrument per scope. Split in two because SQLite treats NULLs as distinct in a
            -- unique index, so the global (amazon_account_id IS NULL) rows need their own partial index to
            -- be deduped on (last4, network); the override rows dedupe on all three columns.
            CREATE UNIQUE INDEX IF NOT EXISTS idx_amazon_funding_global
                ON amazon_funding_map(last4, COALESCE(network, ''))
                WHERE amazon_account_id IS NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS idx_amazon_funding_override
                ON amazon_funding_map(last4, COALESCE(network, ''), amazon_account_id)
                WHERE amazon_account_id IS NOT NULL;
        """)

        _seed_default_categories(conn)

        if is_fresh_db:
            _alphabetize_top_level_category_groups(conn)
            set_db_version(conn, CURRENT_VERSION)
            # A new database holds no transactions, so the duplicate matcher has nothing to re-examine:
            # stamping the version keeps the first app load from opening a write transaction to reach
            # that conclusion. After `set_db_version`, which is what creates `db_meta`. Imported
            # locally, like the services the migrations reach for.
            from backend.services.duplicate_detection import stamp_detection_version

            stamp_detection_version(conn)
            log_info(f"[db] created new database at schema version {CURRENT_VERSION}", keep_in_file=True)
        else:
            # Advance an existing database in place. init_db's schema is all `CREATE TABLE IF NOT
            # EXISTS`, so structural changes belong in registered migrations, which run here.
            migrated_from = get_db_version(conn)
            # Lazy: the wallet services reach back into this module.
            from backend.services.wallet_mentions import remove_wallet_mention_triggers
            remove_wallet_mention_triggers(conn)
            run_migrations(conn)
        # Partial index over just the small set of still-un-reviewed rows (the filter/count always
        # selects needs_review = 1). It lives here rather than in the schema script above because on a
        # pre-v3 database the column is only added by migration v3 (run_migrations, just above); creating
        # it inside the CREATE TABLE script would reference a not-yet-existing column. By this point the
        # column exists in both paths — fresh (baseline CREATE TABLE) and migrated — so IF NOT EXISTS is
        # safe for both.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_txn_needs_review ON txn(needs_review) WHERE needs_review = 1"
        )
        # An EXPRESSION index, and it has to be: the cross-account duplicate sweep pairs rows on
        # `ROUND(t2.amount, 2) = ROUND(t1.amount, 2)`, and a function over the column makes a plain index on
        # `amount` unusable — so the sweep's inner side was a full scan of `txn` for every row it checked,
        # and the pairing is quadratic in the ledger. On a 17.8k-row ledger, sweeping a 7.3k-row card took
        # 109 seconds; with this index, 1.0. Partial on `trashed_at IS NULL` because every consumer excludes
        # trashed rows, which keeps it to the live ledger. With the date, because nearly every consumer also
        # wants a few days around a date: without it each lookup reads every row of that amount in the
        # ledger's history. Created here rather than in the schema script because migration v114 drops the
        # amount-only form it replaces, which an existing database still has when that script runs.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_txn_amount_round ON txn(ROUND(amount, 2), date) WHERE trashed_at IS NULL"
        )
        # Same deferral as idx_txn_needs_review: txn.recurring_series_id only exists after migration v4
        # on a pre-v4 database, so its partial index is created here (after the migrate branch) where the
        # column is present on both fresh and migrated paths.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_txn_recurring ON txn(recurring_series_id) WHERE recurring_series_id IS NOT NULL"
        )
        # Same deferral again: import_batch.connection_id only exists after migration v21 on a pre-v21
        # database, so its index is created here (after run_migrations) rather than in the baseline schema
        # script, where it would reference a not-yet-existing column on an in-place upgrade.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_import_batch_connection ON import_batch(connection_id)"
        )
        # Same deferral as idx_txn_needs_review: txn.is_split is only added by its migration on an
        # existing database. Partial, because only a small minority of rows carry the flag and every
        # reader asks the same question — which of these rows are split (`split_txn_ids`, the bulk and
        # rule-apply guards).
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_txn_is_split ON txn(is_split) WHERE is_split = 1"
        )
        # Every expansion of a split reaches its parts through txn_id. Deliberately *not* unique on
        # (txn_id, category_id): a split records the items a payment covered, and two of them may
        # classify into the same category — two records from one order are two purchases, and folding
        # them together would throw away the per-item detail the split exists to hold.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_txn_split_txn ON txn_split(txn_id)")
        # Same deferral as the indexes above: `document` only exists after its migration on an existing
        # database. Every read reaches a transaction's documents through txn_id — the detail panel's
        # list, and the indicator the ledger draws — and deliberately *not* unique, since a transaction
        # may carry several.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_document_txn ON document(txn_id)")
        # Same deferral as the indexes above: import_batch_duplicate.review_substate is only added by
        # migration v61 on an existing database. Partial, because the card's count asks only for the rows
        # still wanting a look — a handful against a table that reaches tens of thousands of settled
        # rejections on a real ledger.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_import_batch_duplicate_review"
            " ON import_batch_duplicate(batch_id) WHERE review_substate IS NOT NULL AND reviewed_at IS NULL"
        )
        # The import history's duplicate counts per card, taken in one grouped pass over the whole history
        # (`_history_card_counts`), and the removed-duplicates count of one card. Partial, so the pass reads
        # only rows that ever matched a duplicate rather than every imported row; its needs-review
        # counterpart is served by idx_txn_needs_review above.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_txn_batch_suspect"
            " ON txn(import_batch_id) WHERE suspect_duplicate_of IS NOT NULL"
        )
        install_epochs(conn)
        # Lazy: the wallet services reach back into this module.
        from backend.services.wallet_mentions import install_wallet_mentions
        install_wallet_mentions(conn)
        _create_purchase_link_prune_trigger(conn)
        _create_refund_follow_trigger(conn)
        _create_document_search_index(conn)
        ensure_shared_owner(conn)
    # v72 deletes most of what the duplicate reports held (39 MB of an 88 MB file, measured), and SQLite
    # keeps freed pages for reuse rather than returning them. Compacted once, on the upgrade that crossed
    # it, so the file shrinks when the data did; outside the block because VACUUM cannot run inside the
    # transaction the migrations ran in.
    if migrated_from is not None and migrated_from < 72:
        compact_database(resolved_path, reason="upgrade across v72")
    else:
        # Whatever a deletion path that does not compact left behind, given back while nothing else
        # holds the database.
        compact_if_worthwhile(resolved_path, reason="startup")
    refresh_planner_statistics(resolved_path, reason="startup")


# A `txn_link` row has no foreign key to `txn` — deliberately, since a link may outlive the rows it
# joined and the owning feature is what knows whether it should. For a **multi-payment purchase** the
# answer is unambiguous: a purchase whose payments have all been hard-deleted is not a purchase any
# more, and nothing in the app will ever show it again. Left alone it is an invisible row that
# accumulates forever.
#
# A trigger rather than a prune call at each deletion site, for the reason the recon-epoch triggers
# give (`db/epochs.py`): transactions are hard-deleted from five scattered places (empty-trash, batch undo, account
# merge, an Amazon order's removal, a restore's wipe) and a single missed one would leak silently. The
# `WHEN` clause keeps it to this feature's own links — the other kinds' owners have their own reversal
# discipline and must not have rows swept out from under a multi-step operation.
def _create_purchase_link_prune_trigger(conn: sqlite3.Connection) -> None:
    """Create (idempotently) the trigger that drops a purchase link once its last payment is gone, so a
    purchase cannot outlive its payments. A trigger rather than a call at each delete because the
    hard-delete sites are scattered. Runs after run_migrations so both tables exist on fresh and migrated
    databases alike."""
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_purchase_link_prune
        AFTER DELETE ON txn_link_member
        WHEN (SELECT kind FROM txn_link WHERE id = OLD.link_id) = 'purchase'
         AND NOT EXISTS (SELECT 1 FROM txn_link_member WHERE link_id = OLD.link_id)
        BEGIN
            DELETE FROM txn_link WHERE id = OLD.link_id;
        END
    """)

# A refund paired with the payment it returns carries that payment's category, and must keep carrying it
# when the payment is recategorized (services/refund_links.py). A trigger rather than a call at each write
# site, for the reason the triggers above give: a transaction's category is written from many places —
# a hand edit, bulk edit, every rule apply, Run categorization, an import's file labels, a split undone — and a missed one would leave the refund quietly counting against a category
# its payment has left. Only a refund still following (`category_source = 'refund'`) moves, and not while
# the payment is split, when its `category_id` is only the value the allocations replaced.
def _create_refund_follow_trigger(conn: sqlite3.Connection) -> None:
    """Create (idempotently) the trigger that moves a following refund with its payment's category. Runs
    after run_migrations so every table it reads exists on fresh and migrated databases alike."""
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_refund_follows_payment
        AFTER UPDATE OF category_id ON txn
        WHEN NEW.category_id IS NOT OLD.category_id AND NEW.is_split = 0
        BEGIN
            UPDATE txn SET category_id = NEW.category_id
            WHERE  category_source = 'refund'
              AND  id IN (SELECT r.txn_id
                          FROM   txn_link_member p
                          JOIN   txn_link l ON l.id = p.link_id AND l.kind = 'refund'
                          JOIN   txn_link_member r ON r.link_id = p.link_id AND r.role = 'refund'
                          WHERE  p.txn_id = NEW.id AND p.role = 'payment');
        END
    """)

# Full-text index over the text pulled out of attached documents, reached from the Transactions page's
# quick filter as `doc:<terms>`. FTS5 rather than a LIKE over `document.text`: a substring scan grows with
# the stored text and is the wrong instrument for prose anyway, where word matching is what someone means
# by searching a receipt. FTS5 ships inside SQLite, so this costs no dependency.
#
# **External content** (`content='document'`) — the index stores terms, not a second copy of the text, so
# a 200 KB invoice is not held twice.
#
# **Maintained by triggers, and that is not a style preference.** A document row is most often removed by
# `ON DELETE CASCADE` when its transaction is purged, and a restore rebuilds the whole table by streaming
# rows in — neither of which is a place application code could hook even if every endpoint remembered to.
# An index that missed those would keep returning transactions that no longer exist, which is worse than
# no search at all. Triggers make a miss impossible, the same reasoning the recon-epoch triggers
# (`db/epochs.py`) record. It also means the restore needs no FTS awareness whatsoever: rows land, the
# index follows.
#
# The index is derived state and is deliberately **not** backed up — `test_backup_restore.py` excludes it
# and its shadow tables for that reason. It is rebuilt from `document.text` whenever it is created here,
# so an install that somehow lost it gets a correct index on the next start rather than a silent gap.
def _create_document_search_index(conn: sqlite3.Connection) -> None:
    """Create (idempotently) the document text index and the triggers that keep it in step with
    `document`. Runs after run_migrations so the table exists on both fresh and migrated databases."""
    existed = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'document_fts'"
    ).fetchone()
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS document_fts "
        "USING fts5(text, content='document', content_rowid='rowid')"
    )
    # The 'delete' command is how an external-content table is told a row is going away; it needs the
    # *old* text to remove the right terms, which is why the update trigger deletes before inserting.
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_document_fts_insert AFTER INSERT ON document BEGIN
            INSERT INTO document_fts (rowid, text) VALUES (new.rowid, new.text);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_document_fts_delete AFTER DELETE ON document BEGIN
            INSERT INTO document_fts (document_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_document_fts_update AFTER UPDATE ON document BEGIN
            INSERT INTO document_fts (document_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
            INSERT INTO document_fts (rowid, text) VALUES (new.rowid, new.text);
        END
    """)
    if not existed:
        # Populate from whatever `document` already holds. Empty on a fresh install and on any database
        # that predates documents; the case this covers is an index rebuilt after being lost.
        conn.execute("INSERT INTO document_fts (document_fts) VALUES ('rebuild')")


def _seed_default_categories(conn: sqlite3.Connection, *, include_leaves: bool = False):
    # Seeding model: the top-level reporting groups (plus the system Unassigned group) are seeded for
    # every tenant so the import "Group Imported Categories" workspace always has visible buckets to
    # drop imported labels into — even for a user who brings their own categories and never wants ours.
    # The starter *leaf* categories are an explicit opt-in (include_leaves=True), used by the onboarding
    # "Add starter categories" action, its Categories-page equivalent, and the demo dataset. Keeping
    # leaves opt-in means a bring-your-own user's tree stays free of categories they didn't choose, and
    # — since the built-in rules target these leaves by name — no data-mutating starter rules can exist
    # for them either.
    import uuid

    from backend.services.excluded_categories import (
        REIMBURSABLE_GROUP,
        REIMBURSABLE_SYSTEM_KEY,
        TRANSFERS_GROUP,
        TRANSFERS_SYSTEM_KEY,
    )

    category_columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(category)").fetchall()
    }
    has_system_key = "system_key" in category_columns

    def upsert_cat(name, parent_id=None, category_type=None, exclude_from_totals=0, system_key=None):
        if parent_id is None:
            if has_system_key:
                row = conn.execute(
                    """
                    SELECT id
                    FROM category
                    WHERE (
                        (? IS NOT NULL AND system_key = ?)
                        OR (? IS NULL AND name = ? AND parent_id IS NULL)
                    )
                    LIMIT 1
                    """,
                    (system_key, system_key, system_key, name),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id FROM category WHERE name = ? AND parent_id IS NULL",
                    (name,),
                ).fetchone()
        else:
            row = conn.execute(
                "SELECT id FROM category WHERE name = ? AND parent_id = ?",
                (name, parent_id),
            ).fetchone()
        if row:
            if has_system_key:
                conn.execute(
                    """
                    UPDATE category
                    SET category_type = COALESCE(?, category_type),
                        exclude_from_totals = COALESCE(?, exclude_from_totals),
                        system_key = COALESCE(?, system_key)
                    WHERE id = ?
                    """,
                    (category_type, exclude_from_totals, system_key, row["id"]),
                )
            else:
                conn.execute(
                    """
                    UPDATE category
                    SET category_type = COALESCE(?, category_type),
                        exclude_from_totals = COALESCE(?, exclude_from_totals)
                    WHERE id = ?
                    """,
                    (category_type, exclude_from_totals, row["id"]),
                )
            return row["id"]
        new_id = str(uuid.uuid4())
        if has_system_key:
            conn.execute(
                """
                INSERT INTO category (id, parent_id, name, category_type, exclude_from_totals, system_key)
                VALUES (?,?,?,?,?,?)
                """,
                (new_id, parent_id, name, category_type, exclude_from_totals, system_key),
            )
        else:
            conn.execute(
                """
                INSERT INTO category (id, parent_id, name, category_type, exclude_from_totals)
                VALUES (?,?,?,?,?)
                """,
                (new_id, parent_id, name, category_type, exclude_from_totals),
            )
        return new_id

    income_group  = upsert_cat("Income", category_type="income")
    upsert_cat("Unassigned", category_type=None, system_key="unassigned")
    finance       = upsert_cat("Finance", category_type="expense")
    food          = upsert_cat("Food & Drink", category_type="expense")
    gifts         = upsert_cat("Gifts & Donations", category_type="expense")
    health        = upsert_cat("Health & Fitness", category_type="expense")
    household     = upsert_cat("Household", category_type="expense")
    medical       = upsert_cat("Medical", category_type="expense")
    other         = upsert_cat("Miscellaneous", category_type="expense")
    shopping      = upsert_cat("Shopping", category_type="expense")
    entertainment = upsert_cat("Entertainment", category_type="expense")
    transport     = upsert_cat("Auto & Transportation", category_type="expense")
    travel        = upsert_cat("Vacation & Travel", category_type="expense")
    utilities     = upsert_cat("Utilities", category_type="expense")
    # Keyed like the reimbursable group, and stamped the same way for the same reason: adoption. Without
    # it, upsert_cat matches a keyed group by key alone and would build a *second* top-level "Transfers"
    # beside the one already holding the user's money-movement leaves.
    if has_system_key:
        conn.execute(
            """UPDATE category SET system_key = ?
               WHERE name = ? AND parent_id IS NULL AND system_key IS NULL""",
            (TRANSFERS_SYSTEM_KEY, TRANSFERS_GROUP),
        )
    transfers     = upsert_cat(
        TRANSFERS_GROUP, category_type="expense", exclude_from_totals=1, system_key=TRANSFERS_SYSTEM_KEY
    )
    # The reimbursable-expenses holding group. Seeded for everyone, like the other top-level reporting
    # groups; its leaves are created on first use (services/excluded_categories.py), so someone who
    # never records a reimbursable is left with one empty group and no stray category.
    #
    # The stamp below adopts a same-named group the user built by hand before this existed. Without it
    # the tree would gain a *second* top-level "Reimbursable", because upsert_cat matches a keyed group
    # by key alone and would not see theirs. Adoption then asserts exclude_from_totals the same way
    # seeding does for every other group that is already present under its own name.
    if has_system_key:
        conn.execute(
            """UPDATE category SET system_key = ?
               WHERE name = ? AND parent_id IS NULL AND system_key IS NULL""",
            (REIMBURSABLE_SYSTEM_KEY, REIMBURSABLE_GROUP),
        )
    upsert_cat(
        REIMBURSABLE_GROUP,
        category_type="expense",
        exclude_from_totals=1,
        system_key=REIMBURSABLE_SYSTEM_KEY,
    )

    if not include_leaves:
        return

    upsert_cat("Fitness Classes", health)
    upsert_cat("Gym Membership", health)

    upsert_cat("Doctor", medical)
    # Canonical name is "Medical Services", not "Medical": a leaf named "Medical" would collide with the
    # "Medical" group and make rule suggestions and category pickers ambiguous.
    upsert_cat("Medical Services", medical)
    upsert_cat("Dental", medical)
    upsert_cat("Pharmacy", medical)
    upsert_cat("Vision", medical)

    upsert_cat("Alcohol", food)
    upsert_cat("Coffee & Drinks", food)
    upsert_cat("Dining Out", food)
    upsert_cat("Groceries", food)
    upsert_cat("Take-out", food)


    upsert_cat("Home Improvement", household)
    upsert_cat("Home Insurance", household)
    upsert_cat("Home Repairs", household)
    upsert_cat("Property Tax", household)
    upsert_cat("Rent & Mortgage", household)
    upsert_cat("Household Supplies", household)

    upsert_cat("Electricity", utilities)
    upsert_cat("Natural Gas", utilities)
    upsert_cat("Internet", utilities)
    upsert_cat("Phone", utilities)
    upsert_cat("Water", utilities)

    upsert_cat("Auto Insurance", transport)
    upsert_cat("Gas", transport)
    upsert_cat("Parking & Tolls", transport)
    upsert_cat("Public Transit", transport)
    upsert_cat("Rideshare", transport)

    upsert_cat("Hotel", travel)
    upsert_cat("Air Travel", travel)
    upsert_cat("Rental Car", travel)
    upsert_cat("Vacation Food", travel)
    upsert_cat("Vacation Transportation", travel)

    upsert_cat("Clothing", shopping)
    upsert_cat("Electronics", shopping)
    upsert_cat("Online Shopping", shopping)

    upsert_cat("Hobbies", entertainment)
    upsert_cat("Movies & Events", entertainment)
    upsert_cat("Streaming Services", entertainment)

    upsert_cat("Fees & Charges", finance)
    upsert_cat("ATM Fees", finance)

    upsert_cat("Credit Card Payment", transfers)
    upsert_cat("Bank Transfer", transfers)

    upsert_cat("Charity", gifts)
    upsert_cat("Charity (non-deductible)", gifts)
    upsert_cat("Gifts Given", gifts)

    upsert_cat("Other", other)

    upsert_cat("Salary", income_group)
    upsert_cat("Freelance", income_group)
    upsert_cat("Gifts Received", income_group)
    upsert_cat("Investment", income_group)
    upsert_cat("Refund", income_group)
    upsert_cat("Interest Income", income_group)
    upsert_cat("Other Income", income_group)
