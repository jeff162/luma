"""
Balance reconciliation: a source's lag is not a discrepancy, and a row missing or extra is.

The lag cases are the ones worth pinning. A bank dates a row days before its balance reflects it, and a
source can deliver a row days after the balance moved, so a check that compares each balance with the rows
through its own date reports a difference on almost every busy account and its reversal the next day.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from backend.db.database import init_db
from backend.routers.tasks import _balance_reconcile_tasks
from backend.services.balance_reconciliation import (
    RECONCILE_KIND, _Ledger, discrepancies, passes_through, reconcile_key, reconciles_without, shown_discrepancies,
    with_rows_window,
)
from backend.services.signal_dismissals import dismiss

START = date(2026, 8, 1)


def day(n: int, start: date = START) -> str:
    return (start + timedelta(days=n)).isoformat()


def found(balances: dict, rows: list) -> list:
    """`balances` maps a day offset to a stated balance, `rows` lists `(day offset, amount)`, an amount being
    positive for money out."""
    stated = [{"as_of_date": day(n), "balance": balance} for n, balance in sorted(balances.items())]
    return discrepancies(stated, _Ledger([{"day": day(n), "amount": amount} for n, amount in rows]))


def check(balances: dict, rows: list) -> list:
    """Each discrepancy as `{since, amount}`."""
    return [{"since": item["since"], "amount": item["amount"]} for item in found(balances, rows)]


class DiscrepancyTests(unittest.TestCase):
    def test_a_balance_that_reflects_a_row_days_after_its_date_reconciles(self):
        # Dated day 3, in the balance from day 5: the days between disagree, then agree again.
        balances = {n: 1000.0 for n in range(5)} | {n: 900.0 for n in range(5, 12)}
        self.assertEqual(check(balances, [(3, 100.0)]), [])

    def test_a_balance_that_moves_before_its_row_arrives_reconciles(self):
        # A transfer in the balance on day 4, delivered dated day 5.
        balances = {n: 1000.0 for n in range(4)} | {n: 500.0 for n in range(4, 12)}
        self.assertEqual(check(balances, [(5, 500.0)]), [])

    def test_rows_dated_before_the_first_balance_and_not_yet_in_it_are_not_reported(self):
        # The first balance is the only one before the day-0 charge, so no later one can cancel it.
        balances = {1: 1000.0} | {n: 960.0 for n in range(3, 12)}
        self.assertEqual(check(balances, [(0, 40.0)]), [])

    def test_a_snapshot_holding_some_of_a_days_rows_reconciles(self):
        balances = {0: 1000.0, 4: 700.0, 5: 690.0, 10: 690.0}
        self.assertEqual(check(balances, [(4, 300.0), (4, 10.0)]), [])

    def test_a_row_the_balance_never_reflects_is_reported_once_no_lag_explains_it(self):
        # A deposit recorded twice: the balances rose by one. Reported from the first balance more than the
        # allowed lag after it, since until then the balance could still be waiting for the second.
        balances = {n: 1000.0 for n in range(-6, 1)} | {n: 1500.0 for n in range(2, 15)}
        found = check(balances, [(1, -500.0), (1, -500.0)])
        self.assertEqual(found, [{"since": day(4), "amount": -500.0}])

    def test_a_movement_with_no_row_is_reported_from_where_it_began(self):
        balances = {n: 1000.0 for n in range(5)} | {n: 950.0 for n in range(5, 15)}
        self.assertEqual(check(balances, []), [{"since": day(5), "amount": -50.0}])

    def test_a_difference_the_balances_return_from_is_not_reported(self):
        # A fee charged and refunded without either appearing as a row.
        balances = {n: 1000.0 for n in range(5)} | {n: 975.0 for n in range(5, 13)} | {n: 1000.0 for n in range(13, 18)}
        self.assertEqual(check(balances, []), [])

    def test_a_discrepancy_names_the_last_balance_the_rows_account_for(self):
        # A fee charged and refunded with no row leaves the level before it standing, so the stretch to search
        # starts at the last balance of that level, after the excursion.
        balances = ({n: 1000.0 for n in range(5)} | {n: 975.0 for n in range(5, 9)}
                    | {n: 1000.0 for n in range(9, 13)} | {n: 950.0 for n in range(13, 20)})
        [item] = found(balances, [])
        self.assertEqual((item["agreed_on"], item["agreed_balance"]), (day(12), 1000.0))
        self.assertEqual((item["since"], item["since_balance"]), (day(13), 950.0))

    def test_the_rows_window_reaches_back_to_a_row_dated_before_it_and_posted_inside_it(self):
        item = {"agreed_on": day(10), "since": day(14)}
        rows = [{"day": day(9), "date": day(4)}, {"day": day(20), "date": day(15)}, {"day": day(3), "date": day(1)}]
        self.assertEqual(with_rows_window(item, rows)["rows_from"], day(4))
        self.assertEqual(with_rows_window(item, rows)["rows_to"], day(16))

    def test_a_balance_counts_rows_by_when_they_posted(self):
        # Made before the first balance and posted after it, so the second balance is where it shows.
        stated = [{"as_of_date": day(0), "balance": 500.0}, {"as_of_date": day(9), "balance": 200.0},
                  {"as_of_date": day(20), "balance": 200.0}]
        ledger = _Ledger([{"day": day(2), "amount": 300.0}])
        self.assertEqual(discrepancies(stated, ledger), [])


class PassThroughTests(unittest.TestCase):
    """A wallet that pays from a bank: its payments arrive, its funding does not, and its balance stays $0."""

    def _stated(self, balances):
        return [{"as_of_date": day(n), "balance": balance} for n, balance in balances]

    def test_a_balance_that_never_moves_while_rows_do_is_not_reconciled(self):
        stated = self._stated([(0, 0.0), (3, 0.0), (6, 0.0)])
        self.assertTrue(passes_through(stated, [{"day": day(2), "amount": 40.0}]))

    def test_a_balance_that_moves_is_reconciled(self):
        stated = self._stated([(0, 0.0), (3, 25.0), (6, 0.0)])
        self.assertFalse(passes_through(stated, [{"day": day(2), "amount": 40.0}]))

    def test_too_short_a_stretch_does_not_say_so(self):
        stated = self._stated([(0, 0.0), (2, 0.0)])
        self.assertFalse(passes_through(stated, [{"day": day(1), "amount": 40.0}]))


class ShownDiscrepancyTests(unittest.TestCase):
    """What is reported, and when: from the ledger, after the window, until dismissed."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        init_db(str(Path(self.tempdir.name) / "reconcile.db"))
        self.conn = sqlite3.connect(str(Path(self.tempdir.name) / "reconcile.db"))
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        for account_id, name in (("chk", "Harborline Checking"), ("sav", "Harborline Savings")):
            self.conn.execute("INSERT INTO account (id, name, display_name, type) VALUES (?, ?, ?, 'depository')",
                              (account_id, name, name))

    def test_a_suspect_row_is_weighed_by_whether_the_balances_reconcile_without_it(self):
        # The balances move only for the real charge.
        for n in range(20):
            self.conn.execute(
                "INSERT INTO account_balance (account_id, as_of_date, source, balance, recorded_at) "
                "VALUES ('chk', ?, 'provider', ?, '2026-01-01 00:00:00')", (day(n), 1000.0 if n < 8 else 990.0))
        self.conn.execute("INSERT INTO import_batch (id, filename) VALUES ('b', 'sync')")
        for txn_id, amount, on in (("bad", 4217.0, 3), ("real", 10.0, 8)):
            self.conn.execute("INSERT INTO txn (id, account_id, import_batch_id, date, posted_date, amount) "
                              "VALUES (?, 'chk', 'b', ?, ?, ?)", (txn_id, day(on), day(on), amount))
        self.assertEqual(reconciles_without(self.conn, {"chk", "sav"}, {"bad"}), {"chk": "explains"})
        self.assertEqual(reconciles_without(self.conn, {"chk"}, {"real"}), {})

    def _missing_movement(self, account_id: str, began: date, *, before: int = 5, after: int = 15):
        """Balances that drop by 50 on `began` with no row to account for it."""
        for n in range(-before, after):
            self.conn.execute(
                "INSERT INTO account_balance (account_id, as_of_date, source, balance, recorded_at) "
                "VALUES (?, ?, 'provider', ?, '2026-01-01 00:00:00')",
                (account_id, day(n, began), 1000.0 if n < 0 else 950.0))

    def test_a_discrepancy_is_reported_once_it_has_lasted_long_enough_for_its_rows_to_arrive(self):
        self._missing_movement("chk", START)
        self.assertEqual(shown_discrepancies(self.conn, today=START + timedelta(days=3)), {})
        shown = shown_discrepancies(self.conn, today=START + timedelta(days=4))["chk"]
        self.assertEqual([(item["since"], item["amount"], item["days"]) for item in shown],
                         [(day(0), -50.0, 4)])

    def test_an_account_set_not_to_be_checked_is_not_reported(self):
        self._missing_movement("chk", START)
        self.conn.execute("UPDATE account SET skip_balance_reconcile = 1 WHERE id = 'chk'")
        self.assertEqual(shown_discrepancies(self.conn, today=START + timedelta(days=20)), {})

    def test_a_dismissed_discrepancy_is_no_longer_reported(self):
        self._missing_movement("chk", START)
        dismiss(self.conn, reconcile_key("chk", day(0)), RECONCILE_KIND)
        self.assertEqual(shown_discrepancies(self.conn, today=START + timedelta(days=20)), {})

    def test_the_task_escalates_after_twice_the_reporting_delay(self):
        today = date.today()
        self._missing_movement("chk", today - timedelta(days=7), after=8)
        self._missing_movement("sav", today - timedelta(days=12), after=13)
        tasks = {task["id"]: task for task in _balance_reconcile_tasks(self.conn)}
        self.assertEqual(set(tasks), {"balances_unreconciled", "balances_unreconciled_lasting"})
        self.assertEqual((tasks["balances_unreconciled"]["count"], tasks["balances_unreconciled"]["level"]),
                         (1, "routine"))
        self.assertIn("Harborline Checking", tasks["balances_unreconciled"]["description"])
        lasting = tasks["balances_unreconciled_lasting"]
        self.assertEqual((lasting["count"], lasting["level"], lasting["severity"]), (1, "alert", "warning"))
        self.assertIn("Harborline Savings", lasting["description"])

    def test_under_the_owner_lens_the_task_names_only_the_lens_owners_accounts(self):
        self.conn.execute("INSERT INTO owner (id, name) VALUES ('o-ana', 'Ana'), ('o-ben', 'Ben')")
        self.conn.execute("UPDATE account SET owner_id = 'o-ana' WHERE id = 'chk'")
        self.conn.execute("UPDATE account SET owner_id = 'o-ben' WHERE id = 'sav'")
        today = date.today()
        self._missing_movement("chk", today - timedelta(days=7), after=8)
        self._missing_movement("sav", today - timedelta(days=7), after=8)
        [task] = _balance_reconcile_tasks(self.conn, ["o-ana"])
        self.assertEqual(task["count"], 1)
        self.assertIn("Harborline Checking", task["description"])
        self.assertNotIn("Harborline Savings", task["description"])
        self.assertEqual(_balance_reconcile_tasks(self.conn, ["unassigned", "o-cal"]), [])


if __name__ == "__main__":
    unittest.main()
