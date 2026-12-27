"""
Every link kind is known everywhere a changed row could be left wrong.

`services/link_kinds.py` declares the kinds. Each role whose category a feature writes needs a case below, which
makes that link the way the app does. The case is then run through undoing the import that brought the other
row, trashing that row, deleting it for good, and the list of rows a rule may not take. All data is fabricated.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from backend.db.database import get_db, init_db, reset_current_db_path, set_current_db_path
from backend.routers.import_export.amazon import run_amazon_import
from backend.routers.import_export.core import undo_batches
from backend.services import txn_links, wallet_pairs
from backend.services.amazon_import import AmazonOrder, PaymentLeg
from backend.services.import_batch_totals import delete_transactions
from backend.services.link_held_rows import held_txn_ids_sql
from backend.services.link_kinds import AT_ONCE, LINK_KINDS, NEXT_PASS, STAYS
from backend.services.money_movement import suppress_batch_funding_legs
from backend.services.refund_links import pair_stated_refunds
from backend.services.txn_trash import trash_txns
from backend.services.wallet_accounts import fill_wallet_match_text

DAY = "2026-03-10"


def _txn(conn, txn_id, account, amount, name, batch, *, category="before", fields=None):
    evidence = [{"header": h, "value": v, "role": "categorical"} for h, v in (fields or {}).items()]
    conn.execute(
        """INSERT INTO txn (id, account_id, date, amount, raw_name, merchant_name, display_name, category_id,
                            category_source, import_batch_id, import_evidence_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'rule', ?, ?)""",
        (txn_id, account, DAY, amount, name, name, name, category, batch,
         json.dumps({"extra_text_fields": evidence}) if evidence else None))


def _amazon_charge(conn):
    _txn(conn, "changed", "card", 30.0, "AMAZON.COM", "b-changed")
    order = AmazonOrder(order_id="111-0000000-0000001", order_date=DAY, total=30.0, items_summary="Lamp;",
                        payment_legs=[PaymentLeg(method="Card", last4="4321", date=DAY, amount=30.0)],
                        has_order_detail=True)
    batch = run_amazon_import(conn, [order], account_id="amazon", apply_categorization=False)["batch_id"]
    return conn.execute("SELECT id FROM txn WHERE import_batch_id = ?", (batch,)).fetchone()["id"]


def _funding_leg(conn):
    _txn(conn, "partner", "paypal", 30.0, "Lamp Shop", "b-partner")
    _txn(conn, "changed", "paypal", -30.0, None, "b-partner")
    suppress_batch_funding_legs(conn, "b-partner")
    conn.execute("UPDATE txn SET import_batch_id = 'b-changed' WHERE id = 'changed'")
    return "partner"


def _wallet_payment(conn):
    _txn(conn, "partner", "paypal", 30.0, "Lamp Shop", "b-partner")
    _txn(conn, "changed", "card", 30.0, "PAYPAL *LAMPSHOP", "b-changed")
    wallet_pairs.pair_wallet_rows(conn)
    return "partner"


def _wallet_transfer(conn):
    _txn(conn, "partner", "card", -30.0, "PAYPAL TRANSFER", "b-partner")
    _txn(conn, "changed", "paypal", 30.0, "Withdrawal", "b-changed", fields={"Type": "General Withdrawal"})
    wallet_pairs.pair_wallet_rows(conn)
    return "partner"


def _refund(conn):
    _txn(conn, "partner", "card", 30.0, "Lamp Shop", "b-partner", category="other", fields={"Transaction ID": "T-1"})
    _txn(conn, "changed", "card", -30.0, "Lamp Shop", "b-changed", fields={"Reference Txn ID": "T-1"})
    pair_stated_refunds(conn)
    return "partner"


# (kind, the role of the row the feature changes) -> what makes the link. The changed row is `changed`; the
# id of the row it is linked to is returned.
CASES = {
    ("amazon_order", "charge"): _amazon_charge,
    ("wallet_funding", "leg"): _funding_leg,
    ("wallet_pair", "counterpart"): _wallet_payment,
    ("wallet_pair", "wallet"): _wallet_transfer,
    ("refund", "refund"): _refund,
}


class LinkKindTests(unittest.TestCase):
    @contextmanager
    def _linked(self, kind, role):
        """A ledger holding one link of `kind`, as `(conn, partner id)`."""
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "links.db")
            init_db(path)
            token = set_current_db_path(path)
            try:
                with get_db() as conn:
                    conn.executemany(
                        "INSERT INTO account (id, provider, name, display_name, type, mask) VALUES (?, 'fixture', ?, ?, ?, ?)",
                        [("card", "Harborline Card", "Harborline Card", "credit", "4321"),
                         ("paypal", "PayPal", "PayPal", "paypal", None),
                         ("amazon", "Amazon", "Amazon", "other", None)])
                    fill_wallet_match_text(conn, ["paypal"])
                    conn.execute("INSERT INTO category (id, name) VALUES ('group', 'Household')")
                    conn.executemany("INSERT INTO category (id, name, parent_id) VALUES (?, ?, 'group')",
                                     [("before", "Before"), ("other", "Other"), ("chosen", "Chosen")])
                    conn.executemany("INSERT INTO import_batch (id, filename) VALUES (?, ?)",
                                     [("b-partner", "partner.csv"), ("b-changed", "changed.csv")])
                    partner = CASES[(kind, role)](conn)
                    members = {m["txn_id"]: m["role"] for link in txn_links.links_for_txn(conn, "changed")
                               for m in link["members"] if link["kind"] == kind}
                    self.assertEqual((members.get("changed"), partner in members), (role, True), "the case made no link")
                    self.assertNotEqual(self._category(conn), "before", "the case changed nothing")
                    yield conn, partner
            finally:
                reset_current_db_path(token)

    def _category(self, conn):
        return conn.execute("SELECT category_id FROM txn WHERE id = 'changed'").fetchone()["category_id"]

    def _pass(self, conn):
        pair_stated_refunds(conn)
        wallet_pairs.pair_wallet_rows(conn)

    def _leave(self, conn, partner, how):
        if how == "undo":
            batch = conn.execute("SELECT import_batch_id FROM txn WHERE id = ?", (partner,)).fetchone()[0]
            undo_batches(conn, [batch])
        elif how == "trash":
            trash_txns(conn, [partner])
        else:
            delete_transactions(conn, "id = ?", (partner,))

    def _each(self):
        for kind, role in CASES:
            for how in ("undo", "trash", "delete"):
                yield kind, role, how

    def test_every_changed_role_has_a_case(self):
        self.assertEqual(set(CASES), {(k.name, role) for k in LINK_KINDS.values() for role in k.changes})
        for kind in LINK_KINDS.values():
            self.assertLessEqual(set(kind.held), set(kind.changes))
            self.assertLessEqual(set(kind.changes), set(kind.roles))
            self.assertEqual(kind.when_partner_leaves is not None, bool(kind.changes), kind.name)

    def test_an_undeclared_kind_or_role_is_refused(self):
        with self._linked("refund", "refund") as (conn, partner):
            for kind, role in (("gift", "payment"), ("refund", "charge")):
                with self.assertRaises(ValueError):
                    txn_links.create_link(conn, kind, [(partner, role)])

    def test_the_changed_row_gets_back_what_it_held(self):
        for kind, role, how in self._each():
            with self.subTest(kind=kind, role=role, how=how), self._linked(kind, role) as (conn, partner):
                set_by_link = self._category(conn)
                self._leave(conn, partner, how)
                when = AT_ONCE if how == "undo" else LINK_KINDS[kind].when_partner_leaves
                if when == NEXT_PASS:
                    self._pass(conn)
                self.assertEqual(self._category(conn), set_by_link if when == STAYS else "before")

    def test_a_category_chosen_since_is_kept(self):
        for kind, role, how in self._each():
            with self.subTest(kind=kind, role=role, how=how), self._linked(kind, role) as (conn, partner):
                conn.execute("UPDATE txn SET category_id = 'chosen', category_source = 'manual', "
                             "category_overridden = 1 WHERE id = 'changed'")
                self._leave(conn, partner, how)
                self._pass(conn)
                self.assertEqual(self._category(conn), "chosen")

    def test_a_rule_may_not_take_a_held_row(self):
        for kind, role in CASES:
            with self.subTest(kind=kind, role=role), self._linked(kind, role) as (conn, _):
                sql, params = held_txn_ids_sql()
                held = {r["txn_id"] for r in conn.execute(sql, params)}
                self.assertEqual("changed" in held, role in LINK_KINDS[kind].held)


if __name__ == "__main__":
    unittest.main()
