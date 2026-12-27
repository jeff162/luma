# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Every kind of transaction link, and what its feature does to the transactions in it.

A feature that moves a row into an excluded category, or copies a category onto it, has to give the row back
when the link ends: when an import is undone, and when a row of the link goes to the Trash or is deleted. It
also has to be known to the rule passes, which must leave a held row where it is. Each of those is a separate
piece of code, and one that does not know a kind gives a wrong total that nothing reports. So the kinds are
declared here, `txn_links.create_link` refuses one that is not, and `tests/test_link_kinds.py` runs each kind
that changes a row through all of them.
"""

from __future__ import annotations

from dataclasses import dataclass

# What happens to a changed row when the row it was linked to goes to the Trash or is deleted.
AT_ONCE = "at_once"      # it gets back what it held, in the same transaction
NEXT_PASS = "next_pass"  # it gets it back when the feature's pass next runs, which every ingest does
STAYS = "stays"          # it stays as it is, because what the feature said of it is still true


@dataclass(frozen=True)
class LinkKind:
    """`changes` are the roles whose category the feature writes. `held` are those among them that it keeps out
    of the totals. `when_partner_leaves` is one of the three values above, and None for a kind that changes
    nothing."""
    name: str
    roles: tuple[str, ...]
    changes: tuple[str, ...] = ()
    held: tuple[str, ...] = ()
    when_partner_leaves: str | None = None


LINK_KINDS = {kind.name: kind for kind in (
    LinkKind("amazon_order", ("order", "charge"), changes=("charge",), held=("charge",),
             when_partner_leaves=AT_ONCE),
    # A funding leg is money moved from the user's own bank, whatever became of the payment it covered.
    # Counted, it would read as income.
    LinkKind("wallet_funding", ("leg", "purchase", "refund"), changes=("leg",), held=("leg",),
             when_partner_leaves=STAYS),
    LinkKind("wallet_pair", ("wallet", "counterpart"), changes=("wallet", "counterpart"),
             held=("wallet", "counterpart"), when_partner_leaves=NEXT_PASS),
    LinkKind("wallet_pair_declined", ("wallet", "counterpart")),
    LinkKind("wallet_pair_reviewed", ("row",)),
    LinkKind("refund", ("payment", "refund"), changes=("refund",), when_partner_leaves=NEXT_PASS),
    LinkKind("purchase", ("payment",)),
    LinkKind("reimbursement", ("expense", "repayment")),
)}

HOLDING_KINDS = tuple(kind for kind in LINK_KINDS.values() if kind.held)
