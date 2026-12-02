# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pairing a report's coverage rejects one to one with the transactions they repeat."""

from __future__ import annotations

import copy
import unittest

from backend.services.duplicate_detection import coverage_review_substate
from backend.services.duplicate_pairing import ReportRow, pair_rows


def found(txn_id, offset=0, text="exact", **flags):
    return {"id": txn_id, "day_offset": offset, **({"text_relation": text} if text else {}), **flags}


def covered(*candidates, **extra):
    return {"covered": {}, "candidates": list(candidates), "candidate_count": len(candidates), **extra}


def names(matched):
    return [c["id"] for c in matched["candidates"]]


class PairingTests(unittest.TestCase):
    def _pair(self, *matches, released=(), **row):
        rows = [ReportRow(n, m, **row) for n, m in enumerate(matches, 1)]
        pair_rows(rows, released)
        again = copy.deepcopy(list(matches))
        pair_rows([ReportRow(n, m, **row) for n, m in enumerate(again, 1)])
        self.assertEqual(again, list(matches), "pairing again changes nothing")
        return matches

    def test_identical_charges_are_each_given_their_own_and_neither_may_be_enriched(self):
        a, b = self._pair(covered(found("x"), found("y")), covered(found("x"), found("y")))
        self.assertEqual(sorted(names(a) + names(b)), ["x", "y"])
        self.assertTrue(a["candidates"][0]["tied"] and b["candidates"][0]["tied"])
        self.assertIsNone(coverage_review_substate(a))

    def test_a_row_with_no_other_choice_is_not_left_over_because_of_the_order(self):
        a, b = self._pair(covered(found("x"), found("y", 1)), covered(found("x", 1)))
        self.assertEqual((names(a), names(b)), (["y"], ["x"]))

    def test_a_row_too_many_names_its_rival_and_asks_for_review(self):
        a, b = self._pair(covered(found("x")), covered(found("x")))
        self.assertEqual((names(a), names(b)), (["x"], ["x"]))
        self.assertNotIn("contested", a)
        self.assertEqual(b["contested"], {"row": 1})
        self.assertEqual(coverage_review_substate(b), "contested")

    def test_a_further_match_is_taken_only_when_the_nearest_belongs_to_another_row(self):
        a, b = self._pair(covered(found("x"), possible=[found("x"), found("y", 5, reserve=True)]),
                          covered(found("x"), possible=[found("x"), found("y", 4, reserve=True)]))
        self.assertEqual((names(a), names(b)), (["x"], ["y"]))
        self.assertEqual(coverage_review_substate(b), "matched_near_date")

    def test_an_amazon_code_decides_whatever_the_distance(self):
        a, b = self._pair(covered(found("x")), covered(found("x", 5, "amazon_code")))
        self.assertEqual(names(b), ["x"])
        self.assertEqual(a["contested"], {"row": 2})
        self.assertNotIn("tied", b["candidates"][0])

    def test_a_wordless_guess_at_a_row_another_matched_in_words_is_dropped(self):
        _a, b = self._pair(covered(found("x")), covered(found("x", 2, None)))
        self.assertEqual((names(b), coverage_review_substate(b)), ([], "no_match"))

    def test_a_specific_match_is_not_given_away(self):
        _exact, b = self._pair({"id": "x"}, covered(found("x"), found("y", 1)))
        self.assertEqual(names(b), ["y"])

    def test_a_match_on_another_account_explains_as_many_rows_as_it_likes(self):
        a, b = self._pair(covered(found("x", cross_account=True)), covered(found("x", cross_account=True)))
        self.assertEqual((names(a), names(b)), (["x"], ["x"]))

    def test_an_enriched_row_keeps_the_transaction_it_enriched(self):
        a, b = covered(found("x"), found("y", 1)), covered(found("x"))
        pair_rows([ReportRow(1, a, enriched_txn_id="x"), ReportRow(2, b)])
        self.assertEqual((names(a), b["contested"]), (["x"], {"row": 1}))

    def test_a_reviewed_row_is_left_as_it_was_reviewed(self):
        a, b = covered(found("x")), covered(found("x", 2, None))
        before = copy.deepcopy(b)
        pair_rows([ReportRow(1, a), ReportRow(2, b, reviewed=True)])
        self.assertEqual(b, before)

    def test_what_a_row_names_wins_a_tie(self):
        a = covered(found("y"), possible=[found("x"), found("y")])
        self._pair(a)
        self.assertEqual(names(a), ["y"])

    def test_a_row_freed_of_its_rival_takes_the_match_but_not_when_the_rival_was_never_kept(self):
        a, b = covered(found("x")), covered(found("x"))
        pair_rows([ReportRow(1, a), ReportRow(2, b)])
        pruned = copy.deepcopy(b)
        pair_rows([ReportRow(2, pruned)])
        self.assertEqual(pruned["contested"], {"row": 1})
        pair_rows([ReportRow(2, b)], released=[1])
        self.assertNotIn("contested", b)


if __name__ == "__main__":
    unittest.main()
