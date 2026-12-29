"""
What moves when one copy of a transaction leaves the ledger as a duplicate of another.

A split, a claim or a document left on the copy that went is lost without a word: nothing shows a removed copy's
work, and the outstanding total misses the claim. A claim on both copies would count the debt twice.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from backend.routers.import_export.amazon import merge_unaccounted_charges
from backend.routers.import_export.core import restore_confirmed_duplicates_of, undo_batches
from backend.services.connection_dedupe import _confirm_duplicate
from backend.services.duplicate_detection import (
    promote_in_group_suspects_to_confirmed,
    reinstate_displaced_posted,
    resolve_suspect,
    restore_rejected_duplicate,
)
from backend.services.purchase_links import create_purchase, purchase_for_txn
from backend.services.refund_links import pair_stated_refunds, refund_map_for
from backend.services.reimbursements import (
    claimed_amounts,
    complete,
    create_reimbursement,
    get_reimbursement,
    outstanding,
    reopen,
)
from backend.services.txn_links import create_link, links_for_txn
from backend.services.txn_splits import get_split_parts, save_split
from backend.tests.test_reimbursements import ReimbursementTestCase

BACKEND = Path(__file__).resolve().parents[1]


class HandoverCase(ReimbursementTestCase):
    def _pair(self, conn, *, new_amount=500.0):
        """An existing row, and a new one flagged as its copy."""
        old, new = self._txn(conn, amount=500.0), self._txn(conn, amount=new_amount, category=self.groceries)
        conn.execute(
            "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
            (old, new))
        return old, new

    def _divide(self, conn, txn_id):
        save_split(conn, txn_id, [
            {"category_id": self.entertainment, "amount": 125.0, "label": "Mine"},
            {"category_id": self.receivable, "amount": 375.0, "label": "Theirs"}])

    def _document(self, conn, txn_id, document_id, sha="aa"):
        conn.execute(
            "INSERT INTO document (id, txn_id, filename, mime_type, byte_size, sha256, created_at) "
            "VALUES (?, ?, 'receipt.pdf', 'application/pdf', 10, ?, '2026-02-15')", (document_id, txn_id, sha))

    def _documents(self, conn, txn_id):
        return {r["id"] for r in conn.execute("SELECT id FROM document WHERE txn_id = ?", (txn_id,))}

    def _parts(self, conn, txn_id):
        return [(p["category_id"], p["amount"], p["label"]) for p in get_split_parts(conn, txn_id)]

    def _row(self, conn, txn_id):
        return dict(conn.execute("SELECT * FROM txn WHERE id = ?", (txn_id,)).fetchone())

    @property
    def _both(self):
        return [(self.entertainment, 125.0, "Mine"), (self.receivable, 375.0, "Theirs")]


class ReplaceTests(HandoverCase):
    def test_the_split_and_claim_go_to_the_new_row(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            self._divide(conn, old)
            link = create_reimbursement(conn, self._claims(old))["id"]
            before = outstanding(conn)["total"]
            self.assertTrue(resolve_suspect(conn, new, action="replace")["resolved"])
            row = self._row(conn, new)
            self.assertEqual(self._parts(conn, new), self._both)
            self.assertEqual((row["is_split"], row["category_source"], row["category_overridden"]), (1, "split", 1))
            self.assertEqual([m["txn_id"] for m in get_reimbursement(conn, link)["members"]], [new])
            self.assertEqual(claimed_amounts(conn, [old, new]), {old: 0.0, new: 375.0})
            self.assertEqual(outstanding(conn)["total"], before)

    def test_a_claim_on_the_whole_row_takes_its_category_whatever_file_is_trusted(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            conn.execute("INSERT INTO import_batch (id, filename, status, use_imported_categories) "
                         "VALUES ('b', 'new.csv', 'completed', 1)")
            conn.execute("UPDATE txn SET import_batch_id = 'b' WHERE id = ?", (new,))
            conn.execute("UPDATE txn SET category_id = ? WHERE id = ?", (self.receivable, old))
            create_reimbursement(conn, self._claims(old))
            resolve_suspect(conn, new, action="replace")
            row = self._row(conn, new)
            self.assertEqual((row["category_id"], row["category_source"]), (self.receivable, "manual"))
            self.assertEqual(claimed_amounts(conn, [new])[new], 500.0)

    def test_a_completed_record_can_still_be_reopened(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            self._divide(conn, old)
            link = create_reimbursement(conn, self._claims(old))["id"]
            complete(conn, link, category_id=self.entertainment)
            resolve_suspect(conn, new, action="replace")
            reopen(conn, link)
            self.assertEqual(self._parts(conn, new), self._both)
            self.assertEqual(claimed_amounts(conn, [new])[new], 375.0)

    def test_a_split_made_on_another_amount_is_fitted(self):
        with self._db() as conn:
            old, new = self._pair(conn, new_amount=520.0)
            self._divide(conn, old)
            resolve_suspect(conn, new, action="replace")
            self.assertEqual(self._parts(conn, new), [*self._both, (None, 20.0, None)])
            self.assertEqual(self._row(conn, new)["needs_review"], 1)

    def test_two_splits_are_refused_with_nothing_changed(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            self._divide(conn, old)
            self._divide(conn, new)
            result = resolve_suspect(conn, new, action="replace")
            self.assertEqual((result["resolved"], result["reason"]), (False, "cannot_hand_over"))
            self.assertIn("Both", result["detail"])
            self.assertIsNone(self._row(conn, old)["trashed_at"])

    def test_a_charge_an_order_counts_does_not_take_a_split(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            self._divide(conn, old)
            order = self._txn(conn, amount=500.0)
            create_link(conn, "amazon_order", [(order, "order"), (new, "charge")])
            self.assertFalse(resolve_suspect(conn, new, action="replace")["resolved"])
            self.assertEqual(self._parts(conn, new), [])

    def test_an_amazon_merge_does_not_trash_a_split(self):
        with self._db() as conn:
            kept, split = self._txn(conn, amount=500.0, name="AMAZON MKTPLACE 112-99887"), self._txn(conn, amount=500.0)
            self._divide(conn, split)
            with self.assertRaisesRegex(ValueError, "split"):
                merge_unaccounted_charges(conn, [kept, split])
            self.assertIsNone(self._row(conn, split)["trashed_at"])

    def test_a_split_of_the_new_rows_own_is_kept(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            conn.execute("UPDATE txn SET category_id = ?, category_overridden = 1, category_source = 'manual' "
                         "WHERE id = ?", (self.groceries, old))
            self._divide(conn, new)
            resolve_suspect(conn, new, action="replace")
            self.assertEqual(self._parts(conn, new), self._both)
            self.assertEqual(self._row(conn, new)["category_source"], "split")

    def test_undoing_brings_the_old_row_back_split_and_the_claim_counts_once(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            self._divide(conn, old)
            create_reimbursement(conn, self._claims(old))
            resolve_suspect(conn, new, action="replace")
            restore_rejected_duplicate(conn, old)
            self.assertEqual((self._parts(conn, old), self._parts(conn, new)), (self._both, self._both))
            self.assertEqual(claimed_amounts(conn, [old, new]), {old: 0.0, new: 375.0})


class UnaskedTests(HandoverCase):
    def test_a_discarded_or_merged_row_gives_the_kept_one_its_split_and_claim(self):
        for confirm in (
            lambda conn, new: resolve_suspect(conn, new, action="reject"),
            lambda conn, new: promote_in_group_suspects_to_confirmed(conn, [self.account]),
        ):
            with self._db() as conn:
                old, new = self._pair(conn)
                self._divide(conn, new)
                create_reimbursement(conn, self._claims(new))
                conn.execute("UPDATE txn SET date = '2026-05-01' WHERE id NOT IN (?, ?)", (old, new))
                confirm(conn, new)
                self.assertIsNotNone(self._row(conn, new)["trashed_at"])
                self.assertEqual(self._parts(conn, old), self._both)
                self.assertEqual(claimed_amounts(conn, [old, new]), {old: 375.0, new: 0.0})

    def test_a_merge_leaves_the_flag_where_both_were_worked_on(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            self._divide(conn, new)
            conn.execute("UPDATE txn SET category_id = ?, category_overridden = 1, category_source = 'manual' "
                         "WHERE id = ?", (self.groceries, old))
            self.assertEqual(promote_in_group_suspects_to_confirmed(conn, [self.account]), 0)
            self.assertIsNone(self._row(conn, new)["trashed_at"])
            self.assertEqual(self._row(conn, new)["suspect_duplicate_of"], old)


class GivingBackTests(HandoverCase):
    def _replaced(self, conn):
        old, new = self._pair(conn)
        self._divide(conn, old)
        create_reimbursement(conn, self._claims(old))
        self._document(conn, old, "doc")
        resolve_suspect(conn, new, action="replace")
        self.assertEqual(self._documents(conn, new), {"doc"})
        return old, new

    def test_a_copy_restored_because_the_kept_one_is_deleted_gets_everything_back(self):
        with self._db() as conn:
            old, new = self._replaced(conn)
            self.assertEqual(restore_confirmed_duplicates_of(conn, [new]), [old])
            conn.execute("DELETE FROM txn WHERE id = ?", (new,))
            self.assertEqual(self._parts(conn, old), self._both)
            self.assertEqual(claimed_amounts(conn, [old])[old], 375.0)
            self.assertEqual(self._documents(conn, old), {"doc"})

    def test_a_posted_copy_that_returns_for_its_pending_one_takes_the_later_split(self):
        with self._db() as conn:
            posted, pending = self._replaced(conn)
            conn.execute("UPDATE txn SET is_pending = 1 WHERE id = ?", (pending,))
            later = [{"category_id": self.groceries, "amount": 100.0}, {"category_id": self.receivable, "amount": 400.0}]
            save_split(conn, pending, later)
            self.assertEqual(reinstate_displaced_posted(conn, pending), posted)
            self.assertEqual([p[1] for p in self._parts(conn, posted)], [100.0, 400.0])
            self.assertEqual(claimed_amounts(conn, [posted])[posted], 375.0)
            self.assertEqual(self._documents(conn, posted), {"doc"})


class DocumentTests(HandoverCase):
    def test_every_way_of_confirming_moves_them_to_the_row_kept(self):
        ways = {
            "reject": lambda conn, old, new: resolve_suspect(conn, new, action="reject"),
            "merge": lambda conn, old, new: promote_in_group_suspects_to_confirmed(conn, [self.account]),
            "rescan": lambda conn, old, new: _confirm_duplicate(conn, new, old, "connection_rescan"),
        }
        for number, (name, confirm) in enumerate(ways.items()):
            with self.subTest(name), self._db() as conn:
                conn.execute("UPDATE txn SET date = date(date, '-60 days')")
                old, new = self._pair(conn)
                self._document(conn, new, f"doc-{number}")
                confirm(conn, old, new)
                self.assertEqual(self._documents(conn, old), {f"doc-{number}"})

    def test_an_identical_file_stays_with_the_copy_that_left(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            self._document(conn, old, "kept")
            self._document(conn, new, "same")
            self._document(conn, new, "other", sha="bb")
            resolve_suspect(conn, new, action="reject")
            self.assertEqual((self._documents(conn, old), self._documents(conn, new)), ({"kept", "other"}, {"same"}))

    def test_they_go_to_the_row_still_in_the_ledger(self):
        with self._db() as conn:
            first, second = self._pair(conn)
            third = self._txn(conn, amount=500.0)
            conn.execute("UPDATE txn SET suspect_duplicate_of = ? WHERE id = ?", (second, third))
            self._document(conn, third, "doc")
            resolve_suspect(conn, second, action="reject")
            resolve_suspect(conn, third, action="reject")
            self.assertEqual(self._documents(conn, first), {"doc"})

    def test_a_duplicate_is_marked_before_it_is_trashed(self):
        # Trashing is what moves the documents, and it reads the mark to find the row kept.
        confirming = {}
        for path in BACKEND.rglob("*.py"):
            if {"tests", "venv"} & set(path.relative_to(BACKEND).parts):
                continue
            source = path.read_text(encoding="utf-8")
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.FunctionDef):
                    text = ast.get_source_segment(source, node)
                    marks = list(re.finditer(
                        r"UPDATE txn\s+SET(?:(?!WHERE).)*?rejection_reason = 'duplicate_confirmed'", text, re.DOTALL))
                    if marks:
                        confirming[node.name] = "trash_txns(" in text[marks[-1].end():]
        self.assertGreaterEqual(len(confirming), 6)
        self.assertEqual([name for name, trashes in confirming.items() if not trashes], [])


class LinkTests(HandoverCase):
    """The place a removed copy had in a purchase or a refund pairing."""

    WAYS = {
        "reject": lambda self, conn, new: resolve_suspect(conn, new, action="reject"),
        "merge": lambda self, conn, new: promote_in_group_suspects_to_confirmed(conn, [self.account]),
        "rescan": lambda self, conn, new: _confirm_duplicate(
            conn, new, self._row(conn, new)["suspect_duplicate_of"], "connection_rescan"),
    }

    def _each_way(self):
        """`(conn, removed, kept)` and what confirms them, once for each way, on an empty ledger."""
        for name, confirm in {**self.WAYS, "replace": None}.items():
            with self.subTest(name), self._db() as conn:
                conn.execute("DELETE FROM txn")
                old, new = self._pair(conn)
                if confirm:
                    yield conn, new, old, lambda: confirm(self, conn, new)
                else:
                    yield conn, old, new, lambda: resolve_suspect(conn, new, action="replace")

    def _refund(self, conn, payment, refund):
        """`refund` paired with `payment` and following it, as `pair_stated_refunds` leaves them."""
        prior = {k: self._row(conn, refund)[k] for k in ("category_id", "category_source", "category_overridden")}
        create_link(conn, "refund", [(payment, "payment"), (refund, "refund")], metadata={"refund_prior": prior})
        conn.execute("UPDATE txn SET category_id = ?, category_source = 'refund', category_overridden = 0 WHERE id = ?",
                     (self._row(conn, payment)["category_id"], refund))

    def _payments(self, conn, txn_id):
        purchase = purchase_for_txn(conn, txn_id)
        return purchase and {p["txn_id"] for p in purchase["payments"]}

    def test_the_kept_copy_takes_the_place_in_the_purchase(self):
        for conn, removed, kept, confirm in self._each_way():
            deposit = self._txn(conn, amount=80.0, date="2025-06-01", name="Deposit")
            create_purchase(conn, [removed, deposit], label="Counters")
            confirm()
            self.assertIsNotNone(self._row(conn, removed)["trashed_at"])
            self.assertEqual(self._payments(conn, kept), {kept, deposit})
            self.assertEqual(purchase_for_txn(conn, kept)["linked_total"], 580.0)

    def test_two_copies_in_one_purchase_are_one_payment(self):
        for conn, removed, kept, confirm in self._each_way():
            create_purchase(conn, [removed, kept])
            confirm()
            self.assertIsNone(purchase_for_txn(conn, kept))

    def test_copies_in_different_purchases_are_never_settled_unasked(self):
        for conn, removed, kept, confirm in self._each_way():
            first, second = (self._txn(conn, amount=a, date="2025-06-01", name="Other") for a in (80.0, 90.0))
            create_purchase(conn, [removed, first])
            create_purchase(conn, [kept, second])
            result = confirm()
            self.assertEqual(self._payments(conn, kept), {kept, second})
            self.assertEqual(self._payments(conn, removed), {removed, first})
            if isinstance(result, dict) and not result["resolved"]:
                self.assertIn("purchase", result["detail"])
            if result == 0 or (isinstance(result, dict) and result.get("action") != "reject"):
                self.assertIsNone(self._row(conn, removed)["trashed_at"])

    def test_one_merge_never_takes_two_copies_from_different_purchases(self):
        for chained in (False, True):
            with self.subTest(chained=chained), self._db() as conn:
                conn.execute("DELETE FROM txn")
                kept, first = self._pair(conn)
                # Three alike are left for review as repeats, so this takes an amount the source revised since.
                second = self._txn(conn, amount=510.0)
                conn.execute("UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' "
                             "WHERE id = ?", (first if chained else kept, second))
                others = [self._txn(conn, amount=a, date="2025-06-01", name="Other") for a in (80.0, 90.0)]
                create_purchase(conn, [first, others[0]])
                create_purchase(conn, [second, others[1]])
                self.assertEqual(promote_in_group_suspects_to_confirmed(conn, [self.account]), 1)
                live = [t for t in (kept, first, second) if self._row(conn, t)["trashed_at"] is None]
                self.assertEqual(len(live), 2)
                self.assertEqual(sorted(o for t in live for o in self._payments(conn, t) - {t}), sorted(others))

    def test_a_refund_stays_with_its_payment(self):
        for conn, removed, kept, confirm in self._each_way():
            conn.execute("UPDATE txn SET category_id = ? WHERE id = ?", (self.entertainment, removed))
            refund = self._txn(conn, amount=-60.0, date="2025-06-01", category=self.receivable, name="Money back")
            self._refund(conn, removed, refund)
            confirm()
            self.assertEqual([o["id"] for o in refund_map_for(conn, [kept])[kept]["others"]], [refund])
            pair_stated_refunds(conn)
            row = self._row(conn, refund)
            self.assertEqual((row["category_id"], row["category_source"]),
                             (self._row(conn, kept)["category_id"], "refund"))

    def test_a_refund_a_reimbursement_claims_keeps_its_category(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            refund = self._txn(conn, amount=-60.0, date="2025-06-01", category=self.receivable, name="Money back")
            create_reimbursement(conn, self._claims(refund))
            self._refund(conn, old, refund)
            conn.execute("UPDATE txn SET category_id = ? WHERE id = ?", (self.receivable, refund))
            resolve_suspect(conn, new, action="replace")
            self.assertEqual(self._row(conn, refund)["category_id"], self.receivable)
            self.assertEqual([o["id"] for o in refund_map_for(conn, [new])[new]["others"]], [refund])

    def test_a_kept_refund_follows_the_payment_and_the_removed_one_gets_its_category_back(self):
        for conn, removed, kept, confirm in self._each_way():
            conn.execute("UPDATE txn SET amount = -500.0 WHERE id IN (?, ?)", (removed, kept))
            before = self._row(conn, removed)["category_id"]
            payment = self._txn(conn, amount=700.0, date="2025-06-01", category=self.entertainment, name="Payment")
            self._refund(conn, payment, removed)
            confirm()
            row = self._row(conn, kept)
            self.assertEqual((row["category_id"], row["category_source"]), (self.entertainment, "refund"))
            self.assertEqual(self._row(conn, removed)["category_id"], before)
            self.assertEqual(links_for_txn(conn, removed), [])

    def test_undoing_the_import_of_the_kept_copy_gives_both_back(self):
        with self._db() as conn:
            old, new = self._pair(conn)
            conn.execute("INSERT INTO import_batch (id, filename, status) VALUES ('b', 'new.csv', 'completed')")
            conn.execute("UPDATE txn SET import_batch_id = 'b' WHERE id = ?", (new,))
            conn.execute("UPDATE txn SET category_id = ? WHERE id = ?", (self.entertainment, old))
            deposit = self._txn(conn, amount=80.0, date="2025-06-01", name="Deposit")
            refund = self._txn(conn, amount=-60.0, date="2025-06-01", name="Money back")
            create_purchase(conn, [old, deposit])
            self._refund(conn, old, refund)
            resolve_suspect(conn, new, action="replace")
            self.assertEqual(self._payments(conn, new), {new, deposit})
            undo_batches(conn, ["b"])
            self.assertEqual(self._payments(conn, old), {old, deposit})
            self.assertEqual([o["id"] for o in refund_map_for(conn, [old])[old]["others"]], [refund])
            self.assertEqual(self._row(conn, refund)["category_id"], self.entertainment)
