# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""v106 leaves one record of each transaction a connection's syncs rejected, on the earliest card."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from backend.db import database
from backend.db import migrations


class RepeatedHeldRowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "upgrade.db")
        database.init_db(self.db_path)
        with database.get_db(self.db_path) as conn:
            for connection in ("conn-1", "conn-2"):
                conn.execute("INSERT INTO connection (id, provider, external_id, credential, institution) "
                             "VALUES (?, 'simplefin', ?, '', 'Northgate')", (connection, connection))
            # (card, connection, when, the provider id and description of each row it holds)
            for card, connection, when, rows in (
                ("initial", "conn-1", "2026-08-01", [("a", "first"), ("b", "only")]),
                ("october", "conn-1", "2026-10-01", [("a", "second"), ("c", "one"), ("c", "two")]),
                ("emptied", "conn-1", "2026-11-01", [("a", "newest")]),
                ("other", "conn-2", "2026-11-02", [("a", "elsewhere")]),
                ("file", None, "2026-11-03", [(None, "x"), (None, "x")]),
            ):
                conn.execute(
                    "INSERT INTO import_batch (id, filename, status, connection_id, imported_at, source_kind, "
                    "row_count, deduped_count, config_snapshot) VALUES (?, ?, 'completed', ?, ?, ?, ?, ?, ?)",
                    (card, card, connection, when, "connection_sync" if connection else "csv", len(rows),
                     len(rows), json.dumps({"import_summary": {"deduped_count": len(rows)}})),
                )
                for number, (provider_id, text) in enumerate(rows, 1):
                    conn.execute(
                        "INSERT INTO import_batch_duplicate (batch_id, row_number, reason, values_json, "
                        "txn_payload_json) VALUES (?, ?, 'r', ?, ?)",
                        (card, number, json.dumps({"Description": text}),
                         json.dumps({"external_transaction_id": provider_id} if provider_id else {})),
                    )
            conn.execute("UPDATE import_batch_duplicate SET reviewed_at = '2026-10-02' "
                         "WHERE batch_id = 'october' AND row_number = 1")
            conn.execute("UPDATE import_batch_duplicate SET enriched_at = '2026-10-03', enriched_txn_id = 't', "
                         "enriched_delta_json = '[]' WHERE batch_id = 'october' AND row_number = 2")
            migrations.set_db_version(conn, 105)

    def tearDown(self):
        self.tmp.cleanup()

    def _check(self):
        with database.get_db(self.db_path) as conn:
            held = [(r["batch_id"], r["row_number"], json.loads(r["values_json"])["Description"],
                     r["reviewed_at"], r["enriched_txn_id"]) for r in conn.execute(
                "SELECT * FROM import_batch_duplicate ORDER BY batch_id, row_number")]
            cards = {r["id"]: (r["row_count"], r["deduped_count"],
                               json.loads(r["config_snapshot"])["import_summary"]["deduped_count"])
                     for r in conn.execute("SELECT * FROM import_batch")}
        self.assertEqual(held, [
            ("file", 1, "x", None, None), ("file", 2, "x", None, None),
            ("initial", 1, "newest", "2026-10-02", None), ("initial", 2, "only", None, None),
            ("october", 2, "two", None, "t"), ("other", 1, "elsewhere", None, None),
        ])
        self.assertEqual(cards, {"initial": (2, 2, 2), "october": (1, 1, 1), "other": (1, 1, 1),
                                 "file": (2, 2, 2)})

    def test_an_upgrade_keeps_one_record_per_transaction(self):
        database.init_db(self.db_path)
        self._check()

    def test_restoring_an_older_backup_collapses_them_again(self):
        with database.get_db(self.db_path) as conn:
            migrations.run_post_restore_data_init(conn, 105)
        self._check()


if __name__ == "__main__":
    unittest.main()
