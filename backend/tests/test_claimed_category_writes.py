"""
A category write that nobody is there to refuse: a rule, a file's labels, a refund following its payment, an undo.

Each once moved money a reimbursement claims out of the Reimbursable group, and the outstanding report then showed
nothing owed. The last test fails when a new write of a transaction's category is not accounted for.
"""

from __future__ import annotations

import ast
import re
import uuid
from pathlib import Path

from fastapi import HTTPException

from backend.db.database import init_db, reset_current_db_path, set_current_db_path
from backend.routers.import_export.amazon import _require_linkable
from backend.routers.import_export.core import _set_batch_imported_category_usage
from backend.routers.rules import RulePreview, _apply_rule_to_existing, preview_rule
from backend.routers.transactions import (
    CategoryOverride,
    restore_categorization_rows,
    set_imported_category,
    settle_rejected_suggestion_rows,
)
from backend.services.categorizer import preview_recategorize_count, recategorize_all
from backend.services.refund_links import _follow, _release
from backend.services.reimbursements import claimed_amounts, create_reimbursement, outstanding, receivable_amounts
from backend.services.txn_links import create_link
from backend.services.txn_splits import get_split_parts, save_split
from backend.tests.test_reimbursements import ReimbursementTestCase

BACKEND = Path(__file__).resolve().parents[1]


class ClaimedCategoryCase(ReimbursementTestCase):
    def _claimed(self, conn, *, source="rule", amount=500.0, batch=None, label=None):
        """An unsplit row filed as Reimbursable by `source` and claimed whole, still open to the rules."""
        txn_id = self._txn(conn, amount=amount, category=self.receivable)
        create_reimbursement(conn, self._claims(txn_id))
        conn.execute(
            "UPDATE txn SET category_source = ?, category_overridden = ?, import_batch_id = ?, imported_category = ? "
            "WHERE id = ?", (source, int(source == "manual"), batch, label, txn_id))
        return txn_id

    def _rule(self, conn, category_id):
        rule_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO category_rule (id, category_id, keyword, debit_credit) VALUES (?, ?, 'concert', 'both')",
            (rule_id, category_id))
        return rule_id

    def _category(self, conn, txn_id):
        return conn.execute("SELECT category_id FROM txn WHERE id = ?", (txn_id,)).fetchone()[0]

    def _held(self, conn, txn_id):
        self.assertEqual(self._category(conn, txn_id), self.receivable)
        self.assertEqual(receivable_amounts(conn, [txn_id]), claimed_amounts(conn, [txn_id]))


class RuleTests(ClaimedCategoryCase):
    def test_run_categorization_leaves_it_and_does_not_count_it(self):
        with self._db() as conn:
            txn = self._claimed(conn)
            self._rule(conn, self.groceries)
            self.assertEqual(preview_recategorize_count(conn), 0)
            self.assertEqual(recategorize_all(conn), 0)
            self._held(conn, txn)
            self.assertEqual(outstanding(conn)["total"], 500.0)

    def test_reevaluating_with_no_rule_left_does_not_clear_it(self):
        with self._db() as conn:
            txn = self._claimed(conn)
            recategorize_all(conn, txn_ids=[txn], retain_unmatched=False)
            self._held(conn, txn)

    def test_a_rule_applied_over_hand_edits_leaves_it_and_the_preview_agrees(self):
        with self._db() as conn:
            claimed, loose = self._claimed(conn, source="manual"), self._txn(conn, amount=20.0, category=self.receivable)
            rule = self._rule(conn, self.groceries)
        token = set_current_db_path(str(self.db_path))
        try:
            preview = preview_rule(RulePreview(keyword="concert", category_id=self.groceries))
        finally:
            reset_current_db_path(token)
        self.assertEqual([t["id"] for t in preview["transactions"]], [loose])
        with self._db() as conn:
            self.assertEqual(_apply_rule_to_existing(conn, rule), [loose])
            self._held(conn, claimed)
            self.assertEqual(self._category(conn, loose), self.groceries)

    def test_a_rule_can_move_it_to_another_reimbursable_category(self):
        with self._db() as conn:
            other = self._reimbursable_leaf(conn, "Work travel")
            by_pass, by_apply = self._claimed(conn), self._claimed(conn, source="manual")
            rule = self._rule(conn, other)
            recategorize_all(conn)
            _apply_rule_to_existing(conn, rule)
            self.assertEqual([self._category(conn, t) for t in (by_pass, by_apply)], [other, other])
            self.assertEqual(outstanding(conn)["total"], 1000.0)


class ImportedCategoryTests(ClaimedCategoryCase):
    def test_turning_a_files_categories_off_and_on_leaves_it(self):
        with self._db() as conn:
            conn.execute("INSERT INTO import_batch (id, filename, status, use_imported_categories) "
                         "VALUES ('b', 'f.csv', 'completed', 1)")
            claimed = self._claimed(conn, source="import", batch="b", label="Groceries")
            loose = self._txn(conn, amount=9.0, category=self.groceries, name="Corner Shop")
            conn.execute("UPDATE txn SET import_batch_id = 'b', category_source = 'import' WHERE id = ?", (loose,))
            _set_batch_imported_category_usage(conn, "b", False)
            self._held(conn, claimed)
            self.assertIsNone(self._category(conn, loose))
            _set_batch_imported_category_usage(conn, "b", True)
            self._held(conn, claimed)

    def test_a_decision_on_a_suggestion_leaves_it(self):
        with self._db() as conn:
            txn = self._claimed(conn, source="import")
            self.assertEqual(settle_rejected_suggestion_rows(conn, [txn], "clear"), [])
            self.assertEqual(settle_rejected_suggestion_rows(conn, [txn], "keep", self.groceries), [])
            self._held(conn, txn)

    def test_correcting_the_files_category_is_refused_with_the_reason(self):
        with self._db() as conn:
            txn = self._claimed(conn, source="import")
        token = set_current_db_path(str(self.db_path))
        try:
            with self.assertRaises(HTTPException) as refused:
                set_imported_category(txn, CategoryOverride(category_id=self.groceries))
        finally:
            reset_current_db_path(token)
        self.assertIn("500.00", refused.exception.detail)

    def test_undoing_an_accept_leaves_a_row_claimed_or_split_since(self):
        with self._db() as conn:
            claimed, split, plain = self._claimed(conn), self._txn(conn, amount=30.0), self._txn(conn, amount=5.0)
            save_split(conn, split, [{"category_id": self.groceries, "amount": 10.0},
                                     {"category_id": self.entertainment, "amount": 20.0}])
            prior = {"category_id": self.groceries, "category_source": "import", "category_overridden": 0}
            self.assertEqual(
                restore_categorization_rows(conn, [{"id": t, **prior} for t in (claimed, split, plain)]), [plain])
            self._held(conn, claimed)
            self.assertEqual(len(get_split_parts(conn, split)), 2)
            self.assertEqual(
                conn.execute("SELECT category_source FROM txn WHERE id = ?", (split,)).fetchone()[0], "split")


class LinkedRowTests(ClaimedCategoryCase):
    def _following(self, conn):
        payment = self._txn(conn, amount=80.0, category=self.receivable)
        refund = self._claimed(conn, source="refund", amount=-80.0)
        link = create_link(conn, "refund", [(payment, "payment"), (refund, "refund")],
                           metadata={"refund_prior": {"category_id": self.groceries, "category_source": "rule",
                                                      "category_overridden": 0}})
        return payment, refund, link

    def test_a_refund_stays_when_its_payment_moves(self):
        with self._db() as conn:
            # A ledger from before the check has the trigger's old body, which opening it has to replace.
            conn.execute("DROP TRIGGER trg_refund_follows_payment")
            conn.execute("CREATE TRIGGER trg_refund_follows_payment AFTER UPDATE OF category_id ON txn BEGIN "
                         "UPDATE txn SET category_id = NEW.category_id WHERE category_source = 'refund'; END")
        init_db(str(self.db_path))
        with self._db() as conn:
            payment, refund, _ = self._following(conn)
            conn.execute("UPDATE txn SET category_id = ? WHERE id = ?", (self.groceries, payment))
            self._held(conn, refund)

    def test_a_refund_keeps_its_category_when_the_pairing_ends(self):
        with self._db() as conn:
            _, refund, link = self._following(conn)
            _release(conn, link)
            self._held(conn, refund)
            self.assertEqual(
                conn.execute("SELECT category_source FROM txn WHERE id = ?", (refund,)).fetchone()[0], "manual")

    def test_a_refund_paired_later_does_not_start_following(self):
        with self._db() as conn:
            refund, payment = self._claimed(conn, amount=-80.0), self._txn(conn, amount=80.0, category=self.groceries)
            rows = [dict(conn.execute("SELECT * FROM txn WHERE id = ?", (t,)).fetchone()) for t in (refund, payment)]
            self.assertIsNone(_follow(conn, *rows))
            self._held(conn, refund)

    def test_an_order_does_not_take_the_charge(self):
        with self._db() as conn:
            charge = self._claimed(conn)
            with self.assertRaisesRegex(ValueError, "reimbursement"):
                _require_linkable(conn, charge, {"account_id": "amazon"})


class EveryCategoryWriteTests(ClaimedCategoryCase):
    _TXN, _CORE, _AMAZON = "routers/transactions.py:", "routers/import_export/core.py:", "routers/import_export/amazon.py:"
    # Each write, and the function that keeps it from taking claimed money.
    CHECKED_BY = {
        "db/database.py:_create_refund_follow_trigger": "db/database.py:_create_refund_follow_trigger",
        "routers/categories.py:_rewrite_branch_categorizations": "routers/categories.py:delete_category",
        "routers/rules.py:_apply_rule_to_existing": "routers/rules.py:_held_txn_ids",
        "services/categorizer.py:recategorize_all": "services/categorizer.py:plan",
        "services/amount_revision.py:_set_category": "services/amount_revision.py:_fit_split",
        "services/wallet_pairs.py:_exclude": "services/wallet_pairs.py:_changeable",
        _AMAZON + "_exclude_charge": _AMAZON + "_require_linkable",
        **{name: name for name in (
            _TXN + "override_category", _TXN + "set_imported_category", _TXN + "settle_rejected_suggestion_rows",
            _TXN + "restore_categorization_rows", _TXN + "clear_override", _TXN + "_apply_bulk_action",
            _CORE + "_adopt_batch_file_labels", _CORE + "_set_batch_imported_category_usage",
            "services/duplicate_detection.py:resolve_suspect", "services/duplicate_detection.py:carry_user_edits",
            "services/refund_links.py:_follow", "services/refund_links.py:_release",
            "services/refund_links.py:move_pairings",
            "services/txn_handover.py:hand_over",
        )},
    }
    # A claimed row is never among these.
    CANNOT_HOLD_A_CLAIM = {
        "db/demo_examples.py:_categorize": "the demo ledger while it is built",
        _AMAZON + "_categorize_batch_orders": "uncategorized rows",
        _CORE + "apply_rules_to_batch": "uncategorized rows",
        _AMAZON + "_restore_charge": "rows in the category a link put them in",
        "services/wallet_pairs.py:_restore": "rows in the category a link put them in",
        "services/money_movement.py:reverse_batch_money_movement_links": "rows in the category a link put them in",
        "services/money_movement.py:suppress_batch_funding_legs": "rows that have just arrived",
    }
    # Completing and reopening move the money and the claims together.
    REIMBURSEMENTS_OWN = {"services/reimbursements.py:_restore_state", "services/reimbursements.py:_write_allocations"}

    def test_no_category_write_is_unaccounted_for(self):
        functions = {
            f"{path.relative_to(BACKEND).as_posix()}:{node.name}": node
            for path in BACKEND.rglob("*.py")
            if not {"tests", "venv"} & set(path.relative_to(BACKEND).parts) and path.name != "migrations.py"
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

        def writes(node):
            for part in ast.walk(node):
                if isinstance(part, ast.JoinedStr):
                    sql = "".join(p.value if isinstance(p, ast.Constant) else "{}" for p in part.values)
                elif isinstance(part, ast.Constant) and isinstance(part.value, str):
                    sql = part.value
                else:
                    continue
                for update in re.finditer(r"UPDATE\s+txn\s+SET\s+(.*?)(?:\bWHERE\b|$)", sql, re.S):
                    if re.search(r"\bcategory_id\s*=|^\{\}", update.group(1)):
                        return True
            return False

        trash_state_only = {"services/txn_trash.py:_move"}
        found = {name for name, node in functions.items() if writes(node)} - trash_state_only
        self.assertEqual(found, set(self.CHECKED_BY) | set(self.CANNOT_HOLD_A_CLAIM) | self.REIMBURSEMENTS_OWN)

        def code(name):
            body = functions[name].body
            return "\n".join(ast.unparse(line) for line in (body[1:] if ast.get_docstring(functions[name]) else body))

        self.assertEqual(
            [name for name in self.CHECKED_BY.values() if not re.search("(?i)claim|reimburs|receivable", code(name))], [])
