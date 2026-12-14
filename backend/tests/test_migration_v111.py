"""v111 records whether a series' name was chosen by the user. Nothing recorded a rename before, so only a name
the series' charges would produce today counts as the detector's; any other may be one the user typed."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from backend.db import database
from backend.db import migrations


class ClassifySeriesNamesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "upgrade.db")
        database.init_db(self.db_path)
        with database.get_db(self.db_path) as conn:
            conn.execute("INSERT INTO account (id, name, display_name) VALUES ('a', 'Checking', 'Checking')")
            for series_id, name, source in (("kept", "Streamly", "auto"), ("typed", "Family streaming", "auto"),
                                            ("empty", "Gym", "manual"), ("rule", "Utilities", "rule")):
                conn.execute(
                    "INSERT INTO recurring_series (id, payee_key, display_name, cadence, period_days, source, "
                    "confirmed) VALUES (?, ?, ?, 'monthly', 30, ?, 1)",
                    (series_id, name.lower(), name, source),
                )
            for series_id in ("kept", "typed"):
                for i in range(4):
                    conn.execute(
                        "INSERT INTO txn (id, account_id, amount, date, raw_name, display_name, "
                        "recurring_series_id) VALUES (?, 'a', 15.99, ?, 'STREAMLY', 'Streamly', ?)",
                        (f"{series_id}{i}", (date(2026, 11, 1) - timedelta(days=30 * i)).isoformat(), series_id),
                    )
            migrations.set_db_version(conn, 110)

    def tearDown(self):
        self.tmp.cleanup()

    def _sources(self):
        with database.get_db(self.db_path) as conn:
            return {r["id"]: r["name_source"]
                    for r in conn.execute("SELECT id, name_source FROM recurring_series").fetchall()}

    def _check(self):
        sources = self._sources()
        self.assertEqual(sources["kept"], "detected", "its charges give it this name")
        self.assertEqual(sources["typed"], "user", "a name its charges do not give it may be the user's")
        self.assertEqual(sources["empty"], "user", "with no charges nothing says the name was not typed")
        self.assertEqual(sources["rule"], "detected", "a rule-backed series is left alone")

    def test_upgrade(self):
        database.init_db(self.db_path)
        self._check()

    def test_restore_of_an_older_backup(self):
        with database.get_db(self.db_path) as conn:
            migrations.run_post_restore_data_init(conn, 110)
        self._check()


if __name__ == "__main__":
    unittest.main()
