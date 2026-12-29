# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What a statement says about a data problem's transactions (`services/statement_evidence.py`)."""

import unittest

from backend.services.statement_evidence import judge

DAY = "2026-12-31"


def row(row_id, amount, day=DAY, account="checking", **values):
    return {"id": row_id, "amount": amount, "date": day, "posted_date": day, "external_account_id": account,
            "expected_date": None, "expected_amount": None, **values}


BAD, REAL = row("bad", 42.0), {"bad": row("real", 42.17)}


def verdicts(text, suspects=(BAD,), beside=REAL, is_csv=False):
    found = judge(text, is_csv=is_csv, suspects=list(suspects), beside=beside)
    return {entry_id: verdict["verdict"] for entry_id, verdict in found.items()}


class CoverageTests(unittest.TestCase):
    def test_a_statement_covers_a_transaction_only_where_it_has_the_real_one(self):
        for text, covered in (
            ("12/31/2026  HARBOR GROCERY  42.17", True),
            ("12/31  HARBOR GROCERY  42.17", True),
            ("01/02  HARBOR GROCERY  42.17", True),
            ("31.12.2026  HARBOR GROCERY  42,17", True),
            ("Dec 31  PURCHASE  42.17", True),
            ("30 December 2026  PURCHASE  42.17", True),
            ("11/30/2026  HARBOR GROCERY  42.17", False),
            ("12/31/2025  HARBOR GROCERY  42.17", False),
            ("12/31/2026  CORNER FUEL  18.35", False),
        ):
            with self.subTest(text=text):
                self.assertEqual(verdicts(text), {"bad": "wrong"} if covered else {})

    def test_csv_amounts_are_read_however_they_are_written(self):
        bad, real = row("bad", -9000.0), {"bad": row("real", -1250.5)}
        for text in (
            "Account,Amount,Type,Date\n00123456789,1250.5,Credit,12/31/2026",
            'Date,Payee,Amount\n12/31/2026,"Rent, June","$1,250.50 CR"',
            "Datum;Betrag;Text\n31.12.2026;1.250,50;Miete",
        ):
            with self.subTest(text=text):
                self.assertEqual(verdicts(text, [bad], real, is_csv=True), {"bad": "wrong"})

    def test_the_other_side_of_a_transfer_covers_nothing(self):
        bad, real = row("bad", -9000.0, account="savings"), {"bad": row("real", -5000.0)}
        for text, is_csv, covered in (
            ("5000,Debit,12/31/2026,TRANSFER", True, False),
            ("5000,Credit,12/31/2026,TRANSFER", True, True),
            ("12/31/2026  TRANSFER TO SAVINGS  5,000.00", False, False),
            ("12/31/2026  TRANSFER FROM CHECKING  5,000.00", False, True),
            ("12/31/2026  CREDIT CARD REFUND  5,000.00", False, True),
        ):
            with self.subTest(text=text):
                self.assertEqual(verdicts(text, [bad], real, is_csv), {"bad": "wrong"} if covered else {})

    def test_a_copy_with_no_real_row_is_covered_by_its_accounts_statement(self):
        lone, elsewhere = row("lone", 77.0), row("elsewhere", 88.0, account="savings")
        text = "12/31/2026  HARBOR GROCERY  42.17"
        self.assertEqual(verdicts(text, [BAD, lone, elsewhere]), {"bad": "wrong", "lone": "wrong"})
        self.assertEqual(verdicts(text, [lone], {}), {})


class VerdictTests(unittest.TestCase):
    def test_a_statement_that_has_the_extra_one_says_so(self):
        text = "12/31/2026  HARBOR GROCERY  42.17\n12/31/2026  HARBOR GROCERY  42.00"
        self.assertEqual(verdicts(text), {"bad": "as_sent"})

    def test_an_absent_transaction_is_shown_by_the_whole_day_without_account_numbers(self):
        text = ("00123456789,42.17,12/31/2026,HARBOR GROCERY\n00123456789,18.35,12/31/2026,CORNER FUEL\n"
                "00123456789,9.99,12/20/2026,QUIET TEA")
        found = judge(text, is_csv=True, suspects=[BAD], beside=REAL)
        self.assertEqual(found["bad"]["lines"], [
            {"page": None, "text": "x6789,42.17,12/31/2026,HARBOR GROCERY"},
            {"page": None, "text": "x6789,18.35,12/31/2026,CORNER FUEL"}])

    def test_an_absent_transaction_is_set_among_what_else_was_sent_that_day(self):
        text = ("12/31/2026  HARBOR GROCERY  42.17\n12/31/2026  CORNER FUEL  18.35\n12/31/2026  BANK FEE  3.00\n"
                "12/29/2026  QUIET TEA  9.99\n12/28/2026  FERRY  6.50")
        sent = [row("real", 42.17), row("fuel", 18.35, "2027-01-02"), row("tea", 9.99), row("odd", 7.77),
                row("ferry", 6.5, "2026-12-28")]
        sent = [{**entry, "description": entry["id"]} for entry in sent]
        found = judge(text, is_csv=False, suspects=[{**BAD, "txn_id": "bad", "description": "bad"}], beside=REAL, sent={"bad": sent})
        self.assertEqual(
            [(side["sent"] and side["sent"]["id"], side["line"] and side["line"].split("  ")[1]) for side in found["bad"]["sides"]],
            [("real", "HARBOR GROCERY"), ("fuel", "CORNER FUEL"), ("tea", "QUIET TEA"), ("odd", None),
             (None, "BANK FEE"), ("bad", None)])

    def test_two_equal_charges_need_two_lines(self):
        sent = [{**row(name, 5.0), "description": name} for name in ("one", "two")]
        found = judge("12/31/2026  HARBOR GROCERY  42.17\n12/31/2026  RIDE  5.00", is_csv=False,
                      suspects=[{**BAD, "txn_id": "bad", "description": "bad"}], beside=REAL, sent={"bad": sent})
        self.assertEqual([bool(side["line"]) for side in found["bad"]["sides"] if side["sent"]], [True, False, False])

    def test_the_files_own_dates_settle_which_number_is_the_month(self):
        bad, real = row("bad", 42.0, "2026-12-11"), {"bad": row("real", 42.17, "2026-12-11")}
        text = "11/12/2026  HARBOR GROCERY  42.17\n{}  CORNER FUEL  18.35"
        self.assertEqual(verdicts(text.format("12/31/2026"), [bad], real), {})
        self.assertEqual(verdicts(text.format("31/12/2026"), [bad], real), {"bad": "wrong"})

    def test_a_wrong_date_or_amount_is_shown_by_the_right_value(self):
        dated = row("bad", 42.17, "2026-09-16", expected_date="2026-09-14")
        self.assertEqual(verdicts("09/14/2026  HARBOR GROCERY  42.17", [dated], {}), {"bad": "wrong"})
        self.assertEqual(verdicts("09/16/2026  HARBOR GROCERY  42.17", [dated], {}), {"bad": "as_sent"})
        self.assertEqual(verdicts("09/15/2026  HARBOR GROCERY  42.17", [dated], {}), {})
        priced = row("bad", -4217.0, expected_amount=42.17)
        self.assertEqual(verdicts("12/31/2026  HARBOR GROCERY  42.17", [priced], {}), {"bad": "wrong"})


if __name__ == "__main__":
    unittest.main()
