"""
An upgrade that fails leaves the old database as it was, and the next start runs it again.

The failure is raised once a migration has done its work, at three points in the chain: after one that only
alters tables, after v51, and after the last one, which also catches any earlier migration that commits. The
upgrade goes through `init_db`, which runs steps of its own around the migrations. The old database already has
the groups those steps would add, so nothing has changed a row by the time the first table is altered.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.db import database
from backend.db import migrations

BASELINE = Path(__file__).parent / "fixtures" / "schema_v17.sql"

# Stamped 19, which differs from 17 only by tables `init_db` adds, so that v20 is the first migration to run:
# recording a version is itself a change to a row, so only the first migration can alter a table before one.
ROWS = """
    INSERT INTO db_meta (key, value) VALUES ('version', '19');
    INSERT INTO category (id, name, category_type, system_key) VALUES
        ('grp', 'Transfers', 'expense', 'transfers'), ('reimb', 'Reimbursable', 'expense', 'reimbursable'),
        ('none', 'Unassigned', NULL, 'unassigned');
    INSERT INTO category (id, parent_id, name, category_type) VALUES ('leaf', 'grp', 'Card payment', 'expense');
    INSERT INTO account (id, plaid_account_id, plaid_item_id, name, display_name)
        VALUES ('acc', 'ext-1', 'csv_import', 'Checking', 'Checking');
    INSERT INTO txn (id, plaid_transaction_id, account_id, category_id, amount, raw_name, date)
        VALUES ('t1', 'prov-1', 'acc', 'leaf', 12.5, 'CORNER MARKET', '2026-02-03');
"""


def _old_objects(path: str, names: set[str] | None = None) -> dict:
    """The definition of every table, index and trigger, and every row of each table. `names` limits it to
    the objects the old database had, since `init_db` may add missing tables that stay."""
    conn = sqlite3.connect(path)
    try:
        found = {}
        for name, kind, sql in conn.execute(
                "SELECT name, type, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall():
            if names is None or name in names:
                rows = conn.execute(f'SELECT * FROM "{name}"').fetchall() if kind == "table" else None
                found[name] = (sql, rows)
        return found
    finally:
        conn.close()


class FailedUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "old.db")
        conn = sqlite3.connect(self.path)
        conn.executescript(BASELINE.read_text() + ROWS)
        conn.close()

    def _fail_after(self, version: int):
        real = migrations.MIGRATIONS[version]

        def failing(conn):
            real(conn)
            raise RuntimeError("upgrade interrupted")

        return mock.patch.dict(migrations.MIGRATIONS, {version: failing})

    def test_the_old_database_is_unchanged_and_the_next_start_upgrades_it(self):
        before = _old_objects(self.path)
        for version in (20, 51, migrations.CURRENT_VERSION):
            with self.subTest(failed_at=version):
                with self._fail_after(version), self.assertRaisesRegex(RuntimeError, "upgrade interrupted"):
                    database.init_db(self.path)
                self.assertEqual(_old_objects(self.path, set(before)), before)

        database.init_db(self.path)
        with database.get_db(self.path) as conn:
            self.assertEqual(migrations.get_db_version(conn), migrations.CURRENT_VERSION)
            row = conn.execute("SELECT external_transaction_id, amount FROM txn WHERE id = 't1'").fetchone()
        self.assertEqual(tuple(row), ("plaid:prov-1", 12.5))


if __name__ == "__main__":
    unittest.main()
