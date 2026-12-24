"""Regression coverage for owner deletion.

Deleting a personal owner must (a) unassign that owner's own accounts/transactions through the
ON DELETE SET NULL foreign keys, and (b) when the household collapses back to a single personal
owner, clear the now-meaningless "Shared" assignments. The collapse branch referenced a
`category.owner_id` column that the schema no longer defines and raised
`sqlite3.OperationalError: no such column: owner_id`, turning a routine delete into a 500. This
exercises that exact branch so the dead reference can't come back.
"""

from __future__ import annotations

import tempfile
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

from backend.db.database import (
    SHARED_OWNER_ID,
    get_db,
    init_db,
    reset_current_db_path,
    set_current_db_path,
)
from backend.routers.owners import delete_owner, owner_deletion_preview
from backend.routers.rules import RuleCreate, RuleUpdate, create_rule, delete_rule, update_rule


class DeleteOwnerTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "owners.db"
        init_db(str(self.db_path))

    def tearDown(self):
        self.tempdir.cleanup()

    @contextmanager
    def _use_db_path(self):
        token = set_current_db_path(str(self.db_path))
        try:
            yield
        finally:
            reset_current_db_path(token)

    def _insert_owner(self, name):
        owner_id = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.execute("INSERT INTO owner (id, name, color) VALUES (?, ?, '#6366f1')", (owner_id, name))
        return owner_id

    def _insert_account(self, owner_id):
        account_id = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.execute(
                """
                INSERT INTO account
                  (id, external_account_id, provider, name, display_name, type, subtype,
                   mask, owner_id, parent_account_id, trashed_at)
                VALUES (?, ?, 'fixture', 'Acct', 'Acct', 'credit', 'credit_card', NULL, ?, NULL, NULL)
                """,
                (account_id, f"plaid_{account_id}", owner_id),
            )
        return account_id

    def _account_owner(self, account_id):
        with self._use_db_path(), get_db() as conn:
            return conn.execute("SELECT owner_id FROM account WHERE id = ?", (account_id,)).fetchone()["owner_id"]

    def test_delete_owner_unassigns_accounts_and_collapses_shared(self):
        alice = self._insert_owner("Alice")
        bob = self._insert_owner("Bob")
        alice_account = self._insert_account(alice)
        shared_account = self._insert_account(SHARED_OWNER_ID)

        # Deleting Alice leaves a single personal owner (Bob), which triggers the "Shared" collapse —
        # the branch whose stale category.owner_id UPDATE 500-ed the delete.
        with self._use_db_path():
            result = delete_owner(alice)
        self.assertEqual(result, {"ok": True})

        # Alice's account is unassigned by the FK cascade; the shared account by the collapse branch.
        self.assertIsNone(self._account_owner(alice_account))
        self.assertIsNone(self._account_owner(shared_account))

        with self._use_db_path(), get_db() as conn:
            self.assertIsNone(conn.execute("SELECT id FROM owner WHERE id = ?", (alice,)).fetchone())
            self.assertIsNotNone(conn.execute("SELECT id FROM owner WHERE id = ?", (bob,)).fetchone())

    def _leaf(self, conn):
        conn.execute("INSERT INTO category (id, name) VALUES ('group', 'Household')")
        conn.execute("INSERT INTO category (id, name, parent_id) VALUES ('leaf', 'Repairs', 'group')")
        return "leaf"

    def _rule_ids(self):
        with self._use_db_path(), get_db() as conn:
            return {r["id"] for r in conn.execute("SELECT id FROM category_rule")}

    def test_deleting_an_owner_deletes_the_rules_limited_to_them(self):
        # Clearing the limit instead would widen each rule to everyone's transactions.
        alice, bob = self._insert_owner("Alice"), self._insert_owner("Bob")
        self._insert_owner("Carol")
        account = self._insert_account(alice)
        with self._use_db_path():
            with get_db() as conn:
                leaf = self._leaf(conn)
                before = {r["id"] for r in conn.execute("SELECT id FROM category_rule")}
            live = create_rule(RuleCreate(keyword="northgate", category_id=leaf, owner_id=alice, is_recurring=True))["id"]
            trashed = create_rule(RuleCreate(keyword="larkspur", category_id=leaf, owner_id=alice))["id"]
            delete_rule(trashed)
            bobs = create_rule(RuleCreate(keyword="northgate", category_id=leaf, owner_id=bob))["id"]
            everyones = create_rule(RuleCreate(keyword="harborline", category_id=leaf))["id"]
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO txn (id, account_id, amount, merchant_name, raw_name, date, category_id, category_source) "
                    "VALUES ('t', ?, 20, 'Northgate', 'NORTHGATE', '2026-05-01', ?, 'rule')", (account, leaf))
                conn.execute("INSERT INTO category_rule (id, category_id, keyword, owner_id) VALUES ('shared-rule', ?, 'joint', ?)",
                             (leaf, SHARED_OWNER_ID))
            preview = owner_deletion_preview(alice)
            delete_owner(alice)
            with get_db() as conn:
                series = conn.execute("SELECT COUNT(*) FROM recurring_series WHERE source = 'rule'").fetchone()[0]
                category = conn.execute("SELECT category_id FROM txn WHERE id = 't'").fetchone()["category_id"]
        self.assertEqual(preview, {"accounts": 1, "rules": 2, "trashed_rules": 1, "recurring_series": 1, "shared": None})
        # Two people remain, so Shared and the rule limited to it stay.
        self.assertEqual(self._rule_ids() - before, {bobs, everyones, "shared-rule"})
        self.assertNotIn(live, self._rule_ids())
        self.assertEqual((series, category), (0, leaf))

    def test_rules_limited_to_shared_go_when_one_owner_remains(self):
        alice = self._insert_owner("Alice")
        self._insert_owner("Bob")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute("INSERT INTO category_rule (id, category_id, keyword, owner_id) VALUES ('shared-rule', ?, 'joint', ?)",
                             (self._leaf(conn), SHARED_OWNER_ID))
            preview = owner_deletion_preview(alice)
            delete_owner(alice)
        self.assertEqual(preview["shared"]["rules"], 1)
        self.assertNotIn("shared-rule", self._rule_ids())

    def test_a_rule_cannot_be_newly_limited_to_shared(self):
        self._insert_owner("Alice")
        with self._use_db_path():
            with get_db() as conn:
                leaf = self._leaf(conn)
                conn.execute("INSERT INTO category_rule (id, category_id, keyword, owner_id) VALUES ('old', ?, 'joint', ?)",
                             (leaf, SHARED_OWNER_ID))
            with self.assertRaises(HTTPException):
                create_rule(RuleCreate(keyword="northgate", category_id=leaf, owner_id=SHARED_OWNER_ID))
            rule = create_rule(RuleCreate(keyword="northgate", category_id=leaf))["id"]
            with self.assertRaises(HTTPException):
                update_rule(rule, RuleUpdate(owner_id=SHARED_OWNER_ID))
            # One limited to Shared before this was refused can still be edited.
            edited = update_rule("old", RuleUpdate(owner_id=SHARED_OWNER_ID, clean_name="Joint"))
        self.assertEqual(edited["status"], "updated")


if __name__ == "__main__":
    unittest.main()
