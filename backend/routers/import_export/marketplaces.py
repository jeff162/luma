# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The hooks a marketplace importer gives the shared import paths, so those paths reach every vendor
without importing any of them.

An import, a sync, a restore or an undo has marketplace work to do that the vendor's module owns: linking
orders to charges that just arrived, reversing the links a batch made before its rows are deleted, and
annotating the vendor's cards in the import history. The vendor modules import `core`, so `core` calling
them directly would be an import cycle. Instead each vendor registers a `MarketplaceVendor` when its module
loads, and the shared paths call the dispatchers below.

Registration cannot be missed: this module is part of the `import_export` package, whose `__init__` imports
every vendor module, so importing it from anywhere loads them all first. A new vendor is imported there and
registers at the bottom of its own module (`docs/building-a-connector.md` → *Adding a marketplace
importer*).
"""

from __future__ import annotations

import sqlite3
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Callable, Optional


@dataclass(frozen=True)
class MarketplaceVendor:
    source_kind: str
    """The `import_batch.source_kind` the vendor stamps on its batches (`'marketplace:<vendor>'`)."""
    link_after_ingest: Callable[..., None]
    """`(connection, *, txn_ids, batch_id)`: link the vendor's orders to charges among the rows named, in
    the connection context manager given, after the ingest transaction. Logs a failure rather than raising,
    since the rows have already landed."""
    reverse_batch_links: Callable[[sqlite3.Connection, str], object]
    """Undo the links a batch made, inside the caller's transaction and before its rows are deleted."""
    annotate_history_card: Callable[[sqlite3.Connection, dict, dict], None]
    """`(conn, card, config_snapshot)`: add the vendor's fields to one of its batch cards in the history."""


_VENDORS: dict[str, MarketplaceVendor] = {}


def register(vendor: MarketplaceVendor) -> None:
    _VENDORS[vendor.source_kind] = vendor


def link_after_ingest(open_connection: Callable[[], AbstractContextManager], *, txn_ids=None,
                      batch_id: Optional[str] = None) -> None:
    """Give each vendor the rows an import, sync or restore just committed. Runs ahead of PayPal and wallet
    pairing, which would otherwise claim a charge an order should have. Each vendor gets a connection of its
    own from `open_connection`."""
    if not txn_ids and not batch_id:
        return
    for vendor in _VENDORS.values():
        vendor.link_after_ingest(open_connection(), txn_ids=txn_ids, batch_id=batch_id)


def reverse_batch_links(conn: sqlite3.Connection, batch_id: str) -> None:
    for vendor in _VENDORS.values():
        vendor.reverse_batch_links(conn, batch_id)


def annotate_history_card(conn: sqlite3.Connection, card: dict, config_snapshot: dict) -> None:
    vendor = _VENDORS.get(card.get("source_kind"))
    if vendor is not None:
        vendor.annotate_history_card(conn, card, config_snapshot)
