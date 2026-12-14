"""The ledger epoch a client compares on its return: it must move for a write to anything the ledger pages
show — including tables the reconciliation epoch deliberately ignores — and the endpoint must report it."""

from backend.db.database import get_db
from backend.db.epochs import db_meta_epoch, ledger_epoch
from backend.tests._api_client import api_client


def test_a_write_the_recon_epoch_ignores_still_moves_the_ledger_epoch():
    with api_client() as (client, _):
        before = client.get("/api/app/ledger-epoch").json()["epoch"]
        with get_db() as conn:
            conn.execute("INSERT INTO tag (name, color) VALUES ('Trip', '#336699')")
        after = client.get("/api/app/ledger-epoch").json()["epoch"]
        assert after > before
        with get_db() as conn:
            assert ledger_epoch(conn) == after


def test_reading_does_not_move_it():
    with api_client() as (client, _):
        first = client.get("/api/app/ledger-epoch").json()["epoch"]
        client.get("/api/transactions")
        client.get("/api/tasks")
        assert client.get("/api/app/ledger-epoch").json()["epoch"] == first


def test_the_reference_epoch_moves_for_a_category_or_tag_and_not_for_a_transaction():
    # The client refetches its category and tag lists when this moves, so it has to move for a category
    # made where no picker sees it (an import's), and stay put for the ordinary edits that change neither.
    def reference():
        return client.get("/api/app/ledger-epoch").json()["reference_epoch"]

    with api_client() as (client, _):
        before = reference()
        with get_db() as conn:
            conn.execute("INSERT INTO account (id, name, display_name) VALUES ('acct-1', 'Checking', 'Checking')")
            conn.execute("INSERT INTO txn (id, account_id, date, amount, merchant_name) "
                         "VALUES ('t-1', 'acct-1', '2026-01-02', 5, 'Corner Market')")
        assert reference() == before
        with get_db() as conn:
            conn.execute("INSERT INTO category (id, name) VALUES ('cat-imported', 'Imported')")
        after_category = reference()
        assert after_category > before
        with get_db() as conn:
            conn.execute("INSERT INTO tag (name, color) VALUES ('Trip', '#336699')")
        assert reference() > after_category


def test_the_recon_epoch_ignores_a_categorize_and_moves_for_an_amount():
    # Each move recomputes every reconciliation count, so an edit the counts do not read must not move it;
    # one they do read must, or a count goes stale.
    with api_client():
        with get_db() as conn:
            conn.execute("INSERT INTO account (id, name, display_name) VALUES ('acct-1', 'Checking', 'Checking')")
            conn.execute("INSERT INTO category (id, name) VALUES ('cat-1', 'Groceries')")
            conn.execute("INSERT INTO txn (id, account_id, date, amount, merchant_name) "
                         "VALUES ('t-1', 'acct-1', '2026-01-02', 5, 'Corner Market')")
            before = db_meta_epoch(conn, "recon_epoch")
            conn.execute("UPDATE txn SET category_id = 'cat-1', category_source = 'user', needs_review = 0, "
                         "notes = 'weekly shop' WHERE id = 't-1'")
            assert db_meta_epoch(conn, "recon_epoch") == before
            conn.execute("UPDATE txn SET amount = 6 WHERE id = 't-1'")
            assert db_meta_epoch(conn, "recon_epoch") > before
