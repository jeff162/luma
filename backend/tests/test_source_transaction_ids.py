"""
A file source's own transaction ids (`services/source_transaction_ids.py`), driven through the real import.

Each case is a miniature of an aggregator's exports: a month imported once, then a later export of the
same data source overlapping it. What the ids add over the content ladder is pinned case by case — a
revision the ladder cannot see, a second identical charge the ladder would swallow, and the backfill of
ids onto rows imported before the export carried them, including the older-file-in-between case.
"""

from __future__ import annotations

import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from backend.db.database import get_db, init_db, reset_current_db_path, set_current_db_path
from backend.routers.import_export.core import run_import_core
from backend.services.duplicate_detection import build_dedupe_context, evaluate_duplicate

ACCOUNT = "Harborline Card"
WITH_ID = "Date,Merchant,Account,Amount,Id"
WITHOUT_ID = "Date,Merchant,Account,Amount"


def march(day: int) -> str:
    return f"2026-03-{day:02d}"


def csv_text(rows, *, with_id: bool = True, account: str = ACCOUNT) -> str:
    """`rows` are (date, merchant, amount, id) tuples."""
    lines = [WITH_ID if with_id else WITHOUT_ID]
    for date, merchant, amount, source_id in rows:
        cells = [date, merchant, account, f"{amount:.2f}"]
        if with_id:
            cells.append(source_id)
        lines.append(",".join(cells))
    return "\n".join(lines) + "\n"


def month_of_rows(last_day: int = 31) -> list[tuple]:
    """One distinct charge a day, so every row has exactly one plausible twin."""
    return [(march(day), f"Merchant {day:02d}", -(10 + day + 0.25), f"m{day:02d}") for day in range(1, last_day + 1)]


class SourceTransactionIdTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "ids.db"
        init_db(str(self.db_path))
        with get_db(str(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO account (id, external_account_id, provider, name, display_name, type) "
                "VALUES ('acc-card', NULL, 'manual', ?, ?, 'credit')",
                (ACCOUNT, ACCOUNT),
            )
            for profile_id, name in (("src-agg", "Aggregator"), ("src-other", "Other export")):
                conn.execute(
                    "INSERT INTO csv_import_profile (id, name, column_map, date_format, amount_convention) "
                    "VALUES (?, ?, '{}', '%Y-%m-%d', 'single_signed')",
                    (profile_id, name),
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

    def _import(self, text: str, *, filename: str, profile_id: str = "src-agg", map_id: bool = True,
                account: str = ACCOUNT, map_status: bool = False) -> dict:
        column_map = {"date": "Date", "description": "Merchant", "account": "Account", "amount": "Amount"}
        if map_id:
            column_map["transaction_id"] = "Id"
        if map_status:
            column_map["pending"] = "Status"
        cfg = {
            "profile_id": profile_id,
            "account_map": {account: "acc-card"},
            "column_map": column_map,
            "date_format": "%Y-%m-%d",
            "amount_convention": "single_signed",
            "apply_categorization": False,
        }
        with self._use_db_path():
            return run_import_core(text, cfg, filename=filename)

    def _ledger(self) -> list[dict]:
        with get_db(str(self.db_path)) as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, date, raw_name, amount, is_pending, source_transaction_id, import_batch_id FROM txn "
                "WHERE rejection_reason IS NULL ORDER BY date, raw_name, id"
            ).fetchall()]

    def test_a_revised_amount_deep_inside_the_covered_range_corrects_the_held_row(self):
        # The ladder's own revision tier only reaches the trailing window, and needs the descriptor to have
        # survived; on a covered date it can only reject. The id says it is the same transaction.
        first = self._import(csv_text(month_of_rows()), filename="march.csv")
        revised = [row if row[3] != "m05" else (row[0], row[1], -21.50, row[3]) for row in month_of_rows()]
        later = revised + [("2026-04-02", "Merchant 40", -40.25, "m40")]
        held = next(r for r in self._ledger() if r["source_transaction_id"] == "m05")

        result = self._import(csv_text(later), filename="april.csv")

        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["imported"], 1)
        after = next(r for r in self._ledger() if r["source_transaction_id"] == "m05")
        self.assertEqual(after["id"], held["id"], "corrected in place, keeping the row and its curation")
        self.assertEqual(f"{after['amount']:.2f}", "21.50")
        self.assertEqual(after["import_batch_id"], first["batch_id"], "not re-homed to the correcting import")
        self.assertEqual(len(self._ledger()), 32)

    def _batches(self) -> list[dict]:
        with get_db(str(self.db_path)) as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, row_count, skipped_count, updated_count, file_content_hash FROM import_batch"
            ).fetchall()]

    def test_a_file_that_only_corrects_a_held_row_keeps_its_card(self):
        self._import(csv_text(month_of_rows()), filename="march.csv")

        result = self._import(csv_text([(march(5), "Merchant 05", -21.50, "m05")]), filename="correction.csv")

        card = next((b for b in self._batches() if b["id"] == result["batch_id"]), None)
        self.assertIsNotNone(card, "the card is the only record that the amount changed")
        self.assertEqual((card["row_count"], card["updated_count"]), (1, 1))
        self.assertTrue(card["file_content_hash"], "the file was taken, so importing it again is refused")

    def test_a_file_whose_every_row_is_refused_keeps_its_card_but_not_its_hash(self):
        text = csv_text([(march(5), "Merchant 05", 0, "m05"), (march(6), "Merchant 06", 0, "m06")])

        result = self._import(text, filename="zeros.csv")

        with get_db(str(self.db_path)) as conn:
            refused = conn.execute("SELECT COUNT(*) FROM import_batch_rejected_row WHERE batch_id = ?",
                                   (result["batch_id"],)).fetchone()[0]
        self.assertEqual(refused, 2)
        self.assertEqual([(b["skipped_count"], b["file_content_hash"]) for b in self._batches()], [(2, None)],
                         "no hash, so the re-import guard does not claim a file nothing was taken from")

    def test_a_file_with_no_rows_leaves_no_card(self):
        self.assertIsNone(self._import(csv_text([]), filename="empty.csv")["batch_id"])
        self.assertEqual(self._batches(), [])

    def test_a_second_identical_charge_on_a_covered_date_imports_when_its_id_differs(self):
        # Two identical coffees on one day, the second reaching the source after the first export. On a
        # covered date the ladder rejects the late one as "covered"; its id says it is another transaction.
        rows = month_of_rows()
        rows[9] = (march(10), "Corner Cafe", -4.50, "coffee-1")
        self._import(csv_text(rows), filename="march.csv")
        later = rows + [(march(10), "Corner Cafe", -4.50, "coffee-2")]

        result = self._import(csv_text(later), filename="march-again.csv")

        self.assertEqual(result["imported"], 1)
        coffees = [r for r in self._ledger() if r["raw_name"] == "Corner Cafe"]
        self.assertEqual(sorted(r["source_transaction_id"] for r in coffees), ["coffee-1", "coffee-2"])

    def test_rows_imported_before_the_column_existed_take_their_ids_and_an_older_file_cannot_undo_it(self):
        rows = month_of_rows()
        # Two identical charges on one day: each held copy must take one id, not both the same one.
        rows[14] = (march(15), "Corner Cafe", -4.50, "coffee-1")
        rows.insert(15, (march(15), "Corner Cafe", -4.50, "coffee-2"))
        self._import(csv_text(rows, with_id=False), filename="march-no-ids.csv", map_id=False)
        self.assertTrue(all(r["source_transaction_id"] is None for r in self._ledger()))

        with_ids = rows + [("2026-04-03", "Merchant 41", -41.25, "m41")]
        result = self._import(csv_text(with_ids), filename="april.csv")

        self.assertEqual(result["imported"], 1)
        ledger = self._ledger()
        self.assertEqual(len(ledger), 33)
        by_name = {r["raw_name"]: r["source_transaction_id"] for r in ledger if r["raw_name"] != "Corner Cafe"}
        self.assertEqual(by_name["Merchant 05"], "m05", "each held row takes the id of the row it duplicates")
        self.assertEqual(by_name["Merchant 30"], "m30", "including rows in the trailing window")
        self.assertEqual(sorted(r["source_transaction_id"] for r in ledger if r["raw_name"] == "Corner Cafe"),
                         ["coffee-1", "coffee-2"])

        # An older export without the column, imported in between, adds nothing and clears nothing ...
        self._import(csv_text(rows[5:], with_id=False), filename="march-tail-no-ids.csv")
        self.assertEqual([r["source_transaction_id"] for r in self._ledger()],
                         [r["source_transaction_id"] for r in ledger])

        # ... and the next export with ids is recognized by them alone.
        newest = with_ids + [("2026-04-09", "Merchant 42", -42.25, "m42")]
        result = self._import(csv_text(newest), filename="april-later.csv")
        self.assertEqual((result["imported"], result["updated"]), (1, 0))
        self.assertEqual(len(self._ledger()), 34)

    def test_an_id_is_matched_only_within_the_data_source_that_issued_it(self):
        self._import(csv_text([(march(3), "Merchant 03", -13.25, "1001")]), filename="agg.csv")

        result = self._import(
            csv_text([(march(20), "Something else", -99.00, "1001")]), filename="other.csv", profile_id="src-other",
        )

        self.assertEqual((result["imported"], result["updated"]), (1, 0))
        amounts = sorted(f"{r['amount']:.2f}" for r in self._ledger())
        self.assertEqual(amounts, ["13.25", "99.00"], "another source's 1001 is a different transaction")

    def test_a_row_another_origin_brought_in_holds_the_id_the_source_restated_it_with(self):
        # The month arrives first from another origin, then from this source, whose rows are each rejected
        # as a duplicate of the other origin's row. A later export of this source rewords and re-dates the
        # last row past what the month covered: only its id still says which transaction it is.
        other = "Harborline via aggregator"
        self._import(csv_text(month_of_rows(), with_id=False, account=other), filename="other.csv",
                     profile_id="src-other", map_id=False, account=other)
        self.assertEqual(self._import(csv_text(month_of_rows()), filename="agg.csv")["imported"], 0)
        held = next(r for r in self._ledger() if r["raw_name"] == "Merchant 31")
        last = month_of_rows()[-1]

        result = self._import(csv_text([("2026-04-02", "MERCHANT31 REF 88", last[2], "m31")]),
                              filename="agg-later.csv")

        self.assertEqual((result["imported"], result["ignored"], result["deduped"]), (0, 1, 0),
                         "a restatement by id, not a second copy")
        with get_db(str(self.db_path)) as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM import_batch_duplicate WHERE batch_id = ?", (result["batch_id"],)).fetchone())
        self.assertEqual(next(r for r in self._ledger() if r["raw_name"] == "Merchant 31")["id"], held["id"])
        self.assertEqual(len(self._ledger()), 31)

    def test_a_paypal_id_refutes_a_row_another_origin_brought_in_under_another_id(self):
        # The same months as above, from a PayPal source, whose ids name one record each and which leaves
        # out the records that move no money. A later row like the restated one but under another id is a
        # second charge, where another source's id only ever confirms such a row.
        other = "Harborline via aggregator"
        with get_db(str(self.db_path)) as conn:
            conn.execute("UPDATE csv_import_profile SET source_kind = 'source:paypal' WHERE id = 'src-agg'")
        self._import(csv_text(month_of_rows(), with_id=False, account=other), filename="other.csv",
                     profile_id="src-other", map_id=False, account=other)
        self._import(csv_text(month_of_rows()), filename="agg.csv")
        tenth = month_of_rows()[9]

        result = self._import(csv_text([tenth[:3] + ("m10-second",)]), filename="agg-later.csv")

        self.assertEqual(result["imported"], 1)
        self.assertEqual(len([r for r in self._ledger() if r["raw_name"] == "Merchant 10"]), 2)

    def test_a_held_pending_row_settles_in_place_when_its_id_arrives_posted(self):
        # The id rung's `posted` outcome: the source's id says the settled row is the pending one, so the
        # held row converts in place, takes the posted amount, and joins the import that settled it.
        header = f"{WITH_ID},Status"
        self._import(f"{header}\n{march(3)},Corner Cafe,{ACCOUNT},-4.50,p1,Pending\n",
                     filename="pending.csv", map_status=True)
        held = self._ledger()[0]
        self.assertEqual(held["is_pending"], 1)

        result = self._import(f"{header}\n{march(4)},Corner Cafe Settled,{ACCOUNT},-6.25,p1,Posted\n",
                              filename="posted.csv", map_status=True)

        self.assertEqual((result["imported"], result["deduped"], result["updated"]), (1, 0, 0))
        [after] = self._ledger()
        self.assertEqual(after["id"], held["id"], "converted in place, keeping the row and its curation")
        self.assertEqual(after["is_pending"], 0)
        self.assertEqual(f"{after['amount']:.2f}", "6.25")
        self.assertEqual(after["date"], march(3), "the held row keeps its own date and wording")
        self.assertEqual(after["import_batch_id"], result["batch_id"])

    def test_a_different_id_keeps_a_posted_row_from_settling_a_pending_one_it_resembles(self):
        # Account, date and wording are what pair a posted row with a pending one; an id this source gave
        # the pending row says the posted one is another transaction, so both stand.
        header = f"{WITH_ID},Status"
        self._import(f"{header}\n{march(3)},Corner Cafe,{ACCOUNT},-4.50,p1,Pending\n",
                     filename="pending.csv", map_status=True)

        result = self._import(f"{header}\n{march(3)},Corner Cafe,{ACCOUNT},-4.50,p2,Posted\n",
                              filename="posted.csv", map_status=True)

        self.assertEqual(result["imported"], 1)
        rows = sorted((r["source_transaction_id"], r["is_pending"]) for r in self._ledger())
        self.assertEqual(rows, [("p1", 1), ("p2", 0)])

    def test_a_pending_row_settled_by_its_id_is_not_settled_again_by_a_look_alike(self):
        # A second, real charge with the same wording and date follows the settling row in the same file.
        header = f"{WITH_ID},Status"
        self._import(f"{header}\n{march(3)},Corner Cafe,{ACCOUNT},-4.50,p1,Pending\n",
                     filename="pending.csv", map_status=True)

        result = self._import(
            f"{header}\n{march(3)},Corner Cafe,{ACCOUNT},-6.25,p1,Posted\n{march(3)},Corner Cafe,{ACCOUNT},-6.25,,Posted\n",
            filename="posted.csv", map_status=True)

        self.assertEqual(result["imported"], 2)
        rows = sorted((r["source_transaction_id"] or "", r["is_pending"]) for r in self._ledger())
        self.assertEqual(rows, [("", 0), ("p1", 0)])

    def test_an_id_held_by_two_rows_is_reported_rather_than_read_as_a_revision(self):
        # The source gave one id to two rows, and the later row's amount matches neither, so the id cannot say
        # which it is. The descriptor tier would otherwise take the trailing-day one as a lone revision.
        self._import(csv_text([(march(2), "Bistro", -10.00, "t9"), (march(31), "Bistro", -15.00, "t9")]),
                     filename="march.csv")

        result = self._import(csv_text([(march(31), "Bistro", -12.00, "t9")]), filename="march-again.csv")

        self.assertEqual((result["updated"], result["deduped"]), (0, 1))
        self.assertEqual(sorted(f"{r['amount']:.2f}" for r in self._ledger()), ["10.00", "15.00"])


class SharedAccountLabelTests(unittest.TestCase):
    """Two banks can both export an account called "Checking". The name is one account only within one data
    source, or where both files landed on one account or one group."""

    LABEL = "Checking"
    HELD_LAST_DAY = (march(30), "Streamly", -15.49, "")

    setUp = SourceTransactionIdTests.setUp
    tearDown = SourceTransactionIdTests.tearDown
    _use_db_path = SourceTransactionIdTests._use_db_path

    def _add_account(self, account_id: str, *, parent: str | None = None):
        with get_db(str(self.db_path)) as conn:
            conn.execute(
                "INSERT INTO account (id, provider, name, display_name, type, parent_account_id) "
                "VALUES (?, 'manual', ?, ?, 'credit', ?)", (account_id, account_id, account_id, parent))

    def _import(self, rows, *, account_id: str, profile_id: str, filename: str) -> dict:
        cfg = {
            "profile_id": profile_id, "account_map": {self.LABEL: account_id},
            "column_map": {"date": "Date", "description": "Merchant", "account": "Account", "amount": "Amount"},
            "date_format": "%Y-%m-%d", "amount_convention": "single_signed", "apply_categorization": False,
        }
        with self._use_db_path():
            return run_import_core(csv_text(rows, with_id=False, account=self.LABEL), cfg, filename=filename)

    def _hold(self, *extra):
        self._import([*month_of_rows(), *extra], account_id="acc-card", profile_id="src-agg", filename="held.csv")

    def _amounts(self, account_id: str, merchant: str) -> list[float]:
        with get_db(str(self.db_path)) as conn:
            return [r["amount"] for r in conn.execute(
                "SELECT amount FROM txn WHERE account_id = ? AND merchant_name = ?", (account_id, merchant))]

    def test_another_accounts_coverage_does_not_refuse_a_row(self):
        self._add_account("acc-b")
        self._hold((march(8), "Streamly", -15.49, ""))
        result = self._import([(march(10), "Streamly", -15.49, "")], account_id="acc-b",
                              profile_id="src-other", filename="b.csv")
        self.assertEqual((result["imported"], result["ignored"]), (1, 0))

    def test_another_accounts_trailing_days_do_not_refuse_a_same_amount_row(self):
        self._add_account("acc-b")
        self._hold(self.HELD_LAST_DAY)
        result = self._import([(march(30), "Unrelated", -15.49, "")], account_id="acc-b",
                              profile_id="src-other", filename="b.csv")
        self.assertEqual((result["imported"], result["deduped"]), (1, 0))

    def test_a_different_amount_does_not_correct_another_accounts_row(self):
        self._add_account("acc-b")
        self._hold(self.HELD_LAST_DAY)
        before = self._amounts("acc-card", "Streamly")
        result = self._import([(march(30), "Streamly", -22.00, "")], account_id="acc-b",
                              profile_id="src-other", filename="b.csv")
        self.assertEqual((result["imported"], result["updated"]), (1, 0))
        self.assertEqual(self._amounts("acc-card", "Streamly"), before)

    def test_the_label_still_names_one_account_within_a_group(self):
        self._add_account("acc-b", parent="acc-card")
        self._hold((march(8), "Streamly", -15.49, ""))
        result = self._import([(march(8), "Streamly", -15.49, "")], account_id="acc-b",
                              profile_id="src-other", filename="b.csv")
        self.assertEqual(result["imported"], 0)

    def test_the_label_still_names_one_account_when_a_source_is_mapped_elsewhere(self):
        self._add_account("acc-b")
        self._hold((march(8), "Streamly", -15.49, ""))
        result = self._import([(march(8), "Streamly", -15.49, "")], account_id="acc-b",
                              profile_id="src-agg", filename="b.csv")
        self.assertEqual(result["imported"], 0)

    def test_a_compare_target_does_not_pull_in_another_account_with_its_label(self):
        """The label is declared to belong with `acc-b`'s group; the held file's account of that name is not
        in it, so its rows are no candidates for a row the same pass files on `acc-b` under another label."""
        self._add_account("acc-b")
        self._add_account("acc-new", parent="acc-b")
        self._hold(self.HELD_LAST_DAY)
        with get_db(str(self.db_path)) as conn:
            context = build_dedupe_context(
                conn, source_values=[self.LABEL, "Savings"],
                account_by_source_value={self.LABEL: "acc-new", "Savings": "acc-b"},
                compare_targets={self.LABEL: "acc-b"}, alias_values=["Savings"], source_id="src-other")
            verdict = evaluate_duplicate(
                context=context, receiving_account_id="acc-b", csv_value="Savings", content_hash="new",
                parsed_date=march(30), amount=self._amounts("acc-card", "Streamly")[0],
                scope_id=context.scope_id_for("acc-b", "Savings"),
                txn_payload={"merchant_name": "Unrelated", "raw_name": "Unrelated"})
        self.assertTrue(verdict.passthrough)

    def test_a_file_does_not_cover_a_synced_account_of_the_same_name(self):
        """A provider that sends no account number labels an account by its bare name."""
        self._add_account("acc-b")
        self._hold()
        with get_db(str(self.db_path)) as conn:
            context = build_dedupe_context(
                conn, source_values=[self.LABEL], account_by_source_value={self.LABEL: "acc-b"},
                compare_targets={self.LABEL: "acc-b"}, alias_values=[self.LABEL],
                exclude_connection_ids=["conn-b"])
            verdict = evaluate_duplicate(
                context=context, receiving_account_id="acc-b", csv_value=self.LABEL, content_hash="new",
                parsed_date=march(10), amount=15.49, scope_id=context.scope_id_for("acc-b", self.LABEL),
                txn_payload={})
        self.assertTrue(verdict.passthrough)


class PaypalTransactionIdTests(unittest.TestCase):
    """A recognized PayPal file reads its Transaction ID whether or not the saved mapping names it."""

    def test_a_recognized_wallet_export_stores_its_transaction_id_unmapped(self):
        with tempfile.TemporaryDirectory() as tempdir:
            db_path = str(Path(tempdir) / "paypal.db")
            init_db(db_path)
            with get_db(db_path) as conn:
                conn.execute(
                    "INSERT INTO account (id, external_account_id, provider, name, display_name, type) "
                    "VALUES ('acc-wallet', NULL, 'manual', 'Wallet', 'Wallet', 'paypal')"
                )
            text = (
                "Date,Time,TimeZone,Name,Type,Status,Currency,Amount,Fees,Total,Receipt ID,Transaction ID\n"
                "03/04/2026,10:00:00,PST,Streaming Service,Subscription Payment,Completed,USD,-15.49,0.00,-15.49,,7XK11\n"
            )
            cfg = {
                "account_id": "acc-wallet",
                "column_map": {"date": "Date", "description": "Name", "amount": "Total"},
                "date_format": "%m/%d/%Y",
                "amount_convention": "single_signed",
                "apply_categorization": False,
            }
            token = set_current_db_path(db_path)
            try:
                run_import_core(text, cfg, filename="paypal.csv")
            finally:
                reset_current_db_path(token)
            with get_db(db_path) as conn:
                stored = conn.execute("SELECT source_transaction_id FROM txn").fetchone()
            self.assertEqual(stored["source_transaction_id"], "7XK11")


if __name__ == "__main__":
    unittest.main()
