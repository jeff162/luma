"""
What a migration does to existing rows also happens to the rows of a restored older backup.

A restore loads old rows into the current schema, so a migration's change to them is made only if it is
registered in `POST_RESTORE_DATA_INIT`. A missing entry fails nowhere else: the restore succeeds and the rows
are quietly wrong. The guard reads each migration's source, because what a statement does to rows cannot be
seen by running it on a database that has none.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.db import database, migrations
from backend.routers.import_export.backup import CONTENT_HASH_FIELD, RestoreRequest, build_backup_data, restore_backup
from backend.tests.test_backup_restore import BackupFixtureTestCase

BASELINE = Path(__file__).parent / "fixtures" / "schema_v17.sql"

_CHANGES_ROWS = re.compile(
    r"\b(INSERT\s+(OR\s+\w+\s+)?INTO|REPLACE\s+INTO|DELETE\s+FROM|UPDATE\s+(OR\s+\w+\s+)?\S+\s+SET)\b", re.I)


def _versions_that_change_data(source: str) -> set[int]:
    """The migrations that hold a statement changing rows, themselves or through a function of the module,
    or that reach code outside it, which this cannot read and so counts as changing data."""
    tree = ast.parse(source)
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    constants = {target.id: node.value for node in tree.body if isinstance(node, ast.Assign)
                 for target in node.targets if isinstance(target, ast.Name)}
    outside = {alias.asname or alias.name for node in tree.body
               if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("backend.db")
               for alias in node.names if not alias.name.isupper()}

    def changes_rows(node, seen) -> bool:
        docstring = node.body[0].value if (
            isinstance(node, ast.FunctionDef) and isinstance(node.body[0], ast.Expr)) else None
        for part in ast.walk(node):
            if isinstance(part, ast.JoinedStr):
                # An interpolated name stands in as a word, so `UPDATE {table} SET` still reads as one.
                text = "".join(v.value if isinstance(v, ast.Constant) else "x" for v in part.values)
                if _CHANGES_ROWS.search(text):
                    return True
            elif isinstance(part, ast.Constant) and isinstance(part.value, str):
                if part is not docstring and _CHANGES_ROWS.search(part.value):
                    return True
            elif isinstance(part, ast.ImportFrom) and (part.module or "").startswith("backend"):
                return True
            elif isinstance(part, ast.Name) and part.id not in seen:
                if part.id in outside:
                    return True
                target = functions.get(part.id, constants.get(part.id))
                if target is not None:
                    seen.add(part.id)
                    if changes_rows(target, seen):
                        return True
        return False

    versions = set()
    for function in functions.values():
        for decorator in function.decorator_list:
            if isinstance(decorator, ast.Call) and getattr(decorator.func, "id", None) == "migration":
                if changes_rows(function, {function.name, "migration"}):
                    versions.add(decorator.args[0].value)
    return versions


class EveryDataChangeIsAccountedForTests(unittest.TestCase):
    def test_each_is_registered_for_restore_or_listed_with_a_reason(self):
        changing = _versions_that_change_data(inspect.getsource(migrations))
        registered = set(migrations.POST_RESTORE_DATA_INIT)
        excepted = set(migrations.RESTORE_NEEDS_NO_DATA_INIT)
        self.assertEqual(
            changing - registered - excepted, set(),
            "these migrations change rows that a restored older backup also carries: register the data half in "
            "POST_RESTORE_DATA_INIT, or give the reason a restore does not need it in RESTORE_NEEDS_NO_DATA_INIT")
        self.assertEqual(excepted - changing, set(), "these no longer change data; remove the exception")
        self.assertEqual(excepted & registered, set(), "these are registered; remove the exception")
        self.assertTrue(all(reason.strip() for reason in migrations.RESTORE_NEEDS_NO_DATA_INIT.values()))

    def test_the_guard_sees_a_change_however_the_migration_makes_it(self):
        source = '''
from backend.db.epochs import KEY, bump_epoch
_SQL = "DELETE FROM txn"
def _fill(conn):
    conn.execute("UPDATE txn SET a = 1")
@migration(1)
def _direct(conn):
    conn.execute(f"UPDATE {table} SET a = 1")
@migration(2)
def _through_a_function(conn):
    _fill(conn)
@migration(3)
def _through_a_constant(conn):
    conn.execute(_SQL)
@migration(4)
def _through_a_service(conn):
    from backend.services.x import fill
@migration(5)
def _through_an_import(conn):
    bump_epoch(conn, KEY)
@migration(6)
def _schema_only(conn):
    """Rows keep the default, so no UPDATE txn SET is needed."""
    conn.execute("ALTER TABLE txn ADD COLUMN b TEXT REFERENCES a(id) ON DELETE SET NULL")
'''
        self.assertEqual(_versions_that_change_data(source), {1, 2, 3, 4, 5})


# (row number, what the import matched the row to), as reports written before v61 hold them.
_REJECTED = (
    (1, {"covered": True, "candidates": []}),
    (2, {"covered": True, "candidates": [{"id": "other", "cross_account": True, "date": "2026-02-03"}]}),
    (3, {"id": "t1"}),
)


class RestoredDuplicatesTests(BackupFixtureTestCase):
    """A backup from before v61 restores with the review states an upgrade gives the same rows."""

    def _insert(self, conn):
        conn.execute("INSERT INTO import_batch (id, filename, deduped_count) VALUES ('card', 'a.csv', 3)")
        conn.executemany(
            "INSERT INTO import_batch_duplicate (batch_id, row_number, reason, values_json, "
            "matched_transaction_json, txn_payload_json) VALUES ('card', ?, 'covered', '{}', ?, ?)",
            [(number, json.dumps(matched), json.dumps({"date": "2026-02-03", "amount": number * 10.0}))
             for number, matched in _REJECTED])

    def _states(self, conn) -> dict:
        return {row["row_number"]: row["review_substate"] for row in conn.execute(
            "SELECT row_number, review_substate FROM import_batch_duplicate WHERE batch_id = 'card'")}

    def test_a_restore_marks_the_rows_an_upgrade_marks(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "old.db")
            conn = sqlite3.connect(path)
            conn.executescript(BASELINE.read_text() + "INSERT INTO db_meta VALUES ('version', '17');")
            self._insert(conn)
            conn.commit()
            conn.close()
            database.init_db(path)
            with database.get_db(path) as conn:
                upgraded = self._states(conn)
        self.assertEqual(upgraded[1], "no_match")

        with self._use_db_path():
            with database.get_db() as conn:
                self._insert(conn)
                payload = build_backup_data(conn)
            for row in payload["import_batch_duplicates"]:
                del row["review_substate"]
            payload["schema_version"] = 60
            payload.pop(CONTENT_HASH_FIELD, None)
            restore_backup(RestoreRequest(data=payload, force=True))
            with database.get_db() as conn:
                self.assertEqual(self._states(conn), upgraded)

    def test_the_transfers_group_of_an_older_backup_gets_its_identity(self):
        # Without it, renaming the group before the next start would leave the app unable to find it.
        with self._use_db_path():
            with database.get_db() as conn:
                payload = build_backup_data(conn)
            transfers = next(row for row in payload["categories"] if row["system_key"] == "transfers")
            transfers["system_key"] = None
            payload["schema_version"] = 52
            payload.pop(CONTENT_HASH_FIELD, None)
            restore_backup(RestoreRequest(data=payload, force=True))
            with database.get_db() as conn:
                keyed = [r["id"] for r in conn.execute("SELECT id FROM category WHERE system_key = 'transfers'")]
        self.assertEqual(keyed, [transfers["id"]])


if __name__ == "__main__":
    unittest.main()
