"""
Trash visibility coverage for transaction reads.

A trashed transaction should disappear from every user-facing read path while remaining
recoverable. These tests check the main entry points the UI uses — the raw transaction
list and two representative summary endpoints — and also verify that the trash listing
endpoint shows trashed rows while the regular list hides them.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

from backend.db.database import SHARED_OWNER_ID, get_db, init_db, reset_current_db_path, set_current_db_path
from backend.routers.transaction_summaries import monthly_trend, spending_by_group
from backend.routers.transactions import (
    empty_transaction_trash,
    list_transactions,
    list_trashed_transactions,
    restore_transaction,
    trash_transaction,
)
from backend.services.storage_summary import trash_counts
from backend.services.documents import (
    INGEST_GRACE_SECONDS,
    document_file_path,
    new_document_id,
    write_document_file,
)


class TrashFilterCoverageTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "trash-filter.db"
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

    def _insert_account(self) -> str:
        account_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO account
                      (id, external_account_id, provider, name, display_name, type, subtype,
                       mask, owner_id, parent_account_id, trashed_at)
                    VALUES (?, ?, ?, 'Test Account', 'Test Account', 'credit', 'credit_card',
                            NULL, ?, NULL, NULL)
                    """,
                    (account_id, f"plaid_{account_id}", "fixture", SHARED_OWNER_ID),
                )
        return account_id

    def _insert_category(self, *, category_type: str = "expense") -> str:
        category_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO category (id, parent_id, name, category_type)
                    VALUES (?, NULL, 'Test Group', ?)
                    """,
                    (category_id, category_type),
                )
        return category_id

    def _insert_txn(self, *, account_id: str, category_id: str | None, amount: float, date: str) -> str:
        txn_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO txn
                      (id, account_id, category_id, amount, merchant_name,
                       display_name, raw_name, date, is_pending, trashed_at)
                    VALUES (?, ?, ?, ?, 'Merchant', 'Merchant', 'Merchant', ?, 0, NULL)
                    """,
                    (txn_id, account_id, category_id, amount, date),
                )
        return txn_id

    def _seed_two(self):
        """Two expense transactions in the same month and group; the test trashes one."""
        account = self._insert_account()
        group = self._insert_category()
        keep = self._insert_txn(account_id=account, category_id=group, amount=10.00, date="2026-04-10")
        trash = self._insert_txn(account_id=account, category_id=group, amount=25.00, date="2026-04-20")
        return account, group, keep, trash

    def _mark_confirmed_duplicate(self, txn_id: str, *, resolved_by: str) -> None:
        """Soft-delete a row the way the dedupe flow does: trashed + rejection_reason set.
        `resolved_by` is 'auto_merge' (account merge) or 'user' (explicit Reject)."""
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    UPDATE txn
                    SET    trashed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                           rejection_reason = 'duplicate_confirmed',
                           dedupe_resolved_by = ?
                    WHERE  id = ?
                    """,
                    (resolved_by, txn_id),
                )

    def _txn_exists(self, txn_id: str) -> bool:
        with self._use_db_path():
            with get_db() as conn:
                return conn.execute("SELECT 1 FROM txn WHERE id = ?", (txn_id,)).fetchone() is not None

    # ---- list_transactions ----------------------------------------------

    def test_list_transactions_hides_trashed(self):
        _, _, keep, trash = self._seed_two()
        with self._use_db_path():
            trash_transaction(trash)
            result = list_transactions(
                month=None, date_start=None, date_end=None, import_batch_id=None,
                sort_by="date", sort_dir="desc",
                account_id=None, category_id=None,
                direction=None, view=None,
                search=None, quick_filter=None,
                include_trashed=False, limit=200, offset=0,
            )
        ids = [row["id"] for row in result["transactions"]]
        self.assertIn(keep, ids)
        self.assertNotIn(trash, ids)

    def test_list_transactions_include_trashed_flag_returns_them(self):
        _, _, keep, trash = self._seed_two()
        with self._use_db_path():
            trash_transaction(trash)
            result = list_transactions(
                month=None, date_start=None, date_end=None, import_batch_id=None,
                sort_by="date", sort_dir="desc",
                account_id=None, category_id=None,
                direction=None, view=None,
                search=None, quick_filter=None,
                include_trashed=True, limit=200, offset=0,
            )
        ids = [row["id"] for row in result["transactions"]]
        self.assertIn(keep, ids)
        self.assertIn(trash, ids)

    # ---- restore round-trip ---------------------------------------------

    def test_restore_brings_row_back_into_normal_listings(self):
        _, _, _, trash = self._seed_two()
        with self._use_db_path():
            trash_transaction(trash)
            restore_transaction(trash)
            result = list_transactions(
                month=None, date_start=None, date_end=None, import_batch_id=None,
                sort_by="date", sort_dir="desc",
                account_id=None, category_id=None,
                direction=None, view=None,
                search=None, quick_filter=None,
                include_trashed=False, limit=200, offset=0,
            )
        ids = [row["id"] for row in result["transactions"]]
        self.assertIn(trash, ids)

    # ---- summaries ------------------------------------------------------

    def test_monthly_trend_excludes_trashed_amount_from_totals(self):
        _, _, keep, trash = self._seed_two()
        # The endpoint functions default to FastAPI `Query` objects, which aren't real Python
        # defaults — pass explicit `None` for each so the actual code path runs.
        kwargs = dict(
            category_id=None, payee=None, account_id=None, date_start=None, date_end=None, view="cash_flow",
        )
        with self._use_db_path():
            before = monthly_trend(months=120, **kwargs)
            trash_transaction(trash)
            after = monthly_trend(months=120, **kwargs)

        def total_for(rows, month):
            return sum(row["total"] for row in rows if row.get("month") == month)

        # Both rows live in 2026-04. Trashing the 25.00 row should subtract that amount from the
        # April bucket. We don't assume the sign convention; just check the delta is exactly the
        # absolute value of the trashed amount.
        delta = abs(total_for(before, "2026-04") - total_for(after, "2026-04"))
        self.assertAlmostEqual(delta, 25.00, places=2)

    def test_spending_by_group_excludes_trashed(self):
        account, group, keep, trash = self._seed_two()
        kwargs = dict(
            month="2026-04", date_start=None, date_end=None,
            account_id=None, )
        with self._use_db_path():
            before = spending_by_group(**kwargs)
            trash_transaction(trash)
            after = spending_by_group(**kwargs)

        def total_for(rows, group_id):
            for row in rows:
                if row.get("group_id") == group_id:
                    return row.get("total", 0)
            return 0

        before_total = total_for(before, group)
        after_total = total_for(after, group)
        # Same delta argument as above.
        self.assertAlmostEqual(abs(before_total - after_total), 25.00, places=2)

    # ---- trash listing endpoint -----------------------------------------

    def test_list_trashed_only_shows_trashed_rows(self):
        _, _, keep, trash = self._seed_two()
        with self._use_db_path():
            trash_transaction(trash)
            rows = list_trashed_transactions(limit=200)
        ids = [row["id"] for row in rows]
        self.assertIn(trash, ids)
        self.assertNotIn(keep, ids)

    # ---- confirmed-duplicate exclusion from the manual Trash --------------
    # Confirmed duplicates are soft-deleted by the dedupe flow, not by the user. They are owned
    # by the originating file's duplicate report and stay restorable (account detach for
    # 'auto_merge', "undo reject" for 'user'), so the manual Trash must neither list them nor
    # let an empty-trash permanently delete them.

    def test_list_trashed_hides_confirmed_duplicates(self):
        account, group, keep, user_trash = self._seed_two()
        auto = self._insert_txn(account_id=account, category_id=group, amount=30.00, date="2026-04-25")
        user_dup = self._insert_txn(account_id=account, category_id=group, amount=40.00, date="2026-04-26")
        with self._use_db_path():
            trash_transaction(user_trash)  # ordinary user delete
            self._mark_confirmed_duplicate(auto, resolved_by="auto_merge")
            self._mark_confirmed_duplicate(user_dup, resolved_by="user")
            rows = list_trashed_transactions(limit=200)
        ids = [row["id"] for row in rows]
        self.assertIn(user_trash, ids)        # plain trash still shows
        self.assertNotIn(auto, ids)           # merge-confirmed hidden
        self.assertNotIn(user_dup, ids)       # reject-confirmed hidden
        self.assertNotIn(keep, ids)

    def test_empty_trash_preserves_confirmed_duplicates_but_removes_user_trash(self):
        account, group, _, user_trash = self._seed_two()
        auto = self._insert_txn(account_id=account, category_id=group, amount=30.00, date="2026-04-25")
        user_dup = self._insert_txn(account_id=account, category_id=group, amount=40.00, date="2026-04-26")
        with self._use_db_path():
            trash_transaction(user_trash)
            self._mark_confirmed_duplicate(auto, resolved_by="auto_merge")
            self._mark_confirmed_duplicate(user_dup, resolved_by="user")
            result = empty_transaction_trash()
        # Only the ordinary user-trashed row is purged.
        self.assertEqual(result["removed"], 1)
        self.assertFalse(self._txn_exists(user_trash))
        # Confirmed duplicates survive so detach / undo-reject can still restore them.
        self.assertTrue(self._txn_exists(auto))
        self.assertTrue(self._txn_exists(user_dup))

    def test_empty_trash_takes_a_purged_row_off_its_single_account_file_card(self):
        # A single-account file records no account label in its rows' evidence and keys its one account
        # entry ''. The purge still has to find that entry, or the card's account chip keeps counting a row
        # its own report no longer lists.
        account, _, keep, purged = self._seed_two()
        with self._use_db_path(), get_db() as conn:
            conn.execute(
                "INSERT INTO import_batch (id, filename, row_count, status) "
                "VALUES ('file-1', 'harborline-april.csv', 2, 'completed')"
            )
            conn.execute(
                "INSERT INTO import_batch_account (batch_id, csv_value, account_id, row_count, was_skipped) "
                "VALUES ('file-1', '', ?, 2, 0)",
                (account,),
            )
            conn.execute("UPDATE txn SET import_batch_id = 'file-1' WHERE id IN (?, ?)", (keep, purged))
        with self._use_db_path():
            trash_transaction(purged)
            self.assertEqual(empty_transaction_trash()["removed"], 1)
        with self._use_db_path(), get_db() as conn:
            chip = conn.execute("SELECT row_count FROM import_batch_account WHERE batch_id = 'file-1'").fetchone()
            card = conn.execute("SELECT row_count FROM import_batch WHERE id = 'file-1'").fetchone()
        self.assertEqual(chip["row_count"], 1)
        self.assertEqual(card["row_count"], 1)

    def test_trash_hides_a_documented_row_and_the_purge_reclaims_its_file(self):
        # Documents inherit the trash's own two stages rather than defining a second lifetime: trashing
        # is reversible and keeps the file, purging is not and takes it. The row goes with its
        # transaction via ON DELETE CASCADE, but the file is outside that transaction, so only the
        # sweep after the purge actually reclaims the bytes.
        account, group, _, target = self._seed_two()
        with self._use_db_path():
            document_id = new_document_id()
            payload = b"%PDF-1.4\nrepair invoice\n%%EOF\n"
            write_document_file(document_id, payload)
            with get_db(str(self.db_path)) as conn:
                conn.execute(
                    "INSERT INTO document (id, txn_id, filename, mime_type, byte_size, sha256, created_at) "
                    "VALUES (?, ?, 'invoice.pdf', 'application/pdf', ?, ?, '2026-08-24T00:00:00Z')",
                    (document_id, target, len(payload), hashlib.sha256(payload).hexdigest()),
                )
            path = document_file_path(document_id)
            stale = time.time() - (INGEST_GRACE_SECONDS + 60)
            os.utime(path, (stale, stale))

            trash_transaction(target)
            # Still recoverable, so the file must still be there — trashing is the reversible stage.
            self.assertTrue(path.exists())
            with get_db(str(self.db_path)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM document").fetchone()[0], 1)

            restore_transaction(target)
            self.assertTrue(path.exists())

            trash_transaction(target)
            os.utime(path, (stale, stale))
            self.assertEqual(empty_transaction_trash()["removed"], 1)
            self.assertFalse(path.exists())
        with get_db(str(self.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM document").fetchone()[0], 0)

    def test_amazon_removals_show_in_trash_and_empty_by_scope(self):
        # Amazon reconciliation removals (amazon_merge / amazon_discard) are the visible exception
        # among confirmed duplicates: they list in the Trash view (their own section in the UI), the
        # 'deleted' scope leaves them alone, and the 'duplicates' scope empties only them.
        account, group, _, user_trash = self._seed_two()
        merged = self._insert_txn(account_id=account, category_id=group, amount=30.00, date="2026-04-25")
        with self._use_db_path():
            trash_transaction(user_trash)
            self._mark_confirmed_duplicate(merged, resolved_by="amazon_merge")
            ids = [row["id"] for row in list_trashed_transactions(limit=200)]
            self.assertIn(merged, ids)
            self.assertIn(user_trash, ids)
            self.assertEqual(empty_transaction_trash(scope="deleted")["removed"], 1)
        self.assertTrue(self._txn_exists(merged))       # duplicates section untouched
        self.assertFalse(self._txn_exists(user_trash))  # deleted section purged
        with self._use_db_path():
            self.assertEqual(empty_transaction_trash(scope="duplicates")["removed"], 1)
        self.assertFalse(self._txn_exists(merged))

    def test_each_section_lists_and_counts_only_its_own_rows(self):
        # The count Settings shows beside a section has to be the section's own, and so does the page it
        # lists: with one page shared between the two, enough removed duplicates hid every direct delete.
        account, group, _, user_trash = self._seed_two()
        merged = self._insert_txn(account_id=account, category_id=group, amount=30.00, date="2026-04-25")
        auto = self._insert_txn(account_id=account, category_id=group, amount=40.00, date="2026-04-26")
        with self._use_db_path():
            trash_transaction(user_trash)
            self._mark_confirmed_duplicate(merged, resolved_by="amazon_merge")
            self._mark_confirmed_duplicate(auto, resolved_by="auto_merge")   # the dedupe flow's own
            deleted = [row["id"] for row in list_trashed_transactions(limit=200, scope="deleted")]
            duplicates = [row["id"] for row in list_trashed_transactions(limit=200, scope="duplicates")]
            with get_db() as conn:
                counts = trash_counts(conn)
        self.assertEqual(deleted, [user_trash])
        self.assertEqual(duplicates, [merged])
        self.assertEqual((counts["transactions"], counts["duplicates"]), (1, 1))

    def _backdate_trashed_at(self, txn_id: str, modifier: str) -> None:
        """Push a trashed row's trashed_at into the past by a SQLite datetime modifier (e.g. '-7 months'),
        preserving the ISO format the app writes, so age-in-trash cutoffs have something old to match."""
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET trashed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?) WHERE id = ?",
                    (modifier, txn_id),
                )

    def test_empty_trash_older_than_purges_only_aged_rows(self):
        # The timeframe chooser maps to older_than: a cutoff on trashed_at (age in the trash). One row
        # was trashed 7 months ago, the other just now; 'older than 6 months' takes only the aged one.
        account, group, _, old_trash = self._seed_two()
        recent_trash = self._insert_txn(account_id=account, category_id=group, amount=55.00, date="2026-04-27")
        with self._use_db_path():
            trash_transaction(old_trash)
            trash_transaction(recent_trash)
            self._backdate_trashed_at(old_trash, "-7 months")
            result = empty_transaction_trash(scope="deleted", older_than="6m")
        self.assertEqual(result["removed"], 1)
        self.assertFalse(self._txn_exists(old_trash))    # trashed 7 months ago → purged
        self.assertTrue(self._txn_exists(recent_trash))  # trashed just now → kept

    def test_empty_trash_rejects_unknown_timeframe(self):
        with self._use_db_path():
            with self.assertRaises(HTTPException) as ctx:
                empty_transaction_trash(scope="deleted", older_than="bogus")
        self.assertEqual(ctx.exception.status_code, 400)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
