"""
Checking what a connection delivered against a file (`services/data_validation.py`), through the API: which days
and accounts are judged, what pairs with what, and that nothing is stored.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from backend.db.database import SHARED_OWNER_ID, get_db, init_db, reset_current_db_path, set_current_db_path
from backend.tests._api_client import api_client, in_browser_session

COLUMNS = {"date": "Date", "description": "Description", "amount": "Amount"}


class DataValidationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        token = set_current_db_path(Path(self._tmp.name) / "ledger.db")
        self.addCleanup(reset_current_db_path, token)
        init_db()
        with get_db() as conn:
            conn.execute("INSERT INTO connection (id, provider, external_id, credential, institution) "
                         "VALUES ('conn', 'simplefin', 'x', '', 'Harborline Bridge')")
            for account_id, parent in (("checking", None), ("checking-fed", "checking"), ("cash", None)):
                conn.execute("INSERT INTO account (id, name, display_name, type, owner_id, parent_account_id) "
                             "VALUES (?, ?, ?, 'depository', ?, ?)", (account_id, account_id, account_id, SHARED_OWNER_ID, parent))
            conn.execute("UPDATE account SET external_account_id = 'x:1' WHERE id = 'checking-fed'")
            conn.execute("INSERT INTO connection_account (connection_id, external_account_id, account_id, mapping_mode, "
                         "provider_name, coverage_start_date, coverage_through_date) "
                         "VALUES ('conn', 'x:1', 'checking-fed', 'existing', 'EVERYDAY (4455)', '2026-01-01', '2026-03-24')")
            conn.execute("INSERT INTO import_batch (id, filename, connection_id) VALUES ('sync', 'sync', 'conn')")
            conn.execute("INSERT INTO import_batch (id, filename) VALUES ('file', 'old.csv')")
        self.add("first", "2026-03-02", 10.0)

    def add(self, txn_id, day, amount, *, account="checking-fed", batch="sync", posted=None, **values):
        row = {"id": txn_id, "account_id": account, "date": day, "posted_date": posted or day, "amount": amount,
               "raw_name": txn_id.upper(), "import_batch_id": batch, **values}
        with get_db() as conn:
            conn.execute(f"INSERT INTO txn ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))

    def check(self, *rows, columns=COLUMNS, accounts=None, **settings):
        """The answer for a file of (date, description, amount[, account]) rows, money out negative."""
        text = "Date,Description,Amount,Account\n" + "".join(
            ",".join(str(cell) for cell in (*row, "")[:4]) + "\n" for row in rows)
        body = {"column_map": columns, "date_format": "%Y-%m-%d", "accounts": accounts or {"": "checking"}, **settings}
        with api_client() as (client, _):
            in_browser_session(client)
            response = client.post("/api/data-validation", files={"file": ("bank.csv", text, "text/csv")},
                                   data={"settings": json.dumps(body)})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def one(self, *rows, **options):
        [account] = self.check(*rows, **options)["accounts"]
        return account

    def test_reports_what_only_one_side_has(self):
        self.add("deposit", "2026-03-05", -500.0)
        self.add("phantom", "2026-03-06", -50000.0)
        account = self.one(("2026-03-02", "First", -10), ("2026-03-05", "Pay", 500), ("2026-03-09", "Transfer", 75),
                           ("2026-03-12", "Shop", 0))
        self.assertEqual(account["matched"], 2)
        self.assertEqual([(row["date"], row["amount"], row["description"]) for row in account["missing"]],
                         [("2026-03-09", -75.0, "Transfer")])
        self.assertEqual([row["txn_id"] for row in account["extra"]], ["phantom"])

    def test_only_a_group_that_a_connection_delivered_to_can_be_checked(self):
        self.add("coffee", "2026-03-05", 4.0, account="cash", batch="file")
        with api_client() as (client, _):
            in_browser_session(client)
            [account] = client.get("/api/data-validation/accounts").json()["accounts"]
        self.assertEqual((account["id"], account["since"], account["through"]), ("checking", "2026-03-02", "2026-03-20"))
        self.assertEqual(self.check(("2026-03-05", "Coffee", -4), accounts={"": "cash"})["accounts"], [])

    def test_days_before_the_connection_and_the_latest_ones_are_not_judged(self):
        self.add("older", "2026-02-10", 8.0, batch="file")
        account = self.one(("2026-01-15", "Old", -99), ("2026-03-02", "First", -10), ("2026-03-23", "New", -7))
        self.assertEqual((account["from"], account["to"]), ("2026-03-02", "2026-03-20"))
        self.assertEqual((account["matched"], account["missing"], account["extra"], account["too_recent"]), (1, [], [], 1))

    def test_a_ledger_row_outside_the_files_own_days_is_not_extra(self):
        self.add("later", "2026-03-15", 20.0)
        self.assertEqual(self.one(("2026-03-02", "First", -10), ("2026-03-04", "Gone", -3))["extra"], [])

    def test_a_date_either_side_of_the_last_judged_day_is_one_transaction(self):
        self.add("edge", "2026-03-19", 31.0)
        account = self.one(("2026-03-02", "First", -10), ("2026-03-21", "Edge", -31))
        self.assertEqual((account["missing"], account["extra"]), ([], []))

    def test_each_transaction_answers_for_one_row(self):
        self.add("ride-1", "2026-03-05", 6.0)
        self.add("ride-2", "2026-03-07", 6.0)
        account = self.one(("2026-03-02", "First", -10), ("2026-03-04", "Ride", -6), ("2026-03-05", "Ride", -6),
                           ("2026-03-07", "Ride", -6))
        self.assertEqual([row["date"] for row in account["missing"]], ["2026-03-04"])

    def test_the_charge_date_matches_as_well_as_the_posting_date(self):
        self.add("hotel", "2026-03-04", 120.0, posted="2026-03-12")
        self.assertEqual(self.one(("2026-03-02", "First", -10), ("2026-03-04", "Hotel", -120))["missing"], [])

    def test_a_row_in_the_trash_is_told_apart_from_a_missing_one(self):
        self.add("binned", "2026-03-05", 15.0, trashed_at="2026-03-06")
        self.add("duplicate", "2026-03-06", 16.0, trashed_at="2026-03-06", rejection_reason="duplicate")
        account = self.one(("2026-03-02", "First", -10), ("2026-03-05", "A", -15), ("2026-03-06", "B", -16))
        self.assertEqual([(row["txn_id"], row["as_duplicate"]) for row in account["trashed"]],
                         [("binned", False), ("duplicate", True)])
        self.assertEqual(account["missing"], [])

    def test_a_pending_transaction_is_not_extra(self):
        self.add("hold", "2026-03-05", 9.0, is_pending=1)
        self.assertEqual(self.one(("2026-03-02", "First", -10), ("2026-03-10", "X", -1))["extra"], [])

    def record(self, *transactions, status=200):
        with api_client() as (client, _):
            in_browser_session(client)
            response = client.post("/api/data-problems/several", json={"transactions": list(transactions)})
        self.assertEqual(response.status_code, status, response.text)
        return response.json().get("problems")

    def problems(self):
        with api_client() as (client, _):
            in_browser_session(client)
            return {problem["kind"]: problem for problem in client.get("/api/data-problems").json()["problems"]}

    def missing(self, row, **values):
        return {"kind": "missing", "account_id": "checking", **values,
                **{key: row[key] for key in ("date", "amount", "description", "record")}}

    def test_a_recorded_extra_is_the_one_left_over_and_is_not_raised_again(self):
        self.add("a-copy", "2026-03-05", 42.0)
        self.add("b-real", "2026-03-05", 42.0)
        rows = [("2026-03-02", "First", -10), ("2026-03-05", "Shop", -42)]
        self.assertEqual(len(self.one(*rows)["extra"]), 1)
        self.record({"kind": "extra", "txn_id": "a-copy"})
        account = self.one(*rows)
        self.assertEqual((account["extra"], account["recorded"]), ([], 1))

    def test_a_recorded_missing_transaction_is_not_raised_again_by_any_file(self):
        rows = [("2026-03-02", "First", -10), ("2026-03-05", "Ride", -6), ("2026-03-05", "Ride", -6)]
        missing = self.one(*rows)["missing"][0]
        self.assertEqual(missing["record"], {"Date": "2026-03-05", "Description": "Ride", "Amount": "-6"})
        self.record(self.missing(missing))
        self.assertEqual(len(self.one(*rows)["missing"]), 1)
        self.assertEqual(self.one(rows[0], ("2026-03-06", "RIDE 77", -6))["missing"], [], "dated a day later elsewhere")
        problem = self.problems()["missing"]
        [entry] = problem["transactions"]
        with api_client() as (client, _):
            in_browser_session(client)
            client.post(f"/api/data-problems/{problem['id']}/transactions/{entry['id']}/add")
        account = self.one(*rows)
        self.assertEqual((account["matched"], len(account["missing"])), (2, 1))

    def test_a_difference_called_fine_is_marked_as_that(self):
        self.add("phantom", "2026-03-05", 80.0)
        rows = [("2026-03-02", "First", -10), ("2026-03-09", "Ride", -6)]
        self.record({"kind": "extra", "txn_id": "phantom"}, self.missing(self.one(*rows)["missing"][0]))
        for problem in self.problems().values():
            with api_client() as (client, _):
                in_browser_session(client)
                client.post(f"/api/data-problems/{problem['id']}/transactions/{problem['transactions'][0]['id']}/fine")
        account = self.one(*rows)
        self.assertEqual([row["fine"] for row in account["extra"] + account["missing"]], [True, True])

    def test_all_are_recorded_or_none(self):
        self.add("phantom", "2026-03-05", 80.0)
        self.record({"kind": "extra", "txn_id": "phantom"}, {"kind": "missing", "account_id": "cash", "date": "2026-03-05",
                                                            "amount": 5}, status=409)
        self.assertEqual(self.problems(), {})

    # ---- evidence for what is recorded

    STATEMENT = (("2026-03-02", "First", -10), ("2026-03-04", "Bakery", -3), ("2026-03-08", "Fuel", -31),
                 ("2026-03-11", "Transfer 123456789", -75), ("2026-03-14", "Alpha", -45), ("2026-03-15", "Gym", -20))

    def record_one_of_each(self):
        """A phantom on a day of its own, a genuine one called extra, a wrong amount and a missing transaction."""
        for txn_id, day, amount in (("bakery", "2026-03-04", 3.0), ("fuel", "2026-03-08", 31.0), ("alpha", "2026-03-14", 4500.0),
                                    ("gym", "2026-03-15", 20.0), ("phantom", "2026-03-06", 800.0)):
            self.add(txn_id, day, amount)
        [missing] = self.one(*self.STATEMENT)["missing"]
        self.record({"kind": "extra", "txn_id": "phantom"}, {"kind": "extra", "txn_id": "gym"},
                    {"kind": "wrong_amount", "txn_id": "alpha", "expected_amount": 45.0}, self.missing(missing))

    def evidence(self):
        return {entry["description"].split()[0].lower(): entry["statement"]
                for problem in self.problems().values() for entry in problem["transactions"]}

    def test_the_holders_own_file_is_evidence_for_what_is_recorded(self):
        self.record_one_of_each()
        account = self.one(*self.STATEMENT, from_holder=True)
        self.assertEqual((account["recorded"], account["evidence_for"]), (4, 4))
        self.assertEqual([account[name] for name in ("missing", "extra", "wrong_amounts")], [[], [], []])
        found = self.evidence()
        self.assertEqual({name: verdict["verdict"] for name, verdict in found.items()},
                         {"phantom": "wrong", "gym": "as_sent", "alpha": "wrong", "transfer": "wrong"})
        self.assertTrue(found["phantom"]["around"])
        self.assertEqual([line["text"].split(", ")[1] for line in found["phantom"]["lines"]], ["Bakery", "Fuel"])
        self.assertIn("Transfer x6789", found["transfer"]["lines"][0]["text"])

    def test_an_absent_extra_is_set_beside_what_the_file_has_that_day(self):
        self.add("bakery", "2026-03-04", 3.65)
        self.add("phantom", "2026-03-04", 3.0)
        self.record({"kind": "extra", "txn_id": "phantom"})
        self.one(("2026-03-02", "First", -10), ("2026-03-05", "Bakery", -3.65), ("2026-03-04", "Fuel", -31),
                 ("2026-03-15", "Gym", -20), from_holder=True)
        [statement] = self.evidence().values()
        self.assertEqual([(side["sent"] and side["sent"]["id"], side["line"] and side["line"].split(", ")[1])
                          for side in statement["sides"]], [("bakery", "Bakery"), (None, "Fuel"), ("phantom", None)])

    def test_another_services_file_is_no_evidence_and_neither_is_one_for_another_account(self):
        self.record_one_of_each()
        self.assertEqual(self.one(*self.STATEMENT)["evidence_for"], 0)
        other = self.one(("2026-03-02", "First", -10), *((f"2026-03-{day:02}", "Other", -day / 7) for day in range(4, 16)),
                         from_holder=True)
        self.assertEqual((other["doubtful"], other["evidence_for"]), (True, 0))
        self.assertEqual(set(self.evidence().values()), {None})

    def test_the_report_names_whose_export_has_a_missing_transaction(self):
        [missing] = self.one(("2026-03-02", "First", -10), ("2026-03-05", "Ride", -6))["missing"]
        for source, name in (({"from_holder": True}, "on the checking-fed statement"), ({"service": "Budget Friend"}, "in Budget Friend"),
                             ({}, "in another service's data")):
            with self.subTest(name):
                self.record(self.missing(missing, **source))
                problem = self.problems()["missing"]
                with api_client() as (client, _):
                    in_browser_session(client)
                    text = client.get(f"/api/data-problems/{problem['id']}/report").json()["text"]
                    client.delete(f"/api/data-problems/{problem['id']}")
                self.assertIn(f"As it appears {name}:", text)

    def test_only_what_a_source_sent_can_be_reported_as_extra(self):
        self.add("synced", "2026-03-05", 5.0)
        self.add("typed", "2026-03-06", 6.0, batch=None)
        extra = self.one(("2026-03-02", "First", -10), ("2026-03-09", "Other", -1))["extra"]
        self.assertEqual({row["txn_id"]: row["can_report"] for row in extra}, {"synced": True, "typed": False})

    def test_a_file_that_writes_charges_as_positive_is_read_the_other_way(self):
        self.add("shop", "2026-03-05", 42.0)
        account = self.one(("2026-03-02", "First", 10), ("2026-03-05", "Shop", 42), ("2026-03-06", "Cafe", 5))
        self.assertTrue(account["reversed"])
        self.assertEqual((account["matched"], account["missing"][0]["amount"]), (2, 5.0))

    def test_an_account_column_sends_each_value_to_its_account_and_leaves_out_the_rest(self):
        result = self.check(("2026-03-02", "First", -10, "Everyday"), ("2026-03-03", "Other", -1, "Brokerage"),
                            ("someday", "Bad", -2, "Everyday"),
                            columns={**COLUMNS, "account": "Account"}, accounts={"Everyday": "checking"})
        self.assertEqual((result["accounts"][0]["matched"], result["accounts"][0]["missing"]), (1, []))
        self.assertEqual(result["unreadable"], 1)

    def amounts(self, *rows):
        account = self.one(("2026-03-02", "First", -10), *rows)
        return ([(pair["in_luma"]["txn_id"], pair["in_file"]["amount"]) for pair in account["wrong_amounts"]],
                len(account["extra"]), len(account["missing"]))

    def test_one_left_on_each_side_that_look_alike_is_a_possible_wrong_amount(self):
        self.add("harbor hardware", "2026-03-06", 4500.0)
        self.assertEqual(self.amounts(("2026-03-05", "HARBOR HARDWARE 114", -45)), ([("harbor hardware", 45.0)], 0, 0))

    def test_a_moved_decimal_point_or_lost_cents_is_enough_without_a_shared_name(self):
        self.add("one", "2026-03-05", 1230.0)
        self.add("two", "2026-03-06", 45.0)
        found, extra, missing = self.amounts(("2026-03-05", "Alpha", -12.3), ("2026-03-06", "Beta", -45.67))
        self.assertEqual((sorted(found), extra, missing), ([("one", 12.3), ("two", 45.67)], 0, 0))

    def test_unrelated_leftovers_stay_apart(self):
        for name, day, amount, row in (
            ("only the way it was paid", "2026-03-05", 80.0, ("2026-03-05", "Card purchase Beta", -31.0)),
            ("round amounts", "2026-03-05", 500.0, ("2026-03-05", "Beta", -50.0)),
            ("a refund", "2026-03-05", -20.0, ("2026-03-05", "Card purchase Alpha", -31.0)),
            ("too many days", "2026-03-15", 80.0, ("2026-03-05", "Alpha", -31.0)),
        ):
            with self.subTest(name):
                self.add("card purchase alpha", day, amount)
                self.assertEqual(self.amounts(row, ("2026-03-18", "Last", -1)), ([], 1, 2))
                with get_db() as conn:
                    conn.execute("DELETE FROM txn WHERE id = 'card purchase alpha'")

    def test_two_equally_good_choices_are_not_guessed_between(self):
        self.add("corner cafe", "2026-03-05", 7.0)
        self.assertEqual(self.amounts(("2026-03-05", "Corner Cafe", -8), ("2026-03-05", "Corner Cafe", -9)), ([], 1, 2))

    def test_a_recorded_wrong_amount_takes_its_row_and_an_extra_copy_is_not_one(self):
        self.add("alpha", "2026-03-05", 80.0)
        self.add("beta shop", "2026-03-09", 70.0)
        self.record({"kind": "wrong_amount", "txn_id": "alpha", "expected_amount": 31.0}, {"kind": "extra", "txn_id": "beta shop"})
        account = self.one(("2026-03-02", "First", -10), ("2026-03-05", "Unlike", -31), ("2026-03-09", "Beta Shop", -7.5))
        self.assertEqual((account["wrong_amounts"], account["extra"]), ([], []))
        self.assertEqual([row["amount"] for row in account["missing"]], [7.5])

    def two_dates(self, *rows, **options):
        """The account's answer for (charged, posted, description, amount) rows."""
        columns = {"date": "Date", "posted_date": "Account", "description": "Description", "amount": "Amount"}
        return self.one(*((charged, text, amount, posted) for charged, posted, text, amount in rows), columns=columns, **options)

    def test_exchanged_dates_are_found_and_listed_together(self):
        self.add("ride-1", "2026-03-03", 6.0, posted="2026-03-07")
        self.add("ride-2", "2026-03-04", 6.0, posted="2026-03-05")
        rows = [("2026-03-02", "2026-03-02", "First", -10), ("2026-03-03", "2026-03-05", "Ride", -6),
                ("2026-03-04", "2026-03-07", "Ride", -6)]
        account = self.two_dates(*rows)
        self.assertEqual((account["matched"], account["missing"], account["extra"]), (3, [], []))
        [group] = account["exchanged"]
        self.assertTrue(group["can_report"])
        self.assertEqual([(txn["txn_id"], txn["date"], txn["posted_date"], txn["expected_date"]) for txn in group["transactions"]],
                         [("ride-2", "2026-03-04", "2026-03-05", "2026-03-03"), ("ride-1", "2026-03-03", "2026-03-07", "2026-03-04")])

        listed = [{"kind": "wrong_date", "txn_id": txn["txn_id"], "expected_date": txn["expected_date"]}
                  for txn in group["transactions"]]
        self.record(listed[0], {**listed[1], "expected_date": ""}, status=409)
        self.assertEqual(self.problems(), {})
        self.record(*listed)
        self.assertEqual(len(self.problems()["wrong_date"]["transactions"]), 2)
        account = self.two_dates(*rows, from_holder=True)
        self.assertEqual((account["exchanged"], account["recorded"], account["evidence_for"]), ([], 2, 2))
        self.assertEqual({entry["statement"]["verdict"] for entry in self.problems()["wrong_date"]["transactions"]}, {"wrong"})

    def test_dates_that_only_differ_are_not_exchanged(self):
        self.add("ride-1", "2026-03-03", 6.0, posted="2026-03-06")
        self.add("ride-2", "2026-03-04", 6.0, posted="2026-03-08")
        account = self.two_dates(("2026-03-02", "2026-03-02", "First", -10), ("2026-03-03", "2026-03-05", "Ride", -6),
                                 ("2026-03-04", "2026-03-07", "Ride", -6))
        self.assertEqual((account["matched"], account["exchanged"]), (3, []))

    def test_dates_exchanged_between_merchants_are_shown_but_not_reportable(self):
        self.add("cafe", "2026-03-03", 6.0, posted="2026-03-07")
        self.add("bakery", "2026-03-04", 6.0, posted="2026-03-05")
        [group] = self.two_dates(("2026-03-02", "2026-03-02", "First", -10), ("2026-03-03", "2026-03-05", "Cafe", -6),
                                 ("2026-03-04", "2026-03-07", "Bakery", -6))["exchanged"]
        self.assertFalse(group["can_report"])

    def test_nothing_is_stored(self):
        def dump():
            with get_db() as conn:
                return [tuple(row) for table in ("txn", "import_batch", "data_problem")
                        for row in conn.execute(f"SELECT * FROM {table}")]
        before = dump()
        self.one(("2026-03-02", "First", -10), ("2026-03-04", "Missing", -3))
        self.assertEqual(dump(), before)


if __name__ == "__main__":
    unittest.main()
