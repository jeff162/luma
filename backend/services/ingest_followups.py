# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
The checks an ingest owes the rows it brought, recorded with them and run once they have committed.

An import, a sync, Import anyway and a re-judged rejection each bring rows that three checks look at: the
cross-account duplicate sweep, the garbled-copy check and the marketplace order link. Import anyway owes no
garbled-copy check, since the user has looked at the row and chosen it. Each check reads beyond the rows, so it runs after the ingest's transaction rather than inside it (`docs/architecture.md` → *Database
concurrency*), and each looks only at the rows named, so no later ingest goes over them again. A check
that failed used to be logged and never run again for those rows.

So the ingest records what it owes inside its own transaction (`owe`), and `settle` runs it afterwards
and deletes the debt in the transaction of the check that ran, so a check that fails, or a process that
stops before it runs, leaves the debt standing. The caller settles its own debts at once; one still owed
after `OVERDUE_MINUTES` is retried by the app-load catch-up. The whole-ledger passes that follow (refund
and wallet pairing) need no debt, since every ingest runs them over everything.

Settling a debt twice is harmless: each check skips what it has already flagged, listed or linked.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager

from backend.app_logging import log_error
from backend.db.database import get_db

DUPLICATE_SWEEP, GARBLED_COPIES, MARKETPLACE_LINK = "duplicate_sweep", "garbled_copies", "marketplace_link"
# The order the checks run in: the marketplace link goes after the sweep and ahead of the PayPal and wallet
# pairing that follow, which would otherwise claim a charge an order should have.
CHECK_ORDER = (DUPLICATE_SWEEP, GARBLED_COPIES, MARKETPLACE_LINK)

# A debt is ordinarily settled within seconds of its ingest committing, so one still owed after this long
# lost its settle. A younger one is left to the settle already running.
OVERDUE_MINUTES = 2

_CHUNK = 500


def owe(conn: sqlite3.Connection, check_name: str, *, batch_id: str | None = None,
        txn_ids: Iterable[str] | None = None, promote: bool = True,
        exclude_pairs: Iterable[tuple[str, str]] | None = None) -> int | None:
    """Record, inside the ingest's transaction, that `check_name` is owed the rows named: `txn_ids`, or every
    row of `batch_id` when it is None. Returns the debt's id for the caller to settle, or None when an
    explicit list names no rows. `promote` and `exclude_pairs` are the duplicate sweep's
    (`sweep_import_suspects`)."""
    ids = None if txn_ids is None else list(dict.fromkeys(txn_ids))
    if ids is not None and not ids:
        return None
    options = {}
    if not promote:
        options["promote"] = False
    if exclude_pairs:
        options["exclude_pairs"] = sorted([a, b] for a, b in exclude_pairs)
    return conn.execute(
        "INSERT INTO ingest_followup_owed (check_name, batch_id, txn_ids, options, owed_at)"
        " VALUES (?, ?, ?, ?, datetime('now'))",
        (check_name, batch_id, None if ids is None else json.dumps(ids),
         json.dumps(options, sort_keys=True) if options else None),
    ).lastrowid


def owe_batch(conn: sqlite3.Connection, batch_id: str, txn_ids: Iterable[str] | None = None) -> list[int]:
    """The checks a batch's new rows are owed: `txn_ids`, or the whole batch."""
    ids = None if txn_ids is None else list(txn_ids)
    return [debt for check in CHECK_ORDER if (debt := owe(conn, check, batch_id=batch_id, txn_ids=ids)) is not None]


def overdue(conn: sqlite3.Connection) -> bool:
    """Whether any debt has outlived `OVERDUE_MINUTES`. Read-only, for the catch-up's due check."""
    return conn.execute(
        "SELECT 1 FROM ingest_followup_owed WHERE owed_at <= datetime('now', ?) LIMIT 1",
        (f"-{OVERDUE_MINUTES} minutes",),
    ).fetchone() is not None


def settle(owed_ids: Iterable[int] | None = None, *,
           open_connection: Callable[[], AbstractContextManager] = get_db,
           file_lines: dict | None = None) -> None:
    """Run the checks `owed_ids` names, or every overdue one when it is None, and delete each debt with the
    check that settled it. Never raises: the ingest has already landed, and a check that fails is logged and
    left owed. `file_lines` is `{txn id: record}` from a file import, the evidence the garbled-copy check
    keeps; a retry or a re-judged rejection has none, and lists the row without it.

    Debts of one check over one batch, with the same options, are run together, which is how a sync's
    per-page debts become one sweep per card."""
    ids = None if owed_ids is None else [i for i in owed_ids if i is not None]
    if ids is not None and not ids:
        return
    try:
        with open_connection() as conn:
            rows = _read(conn, ids)
    except Exception as e:
        log_error(f"[ingest followups] the owed checks could not be read: {e}", exc_info=e)
        return
    groups: dict[tuple, list[int]] = {}
    for row in rows:
        groups.setdefault((row["check_name"], row["batch_id"], row["options"]), []).append(row["id"])
    for check in CHECK_ORDER:
        for (check_name, batch_id, options), group_ids in groups.items():
            if check_name != check:
                continue
            try:
                with open_connection() as conn:
                    # Read again, since a settle running beside this one may have run them. Not under the
                    # write lock: a check reads far more than it writes, and holding the lock across its
                    # reading is what moving it out of the ingest transaction was for. The two settles can
                    # then run one check twice, which is harmless; the debt goes with the check's own writes.
                    present = _read(conn, group_ids)
                    if present:
                        _CHECKS[check](conn, batch_id, _merged_txn_ids(present),
                                       json.loads(options) if options else {}, file_lines)
                        _delete(conn, [row["id"] for row in present])
            except Exception as e:
                log_error(f"[ingest followups] {check} failed for batch {batch_id}: {e}", exc_info=e)


def _read(conn: sqlite3.Connection, ids: list[int] | None) -> list:
    sql = "SELECT id, check_name, batch_id, txn_ids, options FROM ingest_followup_owed"
    if ids is None:
        return conn.execute(f"{sql} WHERE owed_at <= datetime('now', ?) ORDER BY id",
                            (f"-{OVERDUE_MINUTES} minutes",)).fetchall()
    rows = []
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start:start + _CHUNK]
        rows += conn.execute(f"{sql} WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
    return sorted(rows, key=lambda row: row["id"])


def _delete(conn: sqlite3.Connection, ids: list[int]) -> None:
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start:start + _CHUNK]
        conn.execute(f"DELETE FROM ingest_followup_owed WHERE id IN ({','.join('?' * len(chunk))})", chunk)


def _merged_txn_ids(rows) -> list[str] | None:
    """The rows a group of debts names together; None, the whole batch, when any of them names it."""
    if any(row["txn_ids"] is None for row in rows):
        return None
    return list(dict.fromkeys(txn_id for row in rows for txn_id in json.loads(row["txn_ids"])))


def _rows(conn: sqlite3.Connection, batch_id: str | None, txn_ids: list[str] | None) -> list[str]:
    if txn_ids is not None:
        return txn_ids
    return [r["id"] for r in conn.execute("SELECT id FROM txn WHERE import_batch_id = ?", (batch_id,))]


def _sweep(conn, batch_id, txn_ids, options, _file_lines) -> None:
    from backend.services.duplicate_detection import sweep_import_suspects

    sweep_import_suspects(
        conn, batch_id, txn_ids=txn_ids, promote=options.get("promote", True),
        exclude_pairs={(a, b) for a, b in options.get("exclude_pairs") or []} or None,
    )


def _garbled_copies(conn, batch_id, txn_ids, _options, file_lines) -> None:
    from backend.services.data_problems import list_garbled, settle_arrivals

    rows = _rows(conn, batch_id, txn_ids)
    list_garbled(conn, rows, file_lines=file_lines)
    settle_arrivals(conn, rows)


def _marketplace_link(conn, batch_id, txn_ids, _options, _file_lines) -> None:
    # Lazy: the vendors register from the import routers.
    from backend.routers.import_export import marketplaces

    marketplaces.link_new_charges(conn, _rows(conn, batch_id, txn_ids))


_CHECKS = {DUPLICATE_SWEEP: _sweep, GARBLED_COPIES: _garbled_copies, MARKETPLACE_LINK: _marketplace_link}
