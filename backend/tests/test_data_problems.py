"""
Wrong data from a source (`services/data_problems.py`), driven through the real sync against the simulated
SimpleFIN Bridge, the real file import, and the API.

The bank here sends what a real one was seen to send: a second copy of a charge with its cents cut off or its
amount multiplied, under its own id. The tests then change what the bank sends and check what Luma concludes.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backend.db.database import SHARED_OWNER_ID, get_db, init_db, reset_current_db_path, set_current_db_path
from backend.db.migrations import POST_RESTORE_DATA_INIT
from backend.routers import sync as sync_module
from backend.routers.import_export.core import run_import_core
from backend.routers.tasks import _data_problem_tasks
from backend.services import crypto_service, data_problems
from backend.services.plaid_service import fetch_transaction_records
from backend.services.providers.simplefin import SimpleFinError
from backend.services.txn_trash import restore_txns
from backend.tests._api_client import api_client, in_browser_session
from backend.tests._pdf_fixture import make_positioned_pdf
from backend.tests._simplefin_sim import SimpleFinSim, Txn

CONNECTION_ID = "conn-sfin"
CHECKING = "simplefin:Demo Checking"
MERCHANT = "HARBOR GROCERY STORE"
DAY = (date.today() - timedelta(days=3)).isoformat()
NEXT_DAY = (date.today() - timedelta(days=2)).isoformat()


def stored_id(bank_id: str) -> str:
    return f"{CHECKING}:{bank_id}"


def charge(bank_id: str, amount: str, *, day: str = DAY, memo: str = MERCHANT) -> Txn:
    return Txn(bank_id, "Demo Checking", day, amount, memo.title(), memo=memo, payee=memo.title())


def seed_connection(conn) -> None:
    conn.execute("INSERT INTO connection (id, provider, external_id, credential, institution) "
                 "VALUES (?, 'simplefin', 'sfin_x', '', 'Harborline Bridge')", (CONNECTION_ID,))
    conn.execute("INSERT INTO account (id, name, display_name, type, owner_id, external_account_id, connection_id, "
                 "provider) VALUES ('acct', 'Checking', 'Checking', 'depository', ?, ?, ?, 'simplefin')",
                 (SHARED_OWNER_ID, CHECKING, CONNECTION_ID))
    conn.execute("INSERT INTO connection_account (connection_id, external_account_id, account_id, mapping_mode, "
                 "provider_name) VALUES (?, ?, 'acct', 'new', 'Checking')", (CONNECTION_ID, CHECKING))


@contextmanager
def simulated_bank(sim):
    with mock.patch.object(crypto_service, "is_unlocked", return_value=True), \
         mock.patch.object(crypto_service, "decrypt_connection_credential",
                           return_value="https://u:p@bridge.simplefin.org/simplefin"), \
         mock.patch("backend.services.providers.simplefin._http", sim):
        yield


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        path = str(Path(self.tempdir.name) / "problems.db")
        init_db(path)
        token = set_current_db_path(path)
        self.addCleanup(reset_current_db_path, token)

    def problems(self) -> list[dict]:
        with get_db() as conn:
            return data_problems.list_problems(conn, lambda _provider: True)

    def only(self) -> tuple[dict, dict]:
        """The one open problem and its one suspect."""
        (problem,) = self.problems()
        (entry,) = problem["transactions"]
        return problem, entry

    def task_ids(self) -> list[str]:
        with get_db() as conn:
            return [task["id"] for task in _data_problem_tasks(conn)]


class SyncedProblemTests(LedgerCase):
    def setUp(self):
        super().setUp()
        with get_db() as conn:
            seed_connection(conn)
        self.sim = SimpleFinSim([charge("real", "-42.17"), charge("bad", "-42.00")],
                                accounts=["Demo Checking"], today=date.today().isoformat())

    def sync(self) -> dict:
        with simulated_bank(self.sim):
            return sync_module.run_sync(days=0, connection_id=CONNECTION_ID, full_history=False,
                                        request=SimpleNamespace(state=SimpleNamespace(user={"id": "u1"})))

    def bank_sends(self, *ledger: Txn) -> None:
        self.sim.ledger = list(ledger)

    def a_day_passes(self) -> None:
        with get_db() as conn:
            conn.execute("UPDATE data_problem SET last_checked_at = '2020-01-01T00:00:00.000Z'")

    def act(self, action, *args, **kwargs):
        with get_db() as conn:
            return action(conn, *args, **kwargs)

    def live_ids(self) -> set[str]:
        with get_db() as conn:
            return {row["external_transaction_id"] for row in conn.execute(
                "SELECT external_transaction_id FROM txn WHERE trashed_at IS NULL")}

    def test_a_garbled_copy_is_listed_with_the_real_row_and_the_providers_record(self):
        self.sync()
        problem, entry = self.only()
        self.assertEqual((problem["kind"], problem["status"], problem["source_name"]),
                         ("extra", "found", "Harborline Bridge"))
        self.assertEqual(entry["external_transaction_id"], stored_id("bad"))
        self.assertEqual(entry["beside"]["external_transaction_id"], stored_id("real"))
        # The check that follows the sync has already fetched the evidence.
        self.assertEqual(entry["record"]["amount"], "-42.00")
        self.assertEqual(entry["beside"]["record"]["amount"], "-42.17")
        self.assertEqual(entry["result"], "unchanged")
        self.assertEqual(self.live_ids(), {stored_id("real"), stored_id("bad")}, "nothing is removed unasked")
        self.assertEqual(self.task_ids(), ["data_problems_found"])

    # ---- a transaction the source left out

    def miss(self, amount: float = 75.0, day: str = DAY, *, add: bool = False) -> tuple[str, str]:
        with get_db() as conn:
            problem_id, entry_id = data_problems.report_missing(
                conn, account_id="acct", day=day, amount=amount, description="Harbor Rent",
                record={"Date": day, "Amount": str(-amount), "Account": "123456789", "Note": ""})
            if add:
                data_problems.add_to_ledger(conn, problem_id, entry_id)
        return problem_id, entry_id

    def start_clean(self) -> None:
        self.bank_sends(charge("real", "-42.17"))
        self.sync()

    def test_a_missing_transaction_is_followed_until_the_bank_sends_it(self):
        self.start_clean()
        problem_id, _ = self.miss()
        self.assertEqual(self.task_ids(), ["data_problems_found"])
        self.sync()
        problem, entry = self.only()
        self.assertEqual((problem["kind"], problem["status"], entry["result"]), ("missing", "found", "unchanged"))
        self.act(data_problems.mark_claimed_fixed, problem_id)
        self.sync()
        self.assertIsNotNone(self.only()[0]["still_wrong_at"])

        self.bank_sends(charge("real", "-42.17"), charge("late", "-75.00", day=NEXT_DAY, memo="RENT 0305"))
        self.sync()
        problem, entry = self.only()
        self.assertEqual((problem["status"], entry["can_add"], entry["in_ledger_twice"]), ("fixed", False, False))
        self.assertEqual(entry["sent"]["amount"], 75.0)

    def test_an_added_transaction_the_bank_then_sends_is_noticed_and_replaced(self):
        self.start_clean()
        problem_id, entry_id = self.miss(add=True)
        with self.assertRaises(data_problems.ProblemError):
            self.act(data_problems.add_to_ledger, problem_id, entry_id)
        with self.assertRaises(data_problems.ProblemError):
            self.act(data_problems.drop_added_copy, problem_id, entry_id)
        added = self.only()[1]["txn_id"]
        with get_db() as conn:
            conn.execute("UPDATE txn SET notes = 'mine' WHERE id = ?", (added,))
        # On another day: one dated the same is refused as a duplicate of the added row on arrival.
        self.bank_sends(charge("real", "-42.17"), charge("late", "-75.00", day=NEXT_DAY, memo="RENT 0305"))
        self.sync()
        problem, entry = self.only()
        self.assertEqual((problem["status"], entry["in_ledger_twice"], entry["can_update"]), ("fixed", True, False))
        self.act(data_problems.drop_added_copy, problem_id, entry_id)
        self.assertFalse(self.only()[1]["in_ledger_twice"])
        with get_db() as conn:
            rows = conn.execute("SELECT external_transaction_id, notes FROM txn WHERE amount = 75 AND trashed_at IS NULL").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(stored_id("late"), "mine")])

    def test_an_added_transaction_sent_with_the_same_date_is_fixed_without_a_second_copy(self):
        self.start_clean()
        self.miss(add=True)
        self.bank_sends(charge("real", "-42.17"), charge("late", "-75.00", memo="RENT 0305"))
        self.sync()
        problem, entry = self.only()
        self.assertEqual((problem["status"], entry["in_ledger_twice"], entry["ledger"]), ("fixed", False, "live"))
        with get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM txn WHERE amount = 75").fetchone()[0], 1)

    def test_an_equal_charge_already_received_is_not_the_missing_one(self):
        self.start_clean()
        self.miss(42.17)
        self.sync()
        self.assertEqual(self.only()[1]["result"], "unchanged")

    def test_one_arrival_settles_one_of_two_equal_missing_transactions(self):
        self.start_clean()
        self.miss()
        self.miss()
        self.bank_sends(charge("real", "-42.17"), charge("late", "-75.00"))
        self.sync()
        (problem,) = self.problems()
        self.assertEqual(problem["status"], "found")
        self.assertEqual(sorted(entry["result"] for entry in problem["transactions"]), ["fixed", "unchanged"])

    def test_deleting_the_added_row_keeps_the_problem_and_calling_it_fine_is_remembered(self):
        self.start_clean()
        problem_id, entry_id = self.miss(add=True)
        with get_db() as conn:
            conn.execute("DELETE FROM txn WHERE id = ?", (self.only()[1]["txn_id"],))
            data_problems.drop_vanished(conn)
        self.assertTrue(self.only()[1]["can_add"])
        self.act(data_problems.call_fine, problem_id, entry_id)
        self.assertEqual(self.problems(), [])
        with get_db() as conn:
            self.assertEqual(conn.execute("SELECT mark, amount FROM data_problem_mark").fetchone()[:], ("settled", 75.0))
        self.miss(day=NEXT_DAY)
        with get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM data_problem_mark").fetchone()[0], 0, "raised again")

    def test_closing_a_missing_transaction_that_was_added_leaves_no_mark(self):
        self.start_clean()
        problem_id, _ = self.miss(add=True)
        self.assertTrue(self.only()[1]["ledger_right"])
        self.act(data_problems.close_problem, problem_id)
        with get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM data_problem_mark").fetchone()[0], 0)

    def test_the_report_on_a_missing_transaction_quotes_the_other_export_and_the_statement(self):
        self.start_clean()
        problem_id, _ = self.miss()
        text = self.act(data_problems.report_text, problem_id)
        self.assertIn("1. Missing transaction", text)
        self.assertIn('"Account": "x6789"', text)
        self.assertNotIn("123456789", text)
        self.assertNotIn("Note", text)
        statement = f"Date,Description,Amount\n{DAY},HARBOR RENT,-75.00\n"
        self.assertEqual(self.act(data_problems.read_statement, problem_id, "Date,Description,Amount\n", is_csv=True), 0)
        self.assertEqual(self.act(data_problems.read_statement, problem_id, statement, is_csv=True), 1)
        self.assertIn("The Checking statement contains:\n      " + f"{DAY},HARBOR RENT", self.act(data_problems.report_text, problem_id))

    def test_an_account_no_connection_feeds_has_nothing_missing(self):
        with get_db() as conn:
            conn.execute("UPDATE connection_account SET mapping_mode = 'skip'")
        with self.assertRaises(data_problems.ProblemError):
            self.miss()

    def test_the_real_copy_arriving_second_still_exposes_the_bad_one(self):
        self.bank_sends(charge("bad", "-42.00"))
        self.sync()
        self.assertEqual(self.problems(), [])
        self.bank_sends(charge("bad", "-42.00"), charge("real", "-42.17"))
        self.sync()
        self.assertEqual(self.only()[1]["external_transaction_id"], stored_id("bad"))

    def test_a_removed_copy_stays_out_after_the_trash_is_emptied(self):
        self.sync()
        problem, entry = self.only()
        self.act(data_problems.remove_from_ledger, problem["id"], entry["id"])
        with get_db() as conn:
            conn.execute("DELETE FROM txn WHERE trashed_at IS NOT NULL")
        self.sync()
        self.assertEqual(self.live_ids(), {stored_id("real")})
        breakdowns = [entry["skipped_breakdown"]["skipped_bad_copy"] for entry in sync_module.sync_diagnostics()["entries"]]
        self.assertEqual(sorted(breakdowns), [0, 1])
        self.assertEqual(len(self.problems()), 1, "still open: the source has not stopped sending it")

        # Sent again with other values it may be the correction, so it comes in.
        self.bank_sends(charge("real", "-42.17"), charge("bad", "-18.35"))
        self.sync()
        self.assertEqual(self.live_ids(), {stored_id("real"), stored_id("bad")})

    def test_restoring_a_removed_copy_lets_it_sync_again(self):
        self.sync()
        problem, entry = self.only()
        self.act(data_problems.remove_from_ledger, problem["id"], entry["id"])
        self.act(restore_txns, [entry["txn_id"]])
        with get_db() as conn:
            self.assertEqual(data_problems.kept_out_rows(conn), {})

    def test_a_row_called_fine_is_not_listed_again(self):
        self.sync()
        problem, entry = self.only()
        self.act(data_problems.call_fine, problem["id"], entry["id"])
        self.assertEqual(self.problems(), [], "a problem with nothing left in it goes")
        with get_db() as conn:
            POST_RESTORE_DATA_INIT[115](conn)
        self.assertEqual(self.problems(), [])

    def test_the_upgrade_lists_copies_already_in_the_ledger(self):
        self.sync()
        with get_db() as conn:
            conn.execute("DELETE FROM data_problem")
            POST_RESTORE_DATA_INIT[115](conn)
        self.assertEqual(self.only()[1]["external_transaction_id"], stored_id("bad"))

    def test_a_fix_is_noticed_by_a_sync_and_closes_only_when_told_to(self):
        self.sync()
        problem, _entry = self.only()
        self.act(data_problems.mark_reported, problem["id"], "the report")
        self.assertEqual(self.task_ids(), [], "the source has to act, not the user")
        self.bank_sends(charge("real", "-42.17"))
        self.sync()
        self.assertEqual(self.only()[0]["status"], "reported", "checked again already within the day")
        self.a_day_passes()
        self.sync()
        self.assertEqual(self.only()[0]["status"], "fixed")
        self.assertEqual(self.task_ids(), ["data_problems_fixed"])
        self.act(data_problems.close_problem, problem["id"])
        self.assertEqual(self.problems(), [])
        self.sync()
        self.assertEqual(self.problems(), [])

    def test_a_claimed_fix_the_data_contradicts_is_reported_back(self):
        self.sync()
        problem, _entry = self.only()
        self.act(data_problems.mark_claimed_fixed, problem["id"])
        self.sync()
        problem, _entry = self.only()
        self.assertEqual(problem["status"], "reported")
        self.assertIsNotNone(problem["still_wrong_at"])
        self.assertEqual(self.task_ids(), ["data_problems_still_wrong"])

    def test_an_empty_answer_is_not_taken_as_a_fix(self):
        self.sync()
        self.a_day_passes()
        self.bank_sends()    # the real row is missing too, so the bank is not answering for that day
        self.sync()
        problem, entry = self.only()
        self.assertEqual((problem["status"], entry["result"]), ("found", "unknown"))

    def test_a_corrected_amount_is_offered_and_written_only_on_request(self):
        self.bank_sends(charge("c1", "-420.00"))
        self.sync()
        with get_db() as conn:
            txn_id = conn.execute("SELECT id FROM txn").fetchone()["id"]
            data_problems.report_by_hand(conn, "wrong_amount", txn_id=txn_id, expected_amount=42.17)
        self.bank_sends(charge("c1", "-42.17"))
        self.sync()
        problem, entry = self.only()
        self.assertEqual((problem["status"], entry["result"], entry["can_correct"]), ("fixed", "fixed", True))
        with get_db() as conn:
            self.assertEqual(conn.execute("SELECT amount FROM txn").fetchone()["amount"], 420.0)
        self.act(data_problems.correct_in_ledger, problem["id"], entry["id"])
        with get_db() as conn:
            self.assertEqual(conn.execute("SELECT amount FROM txn").fetchone()["amount"], 42.17)
        self.assertFalse(self.only()[1]["can_correct"])

    def wrong(self, kind: str, **expected) -> tuple[str, str]:
        """One charge, listed as wrong before the bank has corrected anything."""
        self.bank_sends(charge("c1", "-420.00"))
        self.sync()
        with get_db() as conn:
            txn_id = conn.execute("SELECT id FROM txn").fetchone()["id"]
            problem_id = data_problems.report_by_hand(conn, kind, txn_id=txn_id, **expected)
        return problem_id, self.only()[1]["id"]

    def test_the_ledger_is_corrected_without_waiting_for_the_bank(self):
        ids = self.wrong("wrong_amount", expected_amount=42.17)
        self.assertEqual((self.only()[1]["ledger_right"], self.only()[1]["can_correct"]), (False, True))
        self.act(data_problems.correct_in_ledger, *ids)
        problem, entry = self.only()
        self.assertEqual((entry["ledger_right"], entry["can_correct"], problem["status"]), (True, False, "found"))
        with self.assertRaises(data_problems.ProblemError):
            self.act(data_problems.correct_in_ledger, *ids)
        self.a_day_passes()
        self.sync()
        self.assertEqual(self.only()[1]["result"], "unchanged", "the bank is still judged by what it sends")
        with get_db() as conn:
            self.assertEqual([row["amount"] for row in conn.execute("SELECT amount FROM txn")], [42.17])

    def test_a_date_corrected_here_is_kept_as_the_users(self):
        ids = self.wrong("wrong_date", expected_date=NEXT_DAY)
        self.act(data_problems.correct_in_ledger, *ids)
        with get_db() as conn:
            row = conn.execute("SELECT date, posted_date, date_source FROM txn").fetchone()
        self.assertEqual(tuple(row), (NEXT_DAY, DAY, "manual"))
        self.assertTrue(self.only()[1]["ledger_right"])

    def test_an_amount_that_other_figures_rest_on_is_not_corrected_and_says_why(self):
        ids = self.wrong("wrong_amount", expected_amount=42.17)
        with get_db() as conn:
            conn.execute("UPDATE txn SET is_split = 1")
        self.assertIn("split", self.only()[1]["correct_blocked"])
        with self.assertRaises(data_problems.ProblemError):
            self.act(data_problems.correct_in_ledger, *ids)
        with get_db() as conn:
            conn.execute("UPDATE txn SET is_split = 0")
        with mock.patch.object(data_problems, "reimbursements_for_txn", return_value=[{"id": "r"}]):
            self.assertIn("reimbursement", self.only()[1]["correct_blocked"])
            with self.assertRaises(data_problems.ProblemError):
                self.act(data_problems.correct_in_ledger, *ids)
        with get_db() as conn:
            self.assertEqual(conn.execute("SELECT amount FROM txn").fetchone()["amount"], 420.0)

    def test_a_date_corrected_under_a_new_id_is_recognized_and_the_second_row_not_doubled(self):
        self.bank_sends(charge("d1", "-31.10"))
        self.sync()
        with get_db() as conn:
            txn_id = conn.execute("SELECT id FROM txn").fetchone()["id"]
            conn.execute("UPDATE txn SET date_source = 'manual'")
            problem_id = data_problems.report_by_hand(conn, "wrong_date", txn_id=txn_id, expected_date=NEXT_DAY)
            corrected = {"row": {"external_transaction_id": stored_id("d2"), "amount": 31.10, "date": NEXT_DAY,
                                 "posted_date": NEXT_DAY, "raw_name": MERCHANT, "merchant_name": MERCHANT.title(),
                                 "check_number": "101"},
                         "record": {"id": "d2"}}
            held = conn.execute("SELECT raw_name FROM txn").fetchone()["raw_name"]
            corrected["row"]["raw_name"] = held
            data_problems.check_problems(conn, [problem_id], lambda *_: {"records": [corrected], "complete": True})
        problem, entry = self.only()
        self.assertEqual((problem["status"], entry["can_correct"]), ("fixed", True))
        self.act(data_problems.correct_in_ledger, problem["id"], entry["id"])
        with get_db() as conn:
            (row,) = conn.execute("SELECT date, external_transaction_id, date_source, merchant_name FROM txn").fetchall()
        self.assertEqual(tuple(row)[:2], (NEXT_DAY, stored_id("d2")), "a later sync meets the new id as already held")
        self.assertEqual(tuple(row)[2:], (None, "Check #101"), "the date is the bank's again, and a check keeps its number")

    def test_a_check_that_fails_does_not_fail_the_sync(self):
        with mock.patch("backend.services.providers.simplefin.SimpleFinAdapter.fetch_records",
                        side_effect=SimpleFinError("unreachable")):
            result = self.sync()
        self.assertEqual(result["added"], 2)
        self.assertEqual(self.only()[0]["status"], "found")

    def test_a_check_spends_the_accounts_own_allowance_and_records_it_first(self):
        self.sync()
        before = len(self.sim.requests)
        self.a_day_passes()
        self.sync()
        checks = [r for r in self.sim.requests[before:] if r["accounts"] == [CHECKING]]
        self.assertEqual(len(checks), 1)
        with get_db() as conn:
            budget = conn.execute("SELECT provider_request_budget FROM connection").fetchone()[0]
        self.assertIn(CHECKING, budget)

    def test_a_held_duplicate_is_reported_by_the_providers_id(self):
        with get_db() as conn:
            conn.execute("INSERT INTO import_batch (id, filename, connection_id) VALUES ('b', 'sync', ?)",
                         (CONNECTION_ID,))
            payload = {"account_id": "acct", "external_transaction_id": stored_id("held"), "date": DAY,
                       "posted_date": DAY, "amount": 12.5, "raw_name": MERCHANT}
            conn.execute("INSERT INTO import_batch_duplicate (batch_id, row_number, reason, txn_payload_json) "
                         "VALUES ('b', 1, 'same', ?)", (json.dumps(payload),))
            data_problems.report_by_hand(conn, "extra", provider_id="held")
            with self.assertRaises(data_problems.ProblemError):
                data_problems.report_by_hand(conn, "extra", provider_id="never-sent")
        entry = self.only()[1]
        self.assertEqual((entry["amount"], entry["ledger"]), (12.5, "gone"))

    def test_the_report_quotes_the_record_and_the_statement(self):
        self.sync()
        problem, entry = self.only()
        with get_db() as conn:
            # The source gets its own name for the account, and the user, who has to find the statement, theirs.
            conn.execute("UPDATE account SET display_name = 'Household' WHERE id = 'acct'")
            text = data_problems.report_text(conn, problem["id"])
            self.assertIn("Account: Checking, Demo Checking\n", text)
            self.assertIn("[Add the matching lines of the Household statement here]", text)
            statement = f"{DAY}  HARBOR GROCERY  42.17\n{DAY}  CORNER FUEL  18.35"
            self.assertEqual(data_problems.read_statement(conn, problem["id"], statement, is_csv=False), 1)
            (listed,) = data_problems.list_problems(conn, lambda _provider: True)
            self.assertEqual(
                [(side["sent"] and side["sent"]["amount"], bool(side["line"]))
                 for side in listed["transactions"][0]["statement"]["sides"]],
                [(42.17, True), (None, True), (42.0, False)])
            text = data_problems.report_text(conn, problem["id"])
            self.assertIn("Id: bad\n", text)
            self.assertIn('"amount": "-42.00"', text)
            self.assertIn("It is missing from the Household statement, which for that day contains:\n"
                          f"      page 1: {DAY}  HARBOR GROCERY  42.17\n      page 1: {DAY}  CORNER FUEL  18.35", text)
            data_problems.mark_reported(conn, problem["id"], text)
            self.assertIn("still sent unchanged", data_problems.closing_summary(conn, problem["id"]))
            conn.execute("UPDATE data_problem_txn SET record_json = NULL")
            with self.assertRaises(data_problems.ProblemError):
                data_problems.report_text(conn, problem["id"])

    def test_a_report_on_some_transactions_leaves_the_rest_unreported(self):
        self.bank_sends(charge("real", "-42.17"), charge("bad", "-42.00"),
                        charge("fuel", "-18.35", memo="CORNER FUEL STOP"), charge("bad2", "-18.00", memo="CORNER FUEL STOP"))
        self.sync()
        (problem,) = self.problems()
        with get_db() as conn:
            self.assertEqual(data_problems.task_counts(conn)["open"], 2, "one problem, two transactions listed")
        chosen = next(e for e in problem["transactions"] if e["external_transaction_id"] == stored_id("bad"))
        with get_db() as conn:
            data_problems.read_statement(
                conn, problem["id"], f"{DAY},HARBOR GROCERY,42.17\n{DAY},CORNER FUEL STOP,18.35", is_csv=True)
            text = data_problems.report_text(conn, problem["id"], [chosen["id"]])
            self.assertIn("HARBOR GROCERY,42.17", text)
            self.assertNotIn("bad2", text)
            sent_id = data_problems.mark_reported(conn, problem["id"], text, entry_ids=[chosen["id"]],
                                                  ticket=" T-100 ", reported_on="2026-03-04")
        by_id = {p["id"]: p for p in self.problems()}
        sent, rest = by_id[sent_id], by_id[problem["id"]]
        self.assertEqual((sent["status"], sent["ticket"], sent["reported_at"]), ("reported", "T-100", "2026-03-04"))
        self.assertEqual((rest["status"], rest["ticket"], rest["reported_at"]), ("found", None, None))
        for part, bad, real in ((sent, "bad", "real"), (rest, "bad2", "fuel")):
            (entry,) = part["transactions"]
            self.assertEqual(entry["external_transaction_id"], stored_id(bad))
            self.assertEqual(entry["beside"]["external_transaction_id"], stored_id(real))
            self.assertEqual(entry["statement"]["verdict"], "wrong")

        # Each is then fixed apart, and a later copy joins the unreported one.
        self.bank_sends(charge("real", "-42.17"), charge("fuel", "-18.35", memo="CORNER FUEL STOP"),
                        charge("bad2", "-18.00", memo="CORNER FUEL STOP"),
                        charge("tea", "-6.45", memo="QUIET TEA ROOM"), charge("bad3", "-6.00", memo="QUIET TEA ROOM"))
        self.a_day_passes()
        self.sync()
        self.assertEqual({p["id"]: (p["status"], len(p["transactions"])) for p in self.problems()},
                         {sent_id: ("fixed", 1), problem["id"]: ("found", 2)})

    def test_what_is_recorded_of_a_sent_report_can_be_corrected_without_moving_its_status(self):
        self.sync()
        problem, _entry = self.only()
        with get_db() as conn:
            with self.assertRaises(data_problems.ProblemError):
                data_problems.edit_report(conn, problem["id"], text="", ticket="T-1", reported_on=None)
            with self.assertRaises(data_problems.ProblemError):
                data_problems.mark_reported(conn, problem["id"], "", reported_on="2999-01-01")
            data_problems.mark_reported(conn, problem["id"], "sent")
            data_problems.mark_claimed_fixed(conn, problem["id"])
            data_problems.edit_report(conn, problem["id"], text="as sent", ticket="T-1", reported_on="2026-03-04")
            self.assertIn("Ticket: T-1", data_problems.closing_summary(conn, problem["id"]))
        problem, _entry = self.only()
        self.assertEqual((problem["status"], problem["ticket"], problem["reported_at"], problem["report_text"]),
                         ("claimed_fixed", "T-1", "2026-03-04", "as sent"))

    def test_several_are_added_by_id_or_none_are(self):
        self.bank_sends(charge("a1", "-31.10"), charge("a2", "-31.20", memo="CORNER FUEL STOP"),
                        charge("a3", "500.00", memo="PAYROLL"))
        self.sync()

        def add(kind, text):
            with get_db() as conn:
                data_problems.report_by_ids(conn, kind, text)

        with self.assertRaises(data_problems.ProblemError) as refused:
            add("wrong_date", f"a1 {NEXT_DAY}\nnever-sent {NEXT_DAY}\na2 yesterday")
        self.assertIn("Line 2:", str(refused.exception))
        self.assertIn("Line 3:", str(refused.exception))
        self.assertEqual(self.problems(), [])

        add("wrong_date", f"a1, {NEXT_DAY}\n\n{stored_id('a2')}\t{NEXT_DAY}\n")
        (problem,) = self.problems()
        self.assertEqual([e["expected_date"] for e in problem["transactions"]], [NEXT_DAY] * 2)
        add("wrong_amount", "a3 50.25")
        amount = next(p for p in self.problems() if p["kind"] == "wrong_amount")["transactions"][0]["expected_amount"]
        self.assertEqual(amount, -50.25, "money in stays money in")


class RuleTests(unittest.TestCase):
    def test_what_reads_as_a_garbled_amount(self):
        for amount, other, expected in (
            (42.0, 42.17, True), (-42.0, -42.17, True), (4217.0, 42.17, True), (42.17, 42.0, False),
            (43.0, 42.17, False), (42.0, -42.17, False), (42.0, 42.0, False), (84.0, 42.17, False),
        ):
            with self.subTest(amount=amount, other=other):
                self.assertEqual(data_problems.looks_garbled(amount, other), expected)


class FileProblemTests(LedgerCase):
    def test_a_file_problem_keeps_the_files_line_and_is_closed_by_hand(self):
        with get_db() as conn:
            conn.execute("INSERT INTO account (id, provider, name, display_name, type) "
                         "VALUES ('card', 'manual', 'Harborline Card', 'Harborline Card', 'credit')")
            conn.execute("INSERT INTO csv_import_profile (id, name, column_map, date_format, amount_convention) "
                         "VALUES ('src', 'Card export', '{}', '%Y-%m-%d', 'single_signed')")
        run_import_core(
            "Date,Merchant,Account,Amount\n"
            "2026-03-04,HARBOR GROCERY,Harborline Card,-42.17\n2026-03-04,HARBOR GROCERY,Harborline Card,-42.00\n",
            {"profile_id": "src", "account_map": {"Harborline Card": "card"},
             "column_map": {"date": "Date", "description": "Merchant", "account": "Account", "amount": "Amount"},
             "date_format": "%Y-%m-%d", "amount_convention": "single_signed"}, filename="march.csv")
        problem, entry = self.only()
        self.assertEqual((problem["source_name"], problem["can_check"], problem["from_connection"]),
                         ("Card export", False, False))
        self.assertEqual(entry["record"]["Amount"], "-42.00")
        with get_db() as conn:
            self.assertIn('"Amount": "-42.00"', data_problems.report_text(conn, problem["id"]))
            data_problems.close_problem(conn, problem["id"])
            POST_RESTORE_DATA_INIT[115](conn)
            self.assertEqual(data_problems.list_garbled(conn, [entry["txn_id"]]), 0, "settled by closing")


class PlaidRecordTests(unittest.TestCase):
    def test_one_accounts_records_are_fetched_by_date_range_and_stay_json(self):
        pages = [[{"transaction_id": f"t{n}", "account_id": "a", "date": date(2026, 3, 4), "amount": 4.0 + n,
                   "name": MERCHANT, "pending": False}] for n in range(2)]
        client = mock.Mock()
        client.transactions_get.side_effect = [
            SimpleNamespace(to_dict=lambda page=page: {"transactions": page, "total_transactions": 2}) for page in pages]
        with mock.patch("backend.services.plaid_service._get_client", return_value=client):
            records = fetch_transaction_records({}, "token", start_date=date(2026, 3, 1), end_date=date(2026, 3, 9),
                                                account_id="a")
        self.assertEqual([record["transaction_id"] for _row, record in records], ["t0", "t1"])
        self.assertEqual(records[0][1]["date"], "2026-03-04")
        options = [call.args[0].options for call in client.transactions_get.call_args_list]
        self.assertEqual([(o.offset, o.account_ids) for o in options], [(0, ["a"]), (1, ["a"])])


class ApiTests(unittest.TestCase):
    def test_the_whole_course_of_a_problem(self):
        sim = SimpleFinSim([charge("real", "-42.17"), charge("bad", "-42.00")],
                           accounts=["Demo Checking"], today=date.today().isoformat())
        with api_client() as (client, _path), in_browser_session(client):
            with get_db() as conn:
                seed_connection(conn)
                conn.execute("INSERT INTO import_batch (id, filename, connection_id) VALUES ('b', 's', ?)",
                             (CONNECTION_ID,))
                for bank_id, amount in (("real", 42.17), ("bad", 42.0)):
                    conn.execute(
                        "INSERT INTO txn (id, account_id, import_batch_id, external_transaction_id, date, posted_date, "
                        "amount, raw_name) VALUES (?, 'acct', 'b', ?, ?, ?, ?, ?)",
                        (bank_id, stored_id(bank_id), DAY, DAY, amount, MERCHANT))
                data_problems.list_garbled(conn)
            (problem,) = client.get("/api/data-problems").json()["problems"]
            url = f"/api/data-problems/{problem['id']}"
            entry_id = problem["transactions"][0]["id"]

            self.assertEqual(client.get("/api/data-problems/count").json(), {"open": 1})
            for txn_id, status in (("bad", "found"), ("real", None)):
                found = client.get(f"/api/data-problems/for-transaction/{txn_id}").json()["problem"]
                self.assertEqual(found and found["status"], status, "the row beside it is not the wrong one")
            self.assertEqual(client.get(f"{url}/report").status_code, 409, "there is no evidence yet")
            with mock.patch.object(crypto_service, "is_unlocked", return_value=False):
                self.assertEqual(client.post(f"{url}/check").status_code, 423)
            with simulated_bank(sim):
                checked = client.post(f"{url}/check")
            self.assertEqual(checked.status_code, 200, checked.text)
            self.assertEqual(checked.json()["problems"][0]["transactions"][0]["result"], "unchanged")

            day = date.fromisoformat(DAY).strftime("%m/%d/%Y")
            pdf = make_positioned_pdf([[(40, 700, day), (120, 700, "HARBOR GROCERY"), (400, 700, "42.17")]])
            unrelated = client.post(f"{url}/statement", files={"file": ("other.csv", b"Date,Amount\n01/02/2020,5\n", "text/csv")})
            self.assertEqual((unrelated.json()["covered"], unrelated.json()["problems"][0]["transactions"][0]["statement"]),
                             (0, None))
            read = client.post(f"{url}/statement", files={"file": ("june.pdf", pdf, "application/pdf")}).json()
            self.assertEqual((read["covered"], read["problems"][0]["transactions"][0]["statement"]["verdict"]), (1, "wrong"))
            self.assertIn("HARBOR GROCERY", client.get(f"{url}/report").json()["text"].split("Checking statement")[1])
            cleared = client.delete(f"{url}/statement").json()["problems"][0]
            self.assertIsNone(cleared["transactions"][0]["statement"])

            self.assertEqual(client.post(f"{url}/transactions/{entry_id}/remove").status_code, 200)
            self.assertEqual(client.get(f"{url}/report", params={"entry": ["other"]}).status_code, 409)
            self.assertEqual(client.get(f"{url}/report", params={"entry": [entry_id]}).status_code, 200)
            reported = client.post(f"{url}/status", json={"status": "reported", "text": "sent"}).json()["problems"][0]
            self.assertEqual((reported["status"], reported["transactions"][0]["ledger"]), ("reported", "trash"))
            edited = client.put(f"{url}/report", json={"text": "sent", "ticket": "T-1"}).json()["problems"][0]
            self.assertEqual((edited["ticket"], edited["reported_at"]), ("T-1", reported["reported_at"]))
            self.assertEqual(client.post("/api/data-problems/by-id", json={"kind": "extra", "text": "none"}).status_code, 409)
            self.assertIn("Report sent:", client.get(f"{url}/summary").json()["text"])
            self.assertEqual(client.delete(url).json()["problems"], [])
            self.assertEqual(client.delete(url).status_code, 409)


if __name__ == "__main__":
    unittest.main()
