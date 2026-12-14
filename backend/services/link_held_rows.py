# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
The rows a link keeps out of the totals so that the same money counts once.

An Amazon order's card charge, a wallet funding leg, and the excluded side of a wallet funding pair each
record money another row already counts (or, for a wallet transfer, money that never left the
household). The owning feature moves the row into an excluded category when it links it. Two readers
need to know which rows those are, and they ask different questions:

- **`held_txn_ids_sql`: which rows must stay out of the totals.** A rule apply may not take one, because
  a rule's category un-excludes the row and counts the money twice. The judgement is the link plus the
  row's category being excluded *now*, not how it got there: a hand edit that files the row in an
  excluded category leaves it just as held, and a row the user has filed in a counted category is their
  decision, which the user makes by editing or unlinking it.
- **`is_second_record_sql`: whether a row is a second record of money another row counts.** Recurring
  detection leaves these out, since the counted row carries the series. A wallet transfer pair's legs are
  held but are not second records: the two opposite legs are the movement transfer pairing reads. A
  wallet leg is neither the counted purchase nor a duplicate of it, so it stays in the pool as well.

Each returns `(sql, params)`. `held_txn_ids_sql` is the list for a `t.id NOT IN (...)` clause; a rule
apply reads it once. `is_second_record_sql` is a test of one row, because detection reads only a window
of the ledger, and a list would be built from every link in its history.
"""

from __future__ import annotations

from backend.services.amazon_order_amount import LINK_KIND as AMAZON_ORDER_KIND
from backend.services.money_movement import LINK_KIND as WALLET_FUNDING_KIND

AMAZON_CHARGE_ROLE = "charge"
WALLET_LEG_ROLE = "leg"


def _wallet_pairs():
    # Imported here because wallet_pairs reaches recurring_detection, a caller of this module, through
    # txn_trash.
    from backend.services import wallet_pairs
    return wallet_pairs


def held_txn_ids_sql() -> tuple[str, tuple]:
    pairs = _wallet_pairs()
    sql = """
        SELECT m.txn_id
        FROM   txn_link l
        JOIN   txn_link_member m ON m.link_id = l.id
        JOIN   txn ht ON ht.id = m.txn_id
        JOIN   category hc ON hc.id = ht.category_id
        LEFT   JOIN category hpc ON hpc.id = hc.parent_id
        WHERE  ((l.kind = ? AND m.role = ?) OR (l.kind = ? AND m.role = ?) OR (l.kind = ? AND m.role IN (?, ?)))
          AND  COALESCE(hpc.exclude_from_totals, hc.exclude_from_totals, 0) <> 0
    """
    return sql, (AMAZON_ORDER_KIND, AMAZON_CHARGE_ROLE, WALLET_FUNDING_KIND, WALLET_LEG_ROLE,
                 pairs.LINK_KIND, pairs.WALLET_ROLE, pairs.COUNTERPART_ROLE)


def is_second_record_sql(alias: str) -> tuple[str, tuple]:
    """An `EXISTS (...)` test of whether the row `alias` is a second record, answered through the row's own
    link memberships (`idx_txn_link_member_txn`)."""
    # A wallet payment pair has its two rows in the same direction; the card or bank side is the second
    # record only when the pairing excluded it (`enrichment`), since a pair whose wallet row was already
    # money movement leaves the card row as the one that counts.
    pairs = _wallet_pairs()
    sql = f"""EXISTS (
        SELECT 1
        FROM   txn_link_member m
        JOIN   txn_link l ON l.id = m.link_id
        WHERE  m.txn_id = {alias}.id
          AND  (   (l.kind = ? AND m.role = ?)
                OR (    l.kind = ? AND m.role = ?
                    AND {alias}.category_source = 'enrichment'
                    AND EXISTS (
                        SELECT 1
                        FROM   txn_link_member pm
                        JOIN   txn pt ON pt.id = pm.txn_id
                        WHERE  pm.link_id = l.id AND pm.role = ?
                          AND  ({alias}.amount > 0) = (pt.amount > 0)))))"""
    return sql, (AMAZON_ORDER_KIND, AMAZON_CHARGE_ROLE, pairs.LINK_KIND, pairs.COUNTERPART_ROLE,
                 pairs.WALLET_ROLE)
