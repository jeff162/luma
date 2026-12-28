"""
v125 gives the two categories the app files into a key, so a rename or a move cannot lose them, and clears what
still names a deleted category. Run on a current database put back to the shape v124 left, which is also what a
restore of an older backup hands to the data step.
"""

from __future__ import annotations

import json
import unittest

from backend.db import migrations
from backend.db.database import get_db
from backend.tests._api_client import api_client


class HoldingCategoryMigrationTests(unittest.TestCase):
    def setUp(self):
        context = api_client()
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        with get_db() as conn:
            self.transfers = conn.execute("SELECT id FROM category WHERE system_key = 'transfers'").fetchone()["id"]
            conn.execute("INSERT INTO category (id, name, category_type) VALUES ('food', 'Food fixture', 'expense')")
            conn.execute("INSERT INTO account (id, provider, name, display_name, type) VALUES ('a', 'manual', 'Everyday', 'Everyday', 'credit')")

    def _category(self, conn, category_id, parent_id, name, active=1):
        conn.execute("INSERT INTO category (id, parent_id, name, category_type, is_active) VALUES (?, ?, ?, 'expense', ?)",
                     (category_id, parent_id, name, active))

    def _txn(self, conn, txn_id, category_id, source, split=0):
        conn.execute("INSERT INTO txn (id, account_id, date, amount, raw_name, category_id, category_source, is_split)"
                     " VALUES (?, 'a', '2026-03-10', 5, 'x', ?, ?, ?)", (txn_id, category_id, source, split))

    def _pair(self, conn, prior):
        conn.execute("INSERT INTO txn_link (id, kind, metadata_json, created_at) VALUES ('l', 'wallet_pair', ?, '2026-03-10')",
                     (json.dumps({"priors": {"charge": prior}}),))
        conn.execute("INSERT INTO txn_link_member (link_id, txn_id, role) VALUES ('l', 'charge', 'counterpart')")

    def _run(self, conn):
        migrations.run_post_restore_data_init(conn, 124)
        return {r["system_key"]: r["id"] for r in conn.execute("SELECT id, system_key FROM category WHERE system_key IS NOT NULL")}

    def test_the_categories_are_found_by_name_and_a_renamed_one_by_the_pairs_filed_in_it(self):
        with get_db() as conn:
            self._category(conn, "mm", self.transfers, "Own transfers")
            self._category(conn, "amz", self.transfers, "Amazon purchase")
            self._txn(conn, "charge", "mm", "enrichment")
            self._pair(conn, {"category_id": None})
            keys = self._run(conn)
        self.assertEqual((keys["money_movement"], keys["amazon_purchase"]), ("mm", "amz"))

    def test_a_deleted_one_that_still_holds_rows_is_active_again(self):
        with get_db() as conn:
            self._category(conn, "mm", self.transfers, "Money movement", active=0)
            self._category(conn, "amz", self.transfers, "Amazon purchase", active=0)
            self._txn(conn, "charge", "mm", "enrichment")
            self._run(conn)
            active = dict(conn.execute("SELECT id, is_active FROM category WHERE id IN ('mm', 'amz')").fetchall())
            row = conn.execute("SELECT category_id FROM txn").fetchone()["category_id"]
        self.assertEqual((active, row), ({"mm": 1, "amz": 0}, "mm"))

    def test_what_names_a_deleted_category_is_cleared(self):
        with get_db() as conn:
            self._category(conn, "gone", "food", "Gone fixture", active=0)
            self._category(conn, "kept", "food", "Kept fixture")
            self._txn(conn, "loose", "gone", "rule")
            self._txn(conn, "fine", "kept", "rule")
            self._txn(conn, "charge", None, None)
            self._pair(conn, {"category_id": "gone", "category_source": "manual", "category_overridden": 1})
            self._run(conn)
            rows = {r["id"]: (r["category_id"], r["category_source"]) for r in conn.execute("SELECT * FROM txn")}
            prior = json.loads(conn.execute("SELECT metadata_json FROM txn_link").fetchone()[0])["priors"]["charge"]
        self.assertEqual(rows, {"loose": (None, None), "fine": ("kept", "rule"), "charge": (None, None)})
        self.assertEqual(prior, {"category_id": None, "category_source": None, "category_overridden": 0})


if __name__ == "__main__":
    unittest.main()
