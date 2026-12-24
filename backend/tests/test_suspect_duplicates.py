"""
Suspect-duplicate detection coverage.

These tests exercise the service functions in `backend/services/duplicate_detection.py`
directly so each branch of the detection logic (cross-account match, payee normalization,
trash exclusion, account_pair_distinct filtering, promote-on-merge) and the two resolution
paths (keep / trash) can be asserted without standing up a full CSV import for every case.
The functions take a raw connection, so the setup builds the minimum schema state needed
for each scenario.
"""

from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path

from backend.db.database import SHARED_OWNER_ID, get_db, init_db, reset_current_db_path, set_current_db_path
from backend.routers.accounts import attach_account, detach_account, AccountAttachRequest
from backend.routers.import_export.core import get_batch_duplicates_unified, undo_batches
from backend.services.duplicate_detection import (
    clear_account_pair_distinct_for_merge,
    count_active_suspects,
    forget_account_pair_distinct,
    list_distinct_account_pairs,
    list_suspects,
    list_unified_batch_duplicates,
    mark_import_suspects,
    promote_in_group_suspects_to_confirmed,
    record_account_pair_distinct,
    resolve_suspect,
    retire_flags_no_longer_raised,
    unresolved_account_pairs,
    scan_scope_for_cross_account_duplicates,
    restore_auto_merged_after_detach,
    restore_rejected_duplicate,
    source_match_texts,
)


class SuspectDuplicateTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "suspect-duplicates.db"
        init_db(str(self.db_path))

    def tearDown(self):
        self.tempdir.cleanup()

    @contextmanager
    def _use_db_path(self):
        token = set_current_db_path(str(self.db_path))
        try:
            yield
        finally:
            reset_current_db_path(token)

    # ---- factory helpers -------------------------------------------------

    def _insert_account(self, name: str, account_type: str = "credit") -> str:
        account_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO account
                      (id, external_account_id, provider, name, display_name, type, subtype,
                       mask, owner_id, parent_account_id, trashed_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'credit_card', NULL, ?, NULL, NULL)
                    """,
                    (account_id, f"plaid_{account_id}", "fixture", name, name, account_type,
                     SHARED_OWNER_ID),
                )
        return account_id

    def _insert_batch(self, *, filename: str = "fixture.csv") -> str:
        batch_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO import_batch (id, filename, status, row_count, skipped_count, deduped_count)
                    VALUES (?, ?, 'completed', 0, 0, 0)
                    """,
                    (batch_id, filename),
                )
        return batch_id

    def _insert_txn(
        self,
        *,
        account_id: str,
        date: str,
        amount: float,
        merchant_name: str,
        display_name: str | None = None,
        raw_name: str | None = None,
        batch_id: str | None = None,
        trashed_at: str | None = None,
        import_evidence_json: str | None = None,
    ) -> str:
        txn_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    INSERT INTO txn
                      (id, account_id, amount, merchant_name, display_name, raw_name,
                       date, is_pending, import_batch_id, trashed_at, import_evidence_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        txn_id,
                        account_id,
                        amount,
                        merchant_name,
                        display_name or merchant_name,
                        raw_name or merchant_name,
                        date,
                        batch_id,
                        trashed_at,
                        import_evidence_json,
                    ),
                )
        return txn_id

    def _suspect_link(self, txn_id: str) -> dict | None:
        with self._use_db_path():
            with get_db() as conn:
                row = conn.execute(
                    """
                    SELECT id, suspect_duplicate_of, suspect_duplicate_reason,
                           suspect_resolved_at, trashed_at, rejection_reason,
                           dedupe_resolved_by
                    FROM   txn
                    WHERE  id = ?
                    """,
                    (txn_id,),
                ).fetchone()
                return dict(row) if row else None

    def _insert_category(self, name: str) -> str:
        cat_id = str(uuid.uuid4())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO category (id, parent_id, name, category_type, sort_order) VALUES (?, NULL, ?, 'expense', 0)",
                    (cat_id, name),
                )
        return cat_id

    def _set_txn_category(self, txn_id: str, category_id: str | None) -> None:
        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE txn SET category_id = ? WHERE id = ?", (category_id, txn_id))

    def _set_batch_uses_categories(self, batch_id: str, value: bool) -> None:
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE import_batch SET use_imported_categories = ? WHERE id = ?",
                    (1 if value else 0, batch_id),
                )

    def _txn_category(self, txn_id: str) -> dict | None:
        with self._use_db_path():
            with get_db() as conn:
                row = conn.execute(
                    "SELECT category_id, category_overridden, category_source FROM txn WHERE id = ?",
                    (txn_id,),
                ).fetchone()
                return dict(row) if row else None

    # ---- import-time detection ------------------------------------------

    def test_import_flags_cross_account_match(self):
        # Account A exists with a prior transaction; a cross-batch row on Account B in the new
        # import matches A's row on (date, amount, normalized payee). Per-pair-distinct model:
        # the cross-account suspect check runs for all batch rows regardless of whether the
        # receiving account is brand new — no precondition gate.
        account_a = self._insert_account("Northgate")
        account_b = self._insert_account("Credit Card ...4103")
        batch = self._insert_batch()

        existing_id = self._insert_txn(
            account_id=account_a,
            date="2025-10-30",
            amount=-68.00,
            merchant_name="OUTDOOR GEAR CO",
        )
        new_id = self._insert_txn(
            account_id=account_b,
            date="2025-10-30",
            amount=-68.00,
            merchant_name="Outdoor Gear Co",  # case-insensitive match
            batch_id=batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, batch)

        self.assertEqual(marked, 1)
        link = self._suspect_link(new_id)
        self.assertEqual(link["suspect_duplicate_of"], existing_id)
        self.assertEqual(link["suspect_duplicate_reason"], "cross_account")

        # The original (existing) row stays unflagged — only the new arrival gets the badge.
        existing_link = self._suspect_link(existing_id)
        self.assertIsNone(existing_link["suspect_duplicate_of"])

    def test_import_flags_cross_account_match_even_when_receiving_account_has_prior_history(self):
        # The brand-new-account gate was removed in the per-pair-distinct model. The check now
        # runs unconditionally; the receiving account having prior history is no longer a
        # reason to skip cross-account suspect detection. The `account_pair_distinct` table is
        # what keeps the output non-noisy after the user has reviewed pairs.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        prior_batch = self._insert_batch(filename="prior.csv")
        new_batch = self._insert_batch(filename="new.csv")

        existing_match_id = self._insert_txn(
            account_id=account_b,
            date="2025-10-30",
            amount=-68.00,
            merchant_name="MERCHANT",
        )
        # Earlier import already populated account A — receiving account is NOT brand new.
        self._insert_txn(
            account_id=account_a,
            date="2024-01-01",
            amount=-12.00,
            merchant_name="OTHER",
            batch_id=prior_batch,
        )
        # New import adds another row on account A that matches B's existing row.
        new_id = self._insert_txn(
            account_id=account_a,
            date="2025-10-30",
            amount=-68.00,
            merchant_name="MERCHANT",
            batch_id=new_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, new_batch)

        self.assertEqual(marked, 1, "Should flag regardless of receiving-account history")
        self.assertEqual(self._suspect_link(new_id)["suspect_duplicate_of"], existing_match_id)
        self.assertEqual(self._suspect_link(new_id)["suspect_duplicate_reason"], "cross_account")

    def test_import_skips_when_existing_match_is_trashed(self):
        # A trashed row shouldn't anchor a new suspect — once you've decided it's gone, the
        # incoming row is the only live copy.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()

        self._insert_txn(
            account_id=account_a,
            date="2025-10-30",
            amount=-68.00,
            merchant_name="MERCHANT",
            trashed_at="2026-05-01T00:00:00Z",
        )
        new_id = self._insert_txn(
            account_id=account_b,
            date="2025-10-30",
            amount=-68.00,
            merchant_name="MERCHANT",
            batch_id=batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, batch)

        self.assertEqual(marked, 0)
        self.assertIsNone(self._suspect_link(new_id)["suspect_duplicate_of"])

    def test_import_does_not_flag_same_account_duplicate(self):
        # Exact same account + date + amount + payee is the *normal* duplicate the import-level
        # dedup catches. The soft check only cares about different accounts.
        account_a = self._insert_account("Account A")
        batch = self._insert_batch()
        self._insert_txn(
            account_id=account_a,
            date="2025-10-30",
            amount=-68.00,
            merchant_name="MERCHANT",
        )
        new_id = self._insert_txn(
            account_id=account_a,
            date="2025-10-30",
            amount=-68.00,
            merchant_name="MERCHANT",
            batch_id=batch,
        )

        # Same-account match is the responsibility of the hard-reject path (the
        # `import_batch_duplicate` table); the soft check requires `t2.account_id != t1.account_id`
        # so it must never flag a same-account match even though the cross-account check now runs
        # unconditionally for every batch row.
        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, batch)

        self.assertEqual(marked, 0)
        self.assertIsNone(self._suspect_link(new_id)["suspect_duplicate_of"])

    def test_import_does_not_re_flag_existing_suspect(self):
        # An already-flagged row shouldn't get re-flagged when the import sweep runs again
        # (which it does for the "force import these duplicates" pathway).
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        existing = self._insert_txn(
            account_id=account_a, date="2025-10-30", amount=-10.00, merchant_name="X"
        )
        new_id = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-10.00, merchant_name="X", batch_id=batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                first_pass = mark_import_suspects(conn, batch)
                second_pass = mark_import_suspects(conn, batch)

        self.assertEqual(first_pass, 1)
        self.assertEqual(second_pass, 0)
        self.assertEqual(self._suspect_link(new_id)["suspect_duplicate_of"], existing)

    def test_import_does_not_flag_same_batch_different_account(self):
        # Within a single import file, the account column is trusted: two rows on different
        # accounts on the same date for the same amount and payee are distinct transactions
        # (the canonical case being a single real-world purchase that was split across two
        # cards). Even when one of the receiving accounts is brand new, the same-batch sibling
        # row must not be the anchor for a suspect flag — there is no pre-existing match.
        account_existing = self._insert_account("Riverstone")
        account_new = self._insert_account("Checking")
        prior_batch = self._insert_batch(filename="prior.csv")
        new_batch = self._insert_batch(filename="new.csv")

        # Prior history on the existing account so it is well-established before the new
        # batch arrives. The per-pair-distinct model no longer gates on "brand-new" status,
        # but keeping the prior row makes the scenario realistic and matches the design
        # intent: two cards in one statement file are trusted as distinct.
        self._insert_txn(
            account_id=account_existing,
            date="2024-01-01",
            amount=-12.00,
            merchant_name="OTHER",
            batch_id=prior_batch,
        )

        existing_side = self._insert_txn(
            account_id=account_existing,
            date="2026-03-16",
            amount=-19.87,
            merchant_name="Amazon",
            batch_id=new_batch,
        )
        new_side = self._insert_txn(
            account_id=account_new,
            date="2026-03-16",
            amount=-19.87,
            merchant_name="Amazon",
            batch_id=new_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, new_batch)

        self.assertEqual(marked, 0)
        self.assertIsNone(self._suspect_link(existing_side)["suspect_duplicate_of"])
        self.assertIsNone(self._suspect_link(new_side)["suspect_duplicate_of"])

    def test_import_flags_match_from_prior_batch(self):
        # Cross-batch flagging works regardless of whether the anchor row was inserted manually
        # (import_batch_id IS NULL) or came from a previous batch (import_batch_id != current).
        # The existing flags_match_when_receiving_account_is_new test covers the manual-anchor
        # path; this one closes the gap on the prior-batch path so future SQL changes can't
        # silently regress one without the other.
        account_a = self._insert_account("Prior-side account")
        account_b = self._insert_account("New-side account")
        prior_batch = self._insert_batch(filename="prior.csv")
        new_batch = self._insert_batch(filename="new.csv")

        existing_id = self._insert_txn(
            account_id=account_a,
            date="2025-10-30",
            amount=-68.00,
            merchant_name="OUTDOOR GEAR CO",
            batch_id=prior_batch,
        )
        new_id = self._insert_txn(
            account_id=account_b,
            date="2025-10-30",
            amount=-68.00,
            merchant_name="Outdoor Gear Co",
            batch_id=new_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, new_batch)

        self.assertEqual(marked, 1)
        link = self._suspect_link(new_id)
        self.assertEqual(link["suspect_duplicate_of"], existing_id)
        self.assertEqual(link["suspect_duplicate_reason"], "cross_account")

    def test_import_flags_cross_account_match_via_original_statement_evidence(self):
        # The motivating regression: a data-connection row carries the raw bank descriptor in raw_name,
        # while a CSV importer replaced raw_name with a cleaned merchant column and kept the true
        # statement only in an "Original Statement" evidence field. The OLD matcher keyed on
        # merchant_name and compared a cleaned name against a raw statement — a miss. The
        # union-of-source-texts matcher compares the CSV's evidence statement against the connection's
        # raw_name, finds them byte-identical, and flags an EXACT cross_account match.
        #
        # The two cleaned names share nothing, so the evidence field is the ONLY thing that can bridge
        # this pair — see the companion test below, which removes it and expects no flag at all.
        csv_account = self._insert_account("Card (file)")
        sync_account = self._insert_account("Card (connection)")
        csv_batch = self._insert_batch(filename="export.csv")
        sync_batch = self._insert_batch(filename="Card · Initial import")

        existing_id = self._insert_txn(
            account_id=csv_account, date="2026-07-03", amount=-7.75,
            merchant_name="Creamery Downtown", raw_name="Creamery Downtown",
            batch_id=csv_batch,
            import_evidence_json=json.dumps({
                "description": {"header": "Merchant", "value": "Creamery Downtown"},
                "extra_text_fields": [
                    {"header": "Original Statement", "value": "COUNTRY CREAMERY 4471 BOSTON"},
                ],
            }),
        )
        # The synced row: two days later (posted vs. transaction date), raw provider text, no evidence.
        new_id = self._insert_txn(
            account_id=sync_account, date="2026-07-05", amount=-7.75,
            merchant_name="Country Creamery 4471 Boston", raw_name="COUNTRY CREAMERY 4471 BOSTON",
            batch_id=sync_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, sync_batch)

        self.assertEqual(marked, 1)
        link = self._suspect_link(new_id)
        self.assertEqual(link["suspect_duplicate_of"], existing_id)
        # Byte-identical raw descriptor → the high-confidence EXACT tier, not fuzzy.
        self.assertEqual(link["suspect_duplicate_reason"], "cross_account")

    def test_without_the_original_statement_the_same_pair_does_not_match(self):
        # Keeps the test above honest. Same two rows with the evidence field removed: the cleaned
        # merchant names alone are not a match at any tier, so the flag really did come from the captured
        # statement rather than from the names happening to resemble each other.
        csv_account = self._insert_account("Card (file)")
        sync_account = self._insert_account("Card (connection)")
        csv_batch = self._insert_batch(filename="export.csv")
        sync_batch = self._insert_batch(filename="Card · Initial import")

        self._insert_txn(
            account_id=csv_account, date="2026-07-03", amount=-7.75,
            merchant_name="Creamery Downtown", raw_name="Creamery Downtown", batch_id=csv_batch,
        )
        new_id = self._insert_txn(
            account_id=sync_account, date="2026-07-05", amount=-7.75,
            merchant_name="Country Creamery 4471 Boston", raw_name="COUNTRY CREAMERY 4471 BOSTON",
            batch_id=sync_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, sync_batch)

        self.assertEqual(marked, 0)
        self.assertIsNone(self._suspect_link(new_id)["suspect_duplicate_of"])

    def test_import_flags_fuzzy_cross_account_match_as_review_only(self):
        # Same amount + within the date window, but the source texts disagree MID-STRING and neither side
        # captured the other's exact spelling (no evidence to bridge them). That is the FUZZY tier:
        # flagged for review under a distinct reason, never treated as a certain match.
        #
        # The disagreement is deliberately mid-string rather than at the tail. A tail-only difference is
        # a truncation, which the matcher reads as the same descriptor cut short (exact tier) — using one
        # here would leave the review-only tier with no fixture at all.
        csv_account = self._insert_account("CSV account")
        sync_account = self._insert_account("Connection account")
        csv_batch = self._insert_batch(filename="export.csv")
        sync_batch = self._insert_batch(filename="Card · August 2026")

        existing_id = self._insert_txn(
            account_id=csv_account, date="2026-07-03", amount=-7.75,
            merchant_name="Country Creamery & Coffee", raw_name="Country Creamery & Coffee",
            batch_id=csv_batch,
        )
        new_id = self._insert_txn(
            account_id=sync_account, date="2026-07-05", amount=-7.75,
            merchant_name="Country Cremery & Coffee", raw_name="COUNTRY CREMERY & COFFEE",
            batch_id=sync_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, sync_batch)

        self.assertEqual(marked, 1)
        link = self._suspect_link(new_id)
        self.assertEqual(link["suspect_duplicate_of"], existing_id)
        self.assertEqual(link["suspect_duplicate_reason"], "cross_account_fuzzy")

    # ---- the two ways one charge arrives spelled two ways ----------------

    def test_a_processor_tag_on_one_side_only_still_matches_exactly(self):
        # A payment processor stamps its tag on the descriptor it forwards, and whether a source passes
        # that tag through is a property of the source, not of the charge. One side carrying it is the
        # single most common reason two records of the same charge are not byte-identical — so the tag is
        # normalized away and the pair reaches the EXACT tier, not review.
        csv_account = self._insert_account("Card (file)")
        sync_account = self._insert_account("Card (connection)")
        csv_batch = self._insert_batch(filename="export.csv")
        sync_batch = self._insert_batch(filename="Card · August 2026")

        existing_id = self._insert_txn(
            account_id=csv_account, date="2026-06-29", amount=-9.00,
            merchant_name="Riverside Creamery", raw_name="Riverside Creamery", batch_id=csv_batch,
            import_evidence_json=json.dumps({
                "extra_text_fields": [
                    {"header": "Original Statement", "value": "SQ *RIVERSIDE CREAMERY ARSENAL"},
                ],
            }),
        )
        new_id = self._insert_txn(
            account_id=sync_account, date="2026-06-30", amount=-9.00,
            merchant_name="Riverside Creamery Arsenal", raw_name="RIVERSIDE CREAMERY ARSENAL",
            batch_id=sync_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, sync_batch), 1)

        link = self._suspect_link(new_id)
        self.assertEqual(link["suspect_duplicate_of"], existing_id)
        self.assertEqual(link["suspect_duplicate_reason"], "cross_account")

    def test_a_tagged_descriptor_is_offered_both_with_and_without_its_tag(self):
        # Sources disagree about the tag in two directions — dropped entirely, kept punctuated, or kept
        # bare — so both forms are offered and whichever the other side holds is the one that matches.
        # Stripping in place instead would match "SQ *X" to "X" while pulling "SQ *X" and "SQ X" apart.
        self.assertEqual(
            source_match_texts("SQ *Corner Store", "TST* CORNER STORE 0042", None),
            {"sq *corner store", "corner store", "tst* corner store 0042", "corner store 0042"},
        )
        # No variant when too little would survive: a two-letter residue identifies no merchant and
        # would collide with unrelated rows.
        self.assertEqual(source_match_texts("SQ *AB", None, None), {"sq *ab"})
        # An untagged descriptor is left exactly as it was — nothing here changes the ordinary case.
        self.assertEqual(source_match_texts("Corner Store", None, None), {"corner store"})

    def test_a_tagged_descriptor_still_matches_a_source_that_kept_the_tag_unpunctuated(self):
        # The direction an in-place strip breaks. One source writes the tag with its separator, another
        # writes the same tag as a plain word. Removing the tag from only the punctuated side leaves
        # "<merchant>" against "<tag> <merchant>", which resembles each other far less than the two
        # originals did — so a pair that used to be caught would stop matching at any tier.
        account_a = self._insert_account("Card A")
        account_b = self._insert_account("Card B")
        prior_batch = self._insert_batch(filename="prior.csv")
        new_batch = self._insert_batch(filename="new.csv")

        self._insert_txn(
            account_id=account_a, date="2026-06-20", amount=-31.00,
            merchant_name="SQ *Cafe Nation", raw_name="SQ *CAFE NATION", batch_id=prior_batch,
        )
        new_id = self._insert_txn(
            account_id=account_b, date="2026-06-21", amount=-31.00,
            merchant_name="SQ Cafe Nation", raw_name="SQ CAFE NATION", batch_id=new_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, new_batch), 1)

        self.assertIsNotNone(self._suspect_link(new_id)["suspect_duplicate_of"])

    def test_a_truncated_descriptor_matches_the_full_one(self):
        # The other spelling mechanism: one source clipped the descriptor. The cut lands mid-word, which
        # nothing but a length limit plausibly does, so the two texts do not actually disagree.
        csv_account = self._insert_account("Card (file)")
        sync_account = self._insert_account("Card (connection)")
        csv_batch = self._insert_batch(filename="export.csv")
        sync_batch = self._insert_batch(filename="Card · August 2026")

        existing_id = self._insert_txn(
            account_id=csv_account, date="2026-06-26", amount=-95.00,
            merchant_name="Riverside Parks & Recreation", raw_name="Riverside Parks & Recreation",
            batch_id=csv_batch,
        )
        new_id = self._insert_txn(
            account_id=sync_account, date="2026-06-28", amount=-95.00,
            merchant_name="Riverside Parks & Recrea", raw_name="RIVERSIDE PARKS & RECREA",
            batch_id=sync_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, sync_batch), 1)

        link = self._suspect_link(new_id)
        self.assertEqual(link["suspect_duplicate_of"], existing_id)
        self.assertEqual(link["suspect_duplicate_reason"], "cross_account")

    def test_a_short_descriptor_with_extra_words_is_not_a_truncation(self):
        # The boundary the truncation rule has to hold. "<place> parking" vs "<place> parking lex" agrees
        # to a word boundary and then continues with a whole extra word — which describes a second
        # location just as well as a clipped descriptor, and 14 characters is not enough agreement to
        # call it. A real pair from a live ledger; it must not reach the exact tier, where a merge would
        # auto-remove one of them.
        account_a = self._insert_account("Card A")
        account_b = self._insert_account("Card B")
        prior_batch = self._insert_batch(filename="prior.csv")
        new_batch = self._insert_batch(filename="new.csv")

        self._insert_txn(
            account_id=account_a, date="2026-06-26", amount=-4.00,
            merchant_name="Woburn Parking", raw_name="Woburn Parking", batch_id=prior_batch,
        )
        new_id = self._insert_txn(
            account_id=account_b, date="2026-06-27", amount=-4.00,
            merchant_name="Woburn Parking Lex", raw_name="Woburn Parking Lex", batch_id=new_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, new_batch)

        self.assertNotEqual(self._suspect_link(new_id)["suspect_duplicate_reason"], "cross_account")

    def test_a_word_boundary_cut_matches_once_enough_has_already_agreed(self):
        # The same word-boundary shape as above, but past the point where coincidence is a real
        # explanation: 22 characters agree before the tail. Both sides are themselves clipped forms of
        # one bank descriptor, which is exactly how a card payment reaches two sources.
        account_a = self._insert_account("Card A")
        account_b = self._insert_account("Card B")
        prior_batch = self._insert_batch(filename="prior.csv")
        new_batch = self._insert_batch(filename="new.csv")

        existing_id = self._insert_txn(
            account_id=account_a, date="2026-06-16", amount=16.98,
            merchant_name="Payment Thank You Bill Pa", raw_name="Payment Thank You Bill Pa",
            batch_id=prior_batch,
        )
        new_id = self._insert_txn(
            account_id=account_b, date="2026-06-16", amount=16.98,
            merchant_name="Payment Thank You Bill", raw_name="PAYMENT THANK YOU BILL", batch_id=new_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, new_batch), 1)

        link = self._suspect_link(new_id)
        self.assertEqual(link["suspect_duplicate_of"], existing_id)
        self.assertEqual(link["suspect_duplicate_reason"], "cross_account")

    def test_import_does_not_fuzzy_match_distinct_check_numbers(self):
        # Two genuinely different checks share amount + date + "Check #" and differ by a single digit
        # ("#1042" vs "#1043") — close enough to trip the fuzzy ratio. The check-number discriminator
        # must veto the pair so distinct checks are never flagged as duplicates.
        account_a = self._insert_account("Checking A")
        account_b = self._insert_account("Checking B")
        prior_batch = self._insert_batch(filename="prior.csv")
        new_batch = self._insert_batch(filename="new.csv")

        self._insert_txn(
            account_id=account_a, date="2026-07-03", amount=-50.00,
            merchant_name="Check #1042", batch_id=prior_batch,
        )
        new_id = self._insert_txn(
            account_id=account_b, date="2026-07-03", amount=-50.00,
            merchant_name="Check #1043", batch_id=new_batch,
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, new_batch)

        self.assertEqual(marked, 0)
        self.assertIsNone(self._suspect_link(new_id)["suspect_duplicate_of"])

    def test_import_does_not_flag_on_a_shared_categorical_evidence_value(self):
        # Regression: two synced rows on different accounts, unrelated merchants, same amount, one day
        # apart — a pair the SQL gate hands to the text gate on purpose, expecting the text to reject
        # it. Both carry the same `Posted date` because both providers publish one and the two
        # charges happen to have posted the same day. That value is stamped categorical, so it
        # must not reach the matcher: admitting it made the pair byte-identical on the date string and
        # flagged it at the EXACT tier ('cross_account'), which auto-confirms on merge.
        account_a = self._insert_account("Bank A")
        account_b = self._insert_account("Bank B")
        prior_batch = self._insert_batch(filename="prior-sync")
        new_batch = self._insert_batch(filename="new-sync")

        same_day_evidence = json.dumps({
            "account": {"header": "Account", "value": "SAVINGS"},
            "extra_text_fields": [
                {"header": "Posted date", "value": "2026-08-02", "role": "categorical"},
            ],
        })
        self._insert_txn(
            account_id=account_a, date="2026-08-03", amount=-10.00,
            merchant_name="Transit Fare", raw_name="TRANSIT FARE",
            batch_id=prior_batch, import_evidence_json=same_day_evidence,
        )
        new_id = self._insert_txn(
            account_id=account_b, date="2026-08-02", amount=-10.00,
            merchant_name="Corner Bait Shop", raw_name="CORNER BAIT SHOP",
            batch_id=new_batch, import_evidence_json=same_day_evidence,
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, new_batch)

        self.assertEqual(marked, 0)
        self.assertIsNone(self._suspect_link(new_id)["suspect_duplicate_of"])

    def test_import_still_flags_on_a_shared_descriptive_evidence_value(self):
        # The other half of the pair above: excluding categorical fields must not blunt the rule. The
        # same two accounts/dates/amount, but now the shared captured value is a Counterparty — free
        # text that names the charge — and the sweep must still flag it, even though neither row's
        # merchant_name or raw_name overlaps (the union-of-captured-texts behavior this rule exists for).
        account_a = self._insert_account("Bank A")
        account_b = self._insert_account("Bank B")
        prior_batch = self._insert_batch(filename="prior-sync")
        new_batch = self._insert_batch(filename="new-sync")

        def evidence(counterparty: str) -> str:
            return json.dumps({
                "extra_text_fields": [
                    {"header": "Counterparty", "value": counterparty},
                    {"header": "Posted date", "value": "2026-08-02", "role": "categorical"},
                ],
            })

        existing_id = self._insert_txn(
            account_id=account_a, date="2026-08-03", amount=-10.00,
            merchant_name="TRANSIT AUTHORITY 0031", raw_name="TRANSIT AUTHORITY 0031",
            batch_id=prior_batch, import_evidence_json=evidence("Metro Transit"),
        )
        new_id = self._insert_txn(
            account_id=account_b, date="2026-08-02", amount=-10.00,
            merchant_name="Metro Transit", raw_name="METRO TRANSIT MTICKET",
            batch_id=new_batch, import_evidence_json=evidence("Metro Transit"),
        )

        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, new_batch)

        self.assertEqual(marked, 1)
        link = self._suspect_link(new_id)
        self.assertEqual(link["suspect_duplicate_of"], existing_id)
        self.assertEqual(link["suspect_duplicate_reason"], "cross_account")

    def test_report_carries_captured_origin_for_both_sides_of_a_flag(self):
        # The report summarizes each side as date · merchant · amount, which is exactly the projection
        # that omits what the rules actually compared. Both sides therefore carry `origin` — the same
        # captured-field shape the ledger's hover renders — so "why did these match?" is answerable
        # from the report instead of by hunting each row down in the register.
        account_a = self._insert_account("Bank A")
        account_b = self._insert_account("Bank B")
        prior_batch = self._insert_batch(filename="prior.csv")
        new_batch = self._insert_batch(filename="new.csv")

        existing_id = self._insert_txn(
            account_id=account_a, date="2026-08-03", amount=-10.00,
            merchant_name="Metro Transit", raw_name="METRO TRANSIT 0031", batch_id=prior_batch,
            import_evidence_json=json.dumps({"account": {"header": "Account", "value": "CREDIT CARD"}}),
        )
        new_id = self._insert_txn(
            account_id=account_b, date="2026-08-02", amount=-10.00,
            merchant_name="Metro Transit", raw_name="METRO TRANSIT MTICKET", batch_id=new_batch,
            import_evidence_json=json.dumps({"account": {"header": "Account", "value": "SAVINGS"}}),
        )

        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, new_batch)
                entries = list_unified_batch_duplicates(conn, new_batch)

        entry = next(e for e in entries if e["incoming"].get("txn_id") == new_id)
        incoming_origin = entry["incoming"]["origin"]
        matched_origin = entry["matched"]["origin"]

        # The raw descriptors differ between the two sources — the detail the merchant column hides,
        # and the whole reason the hover is worth having.
        self.assertEqual(incoming_origin["raw_name"], "METRO TRANSIT MTICKET")
        self.assertEqual(matched_origin["raw_name"], "METRO TRANSIT 0031")
        self.assertEqual(matched_origin["id"], existing_id)
        # Provenance, so two rows from different sources are tellable apart on the card itself.
        self.assertEqual(incoming_origin["import_batch_filename"], "new.csv")
        self.assertEqual(matched_origin["import_batch_filename"], "prior.csv")
        self.assertIn("SAVINGS", incoming_origin["import_evidence_json"])

    def test_merge_does_not_auto_confirm_fuzzy_suspect(self):
        # A FUZZY cross-account soft-flag is review-only: merging the two accounts must NOT silently
        # trash it (that is reserved for the byte-identical exact tier). The flag survives the promote
        # sweep so the user still decides. Contrast test_attach_promotes_in_group_suspects_to_confirmed,
        # which promotes an exact 'cross_account' flag.
        parent = self._insert_account("Parent")
        child_existing = self._insert_account("Child Existing")
        child_new = self._insert_account("Child New")

        # Mid-string disagreement, so the texts are what the sweep would really tier as fuzzy — the
        # reason below is planted directly, and a fixture the sweep would tier differently would rot.
        existing_id = self._insert_txn(account_id=child_existing, date="2026-07-03", amount=-7.75, merchant_name="Country Creamery & Coffee")
        new_id = self._insert_txn(account_id=child_new, date="2026-07-05", amount=-7.75, merchant_name="Country Cremery & Coffee")

        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, child_existing))
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account_fuzzy' WHERE id = ?",
                    (existing_id, new_id),
                )
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, child_new))
                promoted = promote_in_group_suspects_to_confirmed(conn, [child_new, child_existing, parent])

        self.assertEqual(promoted, 0, "fuzzy suspects must not be auto-confirmed on merge")
        link = self._suspect_link(new_id)
        self.assertIsNone(link["trashed_at"])
        self.assertIsNone(link["rejection_reason"])
        # Still an active suspect awaiting the user's review.
        self.assertEqual(link["suspect_duplicate_of"], existing_id)
        self.assertEqual(link["suspect_duplicate_reason"], "cross_account_fuzzy")

    # ---- how a flag describes itself after a merge ----------------------

    def _pair_from_two_sources_on_one_card(self, *, exact_text: bool, merge: bool):
        """The live shape this behavior exists for: a data connection syncing into an account that was
        merged with the file-imported account already holding the same charges. The connection spells the
        payee slightly differently and posts a day later than the file did, so the pair lands in the
        near-miss tier unless `exact_text` asks for the byte-identical one.

        The near-miss spelling differs mid-string on purpose. These tests are about how a flag DESCRIBES
        itself after a merge, and a tail-only difference would be read as a truncation — exact tier, which
        the merge then auto-confirms — turning them into tests of tiering instead.

        Returns (batch the report is read for, the incoming row, the two account ids).
        """
        file_account = self._insert_account("Card statements")
        sync_account = self._insert_account("CARD")
        file_batch = self._insert_batch(filename="statements-export.csv")
        sync_batch = self._insert_batch(filename="Card · August 2026")

        payee = "Riverside Parks & Recreation"
        near_miss = "Riverside Parks & Recration"
        self._insert_txn(
            account_id=file_account, date="2026-06-26", amount=-95.00,
            merchant_name=payee, raw_name=payee, batch_id=file_batch,
        )
        new_id = self._insert_txn(
            account_id=sync_account,
            date="2026-06-26" if exact_text else "2026-06-28",
            amount=-95.00,
            merchant_name=payee if exact_text else near_miss,
            raw_name=payee if exact_text else near_miss.upper(),
            batch_id=sync_batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, sync_batch), 1)
        if merge:
            with self._use_db_path():
                attach_account(sync_account, AccountAttachRequest(parent_account_id=file_account))
        return sync_batch, new_id, (sync_account, file_account)

    def _report_entry(self, batch_id: str, txn_id: str) -> dict:
        with self._use_db_path():
            with get_db() as conn:
                entries = list_unified_batch_duplicates(conn, batch_id)
        return next(e for e in entries if e["incoming"].get("txn_id") == txn_id)

    def test_report_describes_a_merged_pairs_flag_as_a_duplicate_in_this_account(self):
        # The stored reason records the relationship that CREATED the flag, and the merge retired it:
        # the two rows now sit on one account, and the report prints the same account name on both
        # sides. Continuing to badge that "cross-account" states something the ledger no longer says.
        # The pair is still only a near-miss, so it stays in review — described accurately.
        batch, new_id, _ = self._pair_from_two_sources_on_one_card(exact_text=False, merge=True)
        entry = self._report_entry(batch, new_id)

        self.assertEqual(entry["kind"], "soft_flag")
        self.assertEqual(entry["rule_key"], "in_account_fuzzy")
        self.assertEqual(entry["rule_label"], "Possible duplicate in this account")
        self.assertIn("this account", entry["reason_text"])
        # Still awaiting the user; the merge changed how it reads, not whether it was decided.
        self.assertFalse(entry["resolved"])
        self.assertIsNone(self._suspect_link(new_id)["trashed_at"])

    def test_report_keeps_the_cross_account_description_for_two_separate_accounts(self):
        # The other half: a pair that really does straddle two accounts must keep saying so, or the
        # re-description would just be a blanket rename.
        batch, new_id, _ = self._pair_from_two_sources_on_one_card(exact_text=False, merge=False)
        entry = self._report_entry(batch, new_id)

        self.assertEqual(entry["rule_key"], "cross_account_fuzzy")
        self.assertEqual(entry["rule_label"], "Possible cross-account match")
        self.assertIn("a different account", entry["reason_text"])

    def test_detaching_the_accounts_restores_the_cross_account_description(self):
        # The property that makes deriving the description worth it over storing one: grouping moves in
        # both directions, and a detach has to put the pair back to reading as cross-account. Nothing is
        # written on either transition, so there is no stored state to migrate or to get out of step.
        batch, new_id, (sync_account, _) = self._pair_from_two_sources_on_one_card(exact_text=False, merge=True)
        self.assertEqual(self._report_entry(batch, new_id)["rule_key"], "in_account_fuzzy")

        with self._use_db_path():
            detach_account(sync_account)

        self.assertEqual(self._report_entry(batch, new_id)["rule_key"], "cross_account_fuzzy")

    def test_a_confirmed_in_group_duplicate_also_reads_as_in_account_and_stays_removed(self):
        # The exact tier is auto-confirmed by the merge, and it gets the same re-description — otherwise
        # one report would show two rows of the same account pair under contradictory account labels.
        # The resolution itself is untouched: the row stays trashed and confirmed.
        batch, new_id, _ = self._pair_from_two_sources_on_one_card(exact_text=True, merge=True)
        entry = self._report_entry(batch, new_id)

        self.assertEqual(entry["kind"], "hard_reject")
        self.assertEqual(entry["rule_key"], "in_account_confirmed")
        self.assertEqual(entry["rule_label"], "Duplicate in this account (confirmed)")
        link = self._suspect_link(new_id)
        self.assertIsNotNone(link["trashed_at"])
        self.assertEqual(link["rejection_reason"], "duplicate_confirmed")
        self.assertEqual(link["dedupe_resolved_by"], "auto_merge")

    def test_the_reports_filter_pill_follows_the_in_account_description(self):
        # The pill strip is a rollup of the same keys, so it must not keep offering a "cross-account"
        # filter for a set of rows none of which claims to be cross-account any more.
        batch, _, _ = self._pair_from_two_sources_on_one_card(exact_text=False, merge=True)
        with self._use_db_path():
            payload = get_batch_duplicates_unified(batch)

        keys = {rule["rule_key"] for rule in payload["rule_breakdown"]}
        self.assertIn("in_account_fuzzy", keys)
        self.assertNotIn("cross_account_fuzzy", keys)
        self.assertEqual(payload["soft_flag_count"], 1)

    # ---- account-merge-time behavior ------------------------------------

    # NOTE: in the per-pair-distinct model, merge-time soft-flag CREATION is intentionally
    # absent. Detection happens at import time only; merge's contribution is to (a) promote
    # pre-existing soft-flags between the now-grouped accounts to confirmed duplicates via
    # `promote_in_group_suspects_to_confirmed`, and (b) delete any `account_pair_distinct`
    # row between the merging accounts (the merge contradicts the "distinct" assertion).
    # Tests for those two behaviors live below.

    # ---- list / count / resolve -----------------------------------------

    def test_list_and_count_only_return_unresolved(self):
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        new_id = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X", batch_id=batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                pairs_before = list_suspects(conn)
                count_before = count_active_suspects(conn)
                resolve_suspect(conn, new_id, action="keep")
                pairs_after = list_suspects(conn)
                count_after = count_active_suspects(conn)

        self.assertEqual(count_before, 1)
        self.assertEqual(len(pairs_before), 1)
        self.assertEqual(pairs_before[0]["new_id"], new_id)
        self.assertEqual(count_after, 0)
        self.assertEqual(pairs_after, [])

    def test_resolve_keep_clears_flag_and_leaves_row(self):
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        new_id = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X", batch_id=batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                result = resolve_suspect(conn, new_id, action="keep")

        self.assertEqual(result["resolved"], True)
        self.assertEqual(result["action"], "keep")
        # The pair comes back so a caller can offer an Undo: after this returns, the row no longer
        # records what it was judged against. Canonically ordered, matching how it is stored.
        self.assertIn(new_id, result["pair"])
        self.assertEqual(result["pair"], sorted(result["pair"]))
        self.assertEqual(len(result["pair"]), 2)
        link = self._suspect_link(new_id)
        self.assertIsNone(link["suspect_duplicate_of"])
        self.assertIsNone(link["suspect_duplicate_reason"])
        self.assertIsNotNone(link["suspect_resolved_at"])
        # 'keep' must NOT trash the row.
        self.assertIsNone(link["trashed_at"])

    def test_resolve_reject_routes_to_confirmed_duplicate_pool(self):
        # 'reject' (and its back-compat alias 'trash') confirms the suspect as a real duplicate
        # and routes it into the rejected-duplicates pool — `trashed_at` is set so it leaves the
        # active ledger, and `rejection_reason='duplicate_confirmed'` distinguishes it from a
        # user-driven trash. The unified report uses that discriminator to surface confirmed
        # soft-flags alongside import-time hard-rejects.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        new_id = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X", batch_id=batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                result = resolve_suspect(conn, new_id, action="reject")

        self.assertEqual(result, {"resolved": True, "action": "reject"})
        link = self._suspect_link(new_id)
        self.assertIsNotNone(link["trashed_at"])
        self.assertIsNotNone(link["suspect_resolved_at"])
        self.assertEqual(link["rejection_reason"], "duplicate_confirmed")
        # The suspect_duplicate_of pointer is kept as an audit trail of which row was accepted
        # as the canonical copy.
        self.assertIsNotNone(link["suspect_duplicate_of"])

    def test_resolve_trash_is_alias_for_reject(self):
        # The 'trash' action name is preserved as a back-compat alias of 'reject' so the existing
        # API and the SuspectDuplicates page keep working without changes.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        new_id = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X", batch_id=batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                result = resolve_suspect(conn, new_id, action="trash")

        # Same outcome whether the caller said 'reject' or 'trash'.
        self.assertEqual(result["resolved"], True)
        link = self._suspect_link(new_id)
        self.assertEqual(link["rejection_reason"], "duplicate_confirmed")

    def test_resolve_invalid_action(self):
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        new_id = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X", batch_id=batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                result = resolve_suspect(conn, new_id, action="bogus")
        self.assertFalse(result["resolved"])
        self.assertEqual(result["reason"], "invalid_action")
        # Original flag is preserved.
        self.assertIsNotNone(self._suspect_link(new_id)["suspect_duplicate_of"])

    def test_resolve_rejects_non_suspect_row(self):
        account_a = self._insert_account("Account A")
        txn = self._insert_txn(
            account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X"
        )
        with self._use_db_path():
            with get_db() as conn:
                result = resolve_suspect(conn, txn, action="trash")
        self.assertEqual(result, {"resolved": False, "reason": "not_suspect"})

    def test_restore_rejected_duplicate_round_trip(self):
        # User reviews a soft-flag, decides it's a real duplicate (reject), then changes their
        # mind. restore_rejected_duplicate should put the row back in the active ledger and
        # clear the rejection flag.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        new_id = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X", batch_id=batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                resolve_suspect(conn, new_id, action="reject")
                restored = restore_rejected_duplicate(conn, new_id)

        self.assertEqual(restored, {"restored": True})
        link = self._suspect_link(new_id)
        self.assertIsNone(link["trashed_at"])
        self.assertIsNone(link["rejection_reason"])

    def test_replace_keeps_incoming_row_and_removes_existing(self):
        # 'replace' is the inverse survivor of 'reject': the incoming (new-file) row stays in the
        # ledger (it carries the account the user trusts) and the EXISTING matched row is removed
        # as a confirmed duplicate, its audit pointer flipped to the incoming row so its own
        # batch's report can still surface and Restore it. No account_pair_distinct is written.
        existing_acct = self._insert_account("Legacy Card")
        incoming_acct = self._insert_account("Cashback Card")
        existing_batch = self._insert_batch(filename="legacy_export.csv")
        incoming_batch = self._insert_batch(filename="card_statement.csv")
        existing_id = self._insert_txn(
            account_id=existing_acct, date="2023-10-30", amount=68.00, merchant_name="OUTDOOR CO", batch_id=existing_batch,
        )
        incoming_id = self._insert_txn(
            account_id=incoming_acct, date="2023-10-30", amount=68.00, merchant_name="Outdoor Co", batch_id=incoming_batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (existing_id, incoming_id),
                )
                result = resolve_suspect(conn, incoming_id, action="replace")
        self.assertEqual(result, {"resolved": True, "action": "replace"})
        # Incoming survives with its suspect flag cleared.
        inc = self._suspect_link(incoming_id)
        self.assertIsNone(inc["trashed_at"])
        self.assertIsNone(inc["suspect_duplicate_of"])
        self.assertIsNone(inc["rejection_reason"])
        # Existing removed as a confirmed duplicate, pointing at the incoming row that replaced it.
        ex = self._suspect_link(existing_id)
        self.assertIsNotNone(ex["trashed_at"])
        self.assertEqual(ex["rejection_reason"], "duplicate_confirmed")
        self.assertEqual(ex["dedupe_resolved_by"], "user")
        self.assertEqual(ex["suspect_duplicate_of"], incoming_id)
        # No "accounts are distinct" assertion is recorded (replace means "same transaction").
        with self._use_db_path():
            with get_db() as conn:
                pairs = conn.execute("SELECT COUNT(*) AS n FROM account_pair_distinct").fetchone()
        self.assertEqual(pairs["n"], 0)
        # Its own file's report names what removed it, and counts it as removed later — not among the rows
        # that file rejected at import, where it used to disappear under an unlabelled raw rule key.
        entry = self._report_entry(existing_batch, existing_id)
        self.assertEqual((entry["rule_key"], entry["rule_label"]), ("replaced_confirmed", "Replaced by another copy"))
        self.assertTrue(entry["removed"])
        with self._use_db_path():
            report = get_batch_duplicates_unified(existing_batch)
        self.assertEqual((report["removed_count"], report["hard_reject_count"]), (1, 0))

    def test_a_removal_without_a_stored_reason_is_named_for_what_removed_it(self):
        # Replace wrote no reason before it began writing 'replaced', and an Amazon reconciliation merge
        # writes none, so the reason alone cannot tell the two apart — the resolver can. Both used to fall to
        # the catch-all and show its raw key.
        batch = self._insert_batch(filename="harborline_june.csv")
        account = self._insert_account("Harborline Card")
        kept = self._insert_txn(account_id=account, date="2026-06-02", amount=9.5, merchant_name="Corner Cafe")
        replaced = self._insert_txn(account_id=account, date="2026-06-02", amount=9.5, merchant_name="CORNER CAFE", batch_id=batch)
        merged = self._insert_txn(account_id=account, date="2026-06-03", amount=41.0, merchant_name="AMZN Mktp", batch_id=batch)
        self._confirm_as_duplicate(replaced, kept, "user")
        self._confirm_as_duplicate(merged, kept, "amazon_merge")
        with self._use_db_path(), get_db() as conn:
            conn.execute("UPDATE txn SET suspect_duplicate_reason = NULL WHERE id IN (?, ?)", (replaced, merged))

        self.assertEqual(self._report_entry(batch, replaced)["rule_key"], "replaced_confirmed")
        merged_entry = self._report_entry(batch, merged)
        self.assertEqual(merged_entry["rule_key"], "amazon_merge_confirmed")
        self.assertIn("Merged into another copy", merged_entry["reason_text"])

    def test_every_rule_the_report_can_show_has_a_label(self):
        # `rule_label_for` falls back to the raw key so a missing label renders rather than crashes — which is
        # exactly how `other_soft_confirmed` reached the screen unnoticed. Enumerated from the same tables the
        # report reads, so a new classifier, account re-description or removal occasion fails here first.
        from backend.services import duplicate_detection as dd

        import_rejects = {key for _, key, _ in dd._RULE_REASON_CLASSIFIERS} | {"other_hard"}
        flags = {key for key, _ in dd._SOFT_FLAG_CLASSIFIERS.values()} | {"other_soft"}
        flags |= {dd._IN_ACCOUNT_RULE_KEYS.get(key, key) for key in flags}
        removals = flags | set(dd._REMOVED_WITHOUT_REASON_RULE_KEYS.values())
        emittable = import_rejects | flags | {f"{key}_confirmed" for key in removals}

        unlabelled = sorted(key for key in emittable if dd.rule_label_for(key)[0] == key)
        self.assertEqual(unlabelled, [], "rules the report would show as a raw key")

    def test_replace_category_follows_use_imported_categories_flag(self):
        # The surviving (incoming) row keeps its OWN category only when the incoming file is the
        # sole file flagged to use imported categories; otherwise it adopts the existing row's
        # category (existing-only, and the both/neither tie) as a manual override. A NULL existing
        # category is never copied — we don't downgrade a categorized row to uncategorized.
        existing_cat = self._insert_category("Recreation")
        incoming_cat = self._insert_category("Shopping")

        def run(*, incoming_uses, existing_uses, existing_cat_id=existing_cat):
            ea = self._insert_account(f"ex-{uuid.uuid4()}")
            ia = self._insert_account(f"in-{uuid.uuid4()}")
            eb = self._insert_batch()
            ib = self._insert_batch()
            self._set_batch_uses_categories(eb, existing_uses)
            self._set_batch_uses_categories(ib, incoming_uses)
            eid = self._insert_txn(account_id=ea, date="2023-10-30", amount=68.0, merchant_name="X", batch_id=eb)
            iid = self._insert_txn(account_id=ia, date="2023-10-30", amount=68.0, merchant_name="X", batch_id=ib)
            self._set_txn_category(eid, existing_cat_id)
            self._set_txn_category(iid, incoming_cat)
            with self._use_db_path():
                with get_db() as conn:
                    conn.execute(
                        "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                        (eid, iid),
                    )
                    resolve_suspect(conn, iid, action="replace")
            return self._txn_category(iid)

        # Incoming is the sole categorization file → keep its own category, no override.
        c = run(incoming_uses=True, existing_uses=False)
        self.assertEqual(c["category_id"], incoming_cat)

        # Existing is the sole categorization file → adopt its category as a manual override.
        c = run(incoming_uses=False, existing_uses=True)
        self.assertEqual(c["category_id"], existing_cat)
        self.assertEqual(c["category_overridden"], 1)
        self.assertEqual(c["category_source"], "manual")

        # Both checked → tie → existing wins.
        self.assertEqual(run(incoming_uses=True, existing_uses=True)["category_id"], existing_cat)
        # Neither checked → tie → existing wins.
        self.assertEqual(run(incoming_uses=False, existing_uses=False)["category_id"], existing_cat)
        # Adopt-existing case but existing has no category → never downgrade: keep incoming's.
        self.assertEqual(
            run(incoming_uses=False, existing_uses=True, existing_cat_id=None)["category_id"],
            incoming_cat,
        )

    def test_the_report_names_a_merged_account_by_its_own_name_and_gives_the_group(self):
        # A merged account's `display_name` is the group's, so naming a side by it would show the group
        # twice and hide which account to look in for the row.
        group = self._insert_account("Rewards Card")
        member = self._insert_account("CREDIT CARD")
        other = self._insert_account("Everyday Checking")
        existing = self._insert_txn(account_id=other, date="2025-10-30", amount=-68.00, merchant_name="X")
        flagged = self._insert_txn(account_id=member, date="2025-10-30", amount=-68.00, merchant_name="X")
        with self._use_db_path(), get_db() as conn:
            conn.execute("UPDATE account SET display_name = 'Rewards Card', parent_account_id = ? WHERE id = ?",
                         (group, member))
            conn.execute("INSERT INTO import_batch (id, filename, status) VALUES ('b-merged', 'f.csv', 'completed')")
            conn.execute(
                "UPDATE txn SET import_batch_id = 'b-merged', suspect_duplicate_of = ?, "
                "suspect_duplicate_reason = 'cross_account' WHERE id = ?", (existing, flagged))
            entry = list_unified_batch_duplicates(conn, "b-merged")[0]
        self.assertEqual((entry["incoming"]["account_name"], entry["incoming"]["account_merged_into"]),
                         ("CREDIT CARD", "Rewards Card"))
        self.assertEqual((entry["matched"]["account_name"], entry["matched"]["account_merged_into"]),
                         ("Everyday Checking", None))

    def test_attach_promotes_in_group_suspects_to_confirmed(self):
        # A soft-flag existed between two accounts before they were merged into a single linked
        # group. After the merge, the flag's "cross-account" premise is invalidated — the user
        # just declared the two accounts as the same physical account. The promote sweep should
        # auto-resolve the flag as a confirmed duplicate, matching what the unified report's
        # 'Reject' action would do.
        parent = self._insert_account("Parent")
        child_existing = self._insert_account("Child Existing")
        child_new = self._insert_account("Child New")

        existing_id = self._insert_txn(account_id=child_existing, date="2025-10-30", amount=-68.00, merchant_name="X")
        new_id = self._insert_txn(account_id=child_new, date="2025-10-30", amount=-68.00, merchant_name="X")

        with self._use_db_path():
            with get_db() as conn:
                # Pre-merge: child_existing already in the parent group, child_new independent.
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, child_existing))
                # Plant the soft-flag as mark_import_suspects would have done at import time.
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (existing_id, new_id),
                )
                # Now perform the merge: child_new joins the parent group.
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, child_new))
                promoted = promote_in_group_suspects_to_confirmed(conn, [child_new, child_existing, parent])

        self.assertEqual(promoted, 1)
        link = self._suspect_link(new_id)
        self.assertIsNotNone(link["trashed_at"])
        self.assertEqual(link["rejection_reason"], "duplicate_confirmed")
        self.assertIsNotNone(link["suspect_resolved_at"])
        # Audit pointer stays so the user can see what the flag matched and Restore if needed.
        self.assertEqual(link["suspect_duplicate_of"], existing_id)

    def test_attach_promotes_ignores_suspects_outside_the_group(self):
        # A soft-flag between two accounts that are NOT becoming part of the newly-merged group
        # should not be touched. The promote sweep is strictly scoped to flags whose endpoints
        # are now both in the same linked group as the freshly-attached accounts.
        parent = self._insert_account("Parent")
        child_in_group = self._insert_account("Child In Group")
        outside_a = self._insert_account("Outside A")
        outside_b = self._insert_account("Outside B")

        outside_existing = self._insert_txn(account_id=outside_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        outside_suspect = self._insert_txn(account_id=outside_b, date="2025-10-30", amount=-68.00, merchant_name="X")

        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, child_in_group))
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (outside_existing, outside_suspect),
                )
                # Promote sweep runs for the group containing parent + child_in_group; outside_a
                # and outside_b are not in that group.
                promoted = promote_in_group_suspects_to_confirmed(conn, [child_in_group, parent])

        self.assertEqual(promoted, 0)
        link = self._suspect_link(outside_suspect)
        self.assertIsNone(link["trashed_at"])
        self.assertIsNone(link["rejection_reason"])
        self.assertEqual(link["suspect_duplicate_of"], outside_existing)

    def test_restore_rejected_duplicate_refuses_non_rejected_rows(self):
        # A normal (non-rejected) txn or a user-trashed row should not be restorable via this
        # endpoint — it would lose semantics ("restore from what?").
        account_a = self._insert_account("Account A")
        normal_id = self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        with self._use_db_path():
            with get_db() as conn:
                result = restore_rejected_duplicate(conn, normal_id)
        self.assertEqual(result, {"restored": False, "reason": "not_rejected"})

    # ---- per-pair-distinct model: the account assertion + filtering ------
    # These tests pin the user-visible semantics of the per-pair-distinct dedupe model:
    #   1. resolve_suspect('keep') records nothing in `account_pair_distinct`.
    #   2. record_account_pair_distinct records the pair and clears every unresolved suspect
    #      between the two accounts.
    #   3. mark_import_suspects skips any pair already recorded in account_pair_distinct.
    #   4. forget_account_pair_distinct erases the assertion; the next import re-evaluates.
    #   5. clear_account_pair_distinct_for_merge erases entries between merging accounts.
    #   6. resolve_suspect('reject') does NOT record the pair (a rejection is row-scoped:
    #      "yes, that one IS a duplicate" tells us nothing about the accounts being distinct).

    def test_resolve_keep_asserts_nothing_about_the_accounts(self):
        # Keep is a decision about one transaction and says so. It used to also record the two ACCOUNTS
        # as permanently distinct and clear every other flag between them — a durable, invisible,
        # account-level decision made by a button on a transaction row, which is why selecting five rows
        # and clicking it resolved forty-two. The account question is now asked as an account question,
        # at mapping time and from the report's own prompt.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        new_id = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X", batch_id=batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                resolve_suspect(conn, new_id, action="keep")
                pairs = list_distinct_account_pairs(conn)
        self.assertEqual(pairs, [])
        self.assertIsNone(self._suspect_link(new_id)["suspect_duplicate_of"], "the row itself is resolved")

    def test_recording_a_distinct_pair_stores_it_canonically(self):
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        with self._use_db_path():
            with get_db() as conn:
                # Deliberately the higher id first: the table stores one row per pair whichever direction
                # it arrives from, so every reader can key on (low, high) without normalizing again.
                high_first, low_second = sorted([account_a, account_b], reverse=True)
                record_account_pair_distinct(conn, high_first, low_second)
                pairs = list_distinct_account_pairs(conn)
        self.assertEqual(len(pairs), 1)
        low, high = sorted([account_a, account_b])
        self.assertEqual(pairs[0]["account_id_low"], low)
        self.assertEqual(pairs[0]["account_id_high"], high)
        self.assertIsNotNone(pairs[0]["asserted_at"])

    def test_a_same_account_pair_is_refused_rather_than_recorded(self):
        # A (X, X) row would be matched by the sweep's own MIN/MAX filter for every future candidate on
        # that account, switching detection off there permanently.
        account_a = self._insert_account("Account A")
        with self._use_db_path():
            with get_db() as conn:
                result = record_account_pair_distinct(conn, account_a, account_a)
                pairs = list_distinct_account_pairs(conn)
        self.assertEqual(result, {"recorded": False, "resolved": 0})
        self.assertEqual(pairs, [])

    def test_recording_a_distinct_pair_clears_the_flags_it_just_made_meaningless(self):
        # The two halves are one operation. The assertion suppresses FUTURE detection between the pair,
        # so leaving the flags already raised would make the same evidence read as a problem before the
        # assertion and as nothing after it — with the user staring at rows that can never be flagged
        # again. This is the cascade that used to hide inside Keep, now attached to the decision that
        # actually implies it.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        for day, amount, payee in (("2025-10-01", -10.0, "P1"), ("2025-10-02", -20.0, "P2")):
            self._insert_txn(account_id=account_a, date=day, amount=amount, merchant_name=payee)
        suspects = [
            self._insert_txn(account_id=account_b, date=day, amount=amount, merchant_name=payee,
                             batch_id=batch)
            for day, amount, payee in (("2025-10-01", -10.0, "P1"), ("2025-10-02", -20.0, "P2"))
        ]
        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, batch), 2)
                result = record_account_pair_distinct(conn, account_a, account_b)
        self.assertEqual(result["resolved"], 2)
        for sid in suspects:
            link = self._suspect_link(sid)
            self.assertIsNone(link["suspect_duplicate_of"])
            self.assertIsNotNone(link["suspect_resolved_at"])
            self.assertIsNone(link["trashed_at"], "asserting distinctness never trashes a row")

    def test_the_report_names_the_account_pairs_its_flags_span(self):
        # A pile of flags between one pair is one question, not N. Naming the pairs is what lets the
        # report ask it — the decision that used to ride invisibly on Keep.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        for day, amount, payee in (("2025-10-01", -10.0, "P1"), ("2025-10-02", -20.0, "P2")):
            self._insert_txn(account_id=account_a, date=day, amount=amount, merchant_name=payee)
            self._insert_txn(account_id=account_b, date=day, amount=amount, merchant_name=payee,
                             batch_id=batch)
        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, batch), 2)
                pairs = unresolved_account_pairs(conn, batch)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["flag_count"], 2)
        self.assertEqual(
            {pairs[0]["incoming"]["id"], pairs[0]["matched"]["id"]}, {account_a, account_b})
        low, high = sorted([account_a, account_b])
        self.assertEqual((pairs[0]["account_id_low"], pairs[0]["account_id_high"]), (low, high))

    def test_a_resolved_pair_stops_being_asked_about(self):
        # Answering the question is what removes it. The prompt is driven by what is still unresolved, so
        # nothing has to remember that it was shown.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-01", amount=-10.0, merchant_name="P1")
        self._insert_txn(account_id=account_b, date="2025-10-01", amount=-10.0, merchant_name="P1",
                         batch_id=batch)
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                self.assertEqual(len(unresolved_account_pairs(conn, batch)), 1)
                record_account_pair_distinct(conn, account_a, account_b)
                self.assertEqual(unresolved_account_pairs(conn, batch), [])

    def test_a_pair_that_cannot_be_merged_says_so(self):
        # The prompt offers "same account — merge them" only where a merge is actually possible, and the
        # rule lives here rather than in the browser so this and the Accounts page cannot disagree about
        # whether it is offerable. Checking against savings is still paired (the two types are routinely
        # confused) but cannot merge until one is retyped.
        account_a = self._insert_account("Account A", account_type="depository")
        account_b = self._insert_account("Account B", account_type="savings")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-01", amount=-10.0, merchant_name="P1")
        self._insert_txn(account_id=account_b, date="2025-10-01", amount=-10.0, merchant_name="P1",
                         batch_id=batch)
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                pairs = unresolved_account_pairs(conn, batch)
        self.assertEqual(len(pairs), 1)
        self.assertFalse(pairs[0]["can_merge"])

    def test_accounts_whose_types_cannot_be_one_account_are_never_paired(self):
        # A same-amount match between a checking account and a card is a payment, not one charge recorded
        # twice. Both sweeps leave it alone.
        account_a = self._insert_account("Account A", account_type="depository")
        account_b = self._insert_account("Account B", account_type="credit")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-01", amount=-10.0, merchant_name="P1")
        self._insert_txn(account_id=account_b, date="2025-10-01", amount=-10.0, merchant_name="P1",
                         batch_id=batch)
        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, batch), 0)
                self.assertEqual(scan_scope_for_cross_account_duplicates(conn, [account_a, account_b]), 0)

    def test_a_flag_the_rules_no_longer_raise_is_retired(self):
        # A flag raised under older rules would otherwise stay in the report, since the rescan only adds.
        account_a = self._insert_account("Account A", account_type="depository")
        account_b = self._insert_account("Account B", account_type="credit")
        canonical = self._insert_txn(account_id=account_a, date="2025-10-01", amount=-10.0, merchant_name="P1")
        suspect = self._insert_txn(account_id=account_b, date="2025-10-01", amount=-10.0, merchant_name="P1",
                                   batch_id=self._insert_batch())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical, suspect),
                )
                self.assertEqual(retire_flags_no_longer_raised(conn), 1)
        link = self._suspect_link(suspect)
        self.assertIsNone(link["suspect_duplicate_of"])
        self.assertIsNotNone(link["suspect_resolved_at"])
        self.assertIsNone(link["trashed_at"])

    def test_an_existing_row_is_matched_by_at_most_one_new_row(self):
        # One existing charge cannot be the copy of two new ones. The closer date takes it.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        existing = self._insert_txn(account_id=account_a, date="2025-10-04", amount=-6.75, merchant_name="Scoops")
        near = self._insert_txn(account_id=account_b, date="2025-10-04", amount=-6.75, merchant_name="Scoops",
                                batch_id=batch)
        far = self._insert_txn(account_id=account_b, date="2025-10-01", amount=-6.75, merchant_name="Scoops",
                               batch_id=batch)
        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, batch), 1)
        self.assertEqual(self._suspect_link(near)["suspect_duplicate_of"], existing)
        self.assertIsNone(self._suspect_link(far)["suspect_duplicate_of"])

    def test_an_exact_flag_among_repeats_is_left_for_review(self):
        # A purchase repeated every few days is identical in amount and text, so only the date tells the
        # visits apart. A pair days apart among look-alikes is not confirmed automatically; a same-day
        # pair with no look-alike on its date still is.
        parent = self._insert_account("Card")
        child = self._insert_account("Card (second source)")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, child))
        batch = self._insert_batch()
        repeat_1 = self._insert_txn(account_id=parent, date="2025-10-02", amount=-6.75, merchant_name="Scoops")
        repeat_2 = self._insert_txn(account_id=parent, date="2025-10-06", amount=-6.75, merchant_name="Scoops")
        days_apart = self._insert_txn(account_id=child, date="2025-10-04", amount=-6.75, merchant_name="Scoops",
                                      batch_id=batch)
        same_day = self._insert_txn(account_id=child, date="2025-10-06", amount=-6.75, merchant_name="Scoops",
                                    batch_id=batch)
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (repeat_1, days_apart),
                )
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (repeat_2, same_day),
                )
                promote_in_group_suspects_to_confirmed(conn, [parent, child])
        self.assertIsNone(self._suspect_link(days_apart)["trashed_at"])
        self.assertIsNone(self._suspect_link(days_apart)["suspect_resolved_at"])
        self.assertIsNotNone(self._suspect_link(same_day)["trashed_at"])

    def test_a_flag_whose_target_is_in_the_trash_is_not_confirmed(self):
        # The target left the ledger after the flag was raised. Confirming the flag would trash the
        # charge's only live copy in favour of one that is already gone.
        parent = self._insert_account("Card")
        child = self._insert_account("Card (second source)")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, child))
        target = self._insert_txn(account_id=parent, date="2025-10-02", amount=-12.0, merchant_name="Lakeside Inn",
                                  trashed_at="2025-11-01T00:00:00Z")
        suspect = self._insert_txn(account_id=child, date="2025-10-02", amount=-12.0, merchant_name="Lakeside Inn",
                                   batch_id=self._insert_batch())
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (target, suspect),
                )
                promote_in_group_suspects_to_confirmed(conn, [parent, child])
        self.assertIsNone(self._suspect_link(suspect)["trashed_at"])

    def test_accounts_already_grouped_are_not_asked_about(self):
        # Merged accounts have answered "same account?"; their remaining flags are row-level review only.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-01", amount=-10.0, merchant_name="P1")
        self._insert_txn(account_id=account_b, date="2025-10-01", amount=-10.0, merchant_name="P1",
                         batch_id=batch)
        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (account_a, account_b))
                self.assertEqual(mark_import_suspects(conn, batch), 1)
                self.assertEqual(unresolved_account_pairs(conn, batch), [])

    def test_resolve_keep_touches_only_the_row_it_was_given(self):
        # Keep used to cascade over the whole account pair, which made the bulk selection beside it a
        # fiction: selecting one row of three resolved all three. Bulk now means bulk — N selected rows
        # are N requests — and the account-wide decision has its own question.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        canonical_ids = [
            self._insert_txn(account_id=account_a, date=day, amount=amount, merchant_name=payee)
            for day, amount, payee in (("2025-10-01", -10.00, "P1"), ("2025-10-02", -20.00, "P2"),
                                       ("2025-10-03", -30.00, "P3"))
        ]
        suspect_1, suspect_2, suspect_3 = [
            self._insert_txn(account_id=account_b, date=day, amount=amount, merchant_name=payee,
                             batch_id=batch)
            for day, amount, payee in (("2025-10-01", -10.00, "P1"), ("2025-10-02", -20.00, "P2"),
                                       ("2025-10-03", -30.00, "P3"))
        ]

        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, batch), 3)
                resolve_suspect(conn, suspect_1, action="keep")

        resolved = self._suspect_link(suspect_1)
        self.assertIsNone(resolved["suspect_duplicate_of"])
        self.assertIsNone(resolved["suspect_duplicate_reason"])
        self.assertIsNotNone(resolved["suspect_resolved_at"])
        self.assertIsNone(resolved["trashed_at"], "keep never trashes a row")
        for sid in (suspect_2, suspect_3):
            self.assertIsNotNone(self._suspect_link(sid)["suspect_duplicate_of"],
                                 f"suspect {sid} was not the row Keep was given and must still stand")
        # Canonical rows are never touched.
        for cid in canonical_ids:
            link = self._suspect_link(cid)
            self.assertIsNone(link["suspect_duplicate_of"])
            self.assertIsNone(link["trashed_at"])

    def test_keeping_a_row_something_else_already_resolved_succeeds(self):
        # Rows still get resolved out from under a per-row action: asserting the accounts distinct clears
        # every flag between them, and a bulk keep issued against the same rows arrives after it. If that
        # reads as an error, a bulk of N rows reports failure having done all N rows' work, and the
        # caller abandons the reload that would have shown it. The requested end state holds; say so.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-01", amount=-10.00, merchant_name="P1")
        suspect = self._insert_txn(account_id=account_b, date="2025-10-01", amount=-10.00,
                                   merchant_name="P1", batch_id=batch)

        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(mark_import_suspects(conn, batch), 1)
                record_account_pair_distinct(conn, account_a, account_b)
                # The row was cleared by the assertion, not by a call naming it.
                result = resolve_suspect(conn, suspect, action="keep")
        self.assertTrue(result["resolved"])
        self.assertTrue(result["already_resolved"])
        # And the row is left exactly as the assertion left it — a redundant call changes nothing.
        link = self._suspect_link(suspect)
        self.assertIsNone(link["suspect_duplicate_of"])
        self.assertIsNone(link["trashed_at"])

    def test_a_row_that_was_never_flagged_is_still_an_error(self):
        # The counterpart that gives the case above its force: "already resolved" is forgiven because
        # `suspect_resolved_at` proves the row WAS a suspect and has been dealt with. A row carrying
        # neither field was never flagged, and naming an action on it is a genuine mistake — forgiving
        # that too would turn every wrong-id call into a silent success.
        account_a = self._insert_account("Account A")
        txn = self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        with self._use_db_path():
            with get_db() as conn:
                result = resolve_suspect(conn, txn, action="keep")
        self.assertEqual(result, {"resolved": False, "reason": "not_suspect"})

    def test_resolve_keep_cascade_is_scoped_to_the_specific_pair(self):
        # Cascade should ONLY touch suspects whose endpoints match the (A, B) pair being kept,
        # not suspects involving other accounts (even when those other suspects share the
        # same date/amount/payee or one of the same endpoints).
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        account_c = self._insert_account("Account C")
        batch = self._insert_batch()

        _canonical_ab = self._insert_txn(account_id=account_a, date="2025-10-01", amount=-10.00, merchant_name="X")
        suspect_ab   = self._insert_txn(account_id=account_b, date="2025-10-01", amount=-10.00, merchant_name="X", batch_id=batch)
        # An unrelated suspect involving account C, sharing endpoint A but NOT the (A, B) pair.
        canonical_ac = self._insert_txn(account_id=account_a, date="2025-10-02", amount=-20.00, merchant_name="Y")
        suspect_ac   = self._insert_txn(account_id=account_c, date="2025-10-02", amount=-20.00, merchant_name="Y", batch_id=batch)

        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                resolve_suspect(conn, suspect_ab, action="keep")

        # (A, B) suspect is cleared.
        self.assertIsNone(self._suspect_link(suspect_ab)["suspect_duplicate_of"])
        # (A, C) suspect is UNTOUCHED — different pair, different assertion required.
        ac_link = self._suspect_link(suspect_ac)
        self.assertEqual(ac_link["suspect_duplicate_of"], canonical_ac)
        self.assertEqual(ac_link["suspect_duplicate_reason"], "cross_account")

    def test_mark_import_suspects_skips_pair_already_in_distinct_table(self):
        # Once the user asserts (A, B) distinct, the cross-account check must not surface
        # new candidates between A and B on subsequent imports — even when the (date, amount,
        # payee) match is genuine. That's what makes the broad Keep sustainable.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        first_batch = self._insert_batch(filename="first.csv")
        # Plant the distinct assertion before the import sweep runs.
        with self._use_db_path():
            with get_db() as conn:
                low, high = sorted([account_a, account_b])
                conn.execute(
                    """
                    INSERT INTO account_pair_distinct
                      (account_id_low, account_id_high, asserted_at)
                    VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                    """,
                    (low, high),
                )
        # Existing row on A, new import row on B that would have matched.
        self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        new_id = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X", batch_id=first_batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, first_batch)

        self.assertEqual(marked, 0, "Pair was declared distinct — no flag should be raised")
        self.assertIsNone(self._suspect_link(new_id)["suspect_duplicate_of"])

    def test_forget_account_pair_distinct_re_enables_detection(self):
        # The management UI lets the user undo a prior "these accounts are distinct" assertion.
        # After forgetting, the next import touching the pair must re-surface fresh suspects.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        first_batch = self._insert_batch(filename="first.csv")
        second_batch = self._insert_batch(filename="second.csv")
        self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        suspect = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X", batch_id=first_batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, first_batch)
                record_account_pair_distinct(conn, account_a, account_b)
                self.assertIsNone(self._suspect_link(suspect)["suspect_duplicate_of"])
                self.assertEqual(len(list_distinct_account_pairs(conn)), 1)

                # User forgets the assertion.
                result = forget_account_pair_distinct(conn, account_a, account_b)
                self.assertEqual(result, {"deleted": 1})
                self.assertEqual(list_distinct_account_pairs(conn), [])

        # A new import arrives — fresh match between A and B should surface again.
        canonical_new = self._insert_txn(account_id=account_a, date="2025-11-15", amount=-99.00, merchant_name="Y")
        suspect_new = self._insert_txn(
            account_id=account_b, date="2025-11-15", amount=-99.00, merchant_name="Y", batch_id=second_batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, second_batch)

        self.assertEqual(marked, 1)
        self.assertEqual(self._suspect_link(suspect_new)["suspect_duplicate_of"], canonical_new)

    def test_forget_account_pair_distinct_is_order_independent(self):
        # The pair is stored canonically (low_id, high_id); forget should accept the ids in
        # either order so callers don't need to know the canonical orientation.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        with self._use_db_path():
            with get_db() as conn:
                low, high = sorted([account_a, account_b])
                conn.execute(
                    """
                    INSERT INTO account_pair_distinct
                      (account_id_low, account_id_high, asserted_at)
                    VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                    """,
                    (low, high),
                )
                # Call with the IDs in the OPPOSITE order from how they're stored.
                result = forget_account_pair_distinct(conn, high, low)
                self.assertEqual(result, {"deleted": 1})
                self.assertEqual(list_distinct_account_pairs(conn), [])

    def test_forget_account_pair_distinct_noop_when_no_assertion_exists(self):
        # Forgetting a pair that was never asserted is a no-op (deleted == 0). Endpoint exists
        # mostly so the UI can safely call it without first checking; it shouldn't raise.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        with self._use_db_path():
            with get_db() as conn:
                result = forget_account_pair_distinct(conn, account_a, account_b)
        self.assertEqual(result, {"deleted": 0})

    def test_clear_account_pair_distinct_for_merge_removes_pair_assertions(self):
        # When the user merges A and B, they are asserting the accounts are the SAME physical
        # account — the opposite of the "distinct" assertion. Any prior account_pair_distinct
        # row between them must be removed so the new declaration is the truth of record.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        account_c = self._insert_account("Account C")
        with self._use_db_path():
            with get_db() as conn:
                # Plant two assertions: (A, B) and (A, C).
                for a, b in [(account_a, account_b), (account_a, account_c)]:
                    low, high = sorted([a, b])
                    conn.execute(
                        """
                        INSERT INTO account_pair_distinct
                          (account_id_low, account_id_high, asserted_at)
                        VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                        """,
                        (low, high),
                    )
                # Merge only A and B — only that pair's assertion should be cleared.
                cleared = clear_account_pair_distinct_for_merge(conn, [account_a, account_b])
                remaining = list_distinct_account_pairs(conn)

        self.assertEqual(cleared, 1)
        self.assertEqual(len(remaining), 1)
        # The surviving row is (A, C) — still distinct (no merge declared for that pair).
        low_ac, high_ac = sorted([account_a, account_c])
        self.assertEqual(remaining[0]["account_id_low"], low_ac)
        self.assertEqual(remaining[0]["account_id_high"], high_ac)

    def test_clear_account_pair_distinct_for_merge_handles_n_way_groups(self):
        # When 3+ accounts are merged into a single group, every pairwise distinct assertion
        # among those accounts is contradicted by the merge. clear_…_for_merge must wipe them
        # all in one call (the IN-clause covers every pair from the group).
        a = self._insert_account("A")
        b = self._insert_account("B")
        c = self._insert_account("C")
        with self._use_db_path():
            with get_db() as conn:
                # Plant all three pairwise assertions.
                for pair in [(a, b), (a, c), (b, c)]:
                    low, high = sorted(pair)
                    conn.execute(
                        """
                        INSERT INTO account_pair_distinct
                          (account_id_low, account_id_high, asserted_at)
                        VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                        """,
                        (low, high),
                    )
                cleared = clear_account_pair_distinct_for_merge(conn, [a, b, c])
                remaining = list_distinct_account_pairs(conn)

        self.assertEqual(cleared, 3)
        self.assertEqual(remaining, [])

    def test_clear_account_pair_distinct_for_merge_with_too_few_ids_is_noop(self):
        # Defensive check: callers like detach pass single-account inputs. With fewer than two
        # ids there's no pair to clear; the function should short-circuit and return 0.
        account_a = self._insert_account("Account A")
        with self._use_db_path():
            with get_db() as conn:
                self.assertEqual(clear_account_pair_distinct_for_merge(conn, [account_a]), 0)
                self.assertEqual(clear_account_pair_distinct_for_merge(conn, []), 0)

    def test_resolve_reject_does_not_record_account_pair_distinct(self):
        # 'reject' is a row-scoped decision ("yes, that one IS a duplicate"). It tells us
        # nothing about whether the accounts are distinct overall — in fact it asserts the
        # OPPOSITE for this row. The distinct table must remain empty after a reject so the
        # cross-account check stays active for future rows between the same pair.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        batch = self._insert_batch()
        self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        new_id = self._insert_txn(
            account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X", batch_id=batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                mark_import_suspects(conn, batch)
                resolve_suspect(conn, new_id, action="reject")
                pairs = list_distinct_account_pairs(conn)

        self.assertEqual(pairs, [], "reject must not insert an account_pair_distinct row")

    def test_attach_clearing_distinct_then_re_importing_re_surfaces_suspects(self):
        # Full round-trip: user marks (A, B) distinct → merges them (which clears the assertion
        # via clear_account_pair_distinct_for_merge) → detaches → re-imports. The previously
        # cleared assertion is gone, so the cross-account check fires again — the user's prior
        # "distinct" decision was correctly invalidated by the intervening merge.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        _first_batch = self._insert_batch(filename="first.csv")
        second_batch = self._insert_batch(filename="second.csv")

        # Establish the distinct assertion.
        with self._use_db_path():
            with get_db() as conn:
                low, high = sorted([account_a, account_b])
                conn.execute(
                    """
                    INSERT INTO account_pair_distinct
                      (account_id_low, account_id_high, asserted_at)
                    VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                    """,
                    (low, high),
                )
                # Merge contradicts it — assertion gets cleared.
                clear_account_pair_distinct_for_merge(conn, [account_a, account_b])
                self.assertEqual(list_distinct_account_pairs(conn), [])

        # New import between A and B (post-detach scenario) — fresh match should surface.
        canonical = self._insert_txn(account_id=account_a, date="2025-12-01", amount=-50.00, merchant_name="Z")
        suspect = self._insert_txn(
            account_id=account_b, date="2025-12-01", amount=-50.00, merchant_name="Z", batch_id=second_batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, second_batch)

        self.assertEqual(marked, 1)
        self.assertEqual(self._suspect_link(suspect)["suspect_duplicate_of"], canonical)

    # ---- conservation invariants ----------------------------------------
    # These tests guard against the class of bugs the mutual-flag incident exposed: silent loss
    # of canonical transaction rows after dedupe-state changes. Each one asserts a specific
    # "after the dust settles, this row should still exist" invariant.

    def test_promote_on_merge_preserves_canonical_side_completely(self):
        # Pin the exact post-promotion state of BOTH sides of a flagged pair: the suspect side
        # is fully marked as confirmed-duplicate, the canonical side is left UNTOUCHED (no
        # trashed_at, no rejection_reason, no resolved-at timestamp, no suspect_duplicate_of).
        # This is the invariant the mutual-flag bug violated.
        existing_account = self._insert_account("Existing")
        new_account = self._insert_account("New")
        parent = self._insert_account("Parent")
        canonical_id = self._insert_txn(
            account_id=existing_account, date="2025-11-26", amount=-13.38, merchant_name="GULF OIL",
        )
        suspect_id = self._insert_txn(
            account_id=new_account, date="2025-11-26", amount=-13.38, merchant_name="Gulf Oil",
        )

        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical_id, suspect_id),
                )
                # Now merge new_account into the group containing existing_account.
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, existing_account))
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, new_account))
                promoted = promote_in_group_suspects_to_confirmed(conn, [new_account, existing_account, parent])

        self.assertEqual(promoted, 1)
        suspect_link = self._suspect_link(suspect_id)
        canonical_link = self._suspect_link(canonical_id)
        # Suspect side: fully confirmed-duplicate.
        self.assertIsNotNone(suspect_link["trashed_at"])
        self.assertEqual(suspect_link["rejection_reason"], "duplicate_confirmed")
        self.assertIsNotNone(suspect_link["suspect_resolved_at"])
        self.assertEqual(suspect_link["suspect_duplicate_of"], canonical_id)
        # Canonical side: COMPLETELY UNTOUCHED. This is the bug-class invariant.
        self.assertIsNone(canonical_link["trashed_at"])
        self.assertIsNone(canonical_link["rejection_reason"])
        self.assertIsNone(canonical_link["suspect_resolved_at"])
        self.assertIsNone(canonical_link["suspect_duplicate_of"])

    def test_promote_on_merge_handles_many_suspects_with_conservation(self):
        # N suspect pairs across two accounts being merged. Conservation invariant: after the
        # promote sweep, exactly N rows are trashed (the suspect side of each pair) and exactly
        # N rows remain visible (the canonical side). Total rows in txn stays 2N — nothing
        # actually deleted, just hidden by trashed_at.
        existing_account = self._insert_account("Existing")
        new_account = self._insert_account("New")
        pairs = [
            ("2025-10-01", -10.00, "AAA"),
            ("2025-10-02", -20.00, "BBB"),
            ("2025-10-03", -30.00, "CCC"),
            ("2025-10-04", -40.00, "DDD"),
            ("2025-10-05", -50.00, "EEE"),
        ]
        canonical_ids = []
        suspect_ids = []
        for (d, amt, payee) in pairs:
            c_id = self._insert_txn(account_id=existing_account, date=d, amount=amt, merchant_name=payee)
            s_id = self._insert_txn(account_id=new_account, date=d, amount=amt, merchant_name=payee)
            canonical_ids.append(c_id)
            suspect_ids.append(s_id)
            with self._use_db_path():
                with get_db() as conn:
                    conn.execute(
                        "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                        (c_id, s_id),
                    )

        parent = self._insert_account("Parent")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, existing_account))
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, new_account))
                promoted = promote_in_group_suspects_to_confirmed(conn, [new_account, existing_account, parent])

        self.assertEqual(promoted, len(pairs))
        for suspect_id in suspect_ids:
            self.assertIsNotNone(self._suspect_link(suspect_id)["trashed_at"])
            self.assertEqual(self._suspect_link(suspect_id)["rejection_reason"], "duplicate_confirmed")
        for canonical_id in canonical_ids:
            self.assertIsNone(self._suspect_link(canonical_id)["trashed_at"])
            self.assertIsNone(self._suspect_link(canonical_id)["rejection_reason"])

        # Conservation: 2N rows total in txn, N visible (canonical), N trashed (suspect).
        with self._use_db_path():
            with get_db() as conn:
                total = conn.execute(
                    "SELECT COUNT(*) FROM txn WHERE account_id IN (?, ?)", (existing_account, new_account),
                ).fetchone()[0]
                visible = conn.execute(
                    "SELECT COUNT(*) FROM txn WHERE account_id IN (?, ?) AND trashed_at IS NULL",
                    (existing_account, new_account),
                ).fetchone()[0]
                trashed = conn.execute(
                    "SELECT COUNT(*) FROM txn WHERE account_id IN (?, ?) AND trashed_at IS NOT NULL",
                    (existing_account, new_account),
                ).fetchone()[0]
        self.assertEqual(total, 2 * len(pairs))
        self.assertEqual(visible, len(pairs))
        self.assertEqual(trashed, len(pairs))

    def _confirm_as_duplicate(self, suspect_id: str, canonical_id: str, resolved_by: str) -> None:
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    """
                    UPDATE txn
                    SET    trashed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                           rejection_reason = 'duplicate_confirmed',
                           dedupe_resolved_by = ?,
                           suspect_duplicate_of = ?,
                           suspect_duplicate_reason = 'cross_account',
                           suspect_resolved_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE  id = ?
                    """,
                    (resolved_by, canonical_id, suspect_id),
                )

    def test_undo_restores_rows_removed_as_duplicates_of_the_undone_batch(self):
        # A suspect was confirmed as a duplicate (trashed + rejection_reason), THEN the batch holding
        # the canonical row it deferred to is undone. The decision's premise goes with that row — "the
        # same transaction is already here" stops being true — so the deferring copy comes back to the
        # ledger as an ordinary transaction, dedupe tags and all.
        #
        # This is deliberately unlike restore_auto_merged_after_detach, which restores only 'auto_merge'
        # rows: a detach leaves the canonical row in place, so an explicit user Reject still has a
        # referent. Here it does not, which is why BOTH markers are restored.
        canonical_batch_id = self._insert_batch(filename="canonical_batch.csv")
        suspect_batch_id   = self._insert_batch(filename="suspect_batch.csv")
        existing_account = self._insert_account("Existing")
        new_account = self._insert_account("New")
        by_marker = {}
        for marker, amount in (("user", -13.38), ("auto_merge", -21.75)):
            canonical_id = self._insert_txn(
                account_id=existing_account, date="2025-11-26", amount=amount,
                merchant_name="GULF OIL", batch_id=canonical_batch_id,
            )
            by_marker[marker] = self._insert_txn(
                account_id=new_account, date="2025-11-26", amount=amount,
                merchant_name="Gulf Oil", batch_id=suspect_batch_id,
            )
            self._confirm_as_duplicate(by_marker[marker], canonical_id, marker)

        with self._use_db_path():
            with get_db() as conn:
                result = undo_batches(conn, [canonical_batch_id])

        self.assertEqual(result["restored"], 2)
        for marker, suspect_id in by_marker.items():
            link = self._suspect_link(suspect_id)
            self.assertIsNone(link["trashed_at"], f"{marker} copy should be back in the ledger")
            self.assertIsNone(link["rejection_reason"])
            self.assertIsNone(link["dedupe_resolved_by"])
            self.assertIsNone(link["suspect_duplicate_of"], "no surviving twin to point at")

    def test_undo_clears_a_dangling_pointer_on_an_unresolved_suspect(self):
        # The other half of the same cleanup: an *unresolved* soft-flag whose canonical row is deleted.
        # Nothing was removed on its account, so there is nothing to restore — the row simply stops
        # claiming a match it can no longer name, and is marked resolved so the report skips it.
        canonical_batch_id = self._insert_batch(filename="canonical_batch.csv")
        suspect_batch_id   = self._insert_batch(filename="suspect_batch.csv")
        canonical_id = self._insert_txn(
            account_id=self._insert_account("Existing"), date="2025-11-26", amount=-13.38,
            merchant_name="GULF OIL", batch_id=canonical_batch_id,
        )
        suspect_id = self._insert_txn(
            account_id=self._insert_account("New"), date="2025-11-26", amount=-13.38,
            merchant_name="Gulf Oil", batch_id=suspect_batch_id,
        )
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' "
                    "WHERE id = ?",
                    (canonical_id, suspect_id),
                )
                result = undo_batches(conn, [canonical_batch_id])

        self.assertEqual(result["restored"], 0)
        link = self._suspect_link(suspect_id)
        self.assertIsNone(link["suspect_duplicate_of"])
        self.assertIsNone(link["trashed_at"])
        self.assertIsNotNone(link["suspect_resolved_at"])

    def test_resolve_reject_marks_resolution_as_user(self):
        # The dedupe_resolved_by marker is what protects user-Reject decisions from being
        # auto-undone by a subsequent detach (see restore_auto_merged_after_detach). Pin the
        # source of truth: resolve_suspect('reject') is what sets it to 'user'.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        canonical = self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        suspect = self._insert_txn(account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical, suspect),
                )
                resolve_suspect(conn, suspect, action="reject")
        self.assertEqual(self._suspect_link(suspect)["dedupe_resolved_by"], "user")

    def test_promote_on_merge_marks_resolution_as_auto_merge(self):
        # Auto-promotions during merge are marked 'auto_merge' so detach can safely roll them
        # back without trampling user decisions.
        existing_account = self._insert_account("Existing")
        new_account = self._insert_account("New")
        parent = self._insert_account("Parent")
        canonical = self._insert_txn(account_id=existing_account, date="2025-11-26", amount=-13.38, merchant_name="X")
        suspect = self._insert_txn(account_id=new_account, date="2025-11-26", amount=-13.38, merchant_name="X")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical, suspect),
                )
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, existing_account))
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, new_account))
                promote_in_group_suspects_to_confirmed(conn, [new_account, existing_account, parent])
        self.assertEqual(self._suspect_link(suspect)["dedupe_resolved_by"], "auto_merge")

    def test_restore_rejected_duplicate_clears_resolution_marker(self):
        # When the user clicks Restore on a confirmed_duplicate row the row goes back to an
        # un-resolved state, so the marker should be cleared. If they later Reject again, it'll
        # be set back to 'user' at that point.
        account_a = self._insert_account("Account A")
        account_b = self._insert_account("Account B")
        canonical = self._insert_txn(account_id=account_a, date="2025-10-30", amount=-68.00, merchant_name="X")
        suspect = self._insert_txn(account_id=account_b, date="2025-10-30", amount=-68.00, merchant_name="X")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical, suspect),
                )
                resolve_suspect(conn, suspect, action="reject")
        # Commit-and-read in a separate get_db() block — _suspect_link opens its own connection
        # so it wouldn't see uncommitted writes from the same outer with-block above.
        self.assertEqual(self._suspect_link(suspect)["dedupe_resolved_by"], "user")
        with self._use_db_path():
            with get_db() as conn:
                restore_rejected_duplicate(conn, suspect)
        self.assertIsNone(self._suspect_link(suspect)["dedupe_resolved_by"])

    def test_promote_clears_same_batch_sibling_suspect_via_transitivity(self):
        # A new CSV has one same-amount charge on each of two different cards (A and B). An
        # earlier import has the canonical row on a third account (X). The post-import sweep
        # flags BOTH new rows as cross-account suspects of X. When the user then merges card
        # A with X, A's side is promoted to confirmed — and B's suspect-against-X should
        # clear too. Same-batch trust says A and B are distinct, so once A is identified with
        # X, B can't also be.
        existing_account = self._insert_account("Existing")
        card_a = self._insert_account("Card A")
        card_b = self._insert_account("Card B")
        new_batch = self._insert_batch()
        canonical = self._insert_txn(
            account_id=existing_account, date="2025-05-25", amount=-21.29, merchant_name="VENDOR",
        )
        sibling_to_be_merged = self._insert_txn(
            account_id=card_a, date="2025-05-25", amount=-21.29,
            merchant_name="VENDOR", batch_id=new_batch,
        )
        same_batch_other = self._insert_txn(
            account_id=card_b, date="2025-05-25", amount=-21.29,
            merchant_name="VENDOR", batch_id=new_batch,
        )
        with self._use_db_path():
            with get_db() as conn:
                # Both same-batch rows have cross-account suspects pointing at the canonical.
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical, sibling_to_be_merged),
                )
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical, same_batch_other),
                )
                # User merges card_a with the existing account.
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (existing_account, card_a))
                promoted = promote_in_group_suspects_to_confirmed(conn, [card_a, existing_account])
        # The merged card's suspect is auto-promoted (the existing behavior).
        self.assertEqual(promoted, 1)
        merged_link = self._suspect_link(sibling_to_be_merged)
        self.assertIsNotNone(merged_link["trashed_at"])
        self.assertEqual(merged_link["dedupe_resolved_by"], "auto_merge")
        # The same-batch sibling's suspect is cleared via transitivity: same CSV → distinct
        # from the merged row → distinct from the canonical too. NOT trashed (it's a real,
        # distinct transaction), just no longer flagged for review.
        other_link = self._suspect_link(same_batch_other)
        self.assertIsNone(other_link["suspect_duplicate_of"])
        self.assertIsNone(other_link["suspect_duplicate_reason"])
        self.assertIsNotNone(other_link["suspect_resolved_at"])
        self.assertIsNone(other_link["trashed_at"])
        self.assertIsNone(other_link["rejection_reason"])

    def test_promote_does_not_transitively_clear_when_sibling_targets_different_canonical(self):
        # The transitive-clear should ONLY fire when the sibling's suspect points at the *same
        # canonical row* the promoted row was confirmed against. A sibling whose suspect targets
        # a different row (here on an entirely unrelated account) stays flagged — same-batch
        # trust says nothing about that unrelated pair.
        existing_account = self._insert_account("Existing")
        unrelated_account = self._insert_account("Unrelated")
        card_a = self._insert_account("Card A")
        card_b = self._insert_account("Card B")
        new_batch = self._insert_batch()
        canonical_a = self._insert_txn(account_id=existing_account, date="2025-05-25", amount=-10.00, merchant_name="P1")
        canonical_b = self._insert_txn(account_id=unrelated_account, date="2025-05-25", amount=-20.00, merchant_name="P2")
        promoted_row = self._insert_txn(account_id=card_a, date="2025-05-25", amount=-10.00, merchant_name="P1", batch_id=new_batch)
        sibling_row = self._insert_txn(account_id=card_b, date="2025-05-25", amount=-20.00, merchant_name="P2", batch_id=new_batch)
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical_a, promoted_row),
                )
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical_b, sibling_row),
                )
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (existing_account, card_a))
                promote_in_group_suspects_to_confirmed(conn, [card_a, existing_account])
        # promoted_row is auto-promoted, but sibling_row's suspect (pointing at a different
        # canonical) stays flagged.
        self.assertIsNotNone(self._suspect_link(promoted_row)["trashed_at"])
        sibling_link = self._suspect_link(sibling_row)
        self.assertEqual(sibling_link["suspect_duplicate_of"], canonical_b)
        self.assertIsNone(sibling_link["suspect_resolved_at"])

    def test_promote_does_not_transitively_clear_sibling_targeting_different_row_in_merged_group(self):
        # Real-world regression: a legacy umbrella account "Credit Card" carries transactions that
        # physically belong to two different real cards. A statement import lands rows for card R
        # AND card C in one batch, each flagged cross-account against the corresponding
        # (DIFFERENT) Credit Card transaction. The user merges Credit Card into card R.
        #
        # The card-R row is correctly promoted. The card-C row's suspect points at a DIFFERENT
        # Credit Card transaction that now merely shares the merged group — it is a real, still-
        # open cross-account suspect and must NOT be transitively cleared. The buggy "same merged
        # group" check cleared it (silently, with no confirmed row to restore on a later detach);
        # the correct "same canonical row" check leaves it flagged.
        credit_card     = self._insert_account("Credit Card")    # legacy umbrella, gets merged
        card_r          = self._insert_account("Rewards Card")   # merge target
        card_c          = self._insert_account("Cashback Card")  # untouched by the merge
        batch           = self._insert_batch(filename="card_statement.csv")
        # Two distinct Credit Card transactions (different merchant/amount).
        cc_r_txn = self._insert_txn(account_id=credit_card, date="2023-12-14", amount=-3.65,  merchant_name="PARKS DEPT")
        cc_c_txn = self._insert_txn(account_id=credit_card, date="2023-10-30", amount=-68.00, merchant_name="OUTDOOR CO")
        card_r_row = self._insert_txn(account_id=card_r, date="2023-12-14", amount=-3.65,  merchant_name="Parks Dept", batch_id=batch)
        card_c_row = self._insert_txn(account_id=card_c, date="2023-10-30", amount=-68.00, merchant_name="Outdoor Co", batch_id=batch)
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (cc_r_txn, card_r_row),
                )
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (cc_c_txn, card_c_row),
                )
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (card_r, credit_card))
                promote_in_group_suspects_to_confirmed(conn, [credit_card, card_r])
        # Card-R row promoted (the Credit Card row it matched is now in its group).
        self.assertEqual(self._suspect_link(card_r_row)["dedupe_resolved_by"], "auto_merge")
        # Card-C row must stay an active suspect — it targets a *different* Credit Card
        # transaction, so the merge with card R says nothing about it.
        card_c_link = self._suspect_link(card_c_row)
        self.assertEqual(card_c_link["suspect_duplicate_of"], cc_c_txn,
                         "Card-C suspect was wrongly cleared by an over-broad transitivity rule")
        self.assertIsNone(card_c_link["suspect_resolved_at"])
        self.assertIsNone(card_c_link["trashed_at"])

    def test_attach_then_detach_endpoint_round_trip_restores_promoted_rows(self):
        # End-to-end coverage of the router wiring: the service functions
        # (`promote_in_group_suspects_to_confirmed` on attach,
        # `restore_auto_merged_after_detach` on detach) are exercised through the actual
        # POST /accounts/{id}/attach and /detach endpoints, not via direct service calls.
        # Catches regressions where someone refactors the routers and forgets to keep the
        # dedupe coordination calls wired up.
        existing_account = self._insert_account("Existing")
        new_account = self._insert_account("New")
        canonical_id = self._insert_txn(account_id=existing_account, date="2025-11-26", amount=-13.38, merchant_name="X")
        suspect_id   = self._insert_txn(account_id=new_account,      date="2025-11-26", amount=-13.38, merchant_name="X")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical_id, suspect_id),
                )
        # Attach via the router — this should auto-promote the cross-account suspect because
        # both sides now share an effective root.
        with self._use_db_path():
            attach_account(new_account, AccountAttachRequest(parent_account_id=existing_account))
        promoted_link = self._suspect_link(suspect_id)
        self.assertIsNotNone(promoted_link["trashed_at"])
        self.assertEqual(promoted_link["rejection_reason"], "duplicate_confirmed")
        self.assertEqual(promoted_link["dedupe_resolved_by"], "auto_merge")
        # Detach via the router — should reverse the promotion and report it in the response.
        with self._use_db_path():
            response = detach_account(new_account)
        self.assertEqual(response.get("restored_count"), 1)
        restored_link = self._suspect_link(suspect_id)
        self.assertIsNone(restored_link["trashed_at"])
        self.assertIsNone(restored_link["rejection_reason"])
        self.assertIsNone(restored_link["dedupe_resolved_by"])
        self.assertEqual(restored_link["suspect_duplicate_of"], canonical_id)

    def test_detach_auto_restores_promoted_duplicates(self):
        # Merge promoted the suspect to confirmed (auto_merge). Detach should restore it back
        # to active-suspect state: trashed_at/rejection_reason cleared, suspect_duplicate_of
        # preserved as the audit pointer, marker cleared. The row shows up again in the dialog.
        parent = self._insert_account("Parent")
        existing_account = self._insert_account("Existing")
        new_account = self._insert_account("New")
        canonical_id = self._insert_txn(account_id=existing_account, date="2025-11-26", amount=-13.38, merchant_name="X")
        suspect_id   = self._insert_txn(account_id=new_account,      date="2025-11-26", amount=-13.38, merchant_name="X")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical_id, suspect_id),
                )
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, existing_account))
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, new_account))
                promote_in_group_suspects_to_confirmed(conn, [new_account, existing_account, parent])
                # The router runs this AFTER clearing parent_account_id; the remaining group
                # is the parent plus the still-grouped child (existing_account).
                conn.execute("UPDATE account SET parent_account_id = NULL WHERE id = ?", (new_account,))
                restored = restore_auto_merged_after_detach(conn, new_account, [parent, existing_account])
        self.assertEqual(restored, 1)
        link = self._suspect_link(suspect_id)
        self.assertIsNone(link["trashed_at"])
        self.assertIsNone(link["rejection_reason"])
        self.assertIsNone(link["suspect_resolved_at"])
        self.assertIsNone(link["dedupe_resolved_by"])
        # suspect_duplicate_of preserved — the row is once again an active suspect.
        self.assertEqual(link["suspect_duplicate_of"], canonical_id)

    def test_detach_does_not_restore_user_rejected_duplicates(self):
        # Pin the protection: a row the user explicitly Rejected before the merge stays
        # rejected after detach. The 'user' marker is what distinguishes it from an auto_merge
        # promotion.
        parent = self._insert_account("Parent")
        existing_account = self._insert_account("Existing")
        new_account = self._insert_account("New")
        canonical_id = self._insert_txn(account_id=existing_account, date="2025-11-26", amount=-13.38, merchant_name="X")
        suspect_id   = self._insert_txn(account_id=new_account,      date="2025-11-26", amount=-13.38, merchant_name="X")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical_id, suspect_id),
                )
                # User explicitly Rejects BEFORE the merge.
                resolve_suspect(conn, suspect_id, action="reject")
                # Later the user merges and detaches.
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, existing_account))
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, new_account))
                promote_in_group_suspects_to_confirmed(conn, [new_account, existing_account, parent])
                conn.execute("UPDATE account SET parent_account_id = NULL WHERE id = ?", (new_account,))
                restored = restore_auto_merged_after_detach(conn, new_account, [parent, existing_account])
        # Nothing restored — the row carries the 'user' marker from the explicit Reject.
        self.assertEqual(restored, 0)
        link = self._suspect_link(suspect_id)
        self.assertIsNotNone(link["trashed_at"])
        self.assertEqual(link["rejection_reason"], "duplicate_confirmed")
        self.assertEqual(link["dedupe_resolved_by"], "user")

    # ---- merge-time fresh cross-scope scan -------------------------------

    def _set_needs_review(self, txn_id: str, value: int) -> None:
        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE txn SET needs_review = ? WHERE id = ?", (value, txn_id))

    def test_merge_fresh_scan_catches_uncompared_cross_account_pair(self):
        # The gap the scan closes: two rows that were NEVER compared at import time (e.g. a synced row
        # that ran no detection) carry no suspect pointer, so promote-on-merge alone finds nothing. The
        # fresh scan flags the pair, and promote then confirms it. Attach runs both, end-to-end.
        plaid_acct = self._insert_account("Plaid Checking")
        csv_acct = self._insert_account("CSV Checking")
        kept = self._insert_txn(account_id=csv_acct, date="2026-08-10", amount=-10.0, merchant_name="Coffee")
        synced = self._insert_txn(account_id=plaid_acct, date="2026-08-10", amount=-10.0, merchant_name="Coffee")
        self._set_needs_review(kept, 0)      # reviewed CSV row → the canonical to keep
        self._set_needs_review(synced, 1)    # un-reviewed synced copy → the suspect to trash
        # Neither carries a suspect pointer going in.
        self.assertIsNone(self._suspect_link(synced)["suspect_duplicate_of"])

        with self._use_db_path():
            attach_account(plaid_acct, AccountAttachRequest(parent_account_id=csv_acct))

        # The synced copy is confirmed-trashed against the CSV row; the CSV row is untouched.
        suspect = self._suspect_link(synced)
        self.assertEqual(suspect["suspect_duplicate_of"], kept)
        self.assertEqual(suspect["rejection_reason"], "duplicate_confirmed")
        self.assertEqual(suspect["dedupe_resolved_by"], "auto_merge")
        self.assertIsNotNone(suspect["trashed_at"])
        canonical = self._suspect_link(kept)
        self.assertIsNone(canonical["trashed_at"])
        self.assertIsNone(canonical["suspect_duplicate_of"])

    def test_merge_fresh_scan_is_reversible_on_detach(self):
        # A scan-found, promote-confirmed duplicate is an auto_merge resolution, so detaching the account
        # restores it exactly like any other auto_merge promotion — the scan doesn't create a stuck row.
        plaid_acct = self._insert_account("Plaid Checking")
        csv_acct = self._insert_account("CSV Checking")
        kept = self._insert_txn(account_id=csv_acct, date="2026-08-10", amount=-10.0, merchant_name="Coffee")
        synced = self._insert_txn(account_id=plaid_acct, date="2026-08-10", amount=-10.0, merchant_name="Coffee")
        self._set_needs_review(kept, 0)
        self._set_needs_review(synced, 1)
        with self._use_db_path():
            attach_account(plaid_acct, AccountAttachRequest(parent_account_id=csv_acct))
            response = detach_account(plaid_acct)
        self.assertEqual(response.get("restored_count"), 1)
        link = self._suspect_link(synced)
        self.assertIsNone(link["trashed_at"])
        self.assertIsNone(link["dedupe_resolved_by"])
        self.assertEqual(link["suspect_duplicate_of"], kept)  # back to an active suspect

    def test_merge_fresh_scan_ignores_same_account_repeat(self):
        # Two identical-looking rows on the SAME account are a legitimate repeat (two coffees), not a
        # cross-account duplicate. The scan only pairs rows that straddle two different accounts.
        acct = self._insert_account("Checking")
        other = self._insert_account("Savings")
        r1 = self._insert_txn(account_id=acct, date="2026-08-10", amount=-4.0, merchant_name="Coffee")
        r2 = self._insert_txn(account_id=acct, date="2026-08-10", amount=-4.0, merchant_name="Coffee")
        with self._use_db_path():
            with get_db() as conn:
                flagged = scan_scope_for_cross_account_duplicates(conn, [acct, other])
        self.assertEqual(flagged, 0)
        self.assertIsNone(self._suspect_link(r1)["suspect_duplicate_of"])
        self.assertIsNone(self._suspect_link(r2)["suspect_duplicate_of"])

    def test_detach_restore_skips_rows_pointing_outside_remaining_group(self):
        # The restore SQL filters suspect_duplicate_of to "still in the group" canonicals only,
        # so a promotion that referenced a row on a now-unrelated account doesn't get rolled
        # back (it wasn't part of THIS merge's promotion in any meaningful way).
        parent = self._insert_account("Parent")
        in_group = self._insert_account("Stays in group")
        detaching = self._insert_account("Detaching")
        unrelated = self._insert_account("Unrelated")
        canonical_in_group = self._insert_txn(account_id=in_group, date="2025-11-26", amount=-13.38, merchant_name="X")
        canonical_unrelated = self._insert_txn(account_id=unrelated, date="2025-11-27", amount=-50.00, merchant_name="Y")
        suspect_a = self._insert_txn(account_id=detaching, date="2025-11-26", amount=-13.38, merchant_name="X")
        suspect_b = self._insert_txn(account_id=detaching, date="2025-11-27", amount=-50.00, merchant_name="Y")
        with self._use_db_path():
            with get_db() as conn:
                # Plant both as auto_merge promotions even though only one actually fits the
                # "in-group" pattern. The restore should skip the one pointing outside.
                conn.execute(
                    """UPDATE txn SET trashed_at='2026-01-01', rejection_reason='duplicate_confirmed',
                       suspect_duplicate_of=?, suspect_duplicate_reason='cross_account',
                       suspect_resolved_at='2026-01-01', dedupe_resolved_by='auto_merge' WHERE id=?""",
                    (canonical_in_group, suspect_a),
                )
                conn.execute(
                    """UPDATE txn SET trashed_at='2026-01-01', rejection_reason='duplicate_confirmed',
                       suspect_duplicate_of=?, suspect_duplicate_reason='cross_account',
                       suspect_resolved_at='2026-01-01', dedupe_resolved_by='auto_merge' WHERE id=?""",
                    (canonical_unrelated, suspect_b),
                )
                restored = restore_auto_merged_after_detach(conn, detaching, [parent, in_group])
        self.assertEqual(restored, 1)
        # suspect_a pointed at in_group — restored.
        self.assertIsNone(self._suspect_link(suspect_a)["trashed_at"])
        # suspect_b pointed at unrelated — left alone.
        self.assertIsNotNone(self._suspect_link(suspect_b)["trashed_at"])
        self.assertEqual(self._suspect_link(suspect_b)["dedupe_resolved_by"], "auto_merge")

    def test_detach_restores_promotion_when_canonical_is_on_detaching_account(self):
        # Mirror orientation (the real-world "merge a legacy umbrella source account into a real
        # card" case): the suspect-holding row — the one promotion trashes — sits on the account
        # that STAYS in the group, and the canonical it points at sits on the account being
        # DETACHED. Concretely: a legacy "Credit Card" account is imported first (canonical), then
        # a newer statement imported second carries the suspect pointer at the legacy row. The
        # user attaches Credit Card under the real card (promotes), then detaches it.
        #
        # The pre-fix restore only matched auto_merge rows whose account_id == the detached
        # account, so it never found the trashed statement row (account_id == the account that
        # stayed) and left it confirmed forever — detach silently failed to reverse the merge.
        legacy_cc = self._insert_account("Credit Card")   # umbrella source, gets attached/detached
        real_card = self._insert_account("Rewards Card")  # merge target, stays
        canonical_id = self._insert_txn(account_id=legacy_cc, date="2025-11-26", amount=-13.38, merchant_name="X")
        suspect_id   = self._insert_txn(account_id=real_card, date="2025-11-26", amount=-13.38, merchant_name="X")
        with self._use_db_path():
            with get_db() as conn:
                # The real-card row is the import-time suspect, pointing at the existing legacy row.
                conn.execute(
                    "UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?",
                    (canonical_id, suspect_id),
                )
        with self._use_db_path():
            attach_account(legacy_cc, AccountAttachRequest(parent_account_id=real_card))
        promoted_link = self._suspect_link(suspect_id)
        self.assertEqual(promoted_link["dedupe_resolved_by"], "auto_merge",
                         "the real-card suspect should be auto-promoted by the merge")
        # Detaching the Credit Card must reverse that promotion even though the trashed row lives
        # on the account that stayed (the real card), not on the detaching account.
        with self._use_db_path():
            response = detach_account(legacy_cc)
        self.assertEqual(response.get("restored_count"), 1,
                         "detach must reverse a promotion whose trashed row is on the remaining-group side")
        restored_link = self._suspect_link(suspect_id)
        self.assertIsNone(restored_link["trashed_at"])
        self.assertIsNone(restored_link["rejection_reason"])
        self.assertIsNone(restored_link["dedupe_resolved_by"])
        self.assertEqual(restored_link["suspect_duplicate_of"], canonical_id)


    def test_credit_card_reissue_end_to_end_conservation(self):
        # End-to-end conservation scenario modelling the most common real-world dedupe flow:
        # the user has an account "Old Card" with some prior transactions. Their card is then
        # reissued and the new statement is imported under a brand-new "New Card" account
        # (typical: different last-4 digits, different feed). The new import has SOME rows that
        # overlap with the existing account (the same purchases reposted on the new card mid-
        # cycle) AND some rows that are unique to the new card. The user then merges New Card
        # into Old Card.
        #
        # CONSERVATION INVARIANT after the merge:
        #   * Every existing canonical row is still visible (nothing lost from old import).
        #   * Every unique row from the new import is still visible (no new data lost).
        #   * Every overlapping pair contributes exactly ONE visible row (the canonical), with
        #     the duplicate auto-promoted to confirmed-trashed.
        #   * Total visible count = (old canonical) + (new unique).
        old_card = self._insert_account("Old Card")
        new_card = self._insert_account("New Card")
        batch = self._insert_batch(filename="newcard_statement.csv")

        # Pre-existing rows on Old Card (representing previously-imported data). Payee text
        # is intentionally identical-after-normalization between the matching old/new pairs
        # because mark_import_suspects matches on (date, amount, normalized payee). The unique
        # rows below use distinct payees.
        old_canonical = [
            self._insert_txn(account_id=old_card, date="2025-11-20", amount=-12.34, merchant_name="STARBUCKS"),
            self._insert_txn(account_id=old_card, date="2025-11-22", amount=-45.67, merchant_name="WHOLEFDS"),
            self._insert_txn(account_id=old_card, date="2025-11-24", amount=-89.01, merchant_name="AMAZON"),
            self._insert_txn(account_id=old_card, date="2025-11-26", amount=-13.38, merchant_name="GULF OIL"),
        ]
        # Rows from the new import: 3 overlap with Old Card (case-different text but normalizes
        # to the same value), 2 are unique to the new card.
        new_overlapping = [
            self._insert_txn(account_id=new_card, date="2025-11-22", amount=-45.67, merchant_name="Wholefds", batch_id=batch),
            self._insert_txn(account_id=new_card, date="2025-11-24", amount=-89.01, merchant_name="Amazon", batch_id=batch),
            self._insert_txn(account_id=new_card, date="2025-11-26", amount=-13.38, merchant_name="Gulf Oil", batch_id=batch),
        ]
        new_unique = [
            self._insert_txn(account_id=new_card, date="2025-11-28", amount=-7.99, merchant_name="NETFLIX", batch_id=batch),
            self._insert_txn(account_id=new_card, date="2025-11-30", amount=-35.00, merchant_name="GAS STATION", batch_id=batch),
        ]

        # Step 1: import-time suspect flagging. mark_import_suspects flags each cross-account
        # overlap as a suspect of the corresponding Old Card row, regardless of whether the
        # receiving account is brand-new (the per-pair-distinct model does not gate on
        # account history).
        with self._use_db_path():
            with get_db() as conn:
                marked = mark_import_suspects(conn, batch)
        self.assertEqual(marked, len(new_overlapping),
                         "Each overlapping row should be flagged as a suspect")

        # Step 2: user reviews the dedupe report and decides to merge the accounts. This
        # mirrors what attach_account does: set parent_account_id, then promote in-group
        # suspects to confirmed-rejected.
        parent = self._insert_account("Card Group")
        with self._use_db_path():
            with get_db() as conn:
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, old_card))
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (parent, new_card))
                promoted = promote_in_group_suspects_to_confirmed(conn, [new_card, old_card, parent])

        self.assertEqual(promoted, len(new_overlapping),
                         "Each overlapping suspect should be promoted to confirmed-duplicate")

        # Assert conservation invariant directly:
        # All Old Card canonical rows remain visible and untouched.
        for canonical_id in old_canonical:
            link = self._suspect_link(canonical_id)
            self.assertIsNone(link["trashed_at"], "Old canonical row was incorrectly trashed")
            self.assertIsNone(link["rejection_reason"], "Old canonical row was incorrectly rejected")
            self.assertIsNone(link["suspect_duplicate_of"], "Old canonical row should not be a suspect")

        # All overlapping suspect rows are trashed + confirmed.
        for suspect_id in new_overlapping:
            link = self._suspect_link(suspect_id)
            self.assertIsNotNone(link["trashed_at"], "Overlapping suspect was not trashed")
            self.assertEqual(link["rejection_reason"], "duplicate_confirmed")

        # All unique new rows remain visible.
        for unique_id in new_unique:
            link = self._suspect_link(unique_id)
            self.assertIsNone(link["trashed_at"], "Unique new row was incorrectly trashed — DATA LOSS")
            self.assertIsNone(link["rejection_reason"])

        # Total visible row count check across both accounts.
        with self._use_db_path():
            with get_db() as conn:
                visible = conn.execute(
                    """
                    SELECT COUNT(*) FROM txn
                    WHERE  account_id IN (?, ?)
                      AND  trashed_at IS NULL
                    """,
                    (old_card, new_card),
                ).fetchone()[0]
        expected_visible = len(old_canonical) + len(new_unique)
        self.assertEqual(visible, expected_visible,
                         f"Conservation: expected {expected_visible} visible rows "
                         f"({len(old_canonical)} old canonical + {len(new_unique)} new unique), "
                         f"got {visible} — data was lost or duplicated")

    def test_three_way_merge_keeps_promote_sweep_consistent(self):
        # A, B, C each have a matching row. User merges B into A (promotes B's suspect against
        # A). Then user merges C into A (promotes C's suspect against A). After both merges,
        # exactly ONE row remains visible (A's canonical) and the other two are confirmed.
        a = self._insert_account("A")
        b = self._insert_account("B")
        c = self._insert_account("C")
        a_id = self._insert_txn(account_id=a, date="2025-11-26", amount=-13.38, merchant_name="GULF OIL")
        b_id = self._insert_txn(account_id=b, date="2025-11-26", amount=-13.38, merchant_name="GULF OIL")
        c_id = self._insert_txn(account_id=c, date="2025-11-26", amount=-13.38, merchant_name="GULF OIL")

        with self._use_db_path():
            with get_db() as conn:
                # Plant the two import-time suspects.
                conn.execute("UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?", (a_id, b_id))
                conn.execute("UPDATE txn SET suspect_duplicate_of = ?, suspect_duplicate_reason = 'cross_account' WHERE id = ?", (a_id, c_id))

                # First merge: B → A.
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (a, b))
                promote_in_group_suspects_to_confirmed(conn, [a, b])

                # Second merge: C → A.
                conn.execute("UPDATE account SET parent_account_id = ? WHERE id = ?", (a, c))
                promote_in_group_suspects_to_confirmed(conn, [a, b, c])

        # A's row stays visible; B and C are both trashed + confirmed.
        self.assertIsNone(self._suspect_link(a_id)["trashed_at"])
        self.assertIsNone(self._suspect_link(a_id)["rejection_reason"])
        self.assertIsNotNone(self._suspect_link(b_id)["trashed_at"])
        self.assertEqual(self._suspect_link(b_id)["rejection_reason"], "duplicate_confirmed")
        self.assertIsNotNone(self._suspect_link(c_id)["trashed_at"])
        self.assertEqual(self._suspect_link(c_id)["rejection_reason"], "duplicate_confirmed")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
