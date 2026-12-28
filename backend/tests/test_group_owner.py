"""
A transaction's owner is its account group's: the root's owner, read through the account rather than stored
on the row (`docs/data-model.md` -> *Owners*). A member's own owner lies dormant, so every reader of a row's
owner — the owner facet, the list feed, the rules — has to agree on the root's. All data here is fabricated.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from backend.db.database import SHARED_OWNER_ID, get_db, init_db, reset_current_db_path, set_current_db_path
from backend.routers.accounts import AccountAttachRequest, AccountUpdate, attach_account, detach_account, update_account
from backend.routers.transactions import _build_transaction_filter


class GroupOwnerTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        path = str(Path(self.tempdir.name) / "group-owner.db")
        init_db(path)
        self.token = set_current_db_path(path)
        self.addCleanup(reset_current_db_path, self.token)
        with get_db() as conn:
            conn.executemany("INSERT INTO owner (id, name) VALUES (?, ?)", [("sam", "Sam"), ("robin", "Robin")])
            conn.executemany(
                "INSERT INTO account (id, name, display_name, type, owner_id) VALUES (?, ?, ?, 'credit', ?)",
                [("joint", "Joint Card", "Joint Card", SHARED_OWNER_ID),
                 ("sams", "Rewards Card", "Rewards Card", "sam")])
            conn.execute("INSERT INTO category (id, name) VALUES ('household', 'Household')")
            conn.execute("INSERT INTO category (id, parent_id, name) VALUES ('supplies', 'household', 'Supplies')")
            conn.execute("INSERT INTO category_rule (id, category_id, keyword, owner_id) "
                         "VALUES ('r-shared', 'supplies', 'hardware', ?)", (SHARED_OWNER_ID,))
            # Different days and amounts, so the merge does not take one for the other's duplicate.
            conn.executemany(
                "INSERT INTO txn (id, account_id, amount, merchant_name, display_name, raw_name, date, is_pending) "
                "VALUES (?, ?, ?, 'Hardware Depot', 'Hardware Depot', 'HARDWARE DEPOT', ?, 0)",
                [("on-joint", "joint", 20.0, "2026-05-01"), ("on-sams", "sams", 35.0, "2026-06-12")])

    def _owned_by(self, owner_id: str) -> set[str]:
        clauses, params = _build_transaction_filter(owner_ids=owner_id)
        with get_db() as conn:
            return {r["id"] for r in conn.execute(f"SELECT t.id FROM txn t WHERE {' AND '.join(clauses)}", params)}

    def _category(self, txn_id: str):
        with get_db() as conn:
            return conn.execute("SELECT category_id FROM txn WHERE id = ?", (txn_id,)).fetchone()["category_id"]

    def test_a_member_s_rows_belong_to_the_group_s_owner_and_return_to_its_own_on_detach(self):
        attach_account("sams", AccountAttachRequest(parent_account_id="joint"))
        self.assertEqual(self._owned_by(SHARED_OWNER_ID), {"on-joint", "on-sams"})
        self.assertEqual(self._owned_by("sam"), set())
        detach_account("sams")
        self.assertEqual(self._owned_by("sam"), {"on-sams"})

    def test_joining_a_group_with_another_owner_re_applies_the_owner_scoped_rules(self):
        self.assertIsNone(self._category("on-sams"))
        attach_account("sams", AccountAttachRequest(parent_account_id="joint"))
        self.assertEqual(self._category("on-sams"), "supplies")

    def test_joining_or_leaving_a_group_pairs_a_wallet_by_the_text_that_then_applies(self):
        with get_db() as conn:
            conn.executemany(
                "INSERT INTO account (id, name, display_name, type, owner_id, wallet_match_text) VALUES (?,?,?,?,?,?)",
                [("wallet", "Paywell", "Paywell", "p2p", "sam", "Paywell"),
                 ("old-wallet", "Oldpay", "Oldpay", "p2p", "sam", "Oldpay"),
                 ("bank", "Everyday Checking", "Everyday Checking", "depository", "sam", None)])
            conn.executemany(
                "INSERT INTO txn (id, account_id, amount, merchant_name, raw_name, date) VALUES (?,?,33,?,?,'2026-03-01')",
                [("bought", "old-wallet", "Corner Shop", "Corner Shop"),
                 ("funding", "bank", "PAYWELL PAYMENT", "PAYWELL PAYMENT")])
            conn.executemany(
                "INSERT INTO txn (id, account_id, amount, merchant_name, raw_name, date) VALUES (?,?,58,?,?,'2026-04-01')",
                [("bought-2", "old-wallet", "Book Shop", "Book Shop"),
                 ("funding-2", "bank", "OLDPAY PAYMENT", "OLDPAY PAYMENT")])

        def paired():
            with get_db() as conn:
                return {r["txn_id"] for r in conn.execute(
                    "SELECT m.txn_id FROM txn_link_member m JOIN txn_link l ON l.id = m.link_id"
                    " WHERE l.kind = 'wallet_pair'")}

        attach_account("old-wallet", AccountAttachRequest(parent_account_id="wallet"))
        self.assertEqual(paired(), {"bought", "funding"})
        detach_account("old-wallet")
        self.assertEqual(paired(), {"bought", "funding", "bought-2", "funding-2"})

    def test_the_owner_is_set_on_the_group_s_top_account_only(self):
        attach_account("sams", AccountAttachRequest(parent_account_id="joint"))
        with self.assertRaises(HTTPException):
            update_account("sams", AccountUpdate(owner_id="robin"))
        update_account("joint", AccountUpdate(owner_id="robin"))
        self.assertEqual(self._owned_by("robin"), {"on-joint", "on-sams"})


if __name__ == "__main__":
    unittest.main()
