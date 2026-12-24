"""
A GET request must not hold the write lock past its own write (`docs/architecture.md` → *Database
concurrency*).

A DELETE or UPDATE takes SQLite's write lock even when it matches nothing, and the caller's transaction
then holds it until its block ends. Several read paths write a cache or a maintenance fix and then go on
reading for the length of a listing, so a write left open there makes every other writer wait out the
busy timeout behind a request that is only reading. Nothing fails until two requests collide, which is why
it is pinned twice: the cache helpers directly, where `conn.in_transaction` is true exactly while the
connection holds the lock, and every GET route against the demo ledger, traced statement by statement.
"""

from __future__ import annotations

import tempfile
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from fastapi.openapi.utils import get_openapi

from backend.db import database
from backend.db.database import get_db, init_db, reset_current_db_path, set_current_db_path
from backend.services.import_batch_totals import refresh_batch_totals
from backend.services.reconciliation_attention import batch_attention, ledger_cached
from backend.tests._api_client import api_client


class ReadPathWriteLockTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "read-path-lock.db"
        init_db(str(self.db_path))
        self.account_id, self.batch_id = str(uuid.uuid4()), str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO account (id, provider, name, display_name, type) "
                    "VALUES (?, 'fixture', 'Checking', 'Checking', 'depository')",
                    (self.account_id,),
                )
                conn.execute("INSERT INTO import_batch (id, filename) VALUES (?, 'statement.csv')", (self.batch_id,))
                conn.execute(
                    "INSERT INTO import_batch_account (batch_id, csv_value, account_id) VALUES (?, '', ?)",
                    (self.batch_id, self.account_id),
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

    def test_reconciling_a_consistent_history_takes_no_write_lock(self):
        with self._use_db_path():
            with get_db() as conn:
                refresh_batch_totals(conn, [self.batch_id])
                self.assertFalse(conn.in_transaction)

    def test_a_cache_written_on_a_read_path_releases_the_lock_at_once(self):
        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(batch_attention(conn, self.batch_id, lambda _conn, _batch: 3), 3)
                self.assertFalse(conn.in_transaction)
                self.assertEqual(ledger_cached(conn, "fixture_cache", lambda _conn: {"n": 1}), {"n": 1})
                self.assertFalse(conn.in_transaction)

    def test_a_cache_written_inside_a_callers_write_leaves_that_write_whole(self):
        # Committing here would split the caller's own transaction, making half its work durable on its own.
        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE account SET display_name = 'Renamed' WHERE id = ?", (self.account_id,))
                batch_attention(conn, self.batch_id, lambda _conn, _batch: 3)
                self.assertTrue(conn.in_transaction)
                conn.rollback()
                name = conn.execute("SELECT display_name FROM account WHERE id = ?", (self.account_id,)).fetchone()
        self.assertEqual(name["display_name"], "Checking")


_WRITE_VERBS = ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER")

# A row of each kind a path parameter names, from the demo ledger plus the fixtures `setUp` adds. A route
# whose parameter is missing here fails the walk rather than being skipped.
_PATH_VALUES = {
    "account_id": "SELECT id FROM account ORDER BY rowid LIMIT 1",
    "txn_id": "SELECT txn_id FROM txn_split ORDER BY rowid LIMIT 1",
    "wallet_txn_id": "SELECT m.txn_id FROM txn_link_member m JOIN txn_link l ON l.id = m.link_id "
                     "WHERE l.kind = 'wallet_pair' LIMIT 1",
    "category_id": "SELECT id FROM category WHERE parent_id IS NOT NULL ORDER BY rowid LIMIT 1",
    "owner_id": "SELECT id FROM owner WHERE LOWER(name) <> 'shared' ORDER BY rowid LIMIT 1",
    "rule_id": "SELECT id FROM category_rule ORDER BY rowid LIMIT 1",
    "document_id": "SELECT id FROM document ORDER BY rowid LIMIT 1",
    "link_id": "SELECT id FROM txn_link WHERE kind = 'reimbursement' LIMIT 1",
    "batch_id": "SELECT id FROM import_batch WHERE source_kind = 'marketplace:amazon' LIMIT 1",
    "profile_id": "SELECT id FROM csv_import_profile ORDER BY rowid LIMIT 1",
    "connection_id": "SELECT id FROM connection LIMIT 1",
    "problem_id": "SELECT id FROM data_problem LIMIT 1",
    "file_id": "SELECT id FROM import_watch_file LIMIT 1",
    "provider": "SELECT 'simplefin'",
    "progress_id": "SELECT 'no-such-run'",
}
_PATH_OVERRIDES = {"/api/purchases/{link_id}": "SELECT id FROM txn_link WHERE kind = 'purchase' LIMIT 1"}

# Values for the query parameters a GET route requires. One missing fails the walk.
_REQUIRED_QUERY = {
    "q": "a",
    "group_id": "uncategorized",
    "ranges": "2025-01-01:2025-12-31",
    "before": "2025-01-01",
}

# Routes allowed to break the rule, each for its own reason.
_SECOND_CALL_WRITES = {
    # Recording that a backup was made is what the request is for, on every call.
    "/api/import-export/backup",
}
_READS_UNDER_LOCK = {
    # The download's own write: it records the backup, then reads the retention setting it prunes by.
    "/api/import-export/backup",
    # The history's reconcile probes each recent card and writes the ones that changed, so once one needs
    # a write the rest are probed under the lock. Bounded by its recent-card cap: about a millisecond on a
    # real ledger. The listing after it starts only once the reconcile has committed.
    "/api/import-export/batches",
}


@contextmanager
def _tracing_transactions():
    """Every transaction any connection ends, appended to `opened` as `(label, statements run after its first
    write)`, where the label is whatever `label[0]` held when it began. DDL outside a transaction is not
    counted: `CREATE TABLE IF NOT EXISTS` on an existing table takes no lock."""
    opened: list[tuple[str, list[str]]] = []
    label = [None]
    connect = database.sqlite3.connect

    def tracing_connect(path, *args, **kwargs):
        conn = connect(path, *args, **kwargs)
        current = [None]

        def trace(statement):
            verb = statement.lstrip().upper()
            if verb.startswith("BEGIN"):
                current[0] = {"label": label[0], "after_write": None}
            elif verb.startswith(("COMMIT", "END", "ROLLBACK")):
                if current[0] is not None:
                    opened.append((current[0]["label"], current[0]["after_write"] or []))
                current[0] = None
            elif current[0] is not None:
                if current[0]["after_write"] is not None:
                    current[0]["after_write"].append(" ".join(statement.split())[:120])
                elif verb.startswith(_WRITE_VERBS):
                    current[0]["after_write"] = []

        conn.set_trace_callback(trace)
        return conn

    with mock.patch.object(database.sqlite3, "connect", tracing_connect):
        yield opened, label


class GetRoutesWriteLockTests(unittest.TestCase):
    """Each GET route, run twice against the demo ledger: no read inside a transaction after its write, and
    no write at all on the second call, since a read path's maintenance write runs only when a read has
    found something to change."""

    def test_no_get_route_reads_under_its_write_or_writes_twice(self):
        with api_client() as (client, _data_path):
            # Imported inside the harness, which points both databases at temporary files first.
            from backend.main import app

            self.assertEqual(client.post("/api/auth/demo-data").status_code, 200)
            with get_db() as conn:
                profile_id = conn.execute("SELECT id FROM csv_import_profile LIMIT 1").fetchone()["id"]
                account_id = conn.execute("SELECT id FROM account LIMIT 1").fetchone()["id"]
                connection_id = str(uuid.uuid4())
                conn.execute("INSERT INTO connection (id, provider, institution) VALUES (?, 'simplefin', 'Fixture Bank')",
                             (connection_id,))
                conn.execute("INSERT INTO connection_account (connection_id, external_account_id, account_id, "
                             "mapping_mode) VALUES (?, 'ext-1', ?, 'existing')", (connection_id, account_id))
                conn.execute("INSERT INTO import_watch_file (id, profile_id, filename, size, mtime, state) "
                             "VALUES (?, ?, 'waiting.csv', 10, 1.0, 'parked')", (str(uuid.uuid4()), profile_id))
                conn.execute("INSERT INTO data_problem (id, kind, status, source_id, connection_id) "
                             "VALUES ('problem-1', 'extra', 'found', ?, ?)", (connection_id, connection_id))
                conn.execute("INSERT INTO data_problem_txn (id, problem_id, role, date, amount, record_json) "
                             "VALUES ('entry-1', 'problem-1', 'suspect', '2026-01-05', 5.0, '{\"record\": {}}')")
                urls = self._get_urls(conn, app)
            self.assertGreater(len(urls), 100, "the route walk found too few GET routes to mean anything")

            with _tracing_transactions() as (opened, label):
                for route, url in urls:
                    for call in (1, 2):
                        label[0] = (route, call)
                        response = client.get(url)
                        self.assertLess(response.status_code, 500, f"{url}: {response.text[:200]}")
                        self.assertNotEqual(response.status_code, 422, f"{url} was not reached: {response.text[:200]}")

        reads_under_lock = sorted({f"{route}: {reads[0]}" for (route, _call), reads in opened
                                   if reads and route not in _READS_UNDER_LOCK})
        second_call_writes = sorted({route for (route, call), _reads in opened
                                     if call == 2 and route not in _SECOND_CALL_WRITES})
        self.assertEqual(reads_under_lock, [], "these GET routes read while holding their write lock")
        self.assertEqual(second_call_writes, [], "these GET routes write again with nothing changed")

    def _get_urls(self, conn, app) -> list[tuple[str, str]]:
        schema = get_openapi(title="routes", version="0", routes=app.routes)
        urls = []
        for route, operations in schema["paths"].items():
            operation = operations.get("get")
            if not operation or not route.startswith("/api/"):
                continue
            url, query = route, []
            for parameter in operation.get("parameters", []):
                name = parameter["name"]
                if parameter["in"] == "path":
                    sql = _PATH_OVERRIDES.get(route) or _PATH_VALUES.get(name)
                    self.assertIsNotNone(sql, f"{route}: give path parameter {name!r} a value in _PATH_VALUES")
                    row = conn.execute(sql).fetchone()
                    self.assertIsNotNone(row, f"{route}: the fixture holds no row for {name!r}")
                    url = url.replace("{" + name + "}", str(row[0]))
                elif parameter.get("required"):
                    self.assertIn(name, _REQUIRED_QUERY, f"{route}: give query parameter {name!r} a value")
                    query.append(f"{name}={_REQUIRED_QUERY[name]}")
            urls.append((route, url + ("?" + "&".join(query) if query else "")))
        return urls


if __name__ == "__main__":
    unittest.main()
