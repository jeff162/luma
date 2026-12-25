"""
Import rule suggestion review coverage.

These tests protect the review-state cleanup that happens when a user broadens
an accepted import suggestion. Covered sibling suggestions should move to the
discarded pile, but narrower owner/account/amount-scoped acceptances must not
discard broader suggestions they do not actually replace.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import tempfile
import unittest
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from backend.db.database import SHARED_OWNER_ID, get_db, init_db, reset_current_db_path, set_current_db_path
from backend.routers.import_export import (
    RULE_SUGGESTION_REVIEW_KEY,
    BatchRuleSuggestionMatchRequest,
    BatchRuleSuggestionMatchRefineRequest,
    RuleSuggestionAcceptRequest,
    RuleSuggestionApplyRulesRequest,
    RuleSuggestionConflictSetRequest,
    RuleSuggestionReviewUpdate,
    RuleSuggestionStatusRequest,
    RuleSuggestionUndoRequest,
    _get_system_rule_suggestion_review_state,
    _save_system_rule_suggestion_review_state,
    _set_batch_imported_category_usage,
    accept_batch_rule_suggestions,
    accept_profile_rule_suggestions,
    accept_system_rule_suggestions,
    apply_system_reconciled_rules,
    clear_batch_rule_suggestions,
    clear_profile_rule_suggestions,
    clear_system_rule_suggestions,
    get_batch_rule_suggestion_matches,
    get_batch_rule_suggestions,
    get_profile_rule_suggestion_matches,
    get_profile_rule_suggestions,
    get_system_rule_suggestion_matches,
    get_system_rule_suggestions,
    record_rule_suggestion_review,
    refine_batch_rule_suggestion_match,
    refine_profile_rule_suggestion_match,
    refine_system_rule_suggestion_match,
    resolve_batch_rule_suggestion_conflict_set,
    restore_batch_rule_suggestion_trash_set,
    restore_profile_rule_suggestion_trash_set,
    restore_system_rule_suggestion_trash_set,
    RuleSuggestionClearRequest,
    set_batch_rule_suggestion_status,
    set_profile_rule_suggestion_status,
    summarize_rule_suggestion_review,
    undo_batch_rule_suggestion_action,
    undo_profile_rule_suggestion_action,
    undo_system_rule_suggestion_action,
)
from backend.routers.import_export.core import (
    _assign_rule_suggestion_review_groups,
    _open_batch_review_scope,
    _open_profile_review_scope,
    _open_system_review_scope,
)
from backend.routers.import_export.rule_suggestion_actions import set_system_rule_suggestion_status
from backend.routers.recurring import MembershipOverride, SeriesUpdate, set_membership, update_series
from backend.routers.rules import (
    RuleCreate,
    RuleUpdate,
    _apply_rule_to_existing,
    _rule_snapshot,
    create_rule,
    update_rule_core,
)
from backend.routers.transactions import CategoryOverride, set_imported_category


def _is_remainder(entry: dict) -> bool:
    """A partition holding rows split away from another card — the shape a follow-up is recognized by."""
    return (entry.get("partition") or {}).get("kind") == "remainder"


def _record_review(update: RuleSuggestionReviewUpdate, open_scope=_open_system_review_scope) -> dict:
    """Write one review update the way an action's review-state half does, without its rule and row writes."""
    with get_db() as conn:
        scope = open_scope(conn)
        auto_discarded = record_rule_suggestion_review(conn, scope, update)
        review_summary = summarize_rule_suggestion_review(scope.review_state)
        scope.save(conn)
    return {"review_summary": review_summary, "auto_discarded_suggestion_ids": auto_discarded}


class ImportRuleSuggestionReviewTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "import-rule-suggestion-review.db"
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

    def _save_review_state(self, review_state: dict) -> None:
        with self._use_db_path():
            with get_db() as conn:
                _save_system_rule_suggestion_review_state(conn, review_state)

    def _load_review_state(self) -> dict:
        with self._use_db_path():
            with get_db() as conn:
                return _get_system_rule_suggestion_review_state(conn)

    def _insert_account(self, name: str, owner_id: str = SHARED_OWNER_ID) -> str:
        account_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO account
                      (id, external_account_id, provider, name, display_name, type, subtype, mask, owner_id, parent_account_id, trashed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                    """,
                    (
                        account_id,
                        f"plaid_{account_id}",
                        "fixture_import_rules",
                        name,
                        name,
                        "checking",
                        "checking",
                        "1234",
                        owner_id,
                    ),
                )
        return account_id

    def _insert_expense_leaf(self, name: str) -> str:
        category_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                expense_group = conn.execute(
                    "SELECT id FROM category WHERE category_type = 'expense' AND parent_id IS NULL ORDER BY sort_order, name LIMIT 1"
                ).fetchone()
                conn.execute(
                    """
                    INSERT INTO category (id, parent_id, name, category_type, sort_order)
                    VALUES (?, ?, ?, 'expense', 0)
                    """,
                    (category_id, expense_group["id"], name),
                )
        return category_id

    def _insert_import_batch(self) -> str:
        batch_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO import_batch
                      (id, filename, imported_at, row_count, skipped_count, deduped_count, config_snapshot, status, use_imported_categories)
                    VALUES (?, 'fixture.csv', '2026-04-27T12:00:00', 3, 0, 0, '{}', 'completed', 1)
                    """,
                    (batch_id,),
                )
        return batch_id

    def _insert_import_profile(self, name: str = "Fixture Profile") -> str:
        profile_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO csv_import_profile (id, name, column_map)
                    VALUES (?, ?, '{}')
                    """,
                    (profile_id, name),
                )
        return profile_id

    def _assign_batch_to_profile(self, batch_id: str, profile_id: str) -> None:
        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE import_batch SET profile_id = ? WHERE id = ?", (profile_id, batch_id))

    def _insert_tag(self, name: str) -> str:
        tag_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO tag (id, name, color, sort_order) VALUES (?, ?, '#22c55e', 0)",
                    (tag_id, name),
                )
        return tag_id

    def _insert_import_transaction(
        self,
        *,
        batch_id: str,
        account_id: str,
        category_id: str,
        merchant_name: str,
        amount: float,
        imported_category: str = "Groceries",
        import_evidence_json: str | None = None,
    ) -> str:
        txn_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO txn
                      (id, account_id, category_id, amount, merchant_name, display_name, raw_name, imported_category, date, is_pending, category_overridden, category_source, import_batch_id, import_evidence_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2026-04-27', 0, 0, 'import', ?, ?)
                    """,
                    (
                        txn_id,
                        account_id,
                        category_id,
                        amount,
                        merchant_name,
                        merchant_name,
                        merchant_name,
                        imported_category,
                        batch_id,
                        import_evidence_json,
                    ),
                )
        return txn_id

    def _seed_monthly_import_transactions(self, *, batch_id: str, account_id: str, category_id: str, merchant_name: str, amounts: list[float], start_year: int = 2025) -> None:
        with self._use_db_path():
            with get_db() as conn:
                for index, amount in enumerate(amounts):
                    txn_id = str(uuid.uuid4())
                    year = start_year + (index // 12)
                    month = (index % 12) + 1
                    conn.execute(
                        """
                        INSERT INTO txn
                          (id, account_id, category_id, amount, merchant_name, display_name, raw_name, imported_category, date, is_pending, category_overridden, category_source, import_batch_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 'import', ?)
                        """,
                        (
                            txn_id,
                            account_id,
                            category_id,
                            amount,
                            merchant_name,
                            merchant_name,
                            merchant_name,
                            merchant_name,
                            f"{year}-{month:02d}-15",
                            batch_id,
                        ),
                    )

    def _categorization(self, txn_ids) -> dict:
        txn_ids = list(txn_ids)
        with self._use_db_path(), get_db() as conn:
            return {
                row["id"]: (row["category_id"], row["category_source"])
                for row in conn.execute(
                    f"SELECT id, category_id, category_source FROM txn WHERE id IN ({','.join('?' * len(txn_ids))})",
                    txn_ids,
                ).fetchall()
            }

    def _sources(self, txn_ids) -> dict:
        return {txn_id: source for txn_id, (_, source) in self._categorization(txn_ids).items()}

    def _rule_row(self, rule_id: str) -> dict | None:
        with self._use_db_path(), get_db() as conn:
            row = conn.execute("SELECT id, category_id, amount_min, deleted_at FROM category_rule WHERE id = ?", (rule_id,)).fetchone()
        return dict(row) if row else None

    def _stored_review(self, open_scope) -> dict:
        with self._use_db_path(), get_db() as conn:
            return open_scope(conn).review_state

    def _accept_item(self, suggestion_id: str, row_ids, rule: dict, **extra) -> dict:
        return {
            "suggestion_id": suggestion_id,
            "source_row_ids": list(row_ids),
            "merchant_label": rule["keyword"].title(),
            "rule": rule,
            **extra,
        }

    def _import_rows(self, *, batch_id: str, account_id: str, category_id: str, merchant_name: str, amounts) -> list[str]:
        return [
            self._insert_import_transaction(
                batch_id=batch_id,
                account_id=account_id,
                category_id=category_id,
                imported_category=merchant_name,
                merchant_name=merchant_name,
                amount=amount,
            )
            for amount in amounts
        ]

    # --- undo / data-less restore invariants -----------------------------------------------------
    # Undo replays only {suggestion_id, status} (no entry data). The review endpoints `setdefault` an
    # entry for whatever id they're given, so a data-less call could persist an empty `{}` card and
    # inflate total_count (the summary counts len(suggestions)). These pin the guard that prevents it.

    def test_dataless_status_update_does_not_create_phantom_entry(self):
        self._save_review_state({
            "suggestions": {"alpha": {"merchant_label": "Alpha", "keyword": "alpha", "source_row_ids": ["r1"]}},
            "statuses": {"alpha": {"status": "accepted"}},
        })
        with self._use_db_path():
            result = _record_review(RuleSuggestionReviewUpdate(
                suggestion_id="ghost", status="accepted",
            ))
        self.assertEqual(result["review_summary"]["total_count"], 1)
        self.assertEqual(result["review_summary"]["accepted_count"], 1)
        state = self._load_review_state()
        self.assertNotIn("ghost", state["suggestions"])
        self.assertNotIn("ghost", state["statuses"])

    def test_returning_to_pending_drops_entry_back_to_generated_pool(self):
        # Undo of an accept returns the suggestion to pending; it must leave the persisted review so it
        # regenerates from live rows (real row count + sort position) instead of lingering as a pending
        # shell — the cause of the "doesn't come back to the top" report.
        self._save_review_state({
            "suggestions": {"alpha": {"merchant_label": "Alpha", "keyword": "alpha", "source_row_ids": ["r1"]}},
            "statuses": {"alpha": {"status": "accepted"}},
        })
        with self._use_db_path():
            result = _record_review(RuleSuggestionReviewUpdate(
                suggestion_id="alpha", status="pending",
            ))
        self.assertEqual(result["review_summary"]["total_count"], 0)
        state = self._load_review_state()
        self.assertNotIn("alpha", state["suggestions"])
        self.assertNotIn("alpha", state["statuses"])

    def test_returning_a_remainder_partition_to_pending_keeps_it(self):
        # A partitioned entry owns its rows rather than regenerating from them, so unlike a normal
        # suggestion it must survive a return to pending rather than vanishing.
        self._save_review_state({
            "suggestions": {"syn": {
                "merchant_label": "Syn", "keyword": "syn", "source_row_ids": ["r2"],
                "partition": {"kind": "remainder", "origin_id": "root", "split_root_id": "root"},
            }},
            "statuses": {},
        })
        with self._use_db_path():
            _record_review(RuleSuggestionReviewUpdate(
                suggestion_id="syn", status="pending",
            ))
        state = self._load_review_state()
        self.assertIn("syn", state["suggestions"])

    def test_accepted_review_state_persists_owned_rule_and_row_restore_snapshot(self):
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("FixtureAcceptedOwnedRule")
        batch_id = self._insert_import_batch()
        row_id = self._insert_import_transaction(
            batch_id=batch_id,
            account_id=account_id,
            category_id=leaf,
            merchant_name="Owned Rule Merchant",
            amount=-12.34,
        )
        suggestion_id = f"owned rule merchant:__global__:{leaf}"
        prior_rows = [{
            "id": row_id,
            "category_id": leaf,
            "category_source": "import",
            "category_overridden": 0,
        }]
        rule_id = str(uuid.uuid4())
        self._save_review_state({
            "suggestions": {
                suggestion_id: {
                    "keyword": "owned rule merchant",
                    "merchant_label": "Owned Rule Merchant",
                    "target_category_id": leaf,
                    "target_category_name": "FixtureAcceptedOwnedRule",
                    "source_row_ids": [row_id],
                },
            },
            "statuses": {},
        })
        with self._use_db_path():
            _record_review(RuleSuggestionReviewUpdate(
                suggestion_id=suggestion_id,
                status="accepted",
                rule_id=rule_id,
                created_rule_id=rule_id,
                accepted_prior_rows=prior_rows,
                keyword="owned rule merchant",
                merchant_label="Owned Rule Merchant",
                target_category_id=leaf,
                target_category_name="FixtureAcceptedOwnedRule",
            ))
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET category_source = 'rule', category_overridden = 0 WHERE id = ?",
                    (row_id,),
                )
            result = get_system_rule_suggestions("")

        state = self._load_review_state()
        status = state["statuses"][suggestion_id]
        self.assertEqual(status["rule_id"], rule_id)
        self.assertEqual(status["created_rule_id"], rule_id)
        self.assertEqual(status["accepted_prior_rows"], prior_rows)
        accepted = [suggestion for suggestion in result["suggestions"] if suggestion["id"] == suggestion_id]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["review_status"], "accepted")
        self.assertEqual(accepted[0]["rule_id"], rule_id)
        self.assertEqual(accepted[0]["created_rule_id"], rule_id)
        self.assertEqual(accepted[0]["accepted_prior_rows"], prior_rows)

    def test_matches_report_includes_manually_reconciled_rows_unflagged(self):
        account_id = self._insert_account("Card")
        streaming = self._insert_expense_leaf("Streaming Services")
        entertainment = self._insert_expense_leaf("Entertainment & Recreation")
        batch_id = self._insert_import_batch()
        # Majority Streaming (from file); one still-Entertainment (from file); and one the user has
        # deliberately kept on Entertainment, now category_source = 'manual'. The manual one differs from
        # the Streaming reference on purpose, so it exercises the manual-not-flagged path.
        self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=streaming, merchant_name="Paramount+", amount=-11.99)
        from_file_entertainment = self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=entertainment, merchant_name="Paramount+", amount=-11.99)
        reconciled_id = self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=entertainment, merchant_name="Paramount+", amount=-11.99)
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET category_source = 'manual', category_overridden = 1 WHERE id = ?",
                    (reconciled_id,),
                )

        with self._use_db_path():
            result = get_system_rule_suggestion_matches(
                BatchRuleSuggestionMatchRequest(keyword="Paramount+", reference_target_category_id=streaming)
            )

        rows = {row["id"]: row for row in result["transactions"]}
        # The manually-decided row stays in the report rather than vanishing...
        self.assertEqual(result["count"], 3)
        self.assertIn(reconciled_id, rows)
        self.assertEqual(rows[reconciled_id]["category_source"], "manual")
        # ...and is not flagged as a conflict even though it differs from the reference (it's settled),
        # while the still-from-file row on the same category remains flagged.
        self.assertFalse(rows[reconciled_id]["conflicts_with_reference"])
        self.assertTrue(rows[from_file_entertainment]["conflicts_with_reference"])

    def test_accepting_broader_keyword_discards_covered_same_category_variants(self):
        self._save_review_state({
            "suggestions": {
                "wholefds": {
                    "keyword": "wholefds",
                    "target_category_id": "groceries",
                    "target_category_name": "Groceries",
                },
                "wholefds brklne": {
                    "keyword": "wholefds brklne",
                    "target_category_id": "groceries",
                    "target_category_name": "Groceries",
                },
                "wholefds newton": {
                    "keyword": "wholefds newton",
                    "target_category_id": "groceries",
                    "target_category_name": "Groceries",
                },
                "wholefds wine": {
                    "keyword": "wholefds wine",
                    "target_category_id": "alcohol",
                    "target_category_name": "Alcohol",
                },
            },
            "statuses": {},
        })

        with self._use_db_path():
            result = _record_review(RuleSuggestionReviewUpdate(
                suggestion_id="wholefds",
                status="accepted",
                keyword="wholefds",
                target_category_id="groceries",
                target_category_name="Groceries",
            ))

        self.assertEqual(
            sorted(result["auto_discarded_suggestion_ids"]),
            ["wholefds brklne", "wholefds newton"],
        )

        review_state = self._load_review_state()
        self.assertEqual(review_state["statuses"]["wholefds"]["status"], "accepted")
        self.assertEqual(review_state["statuses"]["wholefds brklne"]["status"], "discarded")
        self.assertEqual(review_state["statuses"]["wholefds newton"]["status"], "discarded")
        self.assertNotIn("wholefds wine", review_state["statuses"])

    def test_accepting_narrower_account_scoped_keyword_does_not_discard_broader_match(self):
        self._save_review_state({
            "suggestions": {
                "wholefds acct1": {
                    "keyword": "wholefds acct1",
                    "target_category_id": "groceries",
                    "target_category_name": "Groceries",
                    "account_id": "acct-1",
                },
                "wholefds": {
                    "keyword": "wholefds",
                    "target_category_id": "groceries",
                    "target_category_name": "Groceries",
                },
            },
            "statuses": {},
        })

        with self._use_db_path():
            result = _record_review(RuleSuggestionReviewUpdate(
                suggestion_id="wholefds acct1",
                status="accepted",
                keyword="wholefds acct1",
                target_category_id="groceries",
                target_category_name="Groceries",
                account_id="acct-1",
            ))

        self.assertEqual(result["auto_discarded_suggestion_ids"], [])

        review_state = self._load_review_state()
        self.assertEqual(review_state["statuses"]["wholefds acct1"]["status"], "accepted")
        self.assertNotIn("wholefds", review_state["statuses"])

    def test_accepting_stricter_amount_rule_creates_pending_follow_up_suggestion_for_leftover_rows(self):
        account_id = self._insert_account("Primary Checking")
        category_id = self._insert_expense_leaf("Groceries")
        batch_id = self._insert_import_batch()
        txn_ids = [
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=category_id, merchant_name="WHOLEFDS BRKLNE", amount=10.99),
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=category_id, merchant_name="WHOLEFDS BRKLNE", amount=20.00),
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=category_id, merchant_name="WHOLEFDS BRKLNE", amount=30.00),
        ]
        source_suggestion_id = "wholefds brklne:__global__:" + category_id
        self._save_review_state({
            "suggestions": {
                source_suggestion_id: {
                    "keyword": "wholefds brklne",
                    "merchant_label": "WHOLEFDS BRKLNE",
                    "target_category_id": category_id,
                    "target_category_name": "Groceries",
                    "source_row_ids": txn_ids,
                },
            },
            "statuses": {},
        })

        with self._use_db_path():
            _record_review(RuleSuggestionReviewUpdate(
                suggestion_id=source_suggestion_id,
                status="accepted",
                keyword="wholefds brklne",
                merchant_label="WHOLEFDS BRKLNE",
                target_category_id=category_id,
                target_category_name="Groceries",
                amount_min=10.99,
                amount_max=10.99,
            ))
            result = get_system_rule_suggestions("")

        follow_up = next(
            (
                suggestion for suggestion in result["suggestions"]
                if suggestion["id"] == f"{source_suggestion_id}:followup:{source_suggestion_id}"
            ),
            None,
        )
        self.assertIsNotNone(follow_up)
        self.assertEqual(follow_up["review_status"], "pending")
        self.assertEqual(follow_up["txn_count"], 2)
        self.assertIsNone(follow_up["amount_min"])
        self.assertIsNone(follow_up["amount_max"])

    def test_conflicting_sibling_below_threshold_still_surfaces_in_pending_conflict_set(self):
        account_id = self._insert_account("Primary Checking")
        trash_id = self._insert_expense_leaf("Trash removal")
        home_services_id = self._insert_expense_leaf("Home Services")
        batch_id = self._insert_import_batch()

        self._seed_monthly_import_transactions(
            batch_id=batch_id,
            account_id=account_id,
            category_id=trash_id,
            merchant_name="Black Earth Compost",
            amounts=[69.99, 30.79, 44.99, 69.99],
            start_year=2025,
        )
        self._seed_monthly_import_transactions(
            batch_id=batch_id,
            account_id=account_id,
            category_id=home_services_id,
            merchant_name="Black Earth Compost",
            amounts=[69.99, 30.79, 44.99],
            start_year=2025,
        )

        with self._use_db_path():
            result = get_system_rule_suggestions("")

        black_earth = [
            suggestion for suggestion in result["suggestions"]
            if suggestion["keyword"] == "black earth compost"
        ]
        self.assertEqual(len(black_earth), 2)
        self.assertTrue(all(suggestion["needs_resolution"] for suggestion in black_earth))
        self.assertEqual(
            sorted(suggestion["target_category_name"] for suggestion in black_earth),
            ["Home Services", "Trash removal"],
        )
        self.assertTrue(all(suggestion["review_status"] == "pending" for suggestion in black_earth))

    def test_reconciled_manual_rows_reinforce_import_backed_suggestion_count(self):
        account_id = self._insert_account("Card")
        streaming = self._insert_expense_leaf("FixtureStreaming")
        batch_id = self._insert_import_batch()
        # Three file-derived Streaming rows, plus two the user reconciled onto Streaming (now 'manual').
        for _ in range(3):
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=streaming, merchant_name="Paramount Plus", amount=-11.99)
        reconciled = [
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=streaming, merchant_name="Paramount Plus", amount=-11.99)
            for _ in range(2)
        ]
        with self._use_db_path():
            with get_db() as conn:
                conn.executemany(
                    "UPDATE txn SET category_source = 'manual', category_overridden = 1 WHERE id = ?",
                    [(rid,) for rid in reconciled],
                )

        with self._use_db_path():
            result = get_system_rule_suggestions("")

        streaming_suggestions = [s for s in result["suggestions"] if s["target_category_name"] == "FixtureStreaming"]
        self.assertEqual(len(streaming_suggestions), 1)
        self.assertFalse(streaming_suggestions[0]["needs_resolution"])
        # The reconciled manual rows count toward the suggestion, not just the file-derived ones.
        self.assertEqual(streaming_suggestions[0]["txn_count"], 5)

    def test_preserved_manual_only_category_does_not_create_a_conflict(self):
        account_id = self._insert_account("Card")
        rideshare = self._insert_expense_leaf("FixtureRideshare")
        travel = self._insert_expense_leaf("FixtureTravel")
        batch_id = self._insert_import_batch()
        # Majority Rideshare from the file; one row the user Preserved on a different category (manual).
        for _ in range(3):
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=rideshare, merchant_name="Uber Trip", amount=-23.40)
        preserved = self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=travel, merchant_name="Uber Trip", amount=-23.40)
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET category_source = 'manual', category_overridden = 1 WHERE id = ?",
                    (preserved,),
                )

        with self._use_db_path():
            result = get_system_rule_suggestions("")

        # The Preserved row's category has no file-derived backing, so it neither spawns its own
        # suggestion nor re-creates a conflict — only the file-derived Rideshare suggestion stands.
        self.assertEqual(len(result["suggestions"]), 1)
        self.assertEqual(result["suggestions"][0]["target_category_name"], "FixtureRideshare")
        self.assertFalse(result["suggestions"][0]["needs_resolution"])


    def test_recategorizing_import_rows_collapses_the_conflict(self):
        account_id = self._insert_account("Primary Checking")
        trash_id = self._insert_expense_leaf("FixtureTrash")
        home_services_id = self._insert_expense_leaf("FixtureHomeServices")
        batch_id = self._insert_import_batch()
        for _ in range(4):
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=trash_id, merchant_name="Black Earth Compost", amount=-69.99)
        home_rows = [
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=home_services_id, merchant_name="Black Earth Compost", amount=-44.99)
            for _ in range(3)
        ]

        with self._use_db_path():
            before = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "black earth compost"]
        # The same merchant is split across two competing import-backed categories — a conflict.
        self.assertEqual(len(before), 2)
        self.assertEqual(
            sorted(s["target_category_name"] for s in before),
            ["FixtureHomeServices", "FixtureTrash"],
        )

        with self._use_db_path():
            for row_id in home_rows:
                set_imported_category(row_id, CategoryOverride(category_id=trash_id))
            after = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "black earth compost"]

        # Re-pinning the minority rows as a corrected file categorization (kept as import) collapses the
        # conflict onto the single surviving suggestion, which now covers every matching row.
        self.assertEqual(len(after), 1)
        self.assertEqual(after[0]["target_category_name"], "FixtureTrash")
        self.assertFalse(after[0]["needs_resolution"])
        self.assertEqual(after[0]["txn_count"], 7)

    def test_recategorized_import_row_survives_trust_flag_retoggle(self):
        account_id = self._insert_account("Primary Checking")
        trash_id = self._insert_expense_leaf("FixtureTrash")
        home_services_id = self._insert_expense_leaf("FixtureHomeServices")
        batch_id = self._insert_import_batch()
        row_id = self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=home_services_id, merchant_name="Black Earth Compost", amount=-44.99)

        with self._use_db_path():
            set_imported_category(row_id, CategoryOverride(category_id=trash_id))
            # Re-deriving import rows from their recorded file label (what toggling "trust this batch"
            # does) must land on the recategorized target, not the original file category — because the
            # recategorize rewrote imported_category to match.
            with get_db() as conn:
                _set_batch_imported_category_usage(conn, batch_id, True)
                row = conn.execute("SELECT category_id, category_source FROM txn WHERE id = ?", (row_id,)).fetchone()

        self.assertEqual(row["category_id"], trash_id)
        self.assertEqual(row["category_source"], "import")

    def test_refining_pending_conflict_match_repartitions_the_card_and_persists_the_split(self):
        account_id = self._insert_account("Primary Checking")
        trash_id = self._insert_expense_leaf("FixtureTrashSplit")
        home_services_id = self._insert_expense_leaf("FixtureHomeServicesSplit")
        batch_id = self._insert_import_batch()
        for amount in [69.99, 69.99, 69.99, 69.99]:
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=trash_id, merchant_name="Black Earth Compost", amount=amount)
        for amount in [69.99, 44.99, 44.99]:
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=home_services_id, merchant_name="Black Earth Compost", amount=amount)

        with self._use_db_path():
            before = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "black earth compost"]
        self.assertEqual(len(before), 2)

        with self._use_db_path():
            refine_system_rule_suggestion_match(BatchRuleSuggestionMatchRefineRequest(
                source_suggestions=[
                    {
                        "id": suggestion["id"],
                        "merchant_label": suggestion["merchant_label"],
                        "target_category_id": suggestion["target_category_id"],
                        "target_category_name": suggestion["target_category_name"],
                        "source_row_ids": suggestion["source_row_ids"],
                    }
                    for suggestion in before
                ],
                keyword="black earth compost",
                amount_min=44.99,
                amount_max=44.99,
            ))
            after = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "black earth compost"]
            after_again = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "black earth compost"]

        unsuffixed = [s for s in after if not _is_remainder(s)]
        self.assertEqual(len(unsuffixed), 2)
        refined = [
            s for s in unsuffixed
            if s["target_category_name"] == "FixtureHomeServicesSplit"
        ]
        self.assertEqual(len(refined), 1)
        self.assertEqual(refined[0]["txn_count"], 2)
        self.assertEqual(refined[0]["amount_min"], 44.99)
        self.assertEqual(refined[0]["amount_max"], 44.99)
        self.assertEqual(refined[0]["review_status"], "pending")

        followups = [s for s in after if _is_remainder(s)]
        self.assertEqual(len(followups), 1)
        self.assertEqual(followups[0]["txn_count"], 1)
        self.assertTrue(all(s["review_status"] == "pending" for s in followups))
        self.assertTrue(all(s["conflict_group_id"] == "black earth compost:__global__" for s in followups))
        original_source_ids = set().union(*(set(suggestion["source_row_ids"]) for suggestion in before))
        refined_source_ids = set().union(*(set(suggestion["source_row_ids"]) for suggestion in unsuffixed))
        followup_source_ids = set().union(*(set(suggestion["source_row_ids"]) for suggestion in followups))
        self.assertFalse(refined_source_ids & followup_source_ids)
        self.assertEqual(refined_source_ids | followup_source_ids, original_source_ids)
        canonical_remainder = [
            s for s in after
            if s["target_category_name"] == "FixtureTrashSplit" and not _is_remainder(s)
        ]
        self.assertEqual(len(canonical_remainder), 1)
        self.assertEqual(canonical_remainder[0]["txn_count"], 4)
        self.assertEqual(
            sorted(suggestion["id"] for suggestion in after),
            sorted(suggestion["id"] for suggestion in after_again),
        )

    def test_refined_owner_conflict_recombines_equivalent_remainders_across_owners(self):
        owner_a = str(uuid.uuid4())
        owner_b = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.executemany(
                "INSERT INTO owner (id, name) VALUES (?, ?)",
                [(owner_a, "Owner A"), (owner_b, "Owner B")],
            )
        account_a = self._insert_account("Owner A Card", owner_a)
        account_b = self._insert_account("Owner B Card", owner_b)
        payment = self._insert_expense_leaf("FixtureCardPayment")
        membership = self._insert_expense_leaf("FixtureMembership")
        batch_id = self._insert_import_batch()

        for _ in range(102):
            self._insert_import_transaction(
                batch_id=batch_id,
                account_id=account_a,
                category_id=payment,
                imported_category="FixtureCardPayment",
                merchant_name="Riverstone",
                amount=100,
            )
        for _ in range(54):
            self._insert_import_transaction(
                batch_id=batch_id,
                account_id=account_b,
                category_id=payment,
                imported_category="FixtureCardPayment",
                merchant_name="Riverstone",
                amount=100,
            )
        self._insert_import_transaction(
            batch_id=batch_id,
            account_id=account_b,
            category_id=membership,
            imported_category="FixtureMembership",
            merchant_name="Riverstone",
            amount=100,
            import_evidence_json=json.dumps({
                "description": {"value": "annual renewal membership fee"},
            }),
        )

        with self._use_db_path():
            before = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "riverstone"]
        owner_a_suggestions = [s for s in before if s["owner_id"] == owner_a]
        owner_b_suggestions = [s for s in before if s["owner_id"] == owner_b]
        self.assertEqual(len(owner_a_suggestions), 1)
        self.assertEqual(owner_a_suggestions[0]["txn_count"], 102)
        self.assertEqual(len(owner_b_suggestions), 2)
        self.assertTrue(all(s["needs_resolution"] for s in owner_b_suggestions))

        with self._use_db_path():
            refine_system_rule_suggestion_match(BatchRuleSuggestionMatchRefineRequest(
                source_suggestions=[
                    {
                        "id": suggestion["id"],
                        "merchant_label": suggestion["merchant_label"],
                        "target_category_id": suggestion["target_category_id"],
                        "target_category_name": suggestion["target_category_name"],
                        "owner_id": suggestion["owner_id"],
                        "owner_name": suggestion["owner_name"],
                        "source_row_ids": suggestion["source_row_ids"],
                    }
                    for suggestion in owner_b_suggestions
                ],
                keyword="renewal",
                owner_id=owner_b,
                match_source_text=True,
            ))
            after = get_system_rule_suggestions("")["suggestions"]

        payment_suggestions = [
            s for s in after
            if s["keyword"] == "riverstone" and s["target_category_id"] == payment
        ]
        self.assertEqual(len(payment_suggestions), 1)
        self.assertEqual(payment_suggestions[0]["txn_count"], 156)
        self.assertIsNone(payment_suggestions[0]["owner_id"])
        membership_suggestions = [
            s for s in after
            if s["keyword"] == "renewal" and s["target_category_id"] == membership
        ]
        self.assertEqual(len(membership_suggestions), 1)
        self.assertEqual(membership_suggestions[0]["txn_count"], 1)
        self.assertEqual(membership_suggestions[0]["owner_id"], owner_b)

    def test_accepting_refined_split_keeps_followup_pending_with_its_own_rows(self):
        owner_a = str(uuid.uuid4())
        owner_b = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.executemany(
                "INSERT INTO owner (id, name) VALUES (?, ?)",
                [(owner_a, "Owner A"), (owner_b, "Owner B")],
            )
        account_a = self._insert_account("Owner A Card", owner_a)
        account_b = self._insert_account("Owner B Card", owner_b)
        pharmacy = self._insert_expense_leaf("FixturePharmacy")
        batch_id = self._insert_import_batch()

        for _ in range(3):
            self._insert_import_transaction(
                batch_id=batch_id,
                account_id=account_a,
                category_id=pharmacy,
                imported_category="FixturePharmacy",
                merchant_name="Walgreens",
                amount=25,
            )
        for _ in range(2):
            self._insert_import_transaction(
                batch_id=batch_id,
                account_id=account_b,
                category_id=pharmacy,
                imported_category="FixturePharmacy",
                merchant_name="WALGREENS #13081",
                amount=25,
            )

        with self._use_db_path():
            before = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "walgreens"]
        self.assertEqual(len(before), 1)
        self.assertEqual(before[0]["txn_count"], 5)

        with self._use_db_path():
            refine_system_rule_suggestion_match(BatchRuleSuggestionMatchRefineRequest(
                source_suggestions=[
                    {
                        "id": before[0]["id"],
                        "merchant_label": before[0]["merchant_label"],
                        "target_category_id": before[0]["target_category_id"],
                        "target_category_name": before[0]["target_category_name"],
                        "source_row_ids": before[0]["source_row_ids"],
                    }
                ],
                keyword="walgreens",
                owner_id=owner_a,
            ))
            split = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "walgreens"]

        refined = [s for s in split if not _is_remainder(s)]
        followups = [s for s in split if _is_remainder(s)]
        self.assertEqual(len(refined), 1)
        self.assertEqual(len(followups), 1)
        self.assertEqual(refined[0]["owner_id"], owner_a)
        self.assertEqual(refined[0]["txn_count"], 3)
        self.assertEqual(followups[0]["txn_count"], 2)
        # The two chunks carry different sampled labels ("Walgreens" / "WALGREENS #13081"); the split root
        # still holds them in one working set.
        self.assertNotEqual(refined[0]["merchant_label"].lower(), followups[0]["merchant_label"].lower())
        self.assertEqual(refined[0]["review_group_id"], followups[0]["review_group_id"])

        with self._use_db_path(), get_db() as conn:
            conn.executemany(
                "UPDATE txn SET category_source = 'rule', category_overridden = 0 WHERE id = ?",
                [(row_id,) for row_id in refined[0]["source_row_ids"]],
            )
            conn.commit()

        with self._use_db_path():
            _record_review(RuleSuggestionReviewUpdate(
                suggestion_id=refined[0]["id"],
                status="accepted",
                rule_id="fixture-rule-id",
                created_rule_id="fixture-rule-id",
                merchant_label=refined[0]["merchant_label"],
                target_category_id=refined[0]["target_category_id"],
                target_category_name=refined[0]["target_category_name"],
                keyword=refined[0]["keyword"],
                owner_id=refined[0]["owner_id"],
                source_row_ids=refined[0]["source_row_ids"],
                txn_count=refined[0]["txn_count"],
                latest_txn_date=refined[0]["latest_txn_date"],
            ))
            after = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "walgreens"]

        accepted = [s for s in after if s["review_status"] == "accepted"]
        pending = [s for s in after if s["review_status"] == "pending"]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["id"], refined[0]["id"])
        self.assertEqual(accepted[0]["owner_id"], owner_a)
        self.assertEqual(accepted[0]["txn_count"], 3)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["partition"]["split_root_id"], refined[0]["id"])
        self.assertEqual(pending[0]["txn_count"], 2)
        self.assertEqual(accepted[0]["review_group_id"], pending[0]["review_group_id"])

    def test_partial_accept_followup_stays_with_its_card_when_the_remainder_regenerates_under_another_scope(self):
        # Owner B's rows are owner-scoped only because owner A files the merchant elsewhere. The leftover of a
        # stricter accept is regenerated from B's rows alone, so it comes back global — under an id that is
        # not the accepted card's — and must still render in the accepted card's working set.
        owner_a = str(uuid.uuid4())
        owner_b = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.executemany(
                "INSERT INTO owner (id, name) VALUES (?, ?)",
                [(owner_a, "Owner A"), (owner_b, "Owner B")],
            )
        account_a = self._insert_account("Owner A Card", owner_a)
        account_b = self._insert_account("Owner B Card", owner_b)
        pharmacy = self._insert_expense_leaf("FixturePharmacyScope")
        household = self._insert_expense_leaf("FixtureHouseholdScope")
        batch_id = self._insert_import_batch()
        for _ in range(2):
            self._insert_import_transaction(
                batch_id=batch_id, account_id=account_a, category_id=household,
                imported_category="FixtureHouseholdScope", merchant_name="Northgate Drug", amount=25,
            )
        for amount in (10, 20, 20):
            self._insert_import_transaction(
                batch_id=batch_id, account_id=account_b, category_id=pharmacy,
                imported_category="FixturePharmacyScope", merchant_name="Northgate Drug", amount=amount,
            )

        with self._use_db_path():
            before = [s for s in get_system_rule_suggestions("")["suggestions"] if s["owner_id"] == owner_b]
            self.assertEqual(len(before), 1)
            accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                before[0]["id"],
                before[0]["source_row_ids"],
                {"keyword": "northgate drug", "category_id": pharmacy, "owner_id": owner_b, "amount_min": 10, "amount_max": 10},
            )]))
            after = get_system_rule_suggestions("")["suggestions"]

        accepted = next(s for s in after if s["id"] == before[0]["id"])
        followup = next(s for s in after if s["review_status"] == "pending" and s["target_category_id"] == pharmacy)
        self.assertEqual(accepted["review_status"], "accepted")
        self.assertIsNone(followup["owner_id"])
        self.assertEqual(followup["txn_count"], 2)
        self.assertFalse(followup["id"].startswith(f"{accepted['id']}:"))
        self.assertEqual(followup["review_group_id"], accepted["review_group_id"])

    def _two_owners_with_rows(self, merchant: str, category_a: str, category_b: str) -> tuple[str, str]:
        owner_a, owner_b = str(uuid.uuid4()), str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.executemany("INSERT INTO owner (id, name) VALUES (?, ?)", [(owner_a, "Owner A"), (owner_b, "Owner B")])
        batch_id = self._insert_import_batch()
        for owner_id, account_name, category_id in ((owner_a, "Owner A Card", category_a), (owner_b, "Owner B Card", category_b)):
            account_id = self._insert_account(account_name, owner_id)
            for _ in range(2):
                self._insert_import_transaction(
                    batch_id=batch_id, account_id=account_id, category_id=category_id,
                    imported_category=category_id, merchant_name=merchant, amount=30,
                )
        return owner_a, owner_b

    def test_accepting_one_owners_rule_leaves_the_other_owners_suggestion_owner_scoped(self):
        # The regression: once owner A's rule claimed A's rows, B's suggestion looked single-owner and came
        # back global, a rule that would overlap A's.
        hardware, garden = self._insert_expense_leaf("FixtureHardware"), self._insert_expense_leaf("FixtureGarden")
        owner_a, owner_b = self._two_owners_with_rows("Larkspur Supply", hardware, garden)

        with self._use_db_path():
            before = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "larkspur supply"]
            self.assertEqual({s["owner_id"] for s in before}, {owner_a, owner_b})
            owner_a_suggestion = next(s for s in before if s["owner_id"] == owner_a)
            accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                owner_a_suggestion["id"],
                owner_a_suggestion["source_row_ids"],
                {"keyword": "larkspur supply", "category_id": hardware, "owner_id": owner_a},
            )]))
            after = get_system_rule_suggestions("")["suggestions"]

        pending = [s for s in after if s["keyword"] == "larkspur supply" and s["review_status"] == "pending"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["owner_id"], owner_b)
        self.assertEqual(pending[0]["target_category_id"], garden)
        self.assertNotIn("__global__", pending[0]["conflict_group_id"] or "")

    def test_a_merchant_shared_files_differently_is_suggested_for_the_shared_account(self):
        # A rule cannot be limited to Shared, so accepting its suggestion has to make an account's rule, and
        # that rule has to keep the other owner's suggestion limited to that owner.
        hardware, garden = self._insert_expense_leaf("FixtureHardware"), self._insert_expense_leaf("FixtureGarden")
        owner_a, owner_b = self._two_owners_with_rows("Larkspur Supply", hardware, garden)
        with self._use_db_path(), get_db() as conn:
            conn.execute("UPDATE account SET owner_id = ? WHERE owner_id = ?", (SHARED_OWNER_ID, owner_b))
            joint = conn.execute("SELECT id FROM account WHERE owner_id = ?", (SHARED_OWNER_ID,)).fetchone()["id"]

        with self._use_db_path():
            before = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "larkspur supply"]
            shared = next(s for s in before if s["target_category_id"] == garden)
            accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                shared["id"], shared["source_row_ids"],
                {"keyword": "larkspur supply", "category_id": garden, "owner_id": shared["owner_id"], "account_id": shared["account_id"]},
            )]))
            after = [s for s in get_system_rule_suggestions("")["suggestions"]
                     if s["keyword"] == "larkspur supply" and s["review_status"] == "pending"]

        self.assertEqual({(s["owner_id"], s["account_id"]) for s in before}, {(owner_a, None), (None, joint)})
        self.assertEqual([(s["owner_id"], s["target_category_id"]) for s in after], [(owner_a, hardware)])

    def test_the_owner_filter_shows_the_decisions_made_on_owner_scoped_suggestions(self):
        # The reported case: both owners' suggestions deferred in the unfiltered view came back pending under
        # an owner filter, because one owner's rows alone made the merchant look single-owner.
        hardware, garden = self._insert_expense_leaf("FixtureHardware"), self._insert_expense_leaf("FixtureGarden")
        owner_a, owner_b = self._two_owners_with_rows("Larkspur Supply", hardware, garden)

        with self._use_db_path():
            unfiltered = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "larkspur supply"]
            set_system_rule_suggestion_status(RuleSuggestionStatusRequest(
                items=[{"suggestion_id": s["id"], "source_row_ids": s["source_row_ids"], "keyword": s["keyword"]} for s in unfiltered],
                status="skipped",
            ))
            filtered = [s for s in get_system_rule_suggestions(owner_a)["suggestions"] if s["keyword"] == "larkspur supply"]

        self.assertEqual({s["owner_id"] for s in unfiltered}, {owner_a, owner_b})
        self.assertEqual([(s["id"], s["review_status"]) for s in filtered],
                         [(s["id"], "skipped") for s in unfiltered if s["owner_id"] == owner_a])

    def test_the_owner_filter_shows_a_global_suggestion_whole_with_its_decision(self):
        hardware = self._insert_expense_leaf("FixtureHardware")
        owner_a, _owner_b = self._two_owners_with_rows("Larkspur Supply", hardware, hardware)

        with self._use_db_path():
            before = [s for s in get_system_rule_suggestions(owner_a)["suggestions"] if s["keyword"] == "larkspur supply"]
            accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                before[0]["id"], before[0]["source_row_ids"], {"keyword": "larkspur supply", "category_id": hardware},
            )]))
            after = [s for s in get_system_rule_suggestions(owner_a)["suggestions"] if s["keyword"] == "larkspur supply"]

        self.assertEqual(len(before), 1)
        self.assertIsNone(before[0]["owner_id"])
        # Every owner's rows, since accepting it makes a rule for all of them.
        self.assertEqual(before[0]["txn_count"], 4)
        self.assertEqual([(s["id"], s["review_status"]) for s in after], [(before[0]["id"], "accepted")])

    def test_an_owner_scoped_rule_with_the_same_category_does_not_scope_the_suggestion(self):
        # The other side of the fix: folding existing rules in must not owner-scope a keyword every owner
        # files the same way.
        hardware = self._insert_expense_leaf("FixtureHardware")
        owner_a, _owner_b = self._two_owners_with_rows("Larkspur Supply", hardware, hardware)
        with self._use_db_path(), get_db() as conn:
            conn.execute(
                "INSERT INTO category_rule (id, category_id, keyword, owner_id) VALUES (?, ?, 'larkspur supply', ?)",
                (str(uuid.uuid4()), hardware, owner_a),
            )

        with self._use_db_path():
            suggestions = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "larkspur supply"]

        self.assertEqual(len(suggestions), 1)
        self.assertIsNone(suggestions[0]["owner_id"])

    def test_a_rule_in_the_trash_does_not_scope_another_owners_suggestion(self):
        hardware, garden = self._insert_expense_leaf("FixtureHardware"), self._insert_expense_leaf("FixtureGarden")
        owner_a, owner_b = self._two_owners_with_rows("Larkspur Supply", hardware, hardware)
        rule_id = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.execute("DELETE FROM txn WHERE account_id IN (SELECT id FROM account WHERE owner_id = ?)", (owner_b,))
            conn.execute(
                "INSERT INTO category_rule (id, category_id, keyword, owner_id) VALUES (?, ?, 'larkspur supply', ?)",
                (rule_id, garden, owner_b),
            )

        def scoped_to():
            with self._use_db_path():
                return [s["owner_id"] for s in get_system_rule_suggestions("")["suggestions"]
                        if s["keyword"] == "larkspur supply"]

        self.assertEqual(scoped_to(), [owner_a])
        with self._use_db_path(), get_db() as conn:
            conn.execute("UPDATE category_rule SET deleted_at = '2026-01-01T00:00:00Z' WHERE id = ?", (rule_id,))
        self.assertEqual(scoped_to(), [None])

    def test_review_group_precedence_is_split_root_then_conflict_keyword_then_label_then_keyword(self):
        suggestions = [
            {"id": "walgreens:__global__:pharmacy", "merchant_label": "Walgreens", "keyword": "walgreens"},
            {
                "id": "walgreens:__global__:pharmacy:followup:walgreens:__global__:seed",
                "merchant_label": "WALGREENS #13081",
                "keyword": "walgreens",
                "partition": {
                    "kind": "remainder",
                    "origin_id": "walgreens:__global__:seed",
                    "split_root_id": "walgreens:__global__:pharmacy",
                },
            },
            # A conflict set whose sampled labels differ, beside a broad sibling of the same merchant.
            {"id": "7-eleven:owner-a:fuel", "merchant_label": "7-Eleven Store 402", "keyword": "7-eleven",
             "conflict_group_id": "7-eleven:owner-a"},
            {"id": "7-eleven:owner-a:food", "merchant_label": "Quick Stop", "keyword": "7-eleven",
             "conflict_group_id": "7-eleven:owner-a"},
            {"id": "7-eleven:__global__:general", "merchant_label": "  7-ELEVEN ", "keyword": "7-eleven"},
            # A refined partition's conflict group names a suggestion id, not a keyword, so its members
            # group by label.
            {"id": "riverstone:__global__:dues", "merchant_label": "Riverstone", "keyword": "riverstone renewal",
             "conflict_group_id": "riverstone:__global__:seed:refined", "partition": {"kind": "refined"}},
            {"id": "riverstone:__global__:card", "merchant_label": "Riverstone", "keyword": "riverstone"},
            {"id": "no-label", "merchant_label": None, "keyword": "  Stop   & Shop  "},
            {"id": "nothing", "merchant_label": "", "keyword": ""},
        ]
        _assign_rule_suggestion_review_groups(suggestions)
        groups = {s["id"]: s["review_group_id"] for s in suggestions}

        self.assertEqual(groups["walgreens:__global__:pharmacy"], "split:walgreens:__global__:pharmacy")
        self.assertEqual(groups["walgreens:__global__:pharmacy:followup:walgreens:__global__:seed"], "split:walgreens:__global__:pharmacy")
        self.assertEqual(groups["7-eleven:owner-a:fuel"], "merchant:7-eleven")
        self.assertEqual(groups["7-eleven:owner-a:food"], "merchant:7-eleven")
        self.assertEqual(groups["7-eleven:__global__:general"], "merchant:7-eleven")
        self.assertEqual(groups["riverstone:__global__:dues"], "merchant:riverstone")
        self.assertEqual(groups["riverstone:__global__:card"], "merchant:riverstone")
        self.assertEqual(groups["no-label"], "keyword:stop & shop")
        self.assertEqual(groups["nothing"], "suggestion:nothing")

        # Without its remainder in the list, a card is not a split and groups by label again.
        alone = [{"id": "walgreens:__global__:pharmacy", "merchant_label": "Walgreens", "keyword": "walgreens"}]
        _assign_rule_suggestion_review_groups(alone)
        self.assertEqual(alone[0]["review_group_id"], "merchant:walgreens")

    def test_broadening_refined_match_rejoins_canonical_conflict_generation(self):
        owner_a = str(uuid.uuid4())
        owner_b = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.executemany(
                "INSERT INTO owner (id, name) VALUES (?, ?)",
                [(owner_a, "Owner A"), (owner_b, "Owner B")],
            )
        account_a = self._insert_account("Owner A Card", owner_a)
        account_b = self._insert_account("Owner B Card", owner_b)
        payment = self._insert_expense_leaf("FixtureCardPaymentBroaden")
        membership = self._insert_expense_leaf("FixtureMembershipBroaden")
        batch_id = self._insert_import_batch()

        for _ in range(102):
            self._insert_import_transaction(
                batch_id=batch_id,
                account_id=account_a,
                category_id=payment,
                imported_category="FixtureCardPaymentBroaden",
                merchant_name="Riverstone",
                amount=100,
            )
        for _ in range(54):
            self._insert_import_transaction(
                batch_id=batch_id,
                account_id=account_b,
                category_id=payment,
                imported_category="FixtureCardPaymentBroaden",
                merchant_name="Riverstone",
                amount=100,
            )
        self._insert_import_transaction(
            batch_id=batch_id,
            account_id=account_b,
            category_id=membership,
            imported_category="FixtureMembershipBroaden",
            merchant_name="Riverstone",
            amount=100,
            import_evidence_json=json.dumps({
                "description": {"value": "annual renewal membership fee"},
            }),
        )

        with self._use_db_path():
            initial = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "riverstone"]
        owner_b_suggestions = [s for s in initial if s["owner_id"] == owner_b]
        self.assertEqual(len(owner_b_suggestions), 2)

        with self._use_db_path():
            refine_system_rule_suggestion_match(BatchRuleSuggestionMatchRefineRequest(
                source_suggestions=[
                    {
                        "id": suggestion["id"],
                        "merchant_label": suggestion["merchant_label"],
                        "target_category_id": suggestion["target_category_id"],
                        "target_category_name": suggestion["target_category_name"],
                        "owner_id": suggestion["owner_id"],
                        "owner_name": suggestion["owner_name"],
                        "source_row_ids": suggestion["source_row_ids"],
                    }
                    for suggestion in owner_b_suggestions
                ],
                keyword="renewal",
                owner_id=owner_b,
                match_source_text=True,
            ))
            narrowed = get_system_rule_suggestions("")["suggestions"]

        narrowed_membership = [
            s for s in narrowed
            if s["keyword"] == "renewal" and s["target_category_id"] == membership
        ]
        self.assertEqual(len(narrowed_membership), 1)
        self.assertEqual(narrowed_membership[0]["txn_count"], 1)
        self.assertEqual(narrowed_membership[0]["partition"]["kind"], "refined")

        with self._use_db_path():
            refine_system_rule_suggestion_match(BatchRuleSuggestionMatchRefineRequest(
                source_suggestions=[
                    {
                        "id": narrowed_membership[0]["id"],
                        "merchant_label": narrowed_membership[0]["merchant_label"],
                        "target_category_id": narrowed_membership[0]["target_category_id"],
                        "target_category_name": narrowed_membership[0]["target_category_name"],
                        "owner_id": narrowed_membership[0]["owner_id"],
                        "owner_name": narrowed_membership[0]["owner_name"],
                        "source_row_ids": narrowed_membership[0]["source_row_ids"],
                    }
                ],
                keyword="riverstone",
                owner_id=owner_b,
            ))
            broadened = [s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "riverstone"]

        self.assertEqual(len(broadened), 3)
        owner_a_payment = [
            s for s in broadened
            if s["target_category_id"] == payment and s["owner_id"] == owner_a
        ]
        owner_b_conflict = [s for s in broadened if s["owner_id"] == owner_b]
        self.assertEqual(len(owner_a_payment), 1)
        self.assertFalse(owner_a_payment[0]["needs_resolution"])
        self.assertEqual(owner_a_payment[0]["txn_count"], 102)
        self.assertEqual(len(owner_b_conflict), 2)
        self.assertTrue(all(s["needs_resolution"] for s in owner_b_conflict))
        self.assertEqual({s["target_category_id"] for s in owner_b_conflict}, {payment, membership})
        self.assertEqual({s["txn_count"] for s in owner_b_conflict}, {1, 54})

    def test_a_scoped_rule_apply_covers_listed_rows_and_skips_manual(self):
        account_id = self._insert_account("Card")
        streaming = self._insert_expense_leaf("FixtureStreaming2")
        other = self._insert_expense_leaf("FixtureOther")
        batch_id = self._insert_import_batch()
        src1 = self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=other, merchant_name="Zorptech Widgets", amount=-15.99)
        src2 = self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=other, merchant_name="Zorptech Widgets", amount=-15.99)
        preserved = self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=other, merchant_name="Zorptech Widgets", amount=-15.99)
        bystander = self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=other, merchant_name="Zorptech Widgets", amount=-15.99)
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET category_source = 'manual', category_overridden = 1 WHERE id = ?",
                    (preserved,),
                )

        with self._use_db_path():
            created = create_rule(RuleCreate(keyword="zorptech widgets", category_id=streaming))
            self.assertEqual(created["status"], "created")
            # Accept applies to exactly the suggestion's own rows — and even though we list the preserved
            # row, preserve_manual leaves it alone; the bystander row isn't listed at all.
            with get_db() as conn:
                _apply_rule_to_existing(
                    conn, created["id"], preserve_manual=True, txn_ids=[src1, src2, preserved],
                )
            with get_db() as conn:
                cats = {
                    row["id"]: (row["category_id"], row["category_source"])
                    for row in conn.execute("SELECT id, category_id, category_source FROM txn").fetchall()
                }

        self.assertEqual(cats[src1], (streaming, "rule"))
        self.assertEqual(cats[src2], (streaming, "rule"))
        # The Preserved (manual) row is untouched even though it was in the apply set.
        self.assertEqual(cats[preserved], (other, "manual"))
        # The row that wasn't part of this suggestion is left alone, not reassigned.
        self.assertEqual(cats[bystander], (other, "import"))

    def test_rule_create_preserves_all_editor_actions_and_match_scope(self):
        owner_id = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.execute("INSERT INTO owner (id, name) VALUES (?, ?)", (owner_id, "Rule Owner"))
        account_id = self._insert_account("Rule Card", owner_id)
        category_id = self._insert_expense_leaf("FixtureRuleActions")
        tag_id = self._insert_tag("FixtureRuleTag")

        with self._use_db_path():
            created = create_rule(RuleCreate(
                keyword="Example Merchant",
                category_id=category_id,
                amount_min=10.0,
                amount_max=25.0,
                debit_credit="debit",
                clean_name="Example Clean Name",
                owner_id=owner_id,
                account_id=account_id,
                tag_ids=[tag_id],
                match_source_text=True,
            ))
            with get_db() as conn:
                rule = conn.execute(
                    """
                    SELECT keyword, category_id, amount_min, amount_max, debit_credit, clean_name,
                           owner_id, account_id, match_source_text
                    FROM category_rule
                    WHERE id = ?
                    """,
                    (created["id"],),
                ).fetchone()
                rule_tag_ids = [
                    row["tag_id"]
                    for row in conn.execute("SELECT tag_id FROM rule_tag WHERE rule_id = ?", (created["id"],)).fetchall()
                ]

        self.assertEqual(created["status"], "created")
        self.assertEqual(rule["keyword"], "example merchant")
        self.assertEqual(rule["category_id"], category_id)
        self.assertEqual(rule["amount_min"], 10.0)
        self.assertEqual(rule["amount_max"], 25.0)
        self.assertEqual(rule["debit_credit"], "debit")
        self.assertEqual(rule["clean_name"], "Example Clean Name")
        self.assertEqual(rule["owner_id"], owner_id)
        self.assertEqual(rule["account_id"], account_id)
        self.assertEqual(rule["match_source_text"], 1)
        self.assertEqual(rule_tag_ids, [tag_id])


    def test_matches_report_scopes_to_row_ids_when_provided(self):
        # The report must show exactly the card's own rows when given row_ids, not every same-keyword row,
        # so a generic suggestion's report doesn't sweep in rows owned by other (e.g. discarded) suggestions.
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("FixtureBillPay")
        batch_id = self._insert_import_batch()
        r1 = self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=leaf, merchant_name="Zorptech Bill", amount=-10.0)
        r2 = self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=leaf, merchant_name="Zorptech Bill", amount=-20.0)
        self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=leaf, merchant_name="Zorptech Bill", amount=-30.0)

        with self._use_db_path():
            full = get_system_rule_suggestion_matches(BatchRuleSuggestionMatchRequest(keyword="Zorptech Bill"))
            scoped = get_system_rule_suggestion_matches(BatchRuleSuggestionMatchRequest(keyword="Zorptech Bill", row_ids=[r1, r2]))

        self.assertEqual(full["count"], 3)
        self.assertEqual(scoped["count"], 2)
        self.assertEqual({row["id"] for row in scoped["transactions"]}, {r1, r2})

    def test_matches_report_honors_source_text_matching(self):
        # A refined suggestion can use a keyword that appears only in imported source detail, not in the
        # merchant name. Accepted suggestion rows are rule-owned, so a scoped matching-row report must
        # use the stored row ids plus the same opt-in matcher or the card says "1 row" while the report
        # opens empty.
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("FixtureMembershipReport")
        batch_id = self._insert_import_batch()
        row_id = self._insert_import_transaction(
            batch_id=batch_id,
            account_id=account_id,
            category_id=leaf,
            merchant_name="Example Card",
            amount=-95.0,
            import_evidence_json=json.dumps({
                "description": {"value": "annual renewal membership fee"},
            }),
        )

        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET category_source = 'rule', category_overridden = 0 WHERE id = ?",
                    (row_id,),
                )
            without_source_text = get_system_rule_suggestion_matches(BatchRuleSuggestionMatchRequest(
                keyword="renewal",
                row_ids=[row_id],
            ))
            with_source_text = get_system_rule_suggestion_matches(BatchRuleSuggestionMatchRequest(
                keyword="renewal",
                match_source_text=True,
                row_ids=[row_id],
            ))

        self.assertEqual(without_source_text["count"], 0)
        self.assertEqual(with_source_text["count"], 1)
        self.assertEqual(with_source_text["transactions"][0]["id"], row_id)

    def test_scoped_matches_report_includes_rule_owned_rows_for_system_batch_and_profile(self):
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("FixtureMembershipAllContexts")
        profile_id = self._insert_import_profile()
        batch_id = self._insert_import_batch()
        self._assign_batch_to_profile(batch_id, profile_id)
        row_id = self._insert_import_transaction(
            batch_id=batch_id,
            account_id=account_id,
            category_id=leaf,
            merchant_name="Example Card",
            amount=-95.0,
            import_evidence_json=json.dumps({
                "description": {"value": "annual renewal membership fee"},
            }),
        )

        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET category_source = 'rule', category_overridden = 0 WHERE id = ?",
                    (row_id,),
                )
            request = BatchRuleSuggestionMatchRequest(
                keyword="renewal",
                match_source_text=True,
                row_ids=[row_id],
            )
            results = [
                get_system_rule_suggestion_matches(request),
                get_batch_rule_suggestion_matches(batch_id, request),
                get_profile_rule_suggestion_matches(profile_id, request),
            ]

        self.assertEqual([result["count"] for result in results], [1, 1, 1])
        self.assertEqual(
            [{row["id"] for row in result["transactions"]} for result in results],
            [{row_id}, {row_id}, {row_id}],
        )

    # --- review scopes -----------------------------------------------------------------------------
    # The same review runs against three stores — one batch's snapshot, a profile's column map, and the
    # system workflow state — each over its own row population. A scope reading another's rows or writing
    # another's store is silent (the page still renders plausible cards), so every endpoint family is
    # driven through every scope over populations that differ, and each store is checked in isolation.

    def test_every_review_scope_reads_its_own_rows_and_writes_its_own_store(self):
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("FixtureScopeMarket")
        profile_id = self._insert_import_profile("Scope Profile")
        batch_id = self._insert_import_batch()
        sibling_batch_id = self._insert_import_batch()
        outside_batch_id = self._insert_import_batch()
        self._assign_batch_to_profile(batch_id, profile_id)
        self._assign_batch_to_profile(sibling_batch_id, profile_id)

        def add_rows(target_batch_id, amounts):
            return [
                self._insert_import_transaction(
                    batch_id=target_batch_id,
                    account_id=account_id,
                    category_id=leaf,
                    imported_category="FixtureScopeMarket",
                    merchant_name="Harborline Market",
                    amount=amount,
                )
                for amount in amounts
            ]

        batch_rows = add_rows(batch_id, [20, 20, 35])
        sibling_rows = add_rows(sibling_batch_id, [20])
        outside_rows = add_rows(outside_batch_id, [20])

        scopes = {
            "batch": {
                "rows": set(batch_rows),
                "get": lambda: get_batch_rule_suggestions(batch_id, None),
                "accept": lambda body: accept_batch_rule_suggestions(batch_id, body),
                "undo": lambda body: undo_batch_rule_suggestion_action(batch_id, body),
                "clear": lambda body: clear_batch_rule_suggestions(batch_id, body),
                "restore": lambda trash_id: restore_batch_rule_suggestion_trash_set(batch_id, trash_id),
                "refine": lambda body: refine_batch_rule_suggestion_match(batch_id, body),
                "matches": lambda body: get_batch_rule_suggestion_matches(batch_id, body),
                "identity": {"batch_id": batch_id, "filename": "fixture.csv"},
            },
            "profile": {
                "rows": set(batch_rows + sibling_rows),
                "get": lambda: get_profile_rule_suggestions(profile_id, None),
                "accept": lambda body: accept_profile_rule_suggestions(profile_id, body),
                "undo": lambda body: undo_profile_rule_suggestion_action(profile_id, body),
                "clear": lambda body: clear_profile_rule_suggestions(profile_id, body),
                "restore": lambda trash_id: restore_profile_rule_suggestion_trash_set(profile_id, trash_id),
                "refine": lambda body: refine_profile_rule_suggestion_match(profile_id, body),
                "matches": lambda body: get_profile_rule_suggestion_matches(profile_id, body),
                "identity": {"profile_id": profile_id, "profile_name": "Scope Profile"},
            },
            "system": {
                "rows": set(batch_rows + sibling_rows + outside_rows),
                "get": lambda: get_system_rule_suggestions(None),
                "accept": accept_system_rule_suggestions,
                "undo": undo_system_rule_suggestion_action,
                "clear": clear_system_rule_suggestions,
                "restore": restore_system_rule_suggestion_trash_set,
                "refine": refine_system_rule_suggestion_match,
                "matches": get_system_rule_suggestion_matches,
                "identity": {},
            },
        }

        def stored(scope_name):
            with get_db() as conn:
                if scope_name == "batch":
                    raw = conn.execute("SELECT config_snapshot FROM import_batch WHERE id = ?", (batch_id,)).fetchone()[0]
                    return json.loads(raw or "{}").get(RULE_SUGGESTION_REVIEW_KEY) or {}
                if scope_name == "profile":
                    raw = conn.execute("SELECT column_map FROM csv_import_profile WHERE id = ?", (profile_id,)).fetchone()[0]
                    return json.loads(raw or "{}").get(RULE_SUGGESTION_REVIEW_KEY) or {}
                return _get_system_rule_suggestion_review_state(conn)

        with self._use_db_path():
            for name, scope in scopes.items():
                with self.subTest(scope=name):
                    # Nothing an earlier scope did may have reached this scope's store.
                    self.assertEqual(stored(name).get("statuses") or {}, {})

                    suggestions = [s for s in scope["get"]()["suggestions"] if s["keyword"] == "harborline market"]
                    self.assertEqual(len(suggestions), 1)
                    suggestion = suggestions[0]
                    self.assertEqual(set(suggestion["source_row_ids"]), scope["rows"])
                    self.assertIn(suggestion["id"], stored(name)["suggestions"])

                    matches = scope["matches"](BatchRuleSuggestionMatchRequest(keyword="harborline market"))
                    self.assertEqual({row["id"] for row in matches["transactions"]}, scope["rows"])
                    for key, value in scope["identity"].items():
                        self.assertEqual(matches[key], value)

                    # A stricter accept claims only the row its matcher reaches and leaves a follow-up built
                    # from this scope's other rows.
                    accepted = scope["accept"](RuleSuggestionAcceptRequest(items=[self._accept_item(
                        suggestion["id"],
                        suggestion["source_row_ids"],
                        {"keyword": "harborline market", "category_id": leaf, "amount_min": 30, "amount_max": 40},
                    )]))
                    self.assertEqual(
                        self._sources(scope["rows"]),
                        {row_id: "rule" if row_id == batch_rows[2] else "import" for row_id in scope["rows"]},
                    )
                    state = stored(name)
                    self.assertEqual(state["statuses"][suggestion["id"]]["status"], "accepted")
                    followups = [entry for entry in state["suggestions"].values() if _is_remainder(entry)]
                    self.assertEqual(len(followups), 1)
                    self.assertEqual(set(followups[0]["source_row_ids"]), scope["rows"] - {batch_rows[2]})

                    cleared = scope["clear"](RuleSuggestionClearRequest(status="accepted"))
                    self.assertEqual(cleared["cleared_count"], 1)
                    self.assertEqual(len(stored(name)["trash_sets"]), 1)
                    scope["restore"](cleared["trash_sets"][0]["id"])
                    state = stored(name)
                    self.assertEqual(state["trash_sets"], [])
                    self.assertEqual(state["statuses"][suggestion["id"]]["status"], "accepted")

                    followup_id, followup = next(
                        (entry_id, entry) for entry_id, entry in state["suggestions"].items() if _is_remainder(entry)
                    )
                    scope["refine"](BatchRuleSuggestionMatchRefineRequest(
                        source_suggestions=[{"id": followup_id, "source_row_ids": followup["source_row_ids"]}],
                        keyword="harborline market",
                        amount_min=20,
                        amount_max=20,
                    ))
                    overrides = [
                        entry for entry in stored(name)["suggestions"].values()
                        if (entry.get("partition") or {}).get("kind") == "refined"
                    ]
                    self.assertEqual(len(overrides), 1)
                    self.assertEqual(set(overrides[0]["source_row_ids"]), scope["rows"] - {batch_rows[2]})

                    # Undo reverses the accept through the same scope, so the next scope starts from import rows.
                    scope["undo"](RuleSuggestionUndoRequest(**accepted["undo"]))
                    self.assertEqual(set(self._sources(scope["rows"]).values()), {"import"})
                    self.assertNotIn(suggestion["id"], stored(name)["statuses"])

            missing = str(uuid.uuid4())
            with self.assertRaises(HTTPException) as batch_missing:
                get_batch_rule_suggestions(missing, None)
            self.assertEqual(batch_missing.exception.status_code, 404)
            with self.assertRaises(HTTPException) as profile_missing:
                set_profile_rule_suggestion_status(
                    missing,
                    RuleSuggestionStatusRequest(items=[{"suggestion_id": "any"}], status="skipped"),
                )
            self.assertEqual(profile_missing.exception.status_code, 404)

    def test_generated_suggestion_carries_latest_txn_date(self):
        # The look-back lens hides stale suggestions by recency, so each suggestion must report the most
        # recent date among the rows it was generated from.
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("Zorptech Monthly")
        batch_id = self._insert_import_batch()
        self._seed_monthly_import_transactions(
            batch_id=batch_id, account_id=account_id, category_id=leaf,
            merchant_name="Zorptech Monthly", amounts=[-9.99] * 6, start_year=2025,
        )

        with self._use_db_path():
            result = get_system_rule_suggestions("")

        sugg = [s for s in result["suggestions"] if s["keyword"] == "zorptech monthly"]
        self.assertEqual(len(sugg), 1)
        # 6 monthly rows from 2025-01-15 .. 2025-06-15 → newest is 2025-06-15.
        self.assertEqual(sugg[0]["latest_txn_date"], "2025-06-15")

    def test_accepted_suggestion_stays_in_list_after_rows_become_rule_sourced(self):
        # Regression: accepting a suggestion creates a rule and flips its rows to category_source='rule',
        # so they leave the candidate pool and _generate_rule_suggestions no longer rebuilds the
        # suggestion. It must still appear in the response under its accepted status — otherwise the
        # accepted/discarded filters show only the few suggestions whose rows happen to still regenerate
        # while the summary pills count the full reviewed set, so the list and the counts disagree.
        account_id = self._insert_account("Primary Checking")
        category_id = self._insert_expense_leaf("Groceries")
        batch_id = self._insert_import_batch()
        row_ids = [
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=category_id, merchant_name="WHOLEFDS BRKLNE", amount=10.99),
            self._insert_import_transaction(batch_id=batch_id, account_id=account_id, category_id=category_id, merchant_name="WHOLEFDS BRKLNE", amount=20.00),
        ]

        with self._use_db_path():
            pending = [s for s in get_system_rule_suggestions("")["suggestions"] if s["review_status"] == "pending"]
            self.assertEqual(len(pending), 1)
            suggestion = pending[0]

            # Accept it the way the UI does: one action creates the rule, claims the rows (flipping them to
            # category_source='rule') and records the acceptance.
            result = accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                suggestion["id"], suggestion["source_row_ids"], {"keyword": suggestion["keyword"], "category_id": category_id},
            )]))
            created_rule_id = result["undo"]["trash_rule_ids"][0]

            after = get_system_rule_suggestions("")

        with self._use_db_path():
            with get_db() as conn:
                sources = {
                    row["id"]: row["category_source"]
                    for row in conn.execute("SELECT id, category_source FROM txn").fetchall()
                }
        # Guard the precondition: without rule-sourced rows the bug can't reproduce.
        self.assertEqual({sources[row_id] for row_id in row_ids}, {"rule"})

        returned_ids = {s["id"] for s in after["suggestions"]}
        self.assertIn(suggestion["id"], returned_ids)
        accepted = [s for s in after["suggestions"] if s["id"] == suggestion["id"]][0]
        self.assertEqual(accepted["review_status"], "accepted")
        # The accepted rule's id is surfaced so the editor updates that rule in place instead of
        # creating a duplicate when an already-accepted suggestion is edited.
        self.assertEqual(accepted["rule_id"], created_rule_id)

        # The returned list must match the summary pills the UI renders, status for status.
        status_counts = Counter(s["review_status"] for s in after["suggestions"])
        summary = after["review_summary"]
        self.assertEqual(len(after["suggestions"]), summary["total_count"])
        self.assertEqual(status_counts["accepted"], summary["accepted_count"])
        self.assertEqual(status_counts["pending"], summary["pending_count"])
        self.assertEqual(status_counts["discarded"], summary["discarded_count"])


    def test_clear_reviewed_suggestions_moves_whole_status_set_to_restorable_trash(self):
        self._save_review_state({
            "suggestions": {
                "accepted-1": {"keyword": "accepted one", "merchant_label": "Accepted One"},
                "accepted-2": {"keyword": "accepted two", "merchant_label": "Accepted Two"},
                "deferred-1": {"keyword": "deferred one", "merchant_label": "Deferred One"},
                "discarded-1": {"keyword": "discarded one", "merchant_label": "Discarded One"},
                "pending-1": {"keyword": "pending one", "merchant_label": "Pending One"},
            },
            "statuses": {
                "accepted-1": {"status": "accepted", "rule_id": "rule-a"},
                "accepted-2": {"status": "accepted", "rule_id": "rule-b"},
                "deferred-1": {"status": "skipped"},
                "discarded-1": {"status": "discarded"},
            },
        })

        with self._use_db_path():
            result = clear_system_rule_suggestions(RuleSuggestionClearRequest(status="accepted"))

        self.assertEqual(result["cleared_count"], 2)
        self.assertEqual(result["review_summary"]["accepted_count"], 0)
        self.assertEqual(result["review_summary"]["pending_count"], 1)
        self.assertEqual(result["review_summary"]["skipped_count"], 1)
        self.assertEqual(result["review_summary"]["discarded_count"], 1)
        self.assertEqual(len(result["trash_sets"]), 1)
        trash_set = result["trash_sets"][0]
        self.assertEqual(trash_set["status"], "accepted")
        self.assertEqual(trash_set["count"], 2)

        review_state = self._load_review_state()
        self.assertEqual(set(review_state["suggestions"]), {"deferred-1", "discarded-1", "pending-1"})
        self.assertEqual(set(review_state["statuses"]), {"deferred-1", "discarded-1"})
        self.assertEqual(len(review_state["trash_sets"]), 1)

        with self._use_db_path():
            restored = restore_system_rule_suggestion_trash_set(trash_set["id"])

        self.assertEqual(restored["restored_count"], 2)
        self.assertEqual(restored["review_summary"]["accepted_count"], 2)
        self.assertEqual(restored["trash_sets"], [])
        restored_state = self._load_review_state()
        self.assertEqual(set(restored_state["suggestions"]), {"accepted-1", "accepted-2", "deferred-1", "discarded-1", "pending-1"})
        self.assertEqual(restored_state["statuses"]["accepted-1"]["rule_id"], "rule-a")
        self.assertEqual(restored_state["statuses"]["accepted-2"]["rule_id"], "rule-b")

    def test_clearing_rule_suggestions_does_not_touch_live_rules_or_transactions(self):
        account_id = self._insert_account("Primary Checking")
        category_id = self._insert_expense_leaf("Fixture Groceries")
        batch_id = self._insert_import_batch()
        txn_id = self._insert_import_transaction(
            batch_id=batch_id,
            account_id=account_id,
            category_id=category_id,
            merchant_name="Fixture Market",
            amount=12.34,
        )
        rule_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO category_rule (id, category_id, keyword)
                    VALUES (?, ?, 'fixture market')
                    """,
                    (rule_id, category_id),
                )
        self._save_review_state({
            "suggestions": {
                "fixture market": {
                    "keyword": "fixture market",
                    "merchant_label": "Fixture Market",
                    "target_category_id": category_id,
                    "source_row_ids": [txn_id],
                },
            },
            "statuses": {
                "fixture market": {"status": "accepted", "rule_id": rule_id},
            },
        })

        with self._use_db_path():
            clear_system_rule_suggestions(RuleSuggestionClearRequest(status="accepted"))
            with get_db() as conn:
                rule = conn.execute("SELECT id FROM category_rule WHERE id = ?", (rule_id,)).fetchone()
                txn = conn.execute(
                    "SELECT id, category_id, category_source FROM txn WHERE id = ?",
                    (txn_id,),
                ).fetchone()

        self.assertIsNotNone(rule)
        self.assertEqual(txn["category_id"], category_id)
        self.assertEqual(txn["category_source"], "import")

    def test_clear_reviewed_suggestions_can_scope_to_visible_suggestion_ids(self):
        self._save_review_state({
            "suggestions": {
                "visible-accepted": {"keyword": "visible", "merchant_label": "Visible"},
                "hidden-accepted": {"keyword": "hidden", "merchant_label": "Hidden"},
                "visible-discarded": {"keyword": "visible discarded", "merchant_label": "Visible Discarded"},
            },
            "statuses": {
                "visible-accepted": {"status": "accepted"},
                "hidden-accepted": {"status": "accepted"},
                "visible-discarded": {"status": "discarded"},
            },
        })

        with self._use_db_path():
            result = clear_system_rule_suggestions(RuleSuggestionClearRequest(
                status="accepted",
                suggestion_ids=["visible-accepted", "visible-discarded"],
            ))

        self.assertEqual(result["cleared_count"], 1)
        review_state = self._load_review_state()
        self.assertNotIn("visible-accepted", review_state["suggestions"])
        self.assertIn("hidden-accepted", review_state["suggestions"])
        self.assertIn("visible-discarded", review_state["suggestions"])
        self.assertEqual(review_state["summary"]["accepted_count"], 1)
        self.assertEqual(review_state["summary"]["discarded_count"], 1)

    def test_cleared_discarded_suggestions_do_not_regenerate_as_pending(self):
        account_id = self._insert_account("Primary Checking")
        category_id = self._insert_expense_leaf("Fixture Utilities")
        batch_id = self._insert_import_batch()
        self._insert_import_transaction(
            batch_id=batch_id,
            account_id=account_id,
            category_id=category_id,
            merchant_name="Fixture Power",
            amount=42.00,
            imported_category="Fixture Utilities",
        )

        with self._use_db_path():
            initial = get_system_rule_suggestions("")
            suggestion = next(s for s in initial["suggestions"] if s["keyword"] == "fixture power")
            _record_review(RuleSuggestionReviewUpdate(
                suggestion_id=suggestion["id"],
                status="discarded",
                keyword=suggestion["keyword"],
                target_category_id=suggestion["target_category_id"],
                target_category_name=suggestion["target_category_name"],
                merchant_label=suggestion["merchant_label"],
            ))
            clear_system_rule_suggestions(RuleSuggestionClearRequest(
                status="discarded",
                suggestion_ids=[suggestion["id"]],
            ))
            after = get_system_rule_suggestions("")

        returned = [item for item in after["suggestions"] if item["id"] == suggestion["id"]]
        self.assertEqual(returned, [])
        self.assertEqual(after["review_summary"]["pending_count"], 0)
        self.assertEqual(after["review_summary"]["discarded_count"], 0)
        self.assertEqual(after["review_summary"]["trash_set_count"], 1)

    def test_clearing_owner_on_accept_persists_to_suggestion_entry(self):
        # Generalizing a rule by removing its owner must be written back into the suggestion record. An
        # explicit null was previously dropped (only non-null owner_id was stored), so the accepted card
        # kept its old owner even though the created rule was unscoped.
        self._save_review_state({
            "suggestions": {
                "aji restaurant": {
                    "keyword": "aji restaurant",
                    "merchant_label": "AJI RESTAURANT",
                    "target_category_id": "restaurants",
                    "target_category_name": "Restaurants",
                    "owner_id": "owner-mark",
                    "owner_name": "Mark",
                },
            },
            "statuses": {},
        })

        with self._use_db_path():
            _record_review(RuleSuggestionReviewUpdate(
                suggestion_id="aji restaurant",
                status="accepted",
                rule_id="rule-1",
                keyword="aji restaurant",
                target_category_id="restaurants",
                target_category_name="Restaurants",
                owner_id=None,
            ))

        review_state = self._load_review_state()
        entry = review_state["suggestions"]["aji restaurant"]
        self.assertIsNone(entry.get("owner_id"))
        self.assertEqual(review_state["statuses"]["aji restaurant"]["status"], "accepted")

    def test_accepted_edit_persists_refreshed_source_rows(self):
        self._save_review_state({
            "suggestions": {
                "fixture pharmacy": {
                    "keyword": "fixture pharmacy",
                    "merchant_label": "Fixture Pharmacy",
                    "target_category_id": "pharmacy",
                    "target_category_name": "Pharmacy",
                    "source_row_ids": ["old-row"],
                    "txn_count": 1,
                    "latest_txn_date": "2024-01-01",
                },
            },
            "statuses": {"fixture pharmacy": {"status": "accepted", "rule_id": "rule-1"}},
        })

        with self._use_db_path():
            _record_review(RuleSuggestionReviewUpdate(
                suggestion_id="fixture pharmacy",
                status="accepted",
                rule_id="rule-1",
                keyword="fixture pharmacy",
                target_category_id="pharmacy",
                target_category_name="Pharmacy",
                source_row_ids=["new-row", "old-row", "new-row"],
                txn_count=2,
                latest_txn_date="2026-04-26",
            ))

        review_state = self._load_review_state()
        entry = review_state["suggestions"]["fixture pharmacy"]
        self.assertEqual(entry["source_row_ids"], ["new-row", "old-row"])
        self.assertEqual(entry["txn_count"], 2)
        self.assertEqual(entry["latest_txn_date"], "2026-04-26")

    def test_review_action_metadata_persists_with_settled_suggestion(self):
        self._save_review_state({
            "suggestions": {
                "fixture cafe": {
                    "keyword": "fixture cafe",
                    "merchant_label": "Fixture Cafe",
                    "target_category_id": "lunch",
                    "target_category_name": "Lunch",
                },
            },
            "statuses": {},
        })
        review_action = {
            "kind": "category_changes",
            "category_changes": [{
                "from_category_id": "food",
                "from_category_name": "Food & Dining",
                "to_category_id": "lunch",
                "to_category_name": "Lunch",
                "count": 79,
            }],
        }

        with self._use_db_path():
            _record_review(RuleSuggestionReviewUpdate(
                suggestion_id="fixture cafe",
                status="discarded",
                keyword="fixture cafe",
                target_category_id="lunch",
                target_category_name="Lunch",
                review_action=review_action,
            ))

        review_state = self._load_review_state()
        self.assertEqual(review_state["suggestions"]["fixture cafe"]["review_action"], review_action)
        self.assertEqual(review_state["statuses"]["fixture cafe"]["review_action"], review_action)

    # --- review actions ----------------------------------------------------------------------------------
    # Each action is one transaction over rules, rows and review state, and its undo payload reverses all
    # three. These drive the lifecycle transitions through non-system scopes and assert the three together,
    # before and after undo.

    def test_accept_claims_the_suggestion_rows_and_undo_reverses_rule_rows_and_review(self):
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("FixtureRiverstoneBakery")
        batch_id = self._insert_import_batch()
        row_ids = self._import_rows(batch_id=batch_id, account_id=account_id, category_id=leaf, merchant_name="Riverstone Bakery", amounts=[8, 9])
        open_scope = lambda conn: _open_batch_review_scope(conn, batch_id)

        with self._use_db_path():
            suggestion = next(s for s in get_batch_rule_suggestions(batch_id, None)["suggestions"] if s["keyword"] == "riverstone bakery")
            result = accept_batch_rule_suggestions(batch_id, RuleSuggestionAcceptRequest(items=[
                self._accept_item(suggestion["id"], suggestion["source_row_ids"], {"keyword": "riverstone bakery", "category_id": leaf}),
            ]))

        rule_id = result["undo"]["trash_rule_ids"][0]
        self.assertEqual(result["summary"]["created"], 1)
        self.assertIsNone(self._rule_row(rule_id)["deleted_at"])
        self.assertEqual(set(self._sources(row_ids).values()), {"rule"})
        status = self._stored_review(open_scope)["statuses"][suggestion["id"]]
        self.assertEqual((status["status"], status["rule_id"], status["created_rule_id"]), ("accepted", rule_id, rule_id))
        self.assertEqual({row["id"] for row in status["accepted_prior_rows"]}, set(row_ids))

        with self._use_db_path():
            undo_batch_rule_suggestion_action(batch_id, RuleSuggestionUndoRequest(**result["undo"]))
            regenerated = [s for s in get_batch_rule_suggestions(batch_id, None)["suggestions"] if s["id"] == suggestion["id"]]

        # Trashed rather than deleted, so an undone accept's rule stays recoverable.
        self.assertIsNotNone(self._rule_row(rule_id)["deleted_at"])
        self.assertEqual(self._categorization(row_ids), {row_id: (leaf, "import") for row_id in row_ids})
        self.assertNotIn(suggestion["id"], self._stored_review(open_scope)["statuses"])
        self.assertEqual([s["review_status"] for s in regenerated], ["pending"])

    def test_undo_of_accept_with_apply_to_existing_restores_rows_outside_the_suggestion(self):
        account_id = self._insert_account("Card")
        fuel = self._insert_expense_leaf("FixtureNorthgateFuel")
        other = self._insert_expense_leaf("FixtureNorthgateOther")
        profile_id = self._insert_import_profile()
        batch_id = self._insert_import_batch()
        outside_batch_id = self._insert_import_batch()
        self._assign_batch_to_profile(batch_id, profile_id)
        row_ids = self._import_rows(batch_id=batch_id, account_id=account_id, category_id=fuel, merchant_name="Northgate Fuel", amounts=[40, 42])
        outside_id = self._import_rows(batch_id=outside_batch_id, account_id=account_id, category_id=other, merchant_name="Northgate Fuel", amounts=[41])[0]

        with self._use_db_path():
            result = accept_profile_rule_suggestions(profile_id, RuleSuggestionAcceptRequest(items=[
                self._accept_item("northgate fuel", row_ids, {"keyword": "northgate fuel", "category_id": fuel}, apply_to_existing=True),
            ]))

        self.assertEqual(self._categorization([outside_id]), {outside_id: (fuel, "rule")})
        # Returning the suggestion to pending restores only its own rows; the rows "apply to existing" reached
        # are recorded in the undo payload alone.
        status = self._stored_review(lambda conn: _open_profile_review_scope(conn, profile_id))["statuses"]["northgate fuel"]
        self.assertNotIn(outside_id, {row["id"] for row in status["accepted_prior_rows"]})

        with self._use_db_path():
            undo_profile_rule_suggestion_action(profile_id, RuleSuggestionUndoRequest(**result["undo"]))

        # The suggestion rows were captured by the scoped apply first and again by the full one; undo must put
        # back the earlier state, not the rule state the scoped apply produced.
        self.assertEqual(
            self._categorization([*row_ids, outside_id]),
            {**{row_id: (fuel, "import") for row_id in row_ids}, outside_id: (other, "import")},
        )
        self.assertIsNotNone(self._rule_row(result["undo"]["trash_rule_ids"][0])["deleted_at"])

    def test_editing_an_accepted_suggestion_redraws_its_partition_and_undo_restores_it(self):
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("FixtureHarborlinePharmacy")
        batch_id = self._insert_import_batch()
        low, mid, high = self._import_rows(batch_id=batch_id, account_id=account_id, category_id=leaf, merchant_name="Harborline Pharmacy", amounts=[10, 20, 30])
        open_scope = lambda conn: _open_batch_review_scope(conn, batch_id)
        suggestion_id = "harborline pharmacy"

        with self._use_db_path():
            accepted = accept_batch_rule_suggestions(batch_id, RuleSuggestionAcceptRequest(items=[
                self._accept_item(suggestion_id, [low, mid, high], {"keyword": "harborline pharmacy", "category_id": leaf}),
            ]))
            rule_id = accepted["undo"]["trash_rule_ids"][0]
            before_edit = self._stored_review(open_scope)
            edited = accept_batch_rule_suggestions(batch_id, RuleSuggestionAcceptRequest(items=[
                self._accept_item(suggestion_id, [low, mid, high], {
                    "keyword": "harborline pharmacy", "category_id": leaf, "amount_min": 25, "amount_max": 35,
                }),
            ]))

        # The rule is edited in place, the row it still reaches stays claimed, and the rows it no longer reaches
        # get their pre-accept categorization back.
        self.assertEqual(self._rule_row(rule_id)["amount_min"], 25)
        self.assertEqual(edited["undo"]["trash_rule_ids"], [])
        self.assertEqual(self._categorization([low, mid, high]), {low: (leaf, "import"), mid: (leaf, "import"), high: (leaf, "rule")})
        review = self._stored_review(open_scope)
        self.assertEqual(review["suggestions"][suggestion_id]["source_row_ids"], [high])
        self.assertEqual(review["suggestions"][suggestion_id]["txn_count"], 1)
        status = review["statuses"][suggestion_id]
        self.assertEqual((status["rule_id"], status["created_rule_id"]), (rule_id, rule_id))
        self.assertEqual(status["accepted_prior_rows"], [{"id": high, "category_id": leaf, "category_source": "import", "category_overridden": 0}])

        with self._use_db_path():
            undo_batch_rule_suggestion_action(batch_id, RuleSuggestionUndoRequest(**edited["undo"]))

        self.assertEqual(set(self._sources([low, mid, high]).values()), {"rule"})
        review = self._stored_review(open_scope)
        self.assertEqual(review["suggestions"][suggestion_id], before_edit["suggestions"][suggestion_id])
        self.assertEqual(review["statuses"][suggestion_id], before_edit["statuses"][suggestion_id])

    # --- undo of an edit to a rule the review did not create ---------------------------------------
    # Three paths mutate a pre-existing rule: an accept folding into one, an accepted-card edit whose new
    # matcher collides (which *deletes* the edited rule), and Replace existing. Each snapshots the rules it
    # writes to, so undo puts them back rather than leaving the edit standing.

    def _rule_state(self, rule_id: str) -> dict | None:
        with self._use_db_path(), get_db() as conn:
            row = conn.execute("SELECT * FROM category_rule WHERE id = ?", (rule_id,)).fetchone()
            if not row:
                return None
            return {
                **dict(row),
                "tag_ids": sorted(
                    r["tag_id"] for r in
                    conn.execute("SELECT tag_id FROM rule_tag WHERE rule_id = ?", (rule_id,)).fetchall()
                ),
            }

    def test_undo_restores_the_actions_an_accept_folded_into_a_pre_existing_rule(self):
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("FixtureMergeTarget")
        batch_id = self._insert_import_batch()
        rows = [
            self._insert_import_transaction(
                batch_id=batch_id, account_id=account_id, category_id=leaf,
                imported_category="FixtureMergeTarget", merchant_name="Harborline Market", amount=amount,
            )
            for amount in (12, 18)
        ]

        with self._use_db_path():
            # A rule the user already had for this merchant, carrying only a rename.
            existing = create_rule(RuleCreate(keyword="harborline market", clean_name="Harborline"))
            suggestion = next(
                s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "harborline market"
            )
            accepted = accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                suggestion["id"], rows, {"keyword": "harborline market", "category_id": leaf},
            )]))

        # The accept folded its category into the rule that already owned the matcher, creating nothing.
        self.assertEqual(accepted["summary"]["merged"], 1)
        self.assertEqual(self._rule_state(existing["id"])["category_id"], leaf)

        with self._use_db_path():
            undo_system_rule_suggestion_action(RuleSuggestionUndoRequest(**accepted["undo"]))

        restored = self._rule_state(existing["id"])
        self.assertIsNone(restored["category_id"])          # the folded-in action is gone again
        self.assertEqual(restored["clean_name"], "Harborline")  # what the rule already had is untouched
        self.assertEqual(set(self._sources(rows).values()), {"import"})

    def test_undo_reinstates_a_rule_an_accepted_card_edit_merged_away(self):
        account_id = self._insert_account("Card")
        dues = self._insert_expense_leaf("FixtureDues")
        tag_id = self._insert_tag("FixtureMergeTag")
        batch_id = self._insert_import_batch()
        rows = [
            self._insert_import_transaction(
                batch_id=batch_id, account_id=account_id, category_id=dues,
                imported_category="FixtureDues", merchant_name="Riverstone Dues", amount=amount,
            )
            for amount in (40, 45)
        ]

        with self._use_db_path():
            # A second rule the review knows nothing about, which the edit below will collide with.
            other = create_rule(RuleCreate(keyword="riverstone club", clean_name="Riverstone"))
            suggestion = next(
                s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "riverstone dues"
            )
            accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                suggestion["id"], rows,
                {"keyword": "riverstone dues", "category_id": dues, "tag_ids": [tag_id]},
            )]))
            created_rule_id = self._stored_review(_open_system_review_scope)["statuses"][suggestion["id"]]["created_rule_id"]
            # Editing the accepted card onto the other rule's matcher: its actions fold in and it is deleted.
            edited = accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                suggestion["id"], rows, {"keyword": "riverstone club", "category_id": dues},
            )]))

        self.assertEqual(edited["summary"]["merged"], 1)
        self.assertIsNone(self._rule_state(created_rule_id))                  # hard-deleted by the merge
        self.assertEqual(self._rule_state(other["id"])["category_id"], dues)  # filled by the fold
        self.assertEqual(self._rule_state(other["id"])["tag_ids"], [tag_id])

        with self._use_db_path():
            undo_system_rule_suggestion_action(RuleSuggestionUndoRequest(**edited["undo"]))

        reinstated = self._rule_state(created_rule_id)
        self.assertIsNotNone(reinstated)                       # the deleted rule is back
        self.assertEqual(reinstated["keyword"], "riverstone dues")
        self.assertEqual(reinstated["category_id"], dues)
        self.assertEqual(reinstated["tag_ids"], [tag_id])      # with the tags it carried
        survivor = self._rule_state(other["id"])
        self.assertIsNone(survivor["category_id"])             # and the fold into the other rule is reversed
        self.assertEqual(survivor["tag_ids"], [])
        self.assertEqual(survivor["clean_name"], "Riverstone")

    def test_undo_is_refused_when_a_newer_rule_has_the_restored_matcher(self):
        with self._use_db_path():
            rule_id = create_rule(RuleCreate(keyword="riverstone dues", clean_name="Dues"))["id"]
            with get_db() as conn:
                snapshot = _rule_snapshot(conn, rule_id)
                update_rule_core(conn, rule_id, RuleUpdate(keyword="riverstone club"))
            create_rule(RuleCreate(keyword="riverstone dues", clean_name="Newer"))
            with self.assertRaises(HTTPException) as refused:
                undo_system_rule_suggestion_action(RuleSuggestionUndoRequest(rules=[snapshot]))
        self.assertEqual(refused.exception.status_code, 409)
        self.assertEqual(self._rule_state(rule_id)["keyword"], "riverstone club")

    def test_undo_gives_a_recurring_rule_back_its_series(self):
        """The name, cadence and removed transactions are the user's, so undo must bring back the series
        itself, whether the action moved it to another rule, dropped it, changed it or trashed its rule."""
        account_id = self._insert_account("Card")

        def user_state(rule_id):
            with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                series = [dict(r) for r in conn.execute(
                    "SELECT id, display_name, name_source, cadence, period_days, expected_min, expected_max "
                    "FROM recurring_series WHERE rule_id = ?", (rule_id,))]
                return [
                    (s,
                     {r[0] for r in conn.execute("SELECT id FROM txn WHERE recurring_series_id = ?", (s["id"],))},
                     {r[0] for r in conn.execute(
                         "SELECT txn_id FROM recurring_membership_override WHERE series_id = ?", (s["id"],))})
                    for s in series
                ]

        # `other` is the rule the edit collides with: None for an edit that stays put, else its is_recurring.
        for case, other, action in (
            ("moved", False, "edit"), ("dropped", True, "edit"), ("cadence", None, "edit"), ("trashed", None, "pending"),
        ):
            with self.subTest(case=case):
                name = f"Fixture{case}"
                leaf = self._insert_expense_leaf(name)
                batch_id = self._insert_import_batch()
                rows = self._import_rows(
                    batch_id=batch_id, account_id=account_id, category_id=leaf,
                    merchant_name=f"{name} Dues", amounts=[40, 45],
                )
                keyword = f"{name.lower()} dues"
                with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
                    conn.execute("UPDATE txn SET date = date('now', '-40 days') WHERE id = ?", (rows[0],))
                    conn.execute("UPDATE txn SET date = date('now', '-5 days') WHERE id = ?", (rows[1],))
                with self._use_db_path():
                    other_id = other is not None and create_rule(RuleCreate(
                        keyword=f"{name.lower()} club", clean_name="Club", is_recurring=other, cadence="weekly",
                    ))["id"]
                    accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                        keyword, rows,
                        {"keyword": keyword, "category_id": leaf, "is_recurring": True, "cadence": "quarterly"},
                    )]))
                    rule_id = self._stored_review(_open_system_review_scope)["statuses"][keyword]["created_rule_id"]
                    series_id = user_state(rule_id)[0][0]["id"]
                    update_series(series_id, SeriesUpdate(display_name="My dues", expected_min=30, expected_max=50))
                    set_membership(series_id, MembershipOverride(transaction_id=rows[0], state="excluded"))
                    before = user_state(rule_id)
                    other_before = other_id and user_state(other_id)
                    self.assertEqual((before[0][1], before[0][2]), ({rows[1]}, {rows[0]}))

                    if action == "edit":
                        result = accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                            keyword, rows,
                            {"keyword": f"{name.lower()} club" if other_id else keyword, "category_id": leaf,
                             "is_recurring": True, "cadence": "annual"},
                        )]))
                    else:
                        result = set_system_rule_suggestion_status(RuleSuggestionStatusRequest(
                            items=[{"suggestion_id": keyword, "keyword": keyword}], status="pending",
                        ))
                    self.assertNotEqual(user_state(rule_id), before)
                    undo_system_rule_suggestion_action(RuleSuggestionUndoRequest(**json.loads(json.dumps(result["undo"]))))

                self.assertEqual(user_state(rule_id), before)
                if other_id:
                    self.assertEqual(user_state(other_id), other_before)

    def test_undo_restores_a_rule_replace_existing_overwrote(self):
        account_id = self._insert_account("Card")
        pharmacy = self._insert_expense_leaf("FixturePharmacyReplace")
        household = self._insert_expense_leaf("FixtureHouseholdReplace")
        batch_id = self._insert_import_batch()
        rows = [
            self._insert_import_transaction(
                batch_id=batch_id, account_id=account_id, category_id=pharmacy,
                imported_category="FixturePharmacyReplace", merchant_name="Northgate Pharmacy", amount=amount,
            )
            for amount in (22, 26)
        ]

        with self._use_db_path():
            # Same matcher, different category: a conflict rather than a merge, settled by Replace existing.
            existing = create_rule(RuleCreate(keyword="northgate pharmacy", category_id=household))
            suggestion = next(
                s for s in get_system_rule_suggestions("")["suggestions"] if s["keyword"] == "northgate pharmacy"
            )
            accepted = accept_system_rule_suggestions(RuleSuggestionAcceptRequest(items=[self._accept_item(
                suggestion["id"], rows, {"keyword": "northgate pharmacy", "category_id": pharmacy},
                replace_existing=True,
            )]))

        self.assertEqual(accepted["summary"]["replaced"], 1)
        self.assertEqual(self._rule_state(existing["id"])["category_id"], pharmacy)

        with self._use_db_path():
            undo_system_rule_suggestion_action(RuleSuggestionUndoRequest(**accepted["undo"]))

        self.assertEqual(self._rule_state(existing["id"])["category_id"], household)

    def test_re_applying_reconciled_rules_is_one_undoable_action(self):
        # The resolve banner's offer after a merge/replace reaches rows *outside* the suggestion that
        # changed the rule. It is a review action, so those rows are captured and one Undo puts them back —
        # and two rules move together rather than one request each.
        account_id = self._insert_account("Card")
        coffee = self._insert_expense_leaf("FixtureCoffeeBanner")
        transit = self._insert_expense_leaf("FixtureTransitBanner")
        other = self._insert_expense_leaf("FixtureOtherBanner")
        batch_id = self._insert_import_batch()
        outsiders = [
            self._insert_import_transaction(
                batch_id=batch_id, account_id=account_id, category_id=other,
                imported_category="FixtureOtherBanner", merchant_name=merchant, amount=7,
            )
            for merchant in ("Harborline Coffee", "Northgate Transit")
        ]

        with self._use_db_path():
            coffee_rule = create_rule(RuleCreate(keyword="harborline coffee", category_id=coffee))
            transit_rule = create_rule(RuleCreate(keyword="northgate transit", category_id=transit))
            applied = apply_system_reconciled_rules(RuleSuggestionApplyRulesRequest(
                rule_ids=[coffee_rule["id"], transit_rule["id"]],
            ))

        self.assertEqual(applied["updated"], 2)
        self.assertEqual(
            self._categorization(outsiders),
            {outsiders[0]: (coffee, "rule"), outsiders[1]: (transit, "rule")},
        )

        with self._use_db_path():
            undo_system_rule_suggestion_action(RuleSuggestionUndoRequest(**applied["undo"]))

        # Both rules' rows are back at the categorization they carried before the banner's apply.
        self.assertEqual(
            self._categorization(outsiders),
            {outsiders[0]: (other, "import"), outsiders[1]: (other, "import")},
        )

    def test_returning_to_pending_trashes_only_a_rule_the_review_created_and_undo_reinstates_it(self):
        account_id = self._insert_account("Card")
        books = self._insert_expense_leaf("FixtureOakridgeBooks")
        cafe = self._insert_expense_leaf("FixtureOakridgeCafe")
        profile_id = self._insert_import_profile()
        batch_id = self._insert_import_batch()
        self._assign_batch_to_profile(batch_id, profile_id)
        book_rows = self._import_rows(batch_id=batch_id, account_id=account_id, category_id=books, merchant_name="Oakridge Books", amounts=[12, 14])
        cafe_rows = self._import_rows(batch_id=batch_id, account_id=account_id, category_id=cafe, merchant_name="Oakridge Cafe", amounts=[5, 6])
        open_scope = lambda conn: _open_profile_review_scope(conn, profile_id)

        with self._use_db_path():
            existing_cafe_rule = create_rule(RuleCreate(keyword="oakridge cafe", category_id=cafe))["id"]
            accepted = accept_profile_rule_suggestions(profile_id, RuleSuggestionAcceptRequest(items=[
                self._accept_item("oakridge books", book_rows, {"keyword": "oakridge books", "category_id": books}),
                self._accept_item("oakridge cafe", cafe_rows, {"keyword": "oakridge cafe", "category_id": cafe}),
            ]))
            books_rule = accepted["undo"]["trash_rule_ids"][0]
            self.assertEqual((accepted["summary"]["created"], accepted["summary"]["skipped"]), (1, 1))
            returned = set_profile_rule_suggestion_status(profile_id, RuleSuggestionStatusRequest(
                items=[{"suggestion_id": "oakridge books", "keyword": "oakridge books"}, {"suggestion_id": "oakridge cafe", "keyword": "oakridge cafe"}],
                status="pending",
            ))

        self.assertEqual(set(self._sources([*book_rows, *cafe_rows]).values()), {"import"})
        self.assertIsNotNone(self._rule_row(books_rule)["deleted_at"])
        # The cafe suggestion merged into a rule that already existed, which is not the review's to remove.
        self.assertIsNone(self._rule_row(existing_cafe_rule)["deleted_at"])
        self.assertEqual(returned["undo"]["restore_rule_ids"], [books_rule])
        self.assertEqual(self._stored_review(open_scope)["statuses"], {})

        with self._use_db_path():
            undo_profile_rule_suggestion_action(profile_id, RuleSuggestionUndoRequest(**returned["undo"]))

        self.assertIsNone(self._rule_row(books_rule)["deleted_at"])
        self.assertEqual(set(self._sources([*book_rows, *cafe_rows]).values()), {"rule"})
        statuses = self._stored_review(open_scope)["statuses"]
        self.assertEqual({key: value["status"] for key, value in statuses.items()}, {"oakridge books": "accepted", "oakridge cafe": "accepted"})

    def test_deferring_or_discarding_an_accepted_suggestion_reverses_the_accept(self):
        """A deferred or discarded suggestion owns no rule (data-model.md → *Rule suggestions*), so leaving
        accepted for either undoes the accept just as returning to pending does."""
        account_id = self._insert_account("Card")
        for status, merchant in (("skipped", "Willow Florist"), ("discarded", "Willow Bakery")):
            with self.subTest(status=status):
                keyword = merchant.lower()
                leaf = self._insert_expense_leaf(f"Fixture{merchant.replace(' ', '')}")
                batch_id = self._insert_import_batch()
                rows = self._import_rows(batch_id=batch_id, account_id=account_id, category_id=leaf, merchant_name=merchant, amounts=[20, 22])
                open_scope = lambda conn, batch_id=batch_id: _open_batch_review_scope(conn, batch_id)

                with self._use_db_path():
                    accepted = accept_batch_rule_suggestions(batch_id, RuleSuggestionAcceptRequest(items=[
                        self._accept_item(keyword, rows, {"keyword": keyword, "category_id": leaf}),
                    ]))
                    rule_id = accepted["undo"]["trash_rule_ids"][0]
                    moved = set_batch_rule_suggestion_status(batch_id, RuleSuggestionStatusRequest(
                        items=[{"suggestion_id": keyword, "source_row_ids": rows, "keyword": keyword}],
                        status=status,
                    ))

                self.assertEqual(set(self._sources(rows).values()), {"import"})
                self.assertIsNotNone(self._rule_row(rule_id)["deleted_at"])
                self.assertEqual(self._stored_review(open_scope)["statuses"][keyword]["status"], status)

                with self._use_db_path():
                    undo_batch_rule_suggestion_action(batch_id, RuleSuggestionUndoRequest(**moved["undo"]))

                self.assertIsNone(self._rule_row(rule_id)["deleted_at"])
                self.assertEqual(set(self._sources(rows).values()), {"rule"})
                self.assertEqual(self._stored_review(open_scope)["statuses"][keyword]["status"], "accepted")

    def test_discard_and_defer_settle_rows_by_intent_and_each_undoes(self):
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("FixtureMapleHardware")
        batch_id = self._insert_import_batch()
        row_ids = self._import_rows(batch_id=batch_id, account_id=account_id, category_id=leaf, merchant_name="Maple Hardware", amounts=[30, 31])
        open_scope = lambda conn: _open_batch_review_scope(conn, batch_id)
        item = {"suggestion_id": "maple hardware", "source_row_ids": row_ids, "keyword": "maple hardware", "merchant_label": "Maple Hardware"}

        for status, clear_categories, expected_rows in (
            ("discarded", True, {row_id: (None, "cleared") for row_id in row_ids}),
            ("discarded", False, {row_id: (leaf, "import") for row_id in row_ids}),
            ("skipped", False, {row_id: (leaf, "import") for row_id in row_ids}),
        ):
            with self.subTest(status=status, clear_categories=clear_categories):
                with self._use_db_path():
                    result = set_batch_rule_suggestion_status(batch_id, RuleSuggestionStatusRequest(
                        items=[item], status=status, clear_categories=clear_categories,
                    ))
                self.assertEqual(self._categorization(row_ids), expected_rows)
                self.assertEqual(self._stored_review(open_scope)["statuses"]["maple hardware"]["status"], status)

                with self._use_db_path():
                    undo_batch_rule_suggestion_action(batch_id, RuleSuggestionUndoRequest(**result["undo"]))
                self.assertEqual(self._categorization(row_ids), {row_id: (leaf, "import") for row_id in row_ids})
                self.assertEqual(self._stored_review(open_scope)["suggestions"], {})
                self.assertEqual(self._stored_review(open_scope)["statuses"], {})

    def test_resolving_a_conflict_set_settles_every_member_in_one_undoable_action(self):
        account_id = self._insert_account("Card")
        produce = self._insert_expense_leaf("FixtureProduce")
        bakery = self._insert_expense_leaf("FixtureBakery")
        deli = self._insert_expense_leaf("FixtureDeli")
        batch_id = self._insert_import_batch()

        def rows(category_id, amounts):
            return self._import_rows(batch_id=batch_id, account_id=account_id, category_id=category_id, merchant_name="Willowmere Grocer", amounts=amounts)

        winner_rows, joining_rows, repointed_rows, emptied_rows = rows(produce, [3, 4]), rows(bakery, [5]), rows(bakery, [6]), rows(bakery, [7])

        def member(suggestion_id, row_ids, target_id, target_name):
            return {
                "suggestion_id": suggestion_id, "source_row_ids": row_ids, "keyword": "willowmere grocer",
                "merchant_label": "Willowmere Grocer", "target_category_id": target_id, "target_category_name": target_name,
            }

        members = [
            member("winner", winner_rows, produce, "FixtureProduce"),
            member("joining", joining_rows, produce, "FixtureProduce"),
            member("repointed", repointed_rows, deli, "FixtureDeli"),
            member("emptied", emptied_rows, None, None),
        ]
        all_rows = [*winner_rows, *joining_rows, *repointed_rows, *emptied_rows]
        before = self._categorization(all_rows)
        open_scope = lambda conn: _open_batch_review_scope(conn, batch_id)

        with self._use_db_path():
            result = resolve_batch_rule_suggestion_conflict_set(batch_id, RuleSuggestionConflictSetRequest(members=members, winner_id="winner"))

        rule_id = result["undo"]["trash_rule_ids"][0]
        self.assertEqual(self._categorization(all_rows), {
            **{row_id: (produce, "rule") for row_id in [*winner_rows, *joining_rows]},
            repointed_rows[0]: (deli, "manual"),
            emptied_rows[0]: (None, "cleared"),
        })
        statuses = self._stored_review(open_scope)["statuses"]
        self.assertEqual((statuses["winner"]["status"], statuses["winner"]["rule_id"]), ("accepted", rule_id))
        transitions = {
            suggestion_id: [
                (change["from_category_name"], change["to_category_name"], change["count"])
                for change in statuses[suggestion_id]["review_action"]["category_changes"]
            ]
            for suggestion_id in ("joining", "repointed", "emptied")
        }
        self.assertEqual(transitions, {
            "joining": [("FixtureBakery", "FixtureProduce", 1)],
            "repointed": [("FixtureBakery", "FixtureDeli", 1)],
            "emptied": [("FixtureBakery", "Uncategorized", 1)],
        })
        self.assertEqual({statuses[key]["status"] for key in ("joining", "repointed", "emptied")}, {"discarded"})

        with self._use_db_path():
            undo_batch_rule_suggestion_action(batch_id, RuleSuggestionUndoRequest(**result["undo"]))

        self.assertEqual(self._categorization(all_rows), before)
        self.assertIsNotNone(self._rule_row(rule_id)["deleted_at"])
        self.assertEqual(self._stored_review(open_scope)["statuses"], {})

    def test_a_failure_part_way_through_an_action_writes_nothing(self):
        # The rule create and the row apply both run before the review write fails. `get_db()` commits only on
        # a clean exit, so this holds only while nothing the action calls commits on its own.
        account_id = self._insert_account("Card")
        leaf = self._insert_expense_leaf("FixtureElmfieldDeli")
        batch_id = self._insert_import_batch()
        row_ids = self._import_rows(batch_id=batch_id, account_id=account_id, category_id=leaf, merchant_name="Elmfield Deli", amounts=[11, 12])

        with patch(
            "backend.routers.import_export.rule_suggestion_actions.record_rule_suggestion_review",
            side_effect=RuntimeError("fixture failure"),
        ):
            with self._use_db_path(), self.assertRaises(RuntimeError):
                accept_batch_rule_suggestions(batch_id, RuleSuggestionAcceptRequest(items=[
                    self._accept_item("elmfield deli", row_ids, {"keyword": "elmfield deli", "category_id": leaf}, apply_to_existing=True),
                ]))

        with self._use_db_path(), get_db() as conn:
            rule_count = conn.execute("SELECT COUNT(*) FROM category_rule WHERE keyword = 'elmfield deli'").fetchone()[0]
        self.assertEqual(rule_count, 0)
        self.assertEqual(self._categorization(row_ids), {row_id: (leaf, "import") for row_id in row_ids})
        self.assertEqual(self._stored_review(lambda conn: _open_batch_review_scope(conn, batch_id))["statuses"], {})

    def test_a_rule_conflict_leaves_that_suggestion_pending_while_the_rest_commits_and_replace_resolves_it(self):
        account_id = self._insert_account("Card")
        tailoring = self._insert_expense_leaf("FixtureTailoring")
        clothing = self._insert_expense_leaf("FixtureClothing")
        shoes = self._insert_expense_leaf("FixtureShoes")
        batch_id = self._insert_import_batch()
        tailor_rows = self._import_rows(batch_id=batch_id, account_id=account_id, category_id=tailoring, merchant_name="Aspen Tailor", amounts=[50, 55])
        cobbler_rows = self._import_rows(batch_id=batch_id, account_id=account_id, category_id=shoes, merchant_name="Birch Cobbler", amounts=[20, 25])
        open_scope = lambda conn: _open_batch_review_scope(conn, batch_id)
        tailor_item = self._accept_item("aspen tailor", tailor_rows, {"keyword": "aspen tailor", "category_id": tailoring})

        with self._use_db_path():
            existing_rule = create_rule(RuleCreate(keyword="aspen tailor", category_id=clothing))["id"]
            result = accept_batch_rule_suggestions(batch_id, RuleSuggestionAcceptRequest(items=[
                tailor_item,
                self._accept_item("birch cobbler", cobbler_rows, {"keyword": "birch cobbler", "category_id": shoes}),
            ]))

        self.assertEqual([conflict["suggestion_id"] for conflict in result["summary"]["conflicts"]], ["aspen tailor"])
        self.assertEqual(result["summary"]["conflicts"][0]["existing_rule_id"], existing_rule)
        self.assertEqual(result["summary"]["created"], 1)
        self.assertEqual(set(self._sources(tailor_rows).values()), {"import"})
        self.assertEqual(set(self._sources(cobbler_rows).values()), {"rule"})
        self.assertEqual(set(self._stored_review(open_scope)["statuses"]), {"birch cobbler"})

        with self._use_db_path():
            replaced = accept_batch_rule_suggestions(batch_id, RuleSuggestionAcceptRequest(items=[{**tailor_item, "replace_existing": True}]))

        self.assertEqual(replaced["summary"]["replaced"], 1)
        self.assertEqual(self._rule_row(existing_rule)["category_id"], tailoring)
        self.assertEqual(self._categorization(tailor_rows), {row_id: (tailoring, "rule") for row_id in tailor_rows})
        status = self._stored_review(open_scope)["statuses"]["aspen tailor"]
        self.assertEqual((status["rule_id"], status.get("created_rule_id")), (existing_rule, None))
        self.assertEqual(replaced["undo"]["trash_rule_ids"], [])

        with self._use_db_path():
            undo_batch_rule_suggestion_action(batch_id, RuleSuggestionUndoRequest(**replaced["undo"]))

        self.assertEqual(set(self._sources(tailor_rows).values()), {"import"})
        self.assertIsNone(self._rule_row(existing_rule)["deleted_at"])
        self.assertNotIn("aspen tailor", self._stored_review(open_scope)["statuses"])


class RedundantSuggestionPruningTests(unittest.TestCase):
    """A suggestion is redundant when another takes the same action over the same rows with a longer keyword
    containing its own; only that one is dropped, wherever the two sit in the list."""

    @staticmethod
    def _suggestion(keyword, rows, category="groceries"):
        return {"keyword": keyword, "_row_ids": set(rows), "target_category_id": category}

    def _kept(self, suggestions):
        from backend.routers.import_export.core import _prune_redundant_rule_suggestions

        return [s["keyword"] for s in _prune_redundant_rule_suggestions(suggestions)]

    def test_only_the_most_specific_of_a_chain_over_the_same_rows_survives(self):
        suggestions = [
            self._suggestion("aspen", ["r1", "r2"]),
            self._suggestion("aspen market co", ["r1", "r2"]),
            self._suggestion("aspen market", ["r1", "r2"]),
        ]
        self.assertEqual(self._kept(suggestions), ["aspen market co"])
        self.assertEqual(self._kept(list(reversed(suggestions))), ["aspen market co"])

    def test_different_rows_or_a_different_action_keep_both(self):
        self.assertEqual(
            self._kept([self._suggestion("aspen", ["r1", "r2"]), self._suggestion("aspen market", ["r1"])]),
            ["aspen", "aspen market"],
        )
        self.assertEqual(
            self._kept([self._suggestion("aspen", ["r1"]), self._suggestion("aspen market", ["r1"], "dining")]),
            ["aspen", "aspen market"],
        )


if __name__ == "__main__":
    unittest.main()
