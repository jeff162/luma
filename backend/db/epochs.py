# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
The data database's epochs: counters in `db_meta` that triggers move on every write to the tables a cached
answer or an open page depends on, so a reader can tell whether what it holds is stale.

There are five, kept apart because each invalidates something different: `recon_epoch` (the
reconciliation reports' attention counts), `ledger_epoch` (whether an open ledger page should reload),
`reference_epoch` (the client's cached category and tag lists), `rule_reach_epoch` (whose transactions each
rule reaches) and `balance_history_epoch` (the balance totals' history flags and per-day ledger). `init_db` calls `install_epochs` after the migrations, so every
table a trigger names exists on fresh and migrated databases alike.
"""

import sqlite3


# The reconciliation reports' attention counts (Amazon's per import batch, the wallet reconciliation over the
# whole ledger) are surfaced in the import history and the Tasks nag — both read paths, hit often.
# Computing one runs the whole report, so it is cached and recomputed lazily only when stale (see
# services/reconciliation_attention.py). "Stale" is a single monotonic epoch in db_meta ('recon_epoch'):
# any write to a table a report reads bumps it, and a count stamped with an older epoch is recomputed on the
# next read. Every table the wallet review's buckets depend on (txn, txn_link and its members, account) is
# already here.
#
# These are triggers, not Python bump calls at each mutation, on purpose: the charge-affecting writes are
# scattered across many endpoints (every transaction edit, link/unlink, account merge/detach, funding-map
# change, "not duplicates" assertion), and a single missed site would silently show a stale count — the bug
# a persisted cache is most prone to. A trigger on each source table makes a miss impossible. The accessor's
# own cache write targets import_batch, which has no trigger, so there is no feedback loop.
#
# A transaction update moves it only for the columns the counts read. Every move recomputes every count, a
# few seconds on a large ledger, and the edits made most often (categorizing, marking reviewed, notes)
# change none of them: the reports read a row's category only to describe it. A column a count comes to
# read must be added here, or the count goes stale after an edit to it.
_RECON_EPOCH_SOURCES = {
    "txn": ("account_id", "amount", "date", "trashed_at", "is_pending", "is_split", "merchant_name",
            "raw_name", "display_name", "import_evidence_json", "import_batch_id", "suspect_duplicate_of",
            "rejection_reason"),
    "txn_link":               None,
    "txn_link_member":        None,
    "account":                None,
    "amazon_funding_map":     None,
    "amazon_charge_distinct": None,
    "amazon_charge_reviewed": None,
}


def _create_epoch_triggers(conn: sqlite3.Connection, key: str, tables: dict) -> None:
    """Create (idempotently) the triggers that bump db_meta `key` on each listed write to each table."""
    for table, events in tables.items():
        for event in events:
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS trg_{key}_{table}_{event.lower()}
                AFTER {event} ON {table}
                BEGIN
                    INSERT INTO db_meta (key, value) VALUES ('{key}', 1)
                    ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1;
                END
            """)


def bump_epoch(conn: sqlite3.Connection, key: str) -> None:
    conn.execute(
        f"""INSERT INTO db_meta (key, value) VALUES ('{key}', 1)
           ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1"""
    )


def _create_recon_epoch_triggers(conn: sqlite3.Connection) -> None:
    """Create the triggers that bump db_meta 'recon_epoch' on a write a reconciliation count reads. Runs
    after run_migrations so every referenced table — including the ones a migration adds
    (amazon_funding_map, amazon_charge_distinct, amazon_charge_reviewed) — and db_meta exist on both fresh
    and migrated databases."""
    _create_column_epoch_triggers(conn, "recon_epoch", _RECON_EPOCH_SOURCES)


def _bump_recon_epoch(conn: sqlite3.Connection) -> None:
    """Make every cached reconciliation count stale, once per start. A cache is stamped only with the data
    it was computed from, not the code that computed it, so without this a value cached by an earlier
    version — in a shape or with a meaning that has since changed — would be served to the new code until
    the next data write. New code only runs after a start, so a cache can never outlive the code that
    wrote it; the cost is one recompute of each count on its next read."""
    bump_epoch(conn, "recon_epoch")


# Whether the ledger a page shows may have changed since a client last looked: one more monotonic epoch in
# db_meta ('ledger_epoch'), bumped by trigger on any write to a table the Transactions, Dashboard or
# Recurring pages read. A client left in the background compares it on its return and reloads those pages
# only when it moved, which is how an edit made on another device reaches a page already open. Triggers for
# the reason the recon epoch gives: writes are scattered and one missed site would leave a page stale.
#
# Kept apart from 'recon_epoch' because the two invalidate different things. That epoch forces the
# reconciliation reports to be recomputed, which is costly, so it watches only what they read; this one
# costs a client one re-query, so it watches everything those pages display — tags, splits, category and
# tag names, recurring series, stated balances, attached documents. Each bump is a row update inside the write that caused it, never a commit
# of its own.
_LEDGER_EPOCH_SOURCE_TABLES = {
    table: ("INSERT", "UPDATE", "DELETE")
    for table in (
        "txn", "txn_tag", "txn_split", "txn_link", "txn_link_member",
        "account", "account_tag", "category", "category_tag", "tag", "owner",
        "recurring_series", "recurring_membership_override", "recurring_signal_dismissal",
        "transfer_pair_decision", "rule_alert_hit", "account_balance", "document",
    )
}


# Whether the category and tag lists a client caches for its pickers (`useCategories`, `useTags`) have
# changed: one more epoch ('reference_epoch'), moved by any write to the tables those lists are read from.
# The client reads it with the ledger epoch, after each burst of its own writes and on its return, and
# refetches the lists only when it moved. A trigger rather than a refresh at each place that edits a
# category, because categories are also created where no picker can see it happen: an import adding the
# categories its file carried, the excluded categories made on first use, demo data, a restore.
REFERENCE_EPOCH_KEY = "reference_epoch"
_REFERENCE_EPOCH_SOURCE_TABLES = {
    table: ("INSERT", "UPDATE", "DELETE") for table in ("category", "category_tag", "tag")
}


# Whose transactions each rule reaches (`services/rule_owner_reach.py`) is a scan of the whole ledger, so
# it is cached and recomputed only when one more epoch ('rule_reach_epoch') has moved. It watches only
# what that answer reads: the rules, the account fields a rule's scope and a row's owner come from, and
# the transaction fields the matcher compares. Categorizing or tagging a row, the edits made most often,
# leave it alone. The column-scoped triggers are dropped and created again at each start, so a change to
# a column list here takes effect, which `CREATE TRIGGER IF NOT EXISTS` alone would not do.
RULE_REACH_EPOCH_KEY = "rule_reach_epoch"
_RULE_REACH_EPOCH_SOURCES = {
    "category_rule": None,
    "account": ("owner_id", "parent_account_id", "type"),
    "txn": ("merchant_name", "raw_name", "amount", "account_id", "trashed_at", "import_evidence_json"),
}


# The history flag of every account group the balance totals count (`services/balance_totals.py`) works
# each group's balance back through its whole ledger, so the flags are cached and recomputed only when this
# epoch has moved, and so are the per-day ledger the totals themselves are worked from and the balance
# reconciliation's findings (`services/balance_reconciliation.py`), which read a subset of the same data
# (the reconciliation's dismissals are read live, so they need not move it). It watches what the flags read: the rows' amounts, days, state, account and import batch
# (the batch says where a group switched from files to a connection), the stated balances, the account
# fields that make up the groups and decide which the totals count, and the flag's own dismissals, which
# share their table with other findings and so are filtered to the flag's kind (`HISTORY_FLAG_KIND`).
# Categorizing, tagging and renaming, the edits made most often, leave it alone.
BALANCE_HISTORY_EPOCH_KEY = "balance_history_epoch"
_BALANCE_HISTORY_EPOCH_SOURCES = {
    "txn": ("amount", "date", "posted_date", "trashed_at", "is_pending", "account_id", "import_batch_id"),
    "account_balance": None,
    "account": ("parent_account_id", "type", "trashed_at", "exclude_from_balance_totals", "balance_totals_from",
                "closed_on", "skip_balance_reconcile"),
    "import_batch": ("source_kind",),
    "recurring_signal_dismissal": None,
}
_BALANCE_HISTORY_EPOCH_ROW_FILTERS = {"recurring_signal_dismissal": "{row}.kind = 'balance_history'"}


def _create_rule_reach_epoch_triggers(conn: sqlite3.Connection) -> None:
    _create_column_epoch_triggers(conn, RULE_REACH_EPOCH_KEY, _RULE_REACH_EPOCH_SOURCES)


def _create_column_epoch_triggers(conn: sqlite3.Connection, key: str, sources: dict,
                                  row_filters: dict | None = None) -> None:
    """The triggers that bump db_meta `key` on an insert or delete in each table of `sources`, and on an
    update of the listed columns (any column where the list is None). A `row_filters` entry limits a table's
    triggers to the rows it matches, written against `{row}`, which stands for the old and new row. Dropped
    and created again each time, so a change to a column list or filter takes effect."""
    row_filters = row_filters or {}
    for table, columns in sources.items():
        for event in ("INSERT", "UPDATE", "DELETE"):
            name = f"trg_{key}_{table}_{event.lower()}"
            on = f"UPDATE OF {', '.join(columns)}" if event == "UPDATE" and columns else event
            row_filter = row_filters.get(table)
            when = ""
            if row_filter:
                rows = {"INSERT": ("NEW",), "DELETE": ("OLD",), "UPDATE": ("NEW", "OLD")}[event]
                when = "WHEN " + " OR ".join(f"({row_filter.format(row=row)})" for row in rows)
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute(f"""
                CREATE TRIGGER {name}
                AFTER {on} ON {table}
                {when}
                BEGIN
                    INSERT INTO db_meta (key, value) VALUES ('{key}', 1)
                    ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1;
                END
            """)


def db_meta_epoch(conn: sqlite3.Connection, key: str) -> int:
    """An epoch kept in db_meta; absent is 0."""
    row = conn.execute("SELECT value FROM db_meta WHERE key = ?", (key,)).fetchone()
    try:
        return int(row["value"]) if row else 0
    except (TypeError, ValueError):
        return 0


def ledger_epoch(conn: sqlite3.Connection) -> int:
    """The current ledger epoch; absent is 0."""
    row = conn.execute("SELECT value FROM db_meta WHERE key = 'ledger_epoch'").fetchone()
    try:
        return int(row["value"]) if row else 0
    except (TypeError, ValueError):
        return 0


def install_epochs(conn: sqlite3.Connection) -> None:
    """Create every epoch's triggers and move each epoch once, at every start."""
    _create_recon_epoch_triggers(conn)
    _bump_recon_epoch(conn)
    _create_epoch_triggers(conn, "ledger_epoch", _LEDGER_EPOCH_SOURCE_TABLES)
    # Once per start as well: a database swapped in from a backup can hold any value, including the
    # one a client last saw, and the cost is one reload on each client's next return.
    bump_epoch(conn, "ledger_epoch")
    _create_epoch_triggers(conn, REFERENCE_EPOCH_KEY, _REFERENCE_EPOCH_SOURCE_TABLES)
    # Once per start, as for the ledger epoch.
    bump_epoch(conn, REFERENCE_EPOCH_KEY)
    _create_rule_reach_epoch_triggers(conn)
    # Once per start, for the reason `_bump_recon_epoch` gives: a cached reach is stamped only with
    # the data it came from, so a start is what keeps one from outliving the code that computed it.
    bump_epoch(conn, RULE_REACH_EPOCH_KEY)
    _create_column_epoch_triggers(conn, BALANCE_HISTORY_EPOCH_KEY, _BALANCE_HISTORY_EPOCH_SOURCES,
                                  _BALANCE_HISTORY_EPOCH_ROW_FILTERS)
    # Once per start, as for the rule reach.
    bump_epoch(conn, BALANCE_HISTORY_EPOCH_KEY)
