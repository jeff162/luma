# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The hooks a marketplace importer gives the shared import paths, so those paths reach every vendor
without importing any of them.

An import, a sync, a restore or an undo has marketplace work to do that the vendor's module owns: linking
orders to charges that just arrived, reversing the links a batch made before its rows are deleted, releasing
them when a transaction is trashed or deleted, and annotating the vendor's cards in the import history. The vendor modules import `core`, so `core` calling
them directly would be an import cycle. Instead each vendor registers a `MarketplaceVendor` when its module
loads, and the shared paths call the dispatchers below.

Registration cannot be missed: this module is part of the `import_export` package, whose `__init__` imports
every vendor module, so importing it from anywhere loads them all first. A new vendor is imported there and
registers at the bottom of its own module (`docs/building-a-connector.md` → *Adding a marketplace
importer*).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class MarketplaceVendor:
    source_kind: str
    """The `import_batch.source_kind` the vendor stamps on its batches (`'marketplace:<vendor>'`)."""
    link_new_charges: Callable[[sqlite3.Connection, list[str]], object]
    """`(conn, txn_ids)`: link the vendor's orders to charges among the rows named, inside the caller's
    transaction, once the ingest that brought them has committed (`services/ingest_followups.py`). Raises on
    failure, so the check stays owed."""
    reverse_batch_links: Callable[[sqlite3.Connection, str], object]
    """Undo the links a batch made, inside the caller's transaction and before its rows are deleted."""
    release_links: Callable[..., object]
    """`(conn, txn_ids, permanently=...)`: transactions have gone to the Trash, or are about to be deleted. Give
    the rows linked to them back what the link took, and with `permanently` drop the links that go with them."""
    restore_links: Callable[[sqlite3.Connection, list[str]], object]
    """`(conn, txn_ids)`: transactions have come back from the Trash. Link again what their trashing released."""
    annotate_history_card: Callable[[sqlite3.Connection, dict, dict], None]
    """`(conn, card, config_snapshot)`: add the vendor's fields to one of its batch cards in the history."""


_VENDORS: dict[str, MarketplaceVendor] = {}


def register(vendor: MarketplaceVendor) -> None:
    _VENDORS[vendor.source_kind] = vendor


def link_new_charges(conn: sqlite3.Connection, txn_ids: list[str]) -> None:
    """Give each vendor the rows an import, sync or restore committed, in one transaction, so one vendor's
    failure leaves the check owed for all of them."""
    if not txn_ids:
        return
    for vendor in _VENDORS.values():
        vendor.link_new_charges(conn, txn_ids)


def reverse_batch_links(conn: sqlite3.Connection, batch_id: str) -> None:
    for vendor in _VENDORS.values():
        vendor.reverse_batch_links(conn, batch_id)


def release_links(conn: sqlite3.Connection, txn_ids: list[str], *, permanently: bool) -> None:
    if txn_ids:
        for vendor in _VENDORS.values():
            vendor.release_links(conn, txn_ids, permanently=permanently)


def restore_links(conn: sqlite3.Connection, txn_ids: list[str]) -> None:
    if txn_ids:
        for vendor in _VENDORS.values():
            vendor.restore_links(conn, txn_ids)


def annotate_history_card(conn: sqlite3.Connection, card: dict, config_snapshot: dict) -> None:
    vendor = _VENDORS.get(card.get("source_kind"))
    if vendor is not None:
        vendor.annotate_history_card(conn, card, config_snapshot)
