# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
A transaction's amount, revised by the source it came from.

A split and a reimbursement's claim are both checked against the amount when they are saved, and a source can
change the amount afterwards: a tip posts, a pending charge settles, an order takes another charge. The new
amount is always taken, so what rested on the old one is brought into line here:

- **More than the parts hold**: the difference is an uncategorized part.
- **Less than the parts hold**: an uncategorized part gives it up. When that is not enough, nothing says which
  part shrank, so the split is removed.
- **A claim on the whole of an unsplit row** follows the amount. Any other claim stays while it still fits and
  is released when it does not.

What the user has to know about is kept on the row (`txn.amount_change_json`) and shown while the row needs
review. Changing only an uncategorized part, or a claim that follows, says nothing.

**Every write of `txn.amount` goes through `revise_amount`**, except one that refuses a split or claimed row
first. `test_amount_revision.py` fails on a write that does neither.

See ``docs/data-model.md`` -> *When a source revises the amount*.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Optional, Sequence

from backend.services.recurring_detection import owe_recurring_rescan
from backend.services.reimbursements import release_claims, settle_claims_on_amount
from backend.services.txn_splits import get_split_parts

_CENT = 0.005


def revise_amount(conn: sqlite3.Connection, txn_id: str, amount: float) -> None:
    """Store the amount a source now gives this transaction, and fit its split and its claims to it."""
    row = conn.execute("SELECT amount FROM txn WHERE id = ?", (txn_id,)).fetchone()
    if not row or row["amount"] == amount:
        return
    conn.execute("UPDATE txn SET amount = ? WHERE id = ?", (amount, txn_id))
    fit_to_amount(conn, txn_id, row["amount"])


def fit_to_amount(conn: sqlite3.Connection, txn_id: str, before: float) -> None:
    """Fit a transaction's split and claims, which were made on an amount of `before`, to the amount it has."""
    row = conn.execute("SELECT amount, is_split FROM txn WHERE id = ?", (txn_id,)).fetchone()
    before, after = round(float(before), 2), round(float(row["amount"]), 2)
    if before == after:
        return
    parts = get_split_parts(conn, txn_id) if row["is_split"] else []
    change = _fit_split(conn, txn_id, parts, before, after) if parts else _fit_claims(conn, txn_id, before, after)
    if change:
        conn.execute(
            "UPDATE txn SET needs_review = 1, amount_change_json = ? WHERE id = ?",
            (json.dumps({"from": before, **change}), txn_id),
        )
    owe_recurring_rescan(conn, [txn_id])


def _fit_claims(conn: sqlite3.Connection, txn_id: str, before: float, after: float) -> Optional[dict]:
    outcome, claims = settle_claims_on_amount(conn, txn_id, before, after)
    return {"outcome": outcome, "claims": claims} if outcome else None


def _fit_split(
    conn: sqlite3.Connection, txn_id: str, parts: Sequence[dict], before: float, after: float
) -> Optional[dict]:
    held = round(sum(part["amount"] for part in parts), 2)
    # The one with no label first: it is a difference left by an earlier revision, where a labelled one is an
    # item whose category was deleted.
    uncategorized = sorted((p for p in parts if not p["category_id"]), key=lambda p: bool(p["label"]))
    spare = round(sum(part["amount"] for part in uncategorized), 2)
    difference = round(after - held, 2)

    if held * after > 0 and abs(after) >= abs(held):
        if abs(difference) < _CENT:
            return None
        if uncategorized:
            _set_part(conn, uncategorized[0], uncategorized[0]["amount"] + difference)
            return None
        conn.execute(
            "INSERT INTO txn_split (id, txn_id, category_id, amount, sort_order, label) VALUES (?, ?, NULL, ?, ?, NULL)",
            (str(uuid.uuid4()), txn_id, difference, max(part["sort_order"] for part in parts) + 1),
        )
        return {"outcome": "unallocated"}

    if held * after > 0 and abs(difference) <= abs(spare) + _CENT:
        for part in uncategorized:
            taken = difference if abs(difference) <= abs(part["amount"]) else -part["amount"]
            _set_part(conn, part, part["amount"] + taken)
            difference = round(difference - taken, 2)
        _collapse_single_part(conn, txn_id)
        return None

    conn.execute("DELETE FROM txn_split WHERE txn_id = ?", (txn_id,))
    # Not the category from before the split, which `clear_split` restores: the user replaced that one.
    _set_category(conn, txn_id, None)
    return {
        "outcome": "split_removed",
        "parts": [
            {"category": part["category_name"], "amount": part["amount"], "label": part["label"]} for part in parts
        ],
        "claims": release_claims(conn, txn_id, before),
    }


def _set_part(conn: sqlite3.Connection, part: dict, amount: float) -> None:
    amount = round(amount, 2)
    if abs(amount) < _CENT:
        conn.execute("DELETE FROM txn_split WHERE id = ?", (part["id"],))
    else:
        conn.execute("UPDATE txn_split SET amount = ? WHERE id = ?", (amount, part["id"]))


def _collapse_single_part(conn: sqlite3.Connection, txn_id: str) -> None:
    """One part left is the whole amount in one category, which is a category and not a split."""
    parts = get_split_parts(conn, txn_id)
    if len(parts) == 1:
        conn.execute("DELETE FROM txn_split WHERE txn_id = ?", (txn_id,))
        _set_category(conn, txn_id, parts[0]["category_id"])


def _set_category(conn: sqlite3.Connection, txn_id: str, category_id: Optional[str]) -> None:
    conn.execute(
        "UPDATE txn SET is_split = 0, category_id = ?, category_source = ?, category_overridden = ? "
        "WHERE id = ?",
        (category_id, "manual" if category_id else None, 1 if category_id else 0, txn_id),
    )
