# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
What moves from one copy of a transaction to the other when one of them leaves the ledger as a duplicate.

- **The split is copied.** The copy that leaves keeps its own, so restoring it brings it back as it was.
- **The reimbursement claims move**, because a claim is on one transaction only, together with the category or
  split that holds the money they claim.
- **The documents move.** One the other copy already has stays where it is.
- **The place in a purchase and in a refund pairing moves**, unless the other copy is in a purchase of its own.

`duplicate_detection.carry_user_edits` copies the category, name, notes and tags. A wallet or Amazon link moves
with neither.

See ``docs/data-model.md`` -> *Soft duplicates*, *Transaction splits* and *Attached documents*.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import Optional

from backend.services.amount_revision import fit_to_amount
from backend.services.purchase_links import PURCHASE_LINK_KIND, move_payment, purchases_differ
from backend.services.recurring_detection import owe_recurring_rescan
from backend.services.refund_links import LINK_KIND as REFUND_LINK_KIND, move_pairings
from backend.services.reimbursements import has_reimbursement, move_transaction_claims
from backend.services.txn_splits import SPLIT_CATEGORY_SOURCE, is_split, second_record_refusal

_CHUNK = 500


def holds_split_or_claim(conn: sqlite3.Connection, txn_id: str) -> bool:
    return is_split(conn, txn_id) or has_reimbursement(conn, txn_id)


def needs_hand_over(conn: sqlite3.Connection, from_id: str, to_id: str) -> bool:
    """Whether confirming `from_id` as the duplicate has to go through `hand_over_unasked`, which may decline."""
    return holds_split_or_claim(conn, from_id) or purchases_differ(conn, [from_id, to_id])


def hand_over_refusal(conn: sqlite3.Connection, from_id: str, to_id: str) -> Optional[str]:
    """Why `to_id` cannot take the split, claims and purchase of `from_id`, or None where it can or there are
    none."""
    if purchases_differ(conn, [from_id, to_id]):
        return ("Each transaction is a payment of a different purchase, and only one can be kept. Remove it from one "
                "of the purchases first.")
    if not holds_split_or_claim(conn, from_id):
        return None
    if holds_split_or_claim(conn, to_id):
        return ("Both transactions have a split or a reimbursement, and only one can be kept. Remove it from one "
                "of them first.")
    if second_record_refusal(conn, to_id):
        return ("The existing transaction has a split or a reimbursement. The new one cannot take it, because an "
                "Amazon order or a wallet payment counts its money. Remove one of the two first.")
    return None


def hand_over(conn: sqlite3.Connection, from_id: str, to_id: str) -> None:
    """Give `to_id` the split and claims of `from_id` in place of its own category or split. Does nothing where
    `from_id` has neither."""
    if not holds_split_or_claim(conn, from_id):
        return
    source = conn.execute(
        "SELECT amount, category_id, is_split, needs_review, amount_change_json FROM txn WHERE id = ?", (from_id,)
    ).fetchone()
    conn.execute("DELETE FROM txn_split WHERE txn_id = ?", (to_id,))
    conn.execute(
        """INSERT INTO txn_split (id, txn_id, category_id, amount, sort_order, label)
           SELECT lower(hex(randomblob(16))), ?, category_id, amount, sort_order, label
           FROM   txn_split WHERE txn_id = ? ORDER BY sort_order, rowid""",
        (to_id, from_id),
    )
    conn.execute(
        "UPDATE txn SET is_split = ?, category_id = ?, category_source = ?, category_overridden = 1 WHERE id = ?",
        (source["is_split"], source["category_id"], SPLIT_CATEGORY_SOURCE if source["is_split"] else "manual", to_id),
    )
    if source["needs_review"] and source["amount_change_json"]:
        conn.execute(
            "UPDATE txn SET needs_review = 1, amount_change_json = ? WHERE id = ?",
            (source["amount_change_json"], to_id),
        )
    move_transaction_claims(conn, from_id, to_id)
    fit_to_amount(conn, to_id, source["amount"])
    owe_recurring_rescan(conn, [to_id])


def hand_over_unasked(conn: sqlite3.Connection, from_id: str, to_id: str) -> bool:
    """Hand over where nobody chose which copy's work to keep. False, with nothing written, where that would
    replace a split, a claim or a category set by hand, where each is in a different purchase, or where `to_id` is
    not in the ledger."""
    target = conn.execute(
        "SELECT category_overridden, category_source FROM txn WHERE id = ? AND trashed_at IS NULL", (to_id,)
    ).fetchone()
    if not target or hand_over_refusal(conn, from_id, to_id):
        return False
    if target["category_overridden"] and (target["category_source"] or "manual") == "manual":
        return False
    hand_over(conn, from_id, to_id)
    return True


def give_back(conn: sqlite3.Connection, from_id: str, to_id: str) -> None:
    """Return the split, claims, documents and links to a copy restored because the one kept in its place is leaving.
    What the kept one holds is the later version, so it replaces the restored copy's own split."""
    if not has_reimbursement(conn, to_id) and not second_record_refusal(conn, to_id):
        hand_over(conn, from_id, to_id)
    move_documents(conn, from_id, to_id)
    move_links(conn, from_id, to_id)


def move_documents(conn: sqlite3.Connection, from_id: str, to_id: str) -> None:
    """Move the documents of one copy to the other. One that `to_id` already has is left, so a restored copy
    still has it and no file is left without a row."""
    conn.execute(
        """UPDATE document SET txn_id = ?1
           WHERE  txn_id = ?2 AND sha256 NOT IN (SELECT sha256 FROM document WHERE txn_id = ?1)""",
        (to_id, from_id),
    )


def move_links(conn: sqlite3.Connection, from_id: str, to_id: str) -> None:
    """Put one copy in the other's place in its purchase and its refund pairings."""
    move_payment(conn, from_id, to_id)
    move_pairings(conn, from_id, to_id)


def move_duplicates_belongings(conn: sqlite3.Connection, txn_ids: Iterable[str]) -> None:
    """Move the documents and the links of the confirmed duplicates among these rows to the copies kept in their
    place."""
    ids = list(dict.fromkeys(txn_ids))
    holders: list[str] = []
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start:start + _CHUNK]
        holders += [r["txn_id"] for r in conn.execute(
            f"""SELECT txn_id FROM document WHERE txn_id IN ({','.join('?' * len(chunk))})
                UNION
                SELECT m.txn_id FROM txn_link_member m JOIN txn_link l ON l.id = m.link_id
                WHERE  l.kind IN (?, ?) AND m.txn_id IN ({','.join('?' * len(chunk))})
                ORDER  BY 1""",
            (*chunk, PURCHASE_LINK_KIND, REFUND_LINK_KIND, *chunk),
        )]
    for from_id, to_id in kept_copies(conn, holders).items():
        if conn.execute("SELECT 1 FROM txn WHERE id = ? AND trashed_at IS NULL", (to_id,)).fetchone():
            move_documents(conn, from_id, to_id)
            move_links(conn, from_id, to_id)


def kept_copies(conn: sqlite3.Connection, txn_ids: list[str]) -> dict[str, str]:
    """For each row confirmed as a duplicate, the copy kept in its place, followed through a copy that was
    itself merged later. A chain that loops back (each copy trashed for the other) keeps nothing."""
    kept: dict[str, str] = {}
    for start in txn_ids:
        current, seen = start, {start}
        while True:
            row = conn.execute(
                "SELECT suspect_duplicate_of FROM txn WHERE id = ? AND trashed_at IS NOT NULL "
                "AND rejection_reason = 'duplicate_confirmed'", (current,),
            ).fetchone()
            if not row or not row["suspect_duplicate_of"]:
                break
            current = row["suspect_duplicate_of"]
            if current in seen:
                current = start
                break
            seen.add(current)
        if current != start:
            kept[start] = current
    return kept
