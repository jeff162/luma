# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""v107 pairs a duplicate report stored before pairing, so one existing transaction is named by one row."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from backend.db import database
from backend.db import migrations


def covered(txn_id):
    return {"covered": {}, "candidates": [{"id": txn_id, "day_offset": 0, "text_relation": "exact"}],
            "candidate_count": 1}


class PairStoredReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "upgrade.db")
        database.init_db(self.db_path)
        with database.get_db(self.db_path) as conn:
            conn.execute("INSERT INTO account (id, name, display_name) VALUES ('a1', 'Card', 'Card')")
            conn.execute("INSERT INTO txn (id, account_id, amount, date) VALUES ('t1', 'a1', -6, '2026-09-01')")
            conn.execute("INSERT INTO import_batch (id, filename, status) VALUES ('file', 'file', 'completed')")
            for number, reviewed in ((1, None), (2, None), (3, "2026-10-02")):
                conn.execute(
                    "INSERT INTO import_batch_duplicate (batch_id, row_number, reason, values_json, "
                    "txn_payload_json, matched_transaction_json, reviewed_at) VALUES ('file', ?, 'r', '{}', '{}', ?, ?)",
                    (number, json.dumps(covered("t1")), reviewed),
                )
            migrations.set_db_version(conn, 106)

    def tearDown(self):
        self.tmp.cleanup()

    def _check(self):
        with database.get_db(self.db_path) as conn:
            rows = {r["row_number"]: (json.loads(r["matched_transaction_json"]), r["review_substate"])
                    for r in conn.execute("SELECT * FROM import_batch_duplicate")}
        self.assertNotIn("contested", rows[1][0])
        self.assertEqual((rows[2][0]["contested"], rows[2][1]), ({"row": 1}, "contested"))
        self.assertEqual(rows[3], (covered("t1"), None), "a reviewed row keeps what it was reviewed with")

    def test_an_upgrade_gives_the_transaction_to_one_row(self):
        database.init_db(self.db_path)
        self._check()

    def test_restoring_an_older_backup_pairs_it_again(self):
        with database.get_db(self.db_path) as conn:
            migrations.run_post_restore_data_init(conn, 106)
        self._check()
