# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Writing a transaction no source delivered: one the user types in, or one a source left out."""

from __future__ import annotations

import sqlite3
import uuid

from backend.services.categorizer import recategorize_all
from backend.services.recurring_detection import owe_recurring_rescan


def enter_transaction(conn: sqlite3.Connection, *, account_id: str, date: str, amount: float, payee: str,
                      category_id: str | None = None, notes: str | None = None) -> str:
    """Add the row and return its id. The caller validates the values and settles the recurring rescan this owes.

    Two decisions are worth stating because neither is visible in the row afterwards:

    **The content hash is the *same* function the importers use.** That is what lets a later import or
    sync of the same charge recognize the hand-entered row as its duplicate — the behavior duplicate
    detection already documents. A second hash implementation here would compute a different digest for
    identical data and the match would silently never happen.

    **An uncategorized entry is run through the rules**, exactly as an imported row is. Skipping it would
    drop every hand-entered transaction into the uncategorized pile the app then nags about, for no
    reason other than which door it came through.
    """
    from backend.routers.import_export.core import make_hash  # lazy: core pulls in many services

    txn_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO txn
          (id, account_id, category_id, amount, merchant_name, display_name, raw_name,
           date, is_pending, content_hash, category_overridden, category_source,
           display_name_source, needs_review)
        VALUES (?,?,?,?,?,?,?,?,0,?,?,?,'manual',0)
        """,
        (txn_id, account_id, category_id, amount, payee, payee, payee, date, make_hash(date, amount, payee),
         1 if category_id else 0, "manual" if category_id else None),
    )
    if notes:
        conn.execute("UPDATE txn SET notes = ? WHERE id = ?", (notes, txn_id))
    if not category_id:
        recategorize_all(conn, txn_ids=[txn_id])
    # The recurring detector's membership cache is only rewritten by a scan, and none of its
    # triggers cover a row appearing outside an import — so a hand-entered charge would never join
    # the series it belongs to without this.
    owe_recurring_rescan(conn, [txn_id])
    return txn_id
