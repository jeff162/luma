"""
The per-source capability declarations, and the guarantee that every source actually makes one.

These are cheap tests guarding an expensive failure mode. The declarations exist so that ingesting code
never branches on which source it is holding, which only works while every source has stated an answer —
and a source that quietly acquires a default is exactly the bug the no-default design is meant to make
impossible. The behavioural halves live with the code that honours each policy — `test_sync_period_cards`
(both branches on the sync path, and the card report), `test_connection_scenarios` (SimpleFIN end to end),
`test_run_import_core` (CSV), and `test_amazon_import`'s zero-dollar order cases (Amazon keeps them, so
there is no filter to test — only that such orders still flow). What is pinned here is the contract.
"""

from __future__ import annotations

import unittest

from backend.services.providers import get_adapter, supported_providers
from backend.services.providers.plaid import PlaidAdapter
from backend.services.providers.simplefin import SimpleFinAdapter
from backend.services.source_capabilities import (
    CURRENCY_PER_ACCOUNT,
    CURRENCY_PER_TRANSACTION,
    KEEP_ZERO_AMOUNT,
    REJECT_ZERO_AMOUNT,
    SOURCE_AMAZON,
    SOURCE_CSV,
    SOURCE_PAYPAL_STATEMENT,
    rejects_zero_amount,
    zero_amount_policy_for_source,
)


class ZeroAmountPolicyTests(unittest.TestCase):
    def test_every_adapter_declares_the_capabilities_that_have_no_default(self):
        # The base class supplies no default for these on purpose, so a registered adapter that has not
        # thought about them fails here rather than at its first sync.
        for provider in supported_providers():
            adapter = get_adapter(provider)
            with self.subTest(provider=provider):
                self.assertIn(getattr(adapter, "zero_amount_rows", None), (KEEP_ZERO_AMOUNT, REJECT_ZERO_AMOUNT),
                              f"{provider} declares no zero-amount policy")
                self.assertIn(getattr(adapter, "currency_scope", None),
                              (CURRENCY_PER_ACCOUNT, CURRENCY_PER_TRANSACTION),
                              f"{provider} declares no currency scope")

    def test_the_declared_policies_are_the_ones_the_reasoning_supports(self):
        # Stated as values rather than left implicit: each is a claim about the provider, and flipping one
        # should have to be a deliberate edit to a test that says why.
        self.assertEqual(PlaidAdapter().zero_amount_rows, KEEP_ZERO_AMOUNT,
                         "Plaid revises rows in place, so a $0 placeholder is what a settlement lands on")
        self.assertEqual(SimpleFinAdapter().zero_amount_rows, REJECT_ZERO_AMOUNT,
                         "SimpleFIN has no change feed and no pending pointer, so nothing can ever settle "
                         "a $0 row it published")
        self.assertEqual(zero_amount_policy_for_source(SOURCE_CSV), REJECT_ZERO_AMOUNT,
                         "a CSV's settled charge arrives in a later file as a row of its own")
        self.assertEqual(zero_amount_policy_for_source(SOURCE_AMAZON), KEEP_ZERO_AMOUNT,
                         "a $0 Amazon order is a finished record, not a placeholder")
        self.assertEqual(zero_amount_policy_for_source(SOURCE_PAYPAL_STATEMENT), REJECT_ZERO_AMOUNT,
                         "a statement is a closed month nothing revises, and its $0 lines moved no money")

    def test_an_undeclared_source_is_an_error_rather_than_a_guess(self):
        with self.assertRaises(ValueError):
            zero_amount_policy_for_source("some-new-importer")

    def test_an_unknown_policy_value_is_refused(self):
        # `rejects_zero_amount` is the single predicate every call site goes through precisely so a typo
        # cannot read as "keep" at one of them and "reject" at another.
        with self.assertRaises(ValueError):
            rejects_zero_amount("Reject")

    def test_the_predicate_answers_both_policies(self):
        self.assertTrue(rejects_zero_amount(REJECT_ZERO_AMOUNT))
        self.assertFalse(rejects_zero_amount(KEEP_ZERO_AMOUNT))


if __name__ == "__main__":
    unittest.main()
