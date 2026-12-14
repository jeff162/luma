"""v108 gives a wallet file's held rows their transaction id, then confirms as duplicates the rows whose id the
source's duplicate records already hold for a row another origin brought in."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from backend.db import database
from backend.db import migrations

COVERED = {"covered": {}, "candidates": [{"id": "synced", "day_offset": 0, "text_relation": "exact"}],
           "candidate_count": 1}


class ConfirmCopiesBySourceIdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "upgrade.db")
        database.init_db(self.db_path)
        with database.get_db(self.db_path) as conn:
            conn.execute("INSERT INTO account (id, name, display_name, type) VALUES ('w', 'Wallet', 'Wallet', 'paypal')")
            conn.execute(
                "INSERT INTO csv_import_profile (id, name, column_map, date_format, amount_convention) "
                "VALUES ('src', 'Wallet files', '{}', '%Y-%m-%d', 'single_signed')"
            )
            conn.execute("INSERT INTO import_batch (id, filename, status) VALUES ('sync', 'Wallet sync', 'completed')")
            for batch in ("statement", "activity"):
                conn.execute(
                    "INSERT INTO import_batch (id, filename, status, profile_id, source_kind) "
                    "VALUES (?, ?, 'completed', 'src', 'source:paypal')",
                    (batch, batch),
                )
            conn.execute(
                "INSERT INTO txn (id, account_id, amount, date, raw_name, import_batch_id) "
                "VALUES ('synced', 'w', 49.2, '2026-09-29', 'Transfer to bank', 'sync')"
            )
            # The statement's row was rejected as the synced row, before the importer stored its id.
            payload = {"account_id": "w", "amount": 49.2, "date": "2026-09-29", "import_evidence": {
                "extra_text_fields": [{"header": "Transaction ID", "value": "TX1", "role": "categorical"}]}}
            conn.execute(
                "INSERT INTO import_batch_duplicate (batch_id, row_number, reason, values_json, txn_payload_json, "
                "matched_transaction_json) VALUES ('statement', 1, 'r', '{}', ?, ?)",
                (json.dumps(payload), json.dumps(COVERED)),
            )
            # The activity file's nameless copy of it, and an unrelated row of the same amount.
            for txn_id, source_id in (("copy", "TX1"), ("other", "TX2")):
                conn.execute(
                    "INSERT INTO txn (id, account_id, amount, date, raw_name, import_batch_id, source_transaction_id, "
                    "category_overridden, category_source) VALUES (?, 'w', 49.2, '2026-09-29', '', 'activity', ?, 1, "
                    "'manual')",
                    (txn_id, source_id),
                )
            migrations.set_db_version(conn, 107)

    def tearDown(self):
        self.tmp.cleanup()

    def _check(self):
        with database.get_db(self.db_path) as conn:
            rows = {r["id"]: dict(r) for r in conn.execute(
                "SELECT id, trashed_at, rejection_reason, suspect_duplicate_of, suspect_duplicate_reason, "
                "category_source FROM txn")}
            payload = json.loads(conn.execute("SELECT txn_payload_json FROM import_batch_duplicate").fetchone()[0])
        self.assertEqual(payload["source_transaction_id"], "TX1")
        copy = rows["copy"]
        self.assertIsNotNone(copy["trashed_at"])
        self.assertEqual((copy["rejection_reason"], copy["suspect_duplicate_of"], copy["suspect_duplicate_reason"]),
                         ("duplicate_confirmed", "synced", "source_transaction_id"))
        self.assertEqual(rows["synced"]["category_source"], "manual", "the kept row takes the copy's edits")
        self.assertIsNone(rows["synced"]["trashed_at"])
        self.assertIsNone(rows["other"]["trashed_at"], "another id is another transaction")

    def test_an_upgrade_confirms_the_copy(self):
        database.init_db(self.db_path)
        self._check()

    def test_restoring_an_older_backup_confirms_it_again(self):
        with database.get_db(self.db_path) as conn:
            migrations.run_post_restore_data_init(conn, 107)
        self._check()
