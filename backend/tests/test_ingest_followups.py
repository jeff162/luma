"""The checks an ingest owes its rows are recorded with them, so one that fails is run again.

The duplicate sweep, the garbled-copy check and the marketplace order link each look only at the rows an
ingest brought. Run once after the commit and logged when they failed, a failure meant those rows were never
checked. These pin that the debt is recorded with the rows, stands until its check succeeds, and is retried.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from fastapi import UploadFile

from backend.db.database import SHARED_OWNER_ID, get_db, init_db, reset_current_db_path, set_current_db_path
from backend.routers.accounts import rescan_duplicates_for_detection_change
from backend.routers.import_export import marketplaces, run_import
from backend.services import data_problems, duplicate_detection, ingest_followups
from backend.services.ingest_followups import DUPLICATE_SWEEP, GARBLED_COPIES, MARKETPLACE_LINK

EXPORT = "Date,Description,Amount\n2025-11-03,CORNER DELI,-14.50\n2025-11-20,CITY POWER,-88.00\n"


class IngestFollowupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "followups.db"
        init_db(str(self.db_path))
        self.account_id = str(uuid.uuid4())
        with self._use_db_path(), get_db() as conn:
            conn.execute(
                """INSERT INTO account (id, external_account_id, provider, name, display_name, type, subtype, owner_id)
                   VALUES (?, ?, 'fixture_import', 'Everyday Checking', 'Everyday Checking', 'depository', 'checking', ?)""",
                (self.account_id, f"test_{self.account_id}", SHARED_OWNER_ID),
            )
            conn.execute("INSERT INTO import_batch (id, filename) VALUES ('card-1', 'card')")

    def tearDown(self):
        self.tempdir.cleanup()

    @contextmanager
    def _use_db_path(self):
        token = set_current_db_path(str(self.db_path))
        try:
            yield
        finally:
            reset_current_db_path(token)

    async def _import(self) -> str:
        config = {
            "filename": "checking.csv", "profile_id": None, "account_id": self.account_id,
            "single_account_new": None, "account_map": {}, "skip_accounts": [], "new_accounts": None,
            "column_map": {"date": "Date", "description": "Description", "amount": "Amount"},
            "date_format": "%Y-%m-%d", "amount_convention": "single_signed", "skip_rows": 0,
            "apply_categorization": False, "use_imported_categories": False,
        }
        upload = UploadFile(filename="checking.csv", file=io.BytesIO(EXPORT.encode("utf-8")))
        with self._use_db_path():
            return (await run_import(file=upload, config=json.dumps(config)))["batch_id"]

    def _owed(self) -> list[dict]:
        with self._use_db_path(), get_db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT check_name, batch_id, txn_ids, options FROM ingest_followup_owed ORDER BY id")]

    def _owe(self, check, **kwargs) -> int:
        with self._use_db_path(), get_db() as conn:
            return ingest_followups.owe(conn, check, **kwargs)

    def _age(self):
        with self._use_db_path(), get_db() as conn:
            conn.execute("UPDATE ingest_followup_owed SET owed_at = datetime('now', '-1 hour')")

    async def test_a_sweep_that_fails_after_an_import_is_run_again_by_the_catch_up(self):
        with mock.patch.object(duplicate_detection, "sweep_import_suspects", side_effect=RuntimeError("boom")):
            batch_id = await self._import()
        self.assertEqual([(o["check_name"], o["batch_id"]) for o in self._owed()], [(DUPLICATE_SWEEP, batch_id)],
                         "the sweep stays owed, and the checks after it still ran")

        with self._use_db_path(), mock.patch.object(duplicate_detection, "sweep_import_suspects") as sweep:
            self.assertEqual(rescan_duplicates_for_detection_change(), {"skipped": True}, "not overdue yet")
            self._age()
            rescan_duplicates_for_detection_change()
        sweep.assert_called_once()
        self.assertEqual(sweep.call_args.args[1], batch_id)
        self.assertEqual(self._owed(), [])

    def test_debts_of_one_card_are_settled_together(self):
        # A sync owes a card's sweep at every page it commits; the settle runs one sweep over all of them.
        owed = [self._owe(DUPLICATE_SWEEP, batch_id="card-1", txn_ids=ids) for ids in (["t1", "t2"], ["t3"])]
        with self._use_db_path(), mock.patch.object(duplicate_detection, "sweep_import_suspects") as sweep:
            ingest_followups.settle(owed)
        sweep.assert_called_once()
        self.assertEqual(sweep.call_args.kwargs["txn_ids"], ["t1", "t2", "t3"])
        self.assertEqual(self._owed(), [])

    def test_import_anyways_narrowings_survive_a_retry(self):
        # A retry must not promote, or hand back, the pair the user has just answered.
        self._owe(DUPLICATE_SWEEP, batch_id="card-1", txn_ids=["t1"], promote=False,
                  exclude_pairs={("t1", "t0")})
        self._age()
        with self._use_db_path(), mock.patch.object(duplicate_detection, "sweep_import_suspects") as sweep:
            ingest_followups.settle()
        self.assertFalse(sweep.call_args.kwargs["promote"])
        self.assertEqual(sweep.call_args.kwargs["exclude_pairs"], {("t1", "t0")})

    def test_a_failing_check_stays_owed_and_the_others_still_run(self):
        owed = [self._owe(check, txn_ids=["t1"]) for check in (GARBLED_COPIES, MARKETPLACE_LINK)]
        with self._use_db_path(), \
                mock.patch.object(data_problems, "list_garbled", side_effect=RuntimeError("boom")), \
                mock.patch.object(marketplaces, "link_new_charges") as link:
            ingest_followups.settle(owed)
        link.assert_called_once()
        self.assertEqual([o["check_name"] for o in self._owed()], [GARBLED_COPIES])

    def test_the_catch_up_leaves_a_debt_its_own_settle_is_still_running(self):
        self._owe(GARBLED_COPIES, txn_ids=["t1"])
        with self._use_db_path(), mock.patch.object(data_problems, "list_garbled") as listed:
            ingest_followups.settle()
        listed.assert_not_called()
        self.assertEqual(len(self._owed()), 1)

    def test_a_batch_taken_away_takes_its_debts(self):
        self._owe(DUPLICATE_SWEEP, batch_id="card-1")
        with self._use_db_path(), get_db() as conn:
            conn.execute("DELETE FROM import_batch WHERE id = 'card-1'")
        self.assertEqual(self._owed(), [])


if __name__ == "__main__":
    unittest.main()
