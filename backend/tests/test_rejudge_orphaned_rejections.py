"""A row one file rejected against another file's import is judged again when that import leaves the ledger.

Each scenario imports single-account files with no data source behind them, so two files describing one
account are two sources and a later file's row inside an earlier file's covered range is refused against it.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import UploadFile

from backend.db.database import SHARED_OWNER_ID, get_db, init_db, reset_current_db_path, set_current_db_path
from backend.routers.accounts import delete_account, rescan_duplicates_for_detection_change
from backend.routers.import_export import run_import, undo_batch
from backend.routers.import_export.core import rejudge_orphaned_rejections
from backend.routers.sync import SYNC_SOURCE_KIND
from backend.routers.transactions import empty_transaction_trash

# CORNER DELI on the 3rd is inside the covered range the file claims: the last date it carries, the 20th,
# opens the trailing window the default leaves uncovered, and the 3rd is the last date before it.
AGGREGATOR_EXPORT = (
    "Date,Description,Amount\n"
    "2025-11-03,CORNER DELI,-14.50\n"
    "2025-11-20,CITY POWER,-88.00\n"
)
# The same deli charge as the bank words it — too differently for a text match, so only coverage refuses it.
BANK_EXPORT = (
    "Date,Description,Amount\n"
    "2025-11-03,POS PURCHASE 0042,-14.50\n"
    "2025-11-21,WATER UTILITY,-30.00\n"
)
# Two wallet exports funding the charge from the bank: nameless legs, which a covered date rejects
# outright, since a named payment would be let through on finding nothing to match.
WALLET_EXPORT = (
    "Date,Description,Amount\n"
    "2025-11-03,,-14.50\n"
    "2025-11-21,WATER UTILITY,-30.00\n"
)
WALLET_RE_EXPORT = (
    "Date,Description,Amount\n"
    "2025-11-03,,-14.50\n"
    "2025-11-22,BOOKSHOP,-12.00\n"
)


class RejudgeOrphanedRejectionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "rejudge.db"
        init_db(str(self.db_path))
        self.account_id = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.execute(
                """INSERT INTO account (id, external_account_id, provider, name, display_name, type, subtype, owner_id)
                   VALUES (?, ?, 'fixture_import', 'Everyday Checking', 'Everyday Checking', 'depository', 'checking', ?)""",
                (self.account_id, f"test_{self.account_id}", SHARED_OWNER_ID),
            )

    def tearDown(self):
        self.tempdir.cleanup()

    @contextmanager
    def _use_db_path(self):
        token = set_current_db_path(str(self.db_path))
        try:
            yield
        finally:
            reset_current_db_path(token)

    async def _import(self, filename: str, text: str, **extra) -> str:
        config = {
            "filename": filename, "profile_id": None, "account_id": self.account_id,
            "single_account_new": None, "account_map": {}, "skip_accounts": [], "new_accounts": None,
            "column_map": {"date": "Date", "description": "Description", "amount": "Amount"},
            "date_format": "%Y-%m-%d", "amount_convention": "single_signed", "skip_rows": 0,
            "apply_categorization": False, "use_imported_categories": False, **extra,
        }
        upload = UploadFile(filename=filename, file=io.BytesIO(text.encode("utf-8")))
        with self._use_db_path():
            return (await run_import(file=upload, config=json.dumps(config)))["batch_id"]

    def _undo(self, batch_id: str) -> None:
        with self._use_db_path():
            undo_batch(batch_id)

    def _deli_rows(self) -> list[tuple[str, str]]:
        """Every live ledger row for the deli charge, as (description, batch id)."""
        with self._use_db_path(), get_db() as conn:
            return [
                (r["raw_name"], r["import_batch_id"]) for r in conn.execute(
                    "SELECT raw_name, import_batch_id FROM txn "
                    "WHERE date = '2025-11-03' AND trashed_at IS NULL ORDER BY rowid"
                )
            ]

    def _held(self, batch_id: str) -> list[dict]:
        with self._use_db_path(), get_db() as conn:
            return [
                {"row": r["row_number"], "matched": json.loads(r["matched_transaction_json"])}
                for r in conn.execute(
                    "SELECT row_number, matched_transaction_json FROM import_batch_duplicate WHERE batch_id = ?",
                    (batch_id,),
                )
            ]

    async def test_undo_imports_a_row_nothing_else_accounts_for(self):
        aggregator = await self._import("aggregator.csv", AGGREGATOR_EXPORT)
        bank = await self._import("bank.csv", BANK_EXPORT)
        self.assertEqual(len(self._held(bank)), 1)

        self._undo(aggregator)

        self.assertEqual(self._deli_rows(), [("POS PURCHASE 0042", bank)])
        self.assertEqual(self._held(bank), [])

    async def test_the_oldest_file_comes_back_and_a_later_one_stays_rejected_against_it(self):
        # Both wallet files refused the leg against the aggregator, and each covers the 3rd itself. The
        # first file's leg comes back; the second's is then its duplicate, not a second copy. Judged with the
        # second file's claim in force, the first would be refused against it and neither would return.
        aggregator = await self._import("aggregator.csv", AGGREGATOR_EXPORT)
        wallet = await self._import("wallet.csv", WALLET_EXPORT)
        re_export = await self._import("wallet-again.csv", WALLET_RE_EXPORT)

        self._undo(aggregator)

        self.assertEqual(self._deli_rows(), [("", wallet)])
        held = self._held(re_export)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["matched"]["covered"]["source_batch_id"], wallet)
        self.assertEqual([c["import_batch_id"] for c in held[0]["matched"]["candidates"]], [wallet])

    async def test_a_replacement_file_takes_over_the_rejection(self):
        # Re-importing the aggregator in place of itself removes the rows the bank's rejection named, then
        # supplies them again; the rejection is judged after the new rows are in, so it moves onto them.
        aggregator = await self._import("aggregator.csv", AGGREGATOR_EXPORT)
        bank = await self._import("bank.csv", BANK_EXPORT)

        replacement = await self._import("aggregator.csv", AGGREGATOR_EXPORT, replace_batch_id=aggregator)

        self.assertEqual(self._deli_rows(), [("CORNER DELI", replacement)])
        held = self._held(bank)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["matched"]["covered"]["source_batch_id"], replacement)

    async def test_a_row_a_replacement_brings_back_is_swept_like_a_fresh_import(self):
        # The same charge as the bank words it, a day later, was imported earlier onto another account: close
        # enough for the sweep to flag, not for the import to refuse. When the replacement no longer covers the
        # 3rd, the bank's deli row comes in, and the sweep a fresh import would run flags it.
        other_id = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.execute(
                """INSERT INTO account (id, external_account_id, provider, name, display_name, type, owner_id)
                   VALUES (?, ?, 'fixture_import', 'Joint Checking', 'Joint Checking', 'depository', ?)""",
                (other_id, f"test_{other_id}", SHARED_OWNER_ID),
            )
        await self._import("joint.csv", "Date,Description,Amount\n2025-11-04,POS PURCHASE 0042,-14.50\n", account_id=other_id)
        aggregator = await self._import("aggregator.csv", AGGREGATOR_EXPORT)
        bank = await self._import("bank.csv", BANK_EXPORT)
        self.assertEqual(len(self._held(bank)), 1)

        await self._import(
            "aggregator.csv", "Date,Description,Amount\n2025-11-20,CITY POWER,-88.00\n", replace_batch_id=aggregator)

        with self._use_db_path(), get_db() as conn:
            restored = conn.execute(
                "SELECT s.account_id AS suspect_account FROM txn t "
                "LEFT JOIN txn s ON s.id = t.suspect_duplicate_of "
                "WHERE t.import_batch_id = ? AND t.date = '2025-11-03'", (bank,)).fetchone()
        self.assertEqual(restored["suspect_account"], other_id)

    async def test_a_garbled_copy_an_undo_lets_in_is_listed(self):
        # Both files hold a charge and a copy of it without its cents. The bank's two rows were refused as
        # duplicates of the aggregator's, so its own import never checked them.
        with self._use_db_path(), get_db() as conn:
            conn.execute("INSERT INTO csv_import_profile (id, name, column_map) VALUES ('bank', 'Bank', '{}')")
        aggregator = await self._import("aggregator.csv", AGGREGATOR_EXPORT + "2025-11-03,CORNER DELI,-14.00\n")
        bank = await self._import("bank.csv", (
            "Date,Description,Amount\n"
            "2025-11-03,POS PURCHASE 0042,-14.50\n"
            "2025-11-03,POS PURCHASE 0042,-14.00\n"
            "2025-11-21,WATER UTILITY,-30.00\n"), profile_id="bank")
        self.assertEqual(len(self._held(bank)), 2)

        self._undo(aggregator)

        with self._use_db_path(), get_db() as conn:
            suspects = [r["amount"] for r in conn.execute(
                "SELECT amount FROM data_problem_txn WHERE role = 'suspect'")]
        self.assertEqual([abs(amount) for amount in suspects], [14.0])

    async def _group_member_with_the_deli_charge(self) -> str:
        member_id = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.execute(
                """INSERT INTO account
                       (id, external_account_id, provider, name, display_name, type, owner_id, parent_account_id)
                   VALUES (?, ?, 'fixture_import', 'Old Checking', 'Everyday Checking', 'depository', ?, ?)""",
                (member_id, f"test_{member_id}", SHARED_OWNER_ID, self.account_id),
            )
        await self._import("old.csv", AGGREGATOR_EXPORT, account_id=member_id)
        return member_id

    async def _refused_against(self) -> str:
        """A file for a new account of the group, whose one row the group already holds."""
        batch_id = await self._import(
            "mine.csv", "Account,Date,Description,Amount\nNew,2025-11-03,CORNER DELI,-14.50\n",
            account_id=None,
            column_map={"date": "Date", "description": "Description", "amount": "Amount", "account": "Account"},
            new_accounts=[{"csv_value": "New", "name": "New Checking", "type": "depository",
                           "group_with_account_id": self.account_id}])
        self.assertEqual(len(self._held(batch_id)), 1)
        return batch_id

    async def test_deleting_an_account_imports_what_was_refused_against_it(self):
        member_id = await self._group_member_with_the_deli_charge()
        mine = await self._refused_against()

        with self._use_db_path():
            delete_account(member_id, transactions="delete")

        self.assertEqual(self._deli_rows(), [("CORNER DELI", mine)])
        self.assertEqual(self._held(mine), [])

    async def test_deleting_an_account_restores_what_was_removed_as_its_duplicate(self):
        member_id = await self._group_member_with_the_deli_charge()
        mine = await self._import("mine.csv", "Date,Description,Amount\n2025-11-03,CORNER DELI,-14.50\n")
        self.assertNotIn(("CORNER DELI", mine), self._deli_rows())

        with self._use_db_path():
            delete_account(member_id, transactions="delete")

        self.assertEqual(self._deli_rows(), [("CORNER DELI", mine)])

    async def test_deleting_an_account_does_not_bring_back_a_charge_the_user_had_trashed(self):
        member_id = await self._group_member_with_the_deli_charge()
        mine = await self._refused_against()
        with self._use_db_path(), get_db() as conn:
            conn.execute("UPDATE txn SET trashed_at = datetime('now') WHERE account_id = ?", (member_id,))

        with self._use_db_path():
            delete_account(member_id, transactions="delete")

        self.assertEqual(self._deli_rows(), [])
        self.assertEqual(len(self._held(mine)), 1)

    async def test_emptying_the_trash_of_a_sync_s_last_row_does_not_bring_its_duplicate_back(self):
        # Unlike a file's, a sync's card goes with its last row, by the Trash or with the account.
        for remove in ("trash", "account"):
            with self.subTest(remove):
                self.setUp()
                member_id = await self._group_member_with_the_deli_charge()
                mine = await self._refused_against()
                with self._use_db_path(), get_db() as conn:
                    conn.execute("UPDATE import_batch SET source_kind = ? WHERE filename = 'old.csv'", (SYNC_SOURCE_KIND,))
                    conn.execute("UPDATE txn SET trashed_at = datetime('now') WHERE account_id = ?", (member_id,))
                with self._use_db_path():
                    if remove == "trash":
                        empty_transaction_trash(scope="all", older_than="all")
                    else:
                        delete_account(member_id, transactions="delete")
                    with get_db() as conn:
                        self.assertIsNone(conn.execute(
                            "SELECT 1 FROM import_batch WHERE filename = 'old.csv'").fetchone())
                        rejudge_orphaned_rejections(conn)
                self.assertEqual(self._deli_rows(), [])
                self.assertEqual(len(self._held(mine)), 1)

    async def test_a_refused_row_of_the_deleted_account_itself_stays_out(self):
        await self._import("aggregator.csv", AGGREGATOR_EXPORT)
        bank = await self._import("bank.csv", BANK_EXPORT)
        self.assertEqual(len(self._held(bank)), 1)

        with self._use_db_path():
            delete_account(self.account_id, transactions="delete")

        self.assertEqual(self._deli_rows(), [])

    async def test_a_purged_match_does_not_bring_its_duplicate_back(self):
        # The aggregator is still imported; the user deleted its deli row outright. That is a decision
        # about the transaction, and undoing an unrelated file must not reopen the bank's rejection.
        aggregator = await self._import("aggregator.csv", AGGREGATOR_EXPORT)
        bank = await self._import("bank.csv", BANK_EXPORT)
        unrelated = await self._import("other.csv", "Date,Description,Amount\n2025-12-15,HARDWARE,-9.00\n")
        with self._use_db_path(), get_db() as conn:
            conn.execute("DELETE FROM txn WHERE import_batch_id = ? AND date = '2025-11-03'", (aggregator,))

        self._undo(unrelated)

        self.assertEqual(self._deli_rows(), [])
        self.assertEqual(len(self._held(bank)), 1)

    async def test_the_app_load_catch_up_judges_rejections_orphaned_before_it_existed(self):
        # An undo that left the bank's rejection behind, as every undo did before rejections were re-judged.
        aggregator = await self._import("aggregator.csv", AGGREGATOR_EXPORT)
        bank = await self._import("bank.csv", BANK_EXPORT)
        with self._use_db_path(), get_db() as conn:
            conn.execute("DELETE FROM txn WHERE import_batch_id = ?", (aggregator,))
            conn.execute("DELETE FROM import_batch_account WHERE batch_id = ?", (aggregator,))
            conn.execute("UPDATE import_batch SET status = 'undone' WHERE id = ?", (aggregator,))
            conn.execute("DELETE FROM db_meta WHERE key = 'duplicate_detection_version'")

        with self._use_db_path():
            rescan_duplicates_for_detection_change()

        self.assertEqual(self._deli_rows(), [("POS PURCHASE 0042", bank)])
        self.assertEqual(self._held(bank), [])


if __name__ == "__main__":
    unittest.main()
