"""
An Amazon order and its card charge count once between them, through the Trash, deletion and a new import.

Covers what `routers/import_export/amazon.py` releases and links again, which charges an import may link at
all, and the migration that repairs links left by an order that was trashed or deleted before this. All data is
fabricated.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.db.database import get_db, init_db, reset_current_db_path, set_current_db_path
from backend.db.migrations import _release_amazon_links_without_orders
from backend.routers.import_export.amazon import (
    LINK_KIND, _added_charge_hint, _txn_summary, add_order_charge, amazon_reconciliation, link_amazon_charges,
    link_orders_to_new_charges, manual_link_charge, run_amazon_import, unlink_order_charges,
)
from backend.services import txn_links
from backend.services.amazon_import import AmazonItem, AmazonOrder, PaymentLeg
from backend.services.import_batch_totals import delete_transactions
from backend.services.txn_splits import SplitValidationError, save_split
from backend.services.txn_trash import restore_txns, trash_txns

DAY = "2026-03-10"


def _order(number, amount=30.0, *, bare=False, items=False):
    leg = PaymentLeg(method="Card", last4="4321", date=None if bare else DAY, amount=None if bare else amount)
    legs = [leg, PaymentLeg(method="Rewards Points", last4=None, date=None, amount=None, is_non_cash=True)] if bare else [leg]
    return AmazonOrder(order_id=f"111-0000000-{number:07d}", order_date=DAY, total=amount, items_summary="Lamp;",
                       payment_legs=legs, has_order_detail=True, has_item_detail=items,
                       items=[AmazonItem(description="Lamp", price=amount, asin="B0AAA")] if items else [])


class AmazonLinkReleaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = str(Path(folder.name) / "amazon.db")
        init_db(path)
        self.addCleanup(reset_current_db_path, set_current_db_path(path))
        context = get_db()
        self.conn = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.conn.executemany(
            "INSERT INTO account (id, provider, name, display_name, type, mask) VALUES (?, 'fixture', ?, ?, ?, ?)",
            [("card", "Harborline Card", "Harborline Card", "credit", "4321"),
             ("amazon", "Amazon", "Amazon", "other", None)])
        self.conn.execute("INSERT INTO category (id, name) VALUES ('group', 'Household')")
        self.conn.executemany("INSERT INTO category (id, name, parent_id) VALUES (?, ?, 'group')",
                              [("before", "Before"), ("chosen", "Chosen")])

    def _charge(self, txn_id, amount=30.0, *, day=DAY, pending=0):
        self.conn.execute(
            """INSERT INTO txn (id, account_id, date, amount, raw_name, merchant_name, display_name, category_id,
                                category_source, is_pending)
               VALUES (?, 'card', ?, ?, 'AMAZON.COM', 'AMAZON.COM', 'AMAZON.COM', 'before', 'rule', ?)""",
            (txn_id, day, amount, pending))
        return txn_id

    def _import(self, *orders):
        return run_amazon_import(self.conn, list(orders), account_id="amazon", apply_categorization=False)

    def _link(self, order):
        return txn_links.find_link(self.conn, LINK_KIND, order.order_id)

    def _members(self, order, role):
        return [m["txn_id"] for m in self._link(order)["members"] if m["role"] == role]

    def _counted(self):
        """What the totals make of the ledger."""
        return round(self.conn.execute(
            """SELECT COALESCE(SUM(t.amount), 0) FROM txn t LEFT JOIN category c ON c.id = t.category_id
               LEFT JOIN category p ON p.id = c.parent_id
               WHERE  t.trashed_at IS NULL AND COALESCE(p.exclude_from_totals, c.exclude_from_totals, 0) = 0"""
        ).fetchone()[0], 2)

    def _split(self, txn_id):
        save_split(self.conn, txn_id, [{"category_id": "before", "amount": 10.0}, {"category_id": "chosen", "amount": 20.0}])

    # ---- an order leaving the ledger and coming back

    def test_the_money_counts_once_while_an_order_is_in_the_trash_and_after_its_restore(self):
        self._charge("c1")
        self._import(_order(1))
        order_id, = self._members(_order(1), "order")
        self.assertEqual(self._counted(), 30.0)
        trash_txns(self.conn, [order_id])
        self.assertEqual((self._counted(), self._members(_order(1), "charge")), (30.0, []))
        restore_txns(self.conn, [order_id])
        self.assertEqual((self._counted(), self._members(_order(1), "charge")), (30.0, ["c1"]))

    def test_an_order_in_the_trash_is_still_held_and_not_reported_as_missing_its_charge(self):
        self._charge("c1")
        batch = self._import(_order(1))["batch_id"]
        trash_txns(self.conn, self._members(_order(1), "order"))
        self.assertEqual(self._import(_order(1))["counts"]["already_applied"], 1)
        report = amazon_reconciliation(self.conn, batch)
        self.assertEqual([k for k, rows in report.items() if rows], [])
        with self.assertRaises(ValueError):
            manual_link_charge(self.conn, self._link(_order(1))["id"], "c1")

    def test_an_order_deleted_for_good_can_be_imported_again_with_its_items(self):
        self._charge("c1")
        # The second order never arrives, which keeps the items file's own card and what it holds.
        self._import(*(AmazonOrder(order_id=_order(n).order_id, order_date=DAY, has_item_detail=True,
                                   has_order_detail=False,
                                   items=[AmazonItem(description="Lamp", price=30.0, asin="B0AAA")]) for n in (1, 2)))
        self._import(_order(1))
        order_id, = self._members(_order(1), "order")
        trash_txns(self.conn, [order_id])
        delete_transactions(self.conn, "id = ?", (order_id,))
        self.assertIsNone(self._link(_order(1)))
        counts = self._import(_order(1))["counts"]
        self.assertEqual((counts["orders_imported"], counts["charges_matched"], counts["items_attached_from_parked"]), (1, 1, 1))
        self.assertEqual(self._counted(), 30.0)

    def test_a_split_order_with_an_added_charge_comes_back_as_it_was(self):
        self._charge("c1")
        self._import(_order(1))
        self._charge("rewards", 5.0)
        add_order_charge(self.conn, self._link(_order(1))["id"], "rewards")
        order_id, = self._members(_order(1), "order")
        save_split(self.conn, order_id, [{"category_id": "before", "amount": 15.0}, {"category_id": "chosen", "amount": 20.0}])
        trash_txns(self.conn, [order_id])
        restore_txns(self.conn, [order_id])
        row = self.conn.execute("SELECT amount, is_split FROM txn WHERE id = ?", (order_id,)).fetchone()
        self.assertEqual((row["amount"], row["is_split"]), (35.0, 1))
        self.assertEqual(set(self._members(_order(1), "charge")), {"c1", "rewards"})

    # ---- a charge leaving the ledger and coming back

    def test_an_order_takes_the_copy_kept_when_its_charge_is_trashed(self):
        self._charge("c1")
        self._import(_order(1))
        self._charge("c2")
        trash_txns(self.conn, ["c1"])
        self.assertEqual((self._members(_order(1), "charge"), self._counted()), (["c2"], 30.0))
        # The first copy has no place on the order any more, so it counts until it is dealt with.
        restore_txns(self.conn, ["c1"])
        self.assertEqual((self._members(_order(1), "charge"), self._counted()), (["c2"], 60.0))

    def test_one_of_several_shipment_charges_returns_to_its_order(self):
        self._import(_order(1))
        self._charge("a", 10.0)
        self._charge("b", 20.0)
        link_amazon_charges(self.conn, self._link(_order(1))["id"], ["a", "b"])
        trash_txns(self.conn, ["a"])
        self.assertEqual(self._members(_order(1), "charge"), ["b"])
        restore_txns(self.conn, ["a"])
        self.assertEqual((set(self._members(_order(1), "charge")), self._counted()), ({"a", "b"}, 30.0))

    def test_an_order_and_charge_trashed_together_are_linked_again_whichever_returns_first(self):
        for number, first in ((1, "order"), (2, "charge")):
            with self.subTest(first=first):
                self._charge(f"c{number}", 30.0 + number)
                order = _order(number, 30.0 + number)
                self._import(order)
                rows = {"order": self._members(order, "order")[0], "charge": f"c{number}"}
                trash_txns(self.conn, rows.values())
                restore_txns(self.conn, [rows.pop(first)])
                restore_txns(self.conn, rows.values())
                self.assertEqual(self._members(order, "charge"), [f"c{number}"])

    def test_a_charge_the_user_unlinked_is_not_linked_again_by_a_restore(self):
        self._charge("c1")
        self._import(_order(1))
        unlink_order_charges(self.conn, self._link(_order(1))["id"])
        order_id = self._members(_order(1), "order")
        trash_txns(self.conn, order_id)
        restore_txns(self.conn, order_id)
        self.assertEqual(self._members(_order(1), "charge"), [])

    # ---- which charges an import links

    def test_two_orders_and_one_charge_are_left_for_the_report(self):
        self._charge("c1")
        self.assertEqual(self._import(_order(1), _order(2))["counts"]["charges_matched"], 0)

    def test_a_pending_charge_waits_and_the_posted_one_is_linked(self):
        self._charge("pending", pending=1)
        self.assertEqual(self._import(_order(1))["counts"]["charges_matched"], 0)
        trash_txns(self.conn, ["pending"])
        self._charge("posted")
        link_orders_to_new_charges(self.conn, ["posted"])
        self.assertEqual(self._members(_order(1), "charge"), ["posted"])

    def test_a_split_charge_is_neither_linked_nor_offered(self):
        self._charge("c1")
        self._split("c1")
        batch = self._import(_order(1))
        self.assertEqual(batch["counts"]["charges_matched"], 0)
        self.assertEqual(amazon_reconciliation(self.conn, batch["batch_id"])["matched_review"], [])
        self.assertEqual(_added_charge_hint(self.conn, _txn_summary(self.conn, "c1"))["order_candidates"], [])
        with self.assertRaisesRegex(ValueError, "split"):
            manual_link_charge(self.conn, self._link(_order(1))["id"], "c1")

    def test_a_linked_charge_cannot_be_split_until_it_is_unlinked(self):
        self._charge("c1")
        self._import(_order(1))
        with self.assertRaisesRegex(SplitValidationError, "Split the order"):
            self._split("c1")
        self._split(self._members(_order(1), "order")[0])
        self.assertEqual(self._counted(), 30.0)
        unlink_order_charges(self.conn, self._link(_order(1))["id"])
        self._split("c1")

    def test_a_charge_two_orders_could_have_paid_with_shows_nothing_about_a_card_with_no_amount(self):
        self._charge("c1")
        self._import(_order(1, bare=True), _order(2))
        self.assertEqual(self._link(_order(1))["metadata"]["disposition"], "non_cash")
        # Counted: the cash order, and the charge until the report settles which order it is.
        self.assertEqual(self._members(_order(2), "charge"), ["c1"])
        self.assertEqual(self._counted(), 30.0)

    # ---- links left behind before trashing released them

    def test_the_migration_releases_a_trashed_order_and_drops_a_deleted_one(self):
        for number in (1, 2, 3):
            self._charge(f"c{number}", 30.0 + number)
            self._import(_order(number, 30.0 + number))
        gone, = self._members(_order(1), "order")
        trashed, = self._members(_order(2), "order")
        # As the rows were left before: written directly, so nothing was released.
        self.conn.execute("DELETE FROM txn WHERE id = ?", (gone,))
        self.conn.execute("UPDATE txn SET trashed_at = '2026-03-11T00:00:00.000Z' WHERE id = ?", (trashed,))
        self.assertEqual(self._counted(), 33.0)
        _release_amazon_links_without_orders(self.conn)
        self.assertEqual(self._counted(), 31.0 + 32.0 + 33.0)
        self.assertIsNone(self._link(_order(1)))
        self.assertEqual(self._members(_order(3, 33.0), "charge"), ["c3"])
        restore_txns(self.conn, [trashed])
        self.assertEqual(self._members(_order(2), "charge"), ["c2"])


if __name__ == "__main__":
    unittest.main()
