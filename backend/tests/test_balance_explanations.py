"""
What a balance discrepancy is put down to (`services/balance_explanations.py`): one transaction, and only when
nothing else fits, since the user is asked to report it to the bank's provider.
"""

from __future__ import annotations

import json
import unittest
from datetime import date, timedelta

from backend.db.database import SHARED_OWNER_ID, get_db
from backend.services import data_problems
from backend.services.balance_explanations import explained_account_discrepancies
from backend.tests._api_client import api_client, in_browser_session

START = date.today() - timedelta(days=30)
URL = "/api/accounts/sav/balance-discrepancy/list-problem"


def day(n: int) -> str:
    return (START + timedelta(days=n)).isoformat()


class ExplanationTests(unittest.TestCase):
    def setUp(self):
        client = api_client()
        self.client, _path = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        session = in_browser_session(self.client)
        session.__enter__()
        self.addCleanup(session.__exit__, None, None, None)
        with get_db() as conn:
            conn.execute("INSERT INTO connection (id, provider, external_id, credential, institution) "
                         "VALUES ('c', 'simplefin', 'x', '', 'Harborline Bridge')")
            conn.execute("INSERT INTO import_batch (id, filename, connection_id) VALUES ('b', 'sync', 'c')")
            for account_id, name in (("chk", "Harborline Checking"), ("sav", "Harborline Savings"), ("oth", "Other")):
                conn.execute("INSERT INTO account (id, name, display_name, type, owner_id, external_account_id) "
                             "VALUES (?, ?, ?, 'depository', ?, ?)", (account_id, name, name, SHARED_OWNER_ID, f"simplefin:{account_id}"))
                conn.execute("INSERT INTO connection_account (connection_id, external_account_id, account_id, mapping_mode, "
                             "provider_name) VALUES ('c', ?, ?, 'new', ?)", (f"simplefin:{account_id}", account_id, name))
            conn.execute("INSERT INTO category (id, name, exclude_from_totals) VALUES ('grp', 'Moves', 1)")
            conn.execute("INSERT INTO category (id, name, parent_id) VALUES ('mov', 'Between accounts', 'grp')")

    def balances(self, change: float) -> None:
        """Savings balances that move by `change` on day 10, whatever the rows say, after a deposit both have: one
        that never moved would be taken for a wallet's and not checked."""
        self.row("both", "sav", -10.0, 2)
        with get_db() as conn:
            conn.executemany(
                "INSERT INTO account_balance (account_id, as_of_date, source, balance, recorded_at) "
                "VALUES ('sav', ?, 'provider', ?, '2026-01-01 00:00:00')",
                [(day(n), 5000.0 + (10.0 if n >= 2 else 0.0) + (change if n >= 10 else 0.0)) for n in range(25)])

    def row(self, txn_id: str, account: str, amount: float, on: int, category: str | None = None, **values) -> None:
        values = {"id": txn_id, "account_id": account, "import_batch_id": "b", "date": day(on), "posted_date": day(on),
                  "amount": amount, "category_id": category, "raw_name": "Moved 123456789",
                  "external_transaction_id": f"simplefin:{account}:{txn_id}", **values}
        with get_db() as conn:
            conn.execute(f"INSERT INTO txn ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values()))

    def item(self) -> dict:
        with get_db() as conn:
            (item,) = explained_account_discrepancies(conn, "sav")
        return item

    def likely(self) -> dict | None:
        return self.item()["likely"]

    def add(self):
        return self.client.post(URL, json={"since": self.item()["since"]})

    def test_a_transfer_with_no_other_side_is_the_missing_one_and_can_be_listed(self):
        self.balances(200.0)
        self.row("out", "chk", 200.0, 9, "mov")
        likely = self.client.get("/api/accounts/sav/balance-checks").json()["discrepancies"][0]["likely"]
        self.assertEqual(
            (likely["kind"], likely["amount"], likely["date"], likely["account_name"], likely["listed"], likely["can_list"]),
            ("missing", -200.0, day(9), "Harborline Checking", False, True))
        self.assertEqual(self.add().status_code, 200)
        self.assertEqual((self.likely()["listed"], self.likely()["can_list"]), (True, False))
        self.assertEqual(self.add().status_code, 409)

        with get_db() as conn:
            (problem,) = data_problems.list_problems(conn, lambda _provider: True)
            (entry,) = problem["transactions"]
            self.assertEqual((problem["kind"], entry["description"], entry["account_name"], entry["other_side"]),
                             ("missing", "Transfer from Harborline Checking", "Harborline Savings", True))
            self.assertEqual(entry["record"], {"Account": "chk", "Id": "out", "Date": day(9), "Amount": "200.00 out",
                                               "Description": "Moved x6789"})
            self.assertIn("The other side of the transfer", data_problems.report_text(conn, problem["id"]))
            data_problems.add_to_ledger(conn, problem["id"], entry["id"])
            self.assertEqual(conn.execute("SELECT category_id FROM txn WHERE account_id = 'sav' AND id != 'both'").fetchone()[0], "mov")
            self.assertEqual(explained_account_discrepancies(conn, "sav"), [])

    def test_a_missing_side_called_fine_is_not_named_again(self):
        self.balances(200.0)
        self.row("out", "chk", 200.0, 9, "mov")
        self.add()
        with get_db() as conn:
            (problem,) = data_problems.list_problems(conn, lambda _provider: True)
            data_problems.call_fine(conn, problem["id"], problem["transactions"][0]["id"])
        self.assertIsNone(self.likely())

    def test_money_out_is_missing_the_other_way_round(self):
        self.balances(-200.0)
        self.row("in", "chk", -200.0, 9, "mov")
        self.assertEqual((self.likely()["kind"], self.likely()["amount"]), ("missing", 200.0))

    def test_a_transfer_that_has_another_side_does_not_explain_it(self):
        self.balances(200.0)
        self.row("out", "chk", 200.0, 9, "mov")
        for account, values in (("oth", {}), ("sav", {"trashed_at": "2026-01-01"})):
            with self.subTest(account):
                # Uncategorized: it may still be the other side.
                self.row("side", account, -200.0, 11, **values)
                self.assertIsNone(self.likely())
                with get_db() as conn:
                    conn.execute("DELETE FROM txn WHERE id = 'side'")
        self.assertIsNotNone(self.likely())

    def test_only_money_movement_near_the_difference_counts_as_a_transfer(self):
        self.balances(200.0)
        self.row("bill", "chk", 200.0, 9)
        self.row("early", "chk", 200.0, 1, "mov")
        self.assertIsNone(self.likely())

    def test_two_that_fit_explain_nothing(self):
        self.balances(200.0)
        self.row("one", "chk", 200.0, 9, "mov")
        self.row("two", "oth", 200.0, 10, "mov")
        self.assertIsNone(self.likely())

    def test_a_row_the_balances_reconcile_without_is_the_extra_one(self):
        self.balances(0.0)
        self.row("bad", "sav", -700.0, 9)
        likely = self.likely()
        self.assertEqual((likely["kind"], likely["txn_id"], likely["amount"], likely["can_list"]), ("extra", "bad", -700.0, True))
        self.assertEqual(self.add().status_code, 200)
        self.assertEqual((self.likely()["listed"], self.likely()["can_list"]), (True, False))
        self.assertEqual(self.add().status_code, 409)

    def test_an_extra_row_from_no_source_is_named_but_cannot_be_listed(self):
        self.balances(0.0)
        self.row("typed", "sav", -700.0, 9, import_batch_id=None, external_transaction_id=None)
        self.assertEqual((self.likely()["kind"], self.likely()["can_list"]), ("extra", False))

    def test_a_transfer_entered_by_hand_is_evidence_without_ids(self):
        self.balances(200.0)
        self.row("out", "chk", 200.0, 9, "mov", import_batch_id=None, external_transaction_id=None)
        self.assertEqual(self.add().status_code, 200)
        with get_db() as conn:
            record = json.loads(conn.execute("SELECT record_json FROM data_problem_txn").fetchone()[0])["record"]
        self.assertEqual(set(record), {"Date", "Amount", "Description"})


if __name__ == "__main__":
    unittest.main()
