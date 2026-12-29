# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Moving transactions into and out of the trash.

Every path that trashes or restores a transaction goes through these two functions, because trash state
is read by more than the ledger's filters. A trashed row stops being a recurring occurrence and a
restored one becomes one again, so each move owes the rows' payees a recurring rescan
(`owe_recurring_rescan`), recorded in the caller's transaction. The caller runs `settle_owed_rescans`
once that transaction has committed. An Amazon order's card charge is out of the totals only because the
order counts, so each move also has the marketplaces release or restore the links of the rows that moved.
A row trashed as a confirmed duplicate gives its documents and links to the copy that was kept (`txn_handover`).

- **Only the move is owned here.** Why a row left (`rejection_reason`, `dedupe_resolved_by` and the
  other dedupe provenance) is the calling flow's record, written by it before the move, which reads it.
- **A move acts only on rows not already in the target state**, so re-trashing keeps a row's original
  `trashed_at` (which emptying the trash by age reads), and the returned ids are the rows that moved.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from backend.services.recurring_detection import owe_recurring_rescan

_CHUNK = 500


def _move(conn: sqlite3.Connection, ids: Iterable[str], *, set_sql: str, from_state_sql: str) -> list[str]:
    wanted = list(dict.fromkeys(i for i in ids if i))
    moved: list[str] = []
    for start in range(0, len(wanted), _CHUNK):
        chunk = wanted[start:start + _CHUNK]
        placeholders = ",".join("?" * len(chunk))
        moved += [
            r["id"] for r in conn.execute(
                f"SELECT id FROM txn WHERE id IN ({placeholders}) AND {from_state_sql}", chunk
            ).fetchall()
        ]
    for start in range(0, len(moved), _CHUNK):
        chunk = moved[start:start + _CHUNK]
        placeholders = ",".join("?" * len(chunk))
        conn.execute(f"UPDATE txn SET {set_sql} WHERE id IN ({placeholders})", chunk)
    if moved:
        owe_recurring_rescan(conn, moved)
    return moved


def trash_txns(conn: sqlite3.Connection, ids: Iterable[str]) -> list[str]:
    """Trash the live rows among `ids`. Returns the ids trashed."""
    from backend.routers.import_export import marketplaces  # lazy: the vendors register from the import routers
    from backend.services.txn_handover import move_duplicates_belongings  # lazy: what it reaches trashes from here

    trashed = _move(conn, ids, set_sql="trashed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
                    from_state_sql="trashed_at IS NULL")
    marketplaces.release_links(conn, trashed, permanently=False)
    move_duplicates_belongings(conn, trashed)
    return trashed


def restore_txns(conn: sqlite3.Connection, ids: Iterable[str]) -> list[str]:
    """Restore the trashed rows among `ids`. Returns the ids restored."""
    from backend.routers.import_export import marketplaces  # lazy, as above
    from backend.services.data_problems import release_marks  # lazy: it trashes through this module

    restored = _move(conn, ids, set_sql="trashed_at = NULL", from_state_sql="trashed_at IS NOT NULL")
    release_marks(conn, restored)
    marketplaces.restore_links(conn, restored)
    return restored
