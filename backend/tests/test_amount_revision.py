"""
A source revising the amount of a transaction that is split or claimed by a reimbursement.

The parts must still add up and a claim must still fit afterwards, whichever path brought the amount. A break in
either is silent: the category totals or the outstanding total are wrong and nothing says so.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from backend.routers import sync
from backend.services.amount_revision import revise_amount
from backend.services.reimbursements import (
    add_claims,
    complete,
    create_reimbursement,
    get_reimbursement,
    outstanding,
    reimbursements_for_txn,
    unclaimed_amounts,
)
from backend.services.txn_splits import get_split_parts, save_split
from backend.tests.test_reimbursements import ReimbursementTestCase

BACKEND = Path(__file__).resolve().parents[1]


class AmountRevisionCase(ReimbursementTestCase):
    def _split(self, conn, *parts, amount=None):
        txn_id = self._txn(conn, amount=amount or sum(p[1] for p in parts))
        save_split(conn, txn_id, [{"category_id": c, "amount": a, "label": None} for c, a in parts])
        return txn_id

    def _row(self, conn, txn_id):
        return dict(conn.execute("SELECT * FROM txn WHERE id = ?", (txn_id,)).fetchone())

    def _parts(self, conn, txn_id):
        return [(p["category_id"], p["amount"]) for p in get_split_parts(conn, txn_id)]

    def _change(self, conn, txn_id):
        return json.loads(self._row(conn, txn_id)["amount_change_json"] or "null")


class SplitTests(AmountRevisionCase):
    def test_an_increase_is_an_uncategorized_part_to_review(self):
        for sign in (1, -1):
            with self.subTest(sign=sign), self._db() as conn:
                txn = self._split(conn, (self.groceries, sign * 60.0), (self.entertainment, sign * 40.0))
                revise_amount(conn, txn, sign * 118.25)
                self.assertEqual(self._parts(conn, txn), [
                    (self.groceries, sign * 60.0), (self.entertainment, sign * 40.0), (None, sign * 18.25)])
                self.assertEqual(self._row(conn, txn)["needs_review"], 1)
                self.assertEqual(self._change(conn, txn), {"from": sign * 100.0, "outcome": "unallocated"})

    def test_an_uncategorized_part_takes_a_later_change_without_asking(self):
        with self._db() as conn:
            txn = self._split(conn, (self.groceries, 60.0), (self.entertainment, 40.0))
            revise_amount(conn, txn, 110.0)
            conn.execute("UPDATE txn SET needs_review = 0 WHERE id = ?", (txn,))
            for amount, left in ((115.0, 15.0), (103.0, 3.0)):
                revise_amount(conn, txn, amount)
                self.assertEqual(self._parts(conn, txn)[2:], [(None, left)])
            revise_amount(conn, txn, 100.0)
            self.assertEqual(self._parts(conn, txn), [(self.groceries, 60.0), (self.entertainment, 40.0)])
            self.assertEqual((self._row(conn, txn)["needs_review"], self._row(conn, txn)["is_split"]), (0, 1))

    def test_a_single_part_left_becomes_the_category(self):
        with self._db() as conn:
            txn = self._split(conn, (self.groceries, 60.0), (self.entertainment, 40.0))
            conn.execute("UPDATE txn_split SET category_id = NULL WHERE txn_id = ? AND amount = 40", (txn,))
            revise_amount(conn, txn, 60.0)
            row = self._row(conn, txn)
        self.assertEqual((row["is_split"], row["category_id"], row["category_source"]), (0, self.groceries, "manual"))

    def test_a_split_that_no_longer_fits_is_removed_and_remembered(self):
        for amount in (90.0, 0.0, -100.0):
            with self.subTest(amount=amount), self._db() as conn:
                txn = self._split(conn, (self.groceries, 60.0), (self.entertainment, 40.0))
                conn.execute("UPDATE txn SET category_id = ? WHERE id = ?", (self.groceries, txn))
                revise_amount(conn, txn, amount)
                row = self._row(conn, txn)
                self.assertEqual((row["is_split"], row["category_id"], row["category_source"],
                                  row["category_overridden"], row["needs_review"]), (0, None, None, 0, 1))
                self.assertEqual(self._parts(conn, txn), [])
                change = self._change(conn, txn)
                self.assertEqual((change["outcome"], change["from"]), ("split_removed", 100.0))
                self.assertEqual([(p["category"], p["amount"]) for p in change["parts"]],
                                 [("Groceries", 60.0), ("Movies & Events", 40.0)])


class ClaimTests(AmountRevisionCase):
    def _total_matches_the_group(self, conn):
        report = outstanding(conn)
        balance = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM (SELECT amount FROM txn WHERE is_split = 0 AND category_id = ?"
            " UNION ALL SELECT amount FROM txn_split WHERE category_id = ?)", (self.receivable, self.receivable),
        ).fetchone()["s"]
        self.assertAlmostEqual(report["total"], balance)
        return report

    def test_a_claim_on_the_whole_row_follows_the_amount(self):
        with self._db() as conn:
            txn = self._txn(conn, amount=250.0, category=self.receivable)
            record = create_reimbursement(conn, self._claims(txn))
            for amount in (240.0, 262.5):
                revise_amount(conn, txn, amount)
                self.assertEqual(get_reimbursement(conn, record["id"])["owed"], amount)
                self._total_matches_the_group(conn)
            self.assertEqual(self._row(conn, txn)["needs_review"], 0)

    def test_part_claims_stay_while_they_fit_and_are_released_when_they_do_not(self):
        with self._db() as conn:
            txn = self._txn(conn, amount=250.0, category=self.receivable)
            first = create_reimbursement(conn, self._claims(txn, amount=100.0), counterparty="Dana")
            create_reimbursement(conn, self._claims(txn, amount=120.0))
            revise_amount(conn, txn, 220.0)
            self.assertEqual(get_reimbursement(conn, first["id"])["owed"], 100.0)
            self.assertEqual(self._row(conn, txn)["needs_review"], 0)
            revise_amount(conn, txn, 200.0)
            self.assertEqual(reimbursements_for_txn(conn, txn), [])
            self.assertEqual(self._row(conn, txn)["category_id"], self.receivable)
            change = self._change(conn, txn)
            self.assertEqual(change["outcome"], "claims_released")
            self.assertIn({"counterparty": "Dana", "amount": 100.0}, change["claims"])
            self.assertEqual(unclaimed_amounts(conn, [txn])[txn], 200.0)
            self._total_matches_the_group(conn)

    def test_a_removed_split_takes_its_claim_off_the_record_which_says_so(self):
        with self._db() as conn:
            txn = self._split(conn, (self.groceries, 125.0), (self.receivable, 375.0))
            back = self._txn(conn, amount=-100.0, category=self.receivable)
            record = create_reimbursement(conn, self._claims(txn, back), counterparty="Dana")
            revise_amount(conn, txn, 490.0)
            kept = get_reimbursement(conn, record["id"])
            self.assertEqual([m["txn_id"] for m in kept["members"]], [back])
            self.assertEqual([(c["txn_id"], c["released"], c["reopened"]) for c in kept["amount_changes"]],
                             [(txn, 375.0, False)])
            self._total_matches_the_group(conn)
            save_split(conn, txn, [{"category_id": self.groceries, "amount": 115.0},
                                   {"category_id": self.receivable, "amount": 375.0}])
            self.assertEqual(add_claims(conn, record["id"], self._claims(txn))["amount_changes"], [])

    def test_an_increase_on_a_split_leaves_its_claims_alone(self):
        with self._db() as conn:
            txn = self._split(conn, (self.groceries, 125.0), (self.receivable, 375.0))
            record = create_reimbursement(conn, self._claims(txn))
            revise_amount(conn, txn, 520.0)
            self.assertEqual(get_reimbursement(conn, record["id"])["owed"], 375.0)
            self._total_matches_the_group(conn)

    def test_a_completed_record_reopens_and_keeps_what_it_settled(self):
        with self._db() as conn:
            expense = self._txn(conn, amount=250.0, category=self.receivable)
            back = self._txn(conn, amount=-225.0, category=self.receivable)
            record = create_reimbursement(conn, self._claims(expense, back))
            complete(conn, record["id"], category_id=self.entertainment)
            revise_amount(conn, back, -220.0)
            reopened = get_reimbursement(conn, record["id"])
            self.assertEqual((reopened["completed"], reopened["residual"]), (False, 5.0))
            self.assertTrue(reopened["amount_changes"][0]["reopened"])
            self.assertEqual(self._parts(conn, expense), [(self.receivable, 225.0), (self.entertainment, 25.0)])
            self.assertEqual(self._change(conn, back)["outcome"], "record_reopened")
            self._total_matches_the_group(conn)
            done = complete(conn, record["id"], category_id=self.entertainment)
            self.assertEqual((done["completed"], done["amount_changes"]), (True, []))
            self._total_matches_the_group(conn)

    def test_a_completed_record_reopens_when_its_settled_split_is_removed(self):
        with self._db() as conn:
            expense = self._txn(conn, amount=250.0, category=self.receivable)
            back = self._txn(conn, amount=-225.0, category=self.receivable)
            record = create_reimbursement(conn, self._claims(expense, back))
            complete(conn, record["id"], category_id=self.entertainment)
            revise_amount(conn, expense, 240.0)
            reopened = get_reimbursement(conn, record["id"])
            self.assertEqual((reopened["completed"], [m["txn_id"] for m in reopened["members"]]), (False, [back]))
            self._total_matches_the_group(conn)


class EveryAmountWriteTests(AmountRevisionCase):
    # The writes that refuse a split or claimed row before changing it.
    REFUSE_FIRST = {"routers/transactions.py": 1, "services/data_problems.py": 2}

    def test_no_other_code_writes_an_amount(self):
        found = {}
        for path in BACKEND.rglob("*.py"):
            name = path.relative_to(BACKEND).as_posix()
            if name.startswith(("tests/", "venv/")):
                continue
            text = re.sub(r'"\s*\n\s*f?"', "", path.read_text())
            count = sum(
                bool(re.search(r"\bamount\s*=", match))
                for match in re.findall(r"UPDATE\s+txn\s+SET\s(.*?)\sWHERE\s", text, re.S))
            if count:
                found[name] = count
        self.assertEqual(found, {**self.REFUSE_FIRST, "services/amount_revision.py": 1})

    def test_a_sync_that_revises_a_split_row_removes_the_split(self):
        with self._db() as conn:
            txn = self._split(conn, (self.groceries, 60.0), (self.entertainment, 40.0))
            sync._refresh_provider_fields(conn, txn, {
                "amount": 90.0, "date": "2026-02-14", "posted_date": "2026-02-15", "is_pending": False,
                "merchant_name": "Concert Tickets", "raw_name": "Concert Tickets"})
            row = self._row(conn, txn)
        self.assertEqual((row["amount"], row["is_split"], row["needs_review"]), (90.0, 0, 1))
