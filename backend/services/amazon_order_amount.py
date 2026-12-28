# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
An Amazon order's amount once a charge has been added to it.

Part of an order can be paid with card rewards. The export's total leaves that part out, while the card
records it as a charge of its own, paid back by a credit of the same amount. Adding that charge to the
order makes the order's amount its imported amount plus every added charge, so the purchase reads at
what it cost. The added charge joins the link as an ordinary ``charge`` member and is listed in the
link's ``added_charge_ids``; the imported amount is kept as ``order_base_amount``.

The amount is stored on the order row, so it is re-derived here after any change to the link's charges:
adding or removing one, unlinking, undoing the import that brought a charge, or deleting a charge. Callers
reach it through `amazon_order_charges.refresh_order_from_charges`, which re-derives the order's copy of
the charges' text in the same step.

Adding or removing a charge by hand is refused on a split order. A change forced from outside (an undo, a
delete) is a source revising the amount, and `services/amount_revision.py` fits the split to it.
"""

from __future__ import annotations

import sqlite3

from backend.services import txn_links

LINK_KIND = "amazon_order"
ADDED_CHARGES_KEY = "added_charge_ids"
BASE_AMOUNT_KEY = "order_base_amount"


def added_charge_ids(meta: dict) -> list[str]:
    return [cid for cid in (meta or {}).get(ADDED_CHARGES_KEY) or [] if isinstance(cid, str)]


def refresh_order_amount(conn: sqlite3.Connection, link_id: str) -> None:
    """Set the order's amount to its imported amount plus the added charges still on the link, and drop
    the bookkeeping once none remain."""
    link = txn_links.get_link(conn, link_id)
    if not link or link.get("kind") != LINK_KIND:
        return
    meta = link.get("metadata") or {}
    if BASE_AMOUNT_KEY not in meta:
        return
    live = set(txn_links.member_txn_ids(conn, link_id, role="charge"))
    added = [cid for cid in added_charge_ids(meta) if cid in live]
    total = 0.0
    if added:
        placeholders = ",".join("?" * len(added))
        total = conn.execute(
            f"SELECT COALESCE(SUM(amount), 0) AS s FROM txn WHERE id IN ({placeholders})", added
        ).fetchone()["s"]
    from backend.services.amount_revision import revise_amount  # lazy: it reaches this module
    amount = round(float(meta[BASE_AMOUNT_KEY]) + float(total), 2)
    for order_id in txn_links.member_txn_ids(conn, link_id, role="order"):
        revise_amount(conn, order_id, amount)
    if added:
        meta[ADDED_CHARGES_KEY] = added
    else:
        meta.pop(ADDED_CHARGES_KEY, None)
        meta.pop(BASE_AMOUNT_KEY, None)
    txn_links.set_metadata(conn, link_id, meta)
