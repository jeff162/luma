"""
What names a category keeps naming one that exists and can hold transactions.

A category is named in more places than the ledger's own rows: by rules, by the category a link keeps so it can
put a row back, by the Amazon charge setting, by a data source's saved mapping, and by the two categories the
app itself files money movement into. Losing any of them fails quietly: a row lands somewhere the Categories
page does not show, or both records of one payment count. Driven through the API, since that is the contract.
"""

from __future__ import annotations

import json
import unittest

from backend.db.database import get_db
from backend.routers.import_export import amazon
from backend.routers.import_export.core import _insert_imported_transaction, _remove_imported_batch_categories
from backend.routers.rules import _restore_rule_snapshot, _rule_snapshot
from backend.routers.transactions import restore_categorization_rows, settle_rejected_suggestion_rows
from backend.services import txn_links, wallet_pairs
from backend.services.excluded_categories import AMAZON_PURCHASE_SYSTEM_KEY, MONEY_MOVEMENT_SYSTEM_KEY
from backend.services.money_movement import create_money_movement_rules
from backend.services.refund_links import pair_stated_refunds
from backend.services.txn_trash import trash_txns
from backend.tests._api_client import api_client


class CategoryReferenceTestCase(unittest.TestCase):
    def setUp(self):
        context = api_client()
        self.client, _path = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        with get_db() as conn:
            for category_id, parent_id in (("food", None), ("groceries", "food"), ("dining", "food"),
                                           ("fun", "food")):
                self._category(conn, category_id, parent_id)
            for account_id, kind, match in (("card", "credit", None), ("wallet", "paypal", "paypal"),
                                            ("shop", "amazon", None)):
                conn.execute(
                    """INSERT INTO account (id, provider, name, display_name, type, wallet_match_text)
                       VALUES (?, 'manual', ?, ?, ?, ?)""", (account_id, account_id, account_id, kind, match))

    def _category(self, conn, category_id, parent_id, active=1):
        conn.execute("INSERT INTO category (id, parent_id, name, category_type, is_active) VALUES (?, ?, ?, 'expense', ?)",
                     (category_id, parent_id, f"{category_id} fixture", active))

    def _txn(self, conn, txn_id, account_id, amount, name, category_id=None, source=None, fields=None):
        evidence = {"extra_text_fields": [{"header": h, "value": v} for h, v in (fields or {}).items()]}
        conn.execute(
            """INSERT INTO txn (id, account_id, date, amount, raw_name, merchant_name, display_name, category_id,
                                category_source, import_evidence_json)
               VALUES (?, ?, '2026-03-10', ?, ?, ?, ?, ?, ?, ?)""",
            (txn_id, account_id, amount, name, name, name, category_id, source, json.dumps(evidence)))

    def _row(self, txn_id):
        with get_db() as conn:
            return dict(conn.execute(
                """SELECT t.category_id, t.category_source, t.is_split,
                          COALESCE(p.exclude_from_totals, c.exclude_from_totals, 0) AS excluded
                   FROM   txn t LEFT JOIN category c ON c.id = t.category_id LEFT JOIN category p ON p.id = c.parent_id
                   WHERE  t.id = ?""", (txn_id,)).fetchone())

    def _delete(self, category_id, replacement=None):
        return self.client.request("DELETE", f"/api/categories/{category_id}",
                                   json={"replacement_category_id": replacement})

    def _leaf(self, key):
        with get_db() as conn:
            return conn.execute("SELECT id FROM category WHERE system_key = ?", (key,)).fetchone()["id"]

    def _wallet_pair(self):
        """A payment from the wallet and the card charge that funded it: the charge is excluded."""
        with get_db() as conn:
            self._txn(conn, "payment", "wallet", 30, "Lamp Shop", "groceries", "rule")
            self._txn(conn, "charge", "card", 30, "PAYPAL *LAMPSHOP", "dining", "rule")
            self.assertEqual(wallet_pairs.pair_wallet_rows(conn)["paired"], 1)

    def _amazon_order(self):
        """An order and the card charge that paid it: the charge is excluded."""
        with get_db() as conn:
            self._txn(conn, "order", "shop", 30, "Desk lamp", "groceries", "rule")
            self._txn(conn, "charge", "card", 30, "AMZN MKTP", "dining", "rule")
            link_id = txn_links.create_link(conn, amazon.LINK_KIND, [("order", "order")], external_ref="111-1")
        answer = self.client.post("/api/import-export/amazon/link-charge",
                                  json={"link_id": link_id, "charge_txn_id": "charge"})
        self.assertEqual(answer.status_code, 200)

    def _release(self, counted_id):
        with get_db() as conn:
            trash_txns(conn, [counted_id])
            wallet_pairs.pair_wallet_rows(conn)


class HoldingCategoryTests(CategoryReferenceTestCase):
    """The two categories the app files into: deleting or un-excluding one would count money twice."""

    def test_neither_can_be_deleted_nor_can_a_group_holding_one(self):
        self._wallet_pair()
        with get_db() as conn:
            amazon.find_or_create_funding_category(conn)
            conn.execute("INSERT INTO category (id, name, category_type, exclude_from_totals) VALUES ('aside', 'Aside', 'expense', 1)")
        for key in (MONEY_MOVEMENT_SYSTEM_KEY, AMAZON_PURCHASE_SYSTEM_KEY):
            leaf_id = self._leaf(key)
            self.assertEqual(self._delete(leaf_id, "groceries").status_code, 400)
            self.assertEqual(self.client.get(f"/api/categories/{leaf_id}/delete-preview").status_code, 400)
            self.assertEqual(self.client.patch(f"/api/categories/{leaf_id}", json={"parent_id": "aside"}).status_code, 200)
        self.assertEqual(self._delete("aside").status_code, 400)
        self.assertEqual(self._row("charge")["excluded"], 1)

    def test_neither_can_move_to_a_group_that_counts_or_to_reimbursable(self):
        self._wallet_pair()
        leaf_id = self._leaf(MONEY_MOVEMENT_SYSTEM_KEY)
        for group_id in ("food", self._leaf("reimbursable")):
            self.assertEqual(self.client.patch(f"/api/categories/{leaf_id}", json={"parent_id": group_id}).status_code, 400)

    def test_a_renamed_and_moved_category_still_gives_its_rows_back_and_takes_new_ones(self):
        self._wallet_pair()
        leaf_id = self._leaf(MONEY_MOVEMENT_SYSTEM_KEY)
        with get_db() as conn:
            conn.execute("INSERT INTO category (id, name, category_type, exclude_from_totals) VALUES ('aside', 'Aside', 'expense', 1)")
        self.assertEqual(self.client.patch(f"/api/categories/{leaf_id}",
                                           json={"name": "Own transfers", "parent_id": "aside"}).status_code, 200)
        self._release("payment")
        self.assertEqual(self._row("charge")["category_id"], "dining")
        with get_db() as conn:
            create_money_movement_rules(conn, ["General Hold"])
            self.assertEqual(conn.execute("SELECT category_id FROM category_rule").fetchone()["category_id"], leaf_id)

    def test_a_chosen_amazon_category_needs_an_excluded_replacement_while_it_holds_charges(self):
        with get_db() as conn:
            transfers = conn.execute("SELECT id FROM category WHERE system_key = 'transfers'").fetchone()["id"]
            self._category(conn, "chosen", transfers)
            self._category(conn, "other", transfers)
        self.assertEqual(self.client.put("/api/import-export/amazon/funding-category",
                                         json={"category_id": "chosen"}).status_code, 200)
        self._amazon_order()
        self.assertEqual(self._row("charge")["category_id"], "chosen")
        self.assertEqual(self._delete("chosen").status_code, 400)
        self.assertEqual(self._delete("chosen", "groceries").status_code, 400)
        self.assertEqual(self._delete("chosen", "other").status_code, 200)
        self.assertEqual(self._row("charge"), {"category_id": "other", "category_source": "enrichment",
                                               "is_split": 0, "excluded": 1})
        with get_db() as conn:
            self.assertEqual(amazon.find_or_create_funding_category(conn), "other")
        self._release("order")
        self.assertEqual(self._row("charge")["category_id"], "dining")

    def test_deleting_the_chosen_amazon_category_returns_to_the_default(self):
        self.client.put("/api/import-export/amazon/funding-category", json={"category_id": "fun"})
        self.assertEqual(self._delete("fun").status_code, 200)
        self.assertTrue(self.client.get("/api/import-export/amazon/funding-category").json()["is_default"])


class SavedCategoryTests(CategoryReferenceTestCase):
    """The category a link keeps for a row follows a delete, as the row's own would have."""

    def test_a_released_row_goes_to_the_replacement_or_is_uncategorized(self):
        for link, counted in ((self._wallet_pair, "payment"), (self._amazon_order, "order")):
            for replacement in ("groceries", None):
                with self.subTest(counted=counted, replacement=replacement):
                    link()
                    self.assertEqual(self._delete("dining", replacement).status_code, 200)
                    self._release(counted)
                    row = self._row("charge")
                    self.assertEqual(row["category_id"], replacement)
                    self.assertEqual(row["category_source"], "rule" if replacement else None)
                    with get_db() as conn:
                        conn.execute("DELETE FROM txn")
                        conn.execute("DELETE FROM txn_link")
                        conn.execute("UPDATE category SET is_active = 1 WHERE id = 'dining'")

    def test_an_undo_does_not_return_a_row_to_a_deleted_category(self):
        with get_db() as conn:
            self._txn(conn, "row", "card", 5, "Cafe", "dining", "import")
            prior = settle_rejected_suggestion_rows(conn, ["row"], "clear")
        self._delete("dining", "groceries")
        with get_db() as conn:
            restore_categorization_rows(conn, prior)
        self.assertEqual((self._row("row")["category_id"], self._row("row")["category_source"]), (None, None))

    def test_a_refused_row_brought_in_later_is_not_filed_in_a_deleted_category(self):
        self._delete("dining")
        with get_db() as conn:
            conn.execute("INSERT INTO import_batch (id, filename, status) VALUES ('b', 'b.csv', 'completed')")
            txn_id = _insert_imported_transaction(conn, "b", {
                "account_id": "card", "amount": 5, "date": "2026-03-10", "raw_name": "Cafe",
                "category_id": "dining", "category_source": "import"}, flag_for_review=False)
        self.assertEqual((self._row(txn_id)["category_id"], self._row(txn_id)["category_source"]), (None, None))

    def test_an_undone_rule_change_does_not_bring_back_a_deleted_category(self):
        for replacement in ("groceries", None):
            with self.subTest(replacement=replacement):
                rule_id = self.client.post("/api/rules", json={"keyword": f"kw {replacement}", "category_id": "dining"}).json()["id"]
                with get_db() as conn:
                    before = _rule_snapshot(conn, rule_id)
                self._delete("dining", replacement)
                with get_db() as conn:
                    _restore_rule_snapshot(conn, before)
                    row = conn.execute("SELECT category_id FROM category_rule WHERE id = ?", (rule_id,)).fetchone()
                    conn.execute("UPDATE category SET is_active = 1 WHERE id = 'dining'")
                self.assertEqual(row and row["category_id"], replacement)

    def test_a_refund_keeps_following_its_payment(self):
        for replacement in ("dining", None):
            with self.subTest(replacement=replacement):
                with get_db() as conn:
                    self._txn(conn, "payment", "card", 30, "Lamp Shop", "groceries", "rule", {"Transaction ID": "T-1"})
                    self._txn(conn, "refund", "card", -30, "Lamp Shop", None, None, {"Ref ID": "T-1"})
                    self.assertEqual(pair_stated_refunds(conn)["paired"], 1)
                self.assertEqual(self._delete("groceries", replacement).status_code, 200)
                self.assertEqual((self._row("refund")["category_id"], self._row("refund")["category_source"]),
                                 (replacement, "refund"))
                self.client.patch("/api/transactions/payment/category", json={"category_id": "fun"})
                self.assertEqual(self._row("refund")["category_id"], "fun")
                with get_db() as conn:
                    conn.execute("DELETE FROM txn")
                    conn.execute("DELETE FROM txn_link")
                    conn.execute("UPDATE category SET is_active = 1 WHERE id = 'groceries'")

    def test_undoing_an_import_keeps_a_category_a_data_source_maps_to(self):
        with get_db() as conn:
            unassigned = conn.execute("SELECT id FROM category WHERE system_key = 'unassigned'").fetchone()["id"]
            conn.execute("INSERT INTO import_batch (id, filename, status) VALUES ('b', 'b.csv', 'completed')")
            for category_id in ("mapped", "unused"):
                self._category(conn, category_id, unassigned)
            conn.execute("UPDATE category SET import_pending = 1, import_source_batch_id = 'b' WHERE parent_id = ?", (unassigned,))
            conn.execute("INSERT INTO csv_import_profile (id, name, column_map) VALUES ('p', 'Source', ?)",
                         (json.dumps({"category_assignments": {"Label": "mapped"}}),))
            _remove_imported_batch_categories(conn, "b")
            left = {r["id"] for r in conn.execute("SELECT id FROM category WHERE parent_id = ?", (unassigned,))}
        self.assertEqual(left, {"mapped"})


class AssignableCategoryTests(CategoryReferenceTestCase):
    """Every way to file into a category refuses a deleted one and a group alike."""

    def test_every_entry_point_refuses_a_deleted_category_and_a_group(self):
        with get_db() as conn:
            self._category(conn, "gone", "food", active=0)
            self._txn(conn, "row", "card", 5, "Cafe", "dining", "import")
        rule_id = self.client.post("/api/rules", json={"keyword": "kept", "category_id": "dining"}).json()["id"]
        for category_id in ("gone", "food"):
            body = {"category_id": category_id}
            answers = {
                "rule create": self.client.post("/api/rules", json={"keyword": f"kw {category_id}", **body}),
                "rule edit": self.client.patch(f"/api/rules/{rule_id}", json=body),
                "category edit": self.client.patch("/api/transactions/row/category", json=body),
                "imported category": self.client.patch("/api/transactions/row/imported-category", json=body),
                "bulk edit": self.client.post("/api/transactions/bulk", json={
                    "selection": {"mode": "ids", "ids": ["row"]}, "actions": [{"type": "set_category", **body}]}),
                "Amazon setting": self.client.put("/api/import-export/amazon/funding-category", json=body),
            }
            self.assertEqual({name: a.status_code for name, a in answers.items()}, dict.fromkeys(answers, 400))
        self.assertEqual(self._row("row")["category_id"], "dining")

    def test_a_starter_rule_is_not_made_for_a_deleted_category(self):
        self.client.post("/api/categories/generate-starter", json={"include_leaves": True})
        with get_db() as conn:
            leaf_id = conn.execute("SELECT id FROM category WHERE name = 'Dining Out' AND parent_id IS NOT NULL").fetchone()["id"]
        self._delete(leaf_id)
        answer = self.client.post("/api/categories/generate-starter", json={"rule_keywords": ["chipotle"]}).json()
        self.assertEqual(answer["rules_added"], 0)


class HeldRowTests(CategoryReferenceTestCase):
    """A rule-suggestion decision leaves alone the rows a split, a refund or a link owns."""

    def test_neither_clearing_nor_repointing_takes_an_owned_row(self):
        self._wallet_pair()
        with get_db() as conn:
            for source in ("refund", "split", "import"):
                self._txn(conn, source, "card", 5, source, "dining", source)
            ids = ["charge", "refund", "split", "import"]
            for mode, category_id in (("keep", "fun"), ("clear", None)):
                changed = settle_rejected_suggestion_rows(conn, ids, mode, category_id)
                self.assertEqual([row["id"] for row in changed], ["import"] if mode == "keep" else [])
        self.assertEqual(self._row("charge")["excluded"], 1)

    def test_the_file_category_of_a_split_or_held_row_cannot_be_set(self):
        self._wallet_pair()
        with get_db() as conn:
            self._txn(conn, "row", "card", 50, "Market", "groceries", "import")
        self.client.put("/api/transactions/row/split", json={"parts": [
            {"category_id": "groceries", "amount": 20}, {"category_id": "dining", "amount": 30}]})
        for txn_id in ("row", "charge"):
            before = self._row(txn_id)
            answer = self.client.patch(f"/api/transactions/{txn_id}/imported-category", json={"category_id": "fun"})
            self.assertEqual(answer.status_code, 400)
            self.assertEqual(self._row(txn_id), before)


if __name__ == "__main__":
    unittest.main()
