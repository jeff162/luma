"""
Connection account mapping — the data-source analog of a CSV import's account step.

The behavior that matters here is not "a row got written": it is that each mapping mode produces the
*relationship* duplicate detection depends on. So these tests assert on what the dedupe ladder would
receive (`dedupe_inputs_for_connection`), on the account rows each mode does or does not create, and
on the two properties that only exist because the mapping is durable: a skipped provider account
stays skipped across a refresh, and re-applying an unchanged mapping is a no-op rather than a
duplicate-account generator.
"""

from __future__ import annotations

import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

from backend.db import control_database as cdb
from backend.db import database
from backend.routers import connections as connections_router
from backend.routers.accounts import (
    AccountAttachRequest, attach_account, detach_account, list_accounts, make_primary, upsert_connection_accounts,
)
from backend.services.account_groups import set_account_parent
from backend.services.connection_mapping import (
    MAPPING_MODES,
    SharedAccountClaim,
    apply_account_mapping,
    dedupe_inputs_for_connection,
    list_connection_accounts,
    provider_account_label,
    record_listed_accounts,
    record_provider_accounts,
    resolve_shared_account_claims,
    unmapped_count,
)


@contextmanager
def _isolated_db():
    tmp = tempfile.TemporaryDirectory()
    data_path = str(Path(tmp.name) / "data.db")
    control_path = str(Path(tmp.name) / "control.db")
    originals = (database.DB_PATH, cdb.DB_PATH, cdb.CONTROL_DB_PATH)
    database.DB_PATH = data_path
    cdb.DB_PATH = data_path
    cdb.CONTROL_DB_PATH = control_path
    database.init_db(data_path)
    try:
        yield data_path
    finally:
        database.DB_PATH, cdb.DB_PATH, cdb.CONTROL_DB_PATH = originals
        tmp.cleanup()


PROVIDER_ACCOUNTS = [
    {"external_account_id": "ext-checking", "name": "CHECKING", "official_name": "Total Checking",
     "type": "depository", "subtype": "checking", "mask": "1111"},
    {"external_account_id": "ext-card", "name": "CREDIT CARD", "official_name": "Voyager Unlimited",
     "type": "credit", "subtype": "credit card", "mask": "4103"},
]


class _MappingFixture(unittest.TestCase):
    """An isolated database, one connection, and the three calls every mapping test makes.

    Split out from the tests rather than sitting on them so a second suite can reuse the fixture without
    inheriting — and silently re-running — the first suite's whole test list."""

    def setUp(self):
        self._stack = _isolated_db()
        self.data_path = self._stack.__enter__()
        with database.get_db() as conn:
            conn.execute(
                "INSERT INTO connection (id, provider, external_id, institution) VALUES (?,?,?,?)",
                ("conn-1", "plaid", "item-1", "Northgate"),
            )
            self.owner_id = conn.execute("SELECT id FROM owner LIMIT 1").fetchone()["id"]

    def tearDown(self):
        self._stack.__exit__(None, None, None)

    # ---- helpers -------------------------------------------------------

    def _existing_account(self, conn, account_id, name, **kw):
        conn.execute(
            "INSERT INTO account (id, name, display_name, type, owner_id, provider) VALUES (?,?,?,?,?,?)",
            (account_id, name, kw.get("display_name", name), kw.get("type", "credit"),
             self.owner_id, kw.get("provider", "csv")),
        )

    def _record(self, conn):
        record_provider_accounts(conn, connection_id="conn-1", accounts=PROVIDER_ACCOUNTS)

    def _apply(self, conn, mappings):
        return apply_account_mapping(
            conn, connection_id="conn-1", provider="plaid", institution="Northgate",
            mappings=mappings, default_owner_id=self.owner_id,
        )


class ConnectionAccountMappingTests(_MappingFixture):
    # ---- recording -----------------------------------------------------

    def test_connecting_records_provider_accounts_without_creating_any(self):
        # The core behavior change: connecting no longer materializes local accounts. Nothing is
        # created until the user has said what each provider account *is*.
        with database.get_db() as conn:
            upsert_connection_accounts(
                conn, connection_id="conn-1", provider="plaid", institution="Northgate",
                accounts=PROVIDER_ACCOUNTS, default_owner_id=self.owner_id,
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()["n"], 0)
            self.assertEqual(unmapped_count(conn, "conn-1"), 2)
            rows = list_connection_accounts(conn, "conn-1")
            self.assertEqual({r["source_label"] for r in rows},
                             {"CHECKING ···1111", "CREDIT CARD ···4103"})
            self.assertTrue(all(not r["mapped"] for r in rows))

    def test_the_account_currency_is_recorded_and_its_verdict_travels_with_the_row(self):
        # Recorded before any mapping decision so the mapping grid can warn rather than let the user create
        # an account whose transactions are all discarded. The *verdict* is computed server-side so the
        # client never has to know which currencies the ledger can hold.
        with database.get_db() as conn:
            record_provider_accounts(conn, connection_id="conn-1", accounts=[
                {"external_account_id": "ext-usd", "name": "Checking", "currency": "USD"},
                {"external_account_id": "ext-eur", "name": "Travel", "currency": "EUR"},
                {"external_account_id": "ext-none", "name": "Quiet"},
            ])
            rows = {r["external_account_id"]: r for r in list_connection_accounts(conn, "conn-1")}
        self.assertEqual(rows["ext-eur"]["provider_currency"], "EUR")
        self.assertFalse(rows["ext-eur"]["currency_supported"])
        self.assertTrue(rows["ext-usd"]["currency_supported"])
        # A provider that states nothing is not thereby suspect: the field is optional, so absence means
        # "not stated". Rejecting the account would discard real data over a formatting gap.
        self.assertIsNone(rows["ext-none"]["provider_currency"])
        self.assertTrue(rows["ext-none"]["currency_supported"])

    def test_a_refresh_updates_a_currency_that_changed(self):
        # `provider_currency` is provider-reported detail, not a user decision, so it is overwritten by a
        # refresh like the other provider_* columns — an account redenominated at the bank must not keep
        # being judged on a stale value.
        with database.get_db() as conn:
            record_provider_accounts(conn, connection_id="conn-1", accounts=[
                {"external_account_id": "ext-1", "name": "Travel", "currency": "EUR"},
            ])
            record_provider_accounts(conn, connection_id="conn-1", accounts=[
                {"external_account_id": "ext-1", "name": "Travel", "currency": "USD"},
            ])
            row = list_connection_accounts(conn, "conn-1")[0]
        self.assertEqual(row["provider_currency"], "USD")
        self.assertTrue(row["currency_supported"])

    def test_provider_label_falls_back_when_name_or_mask_missing(self):
        with database.get_db() as conn:
            record_provider_accounts(conn, connection_id="conn-1", accounts=[
                {"external_account_id": "ext-bare", "name": None, "official_name": None,
                 "type": None, "subtype": None, "mask": None},
            ])
            row = next(r for r in conn.execute(
                "SELECT * FROM connection_account WHERE external_account_id = 'ext-bare'"))
            # No name and no mask: the external id is the last resort, so the label is never empty
            # (an empty source value would collide with a single-account CSV's "" and silently merge
            # two unrelated sources' coverage).
            self.assertEqual(provider_account_label(row), "ext-bare")

    # ---- modes ---------------------------------------------------------

    def test_existing_adopts_the_account_and_creates_nothing(self):
        with database.get_db() as conn:
            self._existing_account(conn, "acct-csv", "Northgate Voyager")
            self._record(conn)
            result = self._apply(conn, {"ext-card": {"mode": "existing", "target_account_id": "acct-csv"}})

            self.assertEqual(result["linked"], ["acct-csv"])
            self.assertEqual(result["created"], [])
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()["n"], 1)
            acc = conn.execute("SELECT * FROM account WHERE id = 'acct-csv'").fetchone()
            self.assertEqual(acc["external_account_id"], "ext-card")
            self.assertEqual(acc["connection_id"], "conn-1")
            # The account is provider-fed now, whatever created it.
            self.assertEqual(acc["provider"], "plaid")

    def test_existing_makes_the_receiving_account_its_own_compare_target(self):
        # Mapping onto an account means the coverage the ladder should consult is that account's own,
        # so the compare target is the account itself and the label counts as an explicit alias.
        with database.get_db() as conn:
            self._existing_account(conn, "acct-csv", "Northgate Voyager")
            self._record(conn)
            self._apply(conn, {"ext-card": {"mode": "existing", "target_account_id": "acct-csv"}})
            inputs = dedupe_inputs_for_connection(conn, "conn-1")

            label = "CREDIT CARD ···4103"
            self.assertEqual(inputs["account_by_source_value"], {label: "acct-csv"})
            self.assertEqual(inputs["compare_targets"], {label: "acct-csv"})
            self.assertIn(label, inputs["alias_values"])

    def test_group_nests_under_the_parent_but_is_not_an_alias(self):
        # A sibling in a linked group is a DIFFERENT physical account, so it gets the group's compare
        # target (exact-hash matches resolve across the group, as a CSV import's group attachment does)
        # but NOT alias status — an alias would let the coverage rules fire across the pair and
        # over-collapse genuinely distinct rows.
        with database.get_db() as conn:
            self._existing_account(conn, "acct-parent", "Northgate Voyager")
            self._record(conn)
            result = self._apply(conn, {"ext-card": {"mode": "group", "target_account_id": "acct-parent"}})

            new_id = result["created"][0]
            self.assertEqual(conn.execute(
                "SELECT parent_account_id FROM account WHERE id = ?", (new_id,)
            ).fetchone()["parent_account_id"], "acct-parent")

            inputs = dedupe_inputs_for_connection(conn, "conn-1")
            self.assertEqual(inputs["compare_targets"], {"CREDIT CARD ···4103": "acct-parent"})
            self.assertEqual(inputs["alias_values"], set())

    def test_group_nests_under_the_target_s_root_not_a_child_target(self):
        # The grouping model is one level deep — every scope is `COALESCE(parent_account_id, id)` — so
        # nesting under an account that is itself a child would put the row in a scope nothing else
        # resolves to. Picking a child means picking its group.
        with database.get_db() as conn:
            self._existing_account(conn, "acct-root", "Northgate Voyager")
            self._existing_account(conn, "acct-child", "Old Statement Card")
            conn.execute("UPDATE account SET parent_account_id = 'acct-root' WHERE id = 'acct-child'")
            self._record(conn)
            result = self._apply(conn, {"ext-card": {"mode": "group", "target_account_id": "acct-child"}})

            self.assertEqual(conn.execute(
                "SELECT parent_account_id FROM account WHERE id = ?", (result["created"][0],)
            ).fetchone()["parent_account_id"], "acct-root")

    def test_compare_is_not_a_mapping_mode(self):
        # Removed deliberately: "keep a separate account, but hard-dedupe it against an existing one"
        # had no analogue anywhere else in the app and asserted two accounts were the same physical
        # account while keeping them apart. 'existing' says that properly; 'group' says "related".
        self.assertNotIn("compare", MAPPING_MODES)
        with database.get_db() as conn:
            self._existing_account(conn, "acct-csv", "Northgate Voyager")
            self._record(conn)
            result = self._apply(conn, {"ext-card": {"mode": "compare", "target_account_id": "acct-csv"}})
            self.assertEqual(result["created"], [])
            self.assertFalse(result["changed"])
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()["n"], 1)

    def test_new_creates_a_plain_account_with_no_relationship(self):
        with database.get_db() as conn:
            self._record(conn)
            result = self._apply(conn, {"ext-checking": {"mode": "new", "name": "My Checking"}})

            new_id = result["created"][0]
            acc = conn.execute("SELECT * FROM account WHERE id = ?", (new_id,)).fetchone()
            self.assertEqual(acc["name"], "My Checking")
            self.assertEqual(acc["mask"], "1111")
            self.assertIsNone(acc["parent_account_id"])
            self.assertEqual(dedupe_inputs_for_connection(conn, "conn-1")["alias_values"], set())

    # ---- skip, the decision only this table can hold -------------------

    def test_skip_creates_no_account_and_is_excluded_from_dedupe_inputs(self):
        with database.get_db() as conn:
            self._record(conn)
            self._apply(conn, {"ext-checking": {"mode": "skip"}})

            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()["n"], 0)
            inputs = dedupe_inputs_for_connection(conn, "conn-1")
            self.assertEqual(inputs["source_values"], [])

    def test_skip_survives_a_refresh_accounts_pass(self):
        # The regression this table exists to prevent: without a remembered decision, every refresh
        # re-creates an account the user already rejected.
        with database.get_db() as conn:
            self._record(conn)
            self._apply(conn, {"ext-checking": {"mode": "skip"}})
            upsert_connection_accounts(
                conn, connection_id="conn-1", provider="plaid", institution="Northgate",
                accounts=PROVIDER_ACCOUNTS, default_owner_id=self.owner_id,
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()["n"], 0)
            row = conn.execute(
                "SELECT mapping_mode FROM connection_account WHERE external_account_id = 'ext-checking'"
            ).fetchone()
            self.assertEqual(row["mapping_mode"], "skip")

    # ---- idempotence and remapping -------------------------------------

    def test_reapplying_an_unchanged_mapping_creates_no_second_account(self):
        with database.get_db() as conn:
            self._record(conn)
            first = self._apply(conn, {"ext-card": {"mode": "new", "name": "Card"}})
            second = self._apply(conn, {"ext-card": {"mode": "new", "name": "Card"}})

            self.assertEqual(len(first["created"]), 1)
            self.assertEqual(second["created"], [], "re-application must adopt, not duplicate")
            self.assertFalse(second["changed"])
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()["n"], 1)

    def test_switching_a_linked_account_to_group_nests_the_account_it_already_had(self):
        # A provider account already adopted onto a local account carries that account's synced
        # history. Choosing 'group' later changes how it is GROUPED, not which account it is —
        # creating a fresh one would strand every transaction already synced under the old one, on an
        # account with no provider linkage left to bring them back.
        with database.get_db() as conn:
            self._existing_account(conn, "acct-plaid", "CREDIT CARD", provider="plaid")
            conn.execute("UPDATE account SET external_account_id = 'ext-card', connection_id = 'conn-1'"
                         " WHERE id = 'acct-plaid'")
            self._existing_account(conn, "acct-parent", "Northgate Voyager")
            self._record(conn)

            self._apply(conn, {"ext-card": {"mode": "group", "target_account_id": "acct-parent"}})

            self.assertEqual(conn.execute(
                "SELECT parent_account_id FROM account WHERE id = 'acct-plaid'"
            ).fetchone()["parent_account_id"], "acct-parent")
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()["n"], 2)

    def test_refresh_reapplies_group_parent_after_the_account_is_gone(self):
        # A restore rolls back accounts but never connections. Re-applying must rebuild the same
        # relationship, which is only possible because the target is stored on the mapping row rather
        # than inferred from the account it produced.
        with database.get_db() as conn:
            self._existing_account(conn, "acct-parent", "Northgate Voyager")
            self._record(conn)
            created = self._apply(conn, {"ext-card": {"mode": "group", "target_account_id": "acct-parent"}})["created"][0]
            conn.execute("DELETE FROM account WHERE id = ?", (created,))

            upsert_connection_accounts(
                conn, connection_id="conn-1", provider="plaid", institution="Northgate",
                accounts=PROVIDER_ACCOUNTS, default_owner_id=self.owner_id,
            )
            rebuilt = conn.execute(
                "SELECT * FROM account WHERE external_account_id = 'ext-card'"
            ).fetchone()
            self.assertIsNotNone(rebuilt, "refresh must rebuild the account the mapping describes")
            self.assertEqual(rebuilt["parent_account_id"], "acct-parent")

    def test_remapping_to_a_different_account_moves_the_provider_handle(self):
        # account.external_account_id is UNIQUE, so a remap must release the handle from the old
        # account first or the update trips the constraint.
        with database.get_db() as conn:
            self._existing_account(conn, "acct-a", "Account A")
            self._existing_account(conn, "acct-b", "Account B")
            self._record(conn)
            self._apply(conn, {"ext-card": {"mode": "existing", "target_account_id": "acct-a"}})
            result = self._apply(conn, {"ext-card": {"mode": "existing", "target_account_id": "acct-b"}})

            self.assertTrue(result["changed"])
            self.assertIsNone(conn.execute(
                "SELECT external_account_id FROM account WHERE id = 'acct-a'").fetchone()["external_account_id"])
            self.assertEqual(conn.execute(
                "SELECT external_account_id FROM account WHERE id = 'acct-b'").fetchone()["external_account_id"],
                "ext-card")

    def test_unknown_external_id_is_ignored_rather_than_inventing_an_account(self):
        with database.get_db() as conn:
            self._record(conn)
            result = self._apply(conn, {"ext-nope": {"mode": "new", "name": "Ghost"}})
            self.assertEqual(result["created"], [])
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()["n"], 0)


class GroupingAnExistingAccountTests(_MappingFixture):
    """Grouping an account Luma already has is a merge, and a group choice is acted on once: applying the
    stored mapping again leaves the account wherever the user has since put it."""

    def _parents(self):
        with database.get_db() as conn:
            return {r["id"]: r["parent_account_id"] for r in conn.execute("SELECT id, parent_account_id FROM account")}

    def _stored(self):
        with database.get_db() as conn:
            row = conn.execute("SELECT mapping_mode, target_account_id FROM connection_account"
                               " WHERE external_account_id = 'ext-card'").fetchone()
            return row["mapping_mode"], row["target_account_id"]

    def _refresh(self):
        with database.get_db() as conn:
            upsert_connection_accounts(
                conn, connection_id="conn-1", provider="plaid", institution="Northgate",
                accounts=PROVIDER_ACCOUNTS, default_owner_id=self.owner_id,
            )

    def _save(self, mode, target=None):
        return connections_router.set_connection_account_map("conn-1", connections_router.AccountMappingRequest(
            mappings={"ext-card": {"mode": mode, "target_account_id": target}}))

    def _created_in_a_group(self):
        with database.get_db() as conn:
            self._existing_account(conn, "acct-parent", "Northgate Voyager")
            self._record(conn)
            return self._apply(
                conn, {"ext-card": {"mode": "group", "target_account_id": "acct-parent"}})["created"][0]

    def _synced_account(self, **kw):
        """`acct-own`, already fed by the connection, beside `acct-parent`."""
        with database.get_db() as conn:
            self._existing_account(conn, "acct-own", "CREDIT CARD", provider="plaid", **kw)
            conn.execute("UPDATE account SET external_account_id = 'ext-card', connection_id = 'conn-1'"
                         " WHERE id = 'acct-own'")
            self._existing_account(conn, "acct-parent", "Northgate Voyager")
            self._record(conn)

    def test_a_refresh_leaves_a_detached_account_detached(self):
        account = self._created_in_a_group()
        detach_account(account)
        self._refresh()
        self.assertIsNone(self._parents()[account])
        self.assertEqual(self._stored(), ("new", None))

    def test_a_refresh_keeps_a_group_whose_primary_was_changed(self):
        account = self._created_in_a_group()
        make_primary(account)
        self._refresh()
        self.assertEqual(self._parents(), {account: None, "acct-parent": account})
        self.assertEqual([a["id"] for a in list_accounts(include_children=False, include_trashed=False)], [account])

    def test_a_choice_stored_before_the_account_moved_does_not_move_it_back(self):
        # A ledger from before the stored choice followed the account still names the old group.
        account = self._created_in_a_group()
        make_primary(account)
        with database.get_db() as conn:
            conn.execute("UPDATE connection_account SET mapping_mode = 'group', target_account_id = 'acct-parent'"
                         " WHERE external_account_id = 'ext-card'")
        self._refresh()
        self._save("group", "acct-parent")
        self.assertEqual(self._parents(), {account: None, "acct-parent": account})

    def test_a_detached_account_can_be_grouped_again(self):
        account = self._created_in_a_group()
        detach_account(account)
        self._save("group", "acct-parent")
        self.assertEqual(self._parents()[account], "acct-parent")

    def test_choosing_an_account_of_its_own_instead_takes_it_out_of_the_group(self):
        account = self._created_in_a_group()
        with database.get_db() as conn:
            # Removed by the group as a duplicate, which the detach reverses.
            for txn_id, on in (("kept", "acct-parent"), ("copy", account)):
                conn.execute("INSERT INTO txn (id, account_id, amount, merchant_name, raw_name, date)"
                             " VALUES (?, ?, 20, 'Hardware Depot', 'HARDWARE DEPOT', '2026-05-01')", (txn_id, on))
            conn.execute("UPDATE txn SET trashed_at = datetime('now'), rejection_reason = 'duplicate_confirmed',"
                         " dedupe_resolved_by = 'auto_merge', suspect_duplicate_of = 'kept' WHERE id = 'copy'")
        self._save("new")
        self.assertIsNone(self._parents()[account])
        with database.get_db() as conn:
            self.assertIsNone(conn.execute("SELECT trashed_at FROM txn WHERE id = 'copy'").fetchone()[0])

    def test_saving_the_mapping_leaves_a_merge_made_on_the_accounts_page(self):
        self._synced_account()
        self._save("new")
        attach_account("acct-own", AccountAttachRequest(parent_account_id="acct-parent"))
        self._save("new")
        self.assertEqual(self._parents()["acct-own"], "acct-parent")

    def test_grouping_an_account_with_members_brings_them_along(self):
        self._synced_account()
        with database.get_db() as conn:
            self._existing_account(conn, "acct-member", "Old card")
            set_account_parent(conn, ["acct-member"], "acct-own")
        self._save("group", "acct-parent")
        self.assertEqual(self._parents(),
                         {"acct-own": "acct-parent", "acct-member": "acct-parent", "acct-parent": None})

    def test_what_a_merge_refuses_is_refused_and_changes_nothing(self):
        self._synced_account(type="depository")
        before = self._parents(), self._stored()
        for target in ("acct-parent", "acct-own"):    # another type; the account itself
            with self.assertRaises(HTTPException) as refused:
                self._save("group", target)
            self.assertEqual(refused.exception.status_code, 400)
            self.assertEqual((self._parents(), self._stored()), before)

    def test_it_drops_a_distinct_accounts_answer(self):
        from backend.services.duplicate_detection import record_account_pair_distinct
        self._synced_account()
        with database.get_db() as conn:
            record_account_pair_distinct(conn, "acct-own", "acct-parent")
        self._save("group", "acct-parent")
        with database.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM account_pair_distinct").fetchone()[0], 0)

    def test_joining_another_owner_s_group_applies_that_owner_s_rules(self):
        self._synced_account()
        with database.get_db() as conn:
            conn.execute("INSERT INTO owner (id, name) VALUES ('sam', 'Sam')")
            conn.execute("UPDATE account SET owner_id = 'sam' WHERE id = 'acct-own'")
            conn.execute("UPDATE account SET owner_id = ? WHERE id = 'acct-parent'", (database.SHARED_OWNER_ID,))
            conn.execute("INSERT INTO category (id, name) VALUES ('household', 'Household')")
            conn.execute("INSERT INTO category (id, parent_id, name) VALUES ('supplies', 'household', 'Supplies')")
            conn.execute("INSERT INTO category_rule (id, category_id, keyword, owner_id)"
                         " VALUES ('r', 'supplies', 'hardware', ?)", (database.SHARED_OWNER_ID,))
            conn.execute("INSERT INTO txn (id, account_id, amount, merchant_name, raw_name, date)"
                         " VALUES ('t', 'acct-own', 20, 'Hardware Depot', 'HARDWARE DEPOT', '2026-05-01')")
        self._save("group", "acct-parent")
        with database.get_db() as conn:
            self.assertEqual(conn.execute("SELECT category_id FROM txn").fetchone()["category_id"], "supplies")

    def test_groups_are_kept_one_level_deep(self):
        with database.get_db() as conn:
            for account_id in ("a", "b", "c"):
                self._existing_account(conn, account_id, account_id)
            set_account_parent(conn, ["b"], "a")
            for moving, parent in ((["a"], "a"), (["c"], "b"), (["a"], "c")):
                with self.assertRaises(ValueError):
                    set_account_parent(conn, moving, parent)


class ReplacedProviderAccountTests(_MappingFixture):
    """A provider that reissues an account's id after the bank is re-linked on its side reports the same
    account twice over a connection's life: the old row stays, and the user maps the new one onto the
    account the old one fed. A local account takes one provider account, so one of the two must be retired
    and the other must hold the handle sync resolves rows by."""

    def _reissued(self, conn, old_mode="existing"):
        # The old id was mapped long ago and holds the account's handle; the new id has just appeared.
        self._existing_account(conn, "acct-chk", "Household Checking", type="depository")
        record_provider_accounts(conn, connection_id="conn-1", accounts=[
            {"external_account_id": "old-chk", "name": "EVERYDAY CHECKING (5150)"},
        ])
        if old_mode == "existing":
            self._apply(conn, {"old-chk": {"mode": "existing", "target_account_id": "acct-chk"}})
        else:
            conn.execute("DELETE FROM account WHERE id = 'acct-chk'")
            self._apply(conn, {"old-chk": {"mode": "new", "name": "Household Checking"}})
        conn.execute(
            "UPDATE connection_account SET coverage_start_date = '2024-01-01', coverage_through_date = '2026-10-01'"
        )
        record_provider_accounts(conn, connection_id="conn-1", accounts=[
            {"external_account_id": "new-chk", "name": "EVERYDAY CHECKING (5150)"},
        ])
        return conn.execute("SELECT account_id FROM connection_account WHERE external_account_id = 'old-chk'"
                            ).fetchone()["account_id"]

    def _row(self, conn, external_id):
        return conn.execute(
            "SELECT * FROM connection_account WHERE connection_id = 'conn-1' AND external_account_id = ?",
            (external_id,),
        ).fetchone()

    def _holder(self, conn, account_id):
        return conn.execute("SELECT external_account_id FROM account WHERE id = ?", (account_id,)
                            ).fetchone()["external_account_id"]

    def _listed(self, conn, external_id, day):
        conn.execute(
            "UPDATE connection_account SET last_listed_at = ? WHERE external_account_id = ?", (day, external_id),
        )

    def _both_claim(self, conn, account_id):
        # The stored shape a save made before claims were settled: both rows point at the account.
        conn.execute(
            "UPDATE connection_account SET mapping_mode = 'existing', account_id = ?, target_account_id = ?, "
            "history_complete = 1 WHERE external_account_id = 'new-chk'",
            (account_id, account_id),
        )

    def test_mapping_the_new_id_retires_the_old_one_whatever_order_the_dialog_sends(self):
        # The dialog sends every row it lists, the old one included, in an order nothing chose.
        for order in (("old-chk", "new-chk"), ("new-chk", "old-chk")):
            with self.subTest(order=order), database.get_db() as conn:
                conn.execute("SAVEPOINT reissue")
                account_id = self._reissued(conn)
                choice = {"mode": "existing", "target_account_id": account_id}
                self._apply(conn, {e: choice for e in order})

                self.assertEqual(self._holder(conn, account_id), "new-chk")
                old = self._row(conn, "old-chk")
                self.assertEqual((old["mapping_mode"], old["account_id"], old["replaced_by"]),
                                 ("skip", None, "new-chk"))
                self.assertEqual([r["external_account_id"] for r in list_connection_accounts(conn, "conn-1")],
                                 ["new-chk"])
                conn.execute("ROLLBACK TO reissue")
                conn.execute("RELEASE reissue")

    def test_an_old_row_that_created_its_account_does_not_create_a_second_one(self):
        for order in (("old-chk", "new-chk"), ("new-chk", "old-chk")):
            with self.subTest(order=order), database.get_db() as conn:
                conn.execute("SAVEPOINT reissue")
                account_id = self._reissued(conn, old_mode="new")
                choices = {"old-chk": {"mode": "new", "name": "Household Checking"},
                           "new-chk": {"mode": "existing", "target_account_id": account_id}}
                self._apply(conn, {e: choices[e] for e in order})

                self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM account").fetchone()["n"], 1)
                self.assertEqual(self._holder(conn, account_id), "new-chk")
                self.assertEqual(self._row(conn, "old-chk")["replaced_by"], "new-chk")
                conn.execute("ROLLBACK TO reissue")
                conn.execute("RELEASE reissue")

    def test_two_new_ids_onto_one_account_at_once_are_refused_and_nothing_changes(self):
        with database.get_db() as conn:
            self._existing_account(conn, "acct-chk", "Household Checking", type="depository")
            self._record(conn)
            choice = {"mode": "existing", "target_account_id": "acct-chk"}
            with self.assertRaises(SharedAccountClaim):
                self._apply(conn, {"ext-checking": choice, "ext-card": choice})
            self.assertIsNone(self._holder(conn, "acct-chk"))
            self.assertEqual(unmapped_count(conn, "conn-1"), 2)

    def test_a_pull_hands_a_stored_pair_to_the_id_the_provider_still_lists(self):
        # The dead id holds the handle, so the new id's rows have been dropped on every pull while its
        # history walk recorded coverage over them.
        with database.get_db() as conn:
            account_id = self._reissued(conn)
            self._both_claim(conn, account_id)
            self._listed(conn, "old-chk", "2026-11-01")
            record_listed_accounts(conn, "conn-1", [{"external_account_id": "new-chk", "start": "x", "end": "y"}])

            self.assertEqual(resolve_shared_account_claims(conn, "conn-1"), 1)
            self.assertEqual(self._holder(conn, account_id), "new-chk")
            self.assertEqual(self._row(conn, "old-chk")["replaced_by"], "new-chk")
            new = self._row(conn, "new-chk")
            self.assertEqual((new["coverage_start_date"], new["coverage_through_date"], new["history_complete"]),
                             (None, None, 0))

    def test_a_holder_listed_alongside_the_other_keeps_the_account(self):
        # Both ids still listed — an institution reported under its old and new name at once. The one
        # already feeding the account keeps it, rather than the account switching to the other's rows.
        with database.get_db() as conn:
            account_id = self._reissued(conn)
            self._both_claim(conn, account_id)
            self._listed(conn, "old-chk", "2026-11-18")
            self._listed(conn, "new-chk", "2026-11-18")

            resolve_shared_account_claims(conn, "conn-1")
            self.assertEqual(self._holder(conn, account_id), "old-chk")
            self.assertEqual(self._row(conn, "new-chk")["replaced_by"], "old-chk")
            self.assertEqual(self._row(conn, "old-chk")["coverage_start_date"], "2024-01-01")

    def test_with_no_listing_nothing_is_retired_and_the_holder_keeps_the_handle_in_any_order(self):
        # Nothing stored says which id is live — a provider that lists nothing, or no pull since the column
        # existed — so neither is retired on a guess, and a save naming them in either order leaves the
        # handle where it was.
        for order in (("old-chk", "new-chk"), ("new-chk", "old-chk")):
            with self.subTest(order=order), database.get_db() as conn:
                conn.execute("SAVEPOINT reissue")
                account_id = self._reissued(conn)
                self._both_claim(conn, account_id)
                choice = {"mode": "existing", "target_account_id": account_id}
                self._apply(conn, {e: choice for e in order})
                self.assertEqual(resolve_shared_account_claims(conn, "conn-1"), 0)

                self.assertEqual(self._holder(conn, account_id), "old-chk")
                self.assertIsNone(self._row(conn, "old-chk")["replaced_by"])
                self.assertIsNone(self._row(conn, "new-chk")["replaced_by"])
                conn.execute("ROLLBACK TO reissue")
                conn.execute("RELEASE reissue")

    def test_a_refresh_keeps_a_replaced_account_retired(self):
        with database.get_db() as conn:
            account_id = self._reissued(conn)
            self._apply(conn, {"new-chk": {"mode": "existing", "target_account_id": account_id}})
            upsert_connection_accounts(
                conn, connection_id="conn-1", provider="plaid", institution="Northgate",
                accounts=[{"external_account_id": "old-chk", "name": "EVERYDAY CHECKING (5150)"},
                          {"external_account_id": "new-chk", "name": "EVERYDAY CHECKING (5150)"}],
                default_owner_id=self.owner_id,
            )
            self.assertEqual(self._row(conn, "old-chk")["replaced_by"], "new-chk")
            self.assertEqual(self._holder(conn, account_id), "new-chk")

    def test_moving_the_winner_elsewhere_hands_back_the_account_it_replaced(self):
        # Retirement is a consequence of the winner feeding the account; once it stops, the old row shows
        # again, as skipped, for the user to decide about.
        with database.get_db() as conn:
            account_id = self._reissued(conn)
            self._apply(conn, {"new-chk": {"mode": "existing", "target_account_id": account_id}})
            self._apply(conn, {"new-chk": {"mode": "skip"}})
            old = self._row(conn, "old-chk")
            self.assertEqual((old["mapping_mode"], old["replaced_by"]), ("skip", None))
            self.assertEqual(len(list_connection_accounts(conn, "conn-1")), 2)


class AccountsAwaitingHistoryTests(unittest.TestCase):
    """Which accounts still hold no history — derived from coverage rather than tracked separately.

    Every account present during a history pull came away with a `coverage_start_date`, so a mapped account
    that still has none either joined the connection later or has never been backfilled. Both want the same
    thing, so no flag has to be set anywhere and nothing can drift out of step with the data.
    """

    def setUp(self):
        self._stack = _isolated_db()
        self.data_path = self._stack.__enter__()
        with database.get_db() as conn:
            conn.execute(
                "INSERT INTO connection (id, provider, external_id, institution) "
                "VALUES ('conn-1','simplefin','sfin_x','SimpleFIN Bridge')"
            )
            conn.execute(
                "INSERT INTO account (id, name, display_name, type, owner_id) "
                "VALUES ('acct-1','A','A','credit', (SELECT id FROM owner LIMIT 1))"
            )

    def tearDown(self):
        self._stack.__exit__(None, None, None)

    def _row(self, conn, external_id, *, mode, coverage, account_id="acct-1"):
        conn.execute(
            "INSERT INTO connection_account (connection_id, external_account_id, account_id, "
            "mapping_mode, coverage_start_date) VALUES ('conn-1', ?, ?, ?, ?)",
            (external_id, account_id, mode, coverage),
        )

    def _awaiting(self, conn):
        return connections_router._accounts_awaiting_history(conn, "conn-1")

    def test_a_mapped_account_with_no_coverage_is_awaiting_history(self):
        with database.get_db() as conn:
            self._row(conn, "simplefin:old", mode="new", coverage="2026-02-01")
            self._row(conn, "simplefin:new", mode="new", coverage=None)
            self.assertEqual(self._awaiting(conn), ["simplefin:new"])

    def test_an_account_that_already_has_coverage_is_not(self):
        with database.get_db() as conn:
            self._row(conn, "simplefin:old", mode="new", coverage="2026-02-01")
            self.assertEqual(self._awaiting(conn), [])

    def test_a_skipped_account_is_never_awaiting_history(self):
        # Nothing to fill: `skip` means the user declined it a destination.
        with database.get_db() as conn:
            self._row(conn, "simplefin:skipped", mode="skip", coverage=None, account_id=None)
            self.assertEqual(self._awaiting(conn), [])

    def test_an_undecided_account_is_not_awaiting_history_either(self):
        # It has nowhere to put transactions yet; the mapping decision comes first.
        with database.get_db() as conn:
            self._row(conn, "simplefin:undecided", mode=None, coverage=None, account_id=None)
            self.assertEqual(self._awaiting(conn), [])


if __name__ == "__main__":
    unittest.main()


class KeepSeparateIsAnAnswerTests(_MappingFixture):
    """The "Possible duplicate account?" chooser's third option, and why discarding it was the bug.

    The chooser asks the account-identity question at the only moment it can be answered cheaply: before
    any rows exist, with both account names on screen. Two of its three answers were persisted as
    relationships ('existing' adopts, 'group' nests) and the third — "Keep separate" — recorded nothing.
    So a user who had just declared two accounts different was asked the same question again as soon as
    the data landed, once per coincidence, as a pile of flagged transactions.
    """

    def _distinct_pairs(self, conn):
        return [(r["account_id_low"], r["account_id_high"])
                for r in conn.execute("SELECT * FROM account_pair_distinct").fetchall()]

    def test_keep_separate_is_recorded_as_a_distinct_pair(self):
        with database.get_db() as conn:
            self._existing_account(conn, "acct-existing", "Voyager Unlimited")
            self._record(conn)
            result = self._apply(conn, {
                "ext-card": {"mode": "new", "name": "Voyager (new)",
                             "distinct_from_account_ids": ["acct-existing"]},
            })
            created = result["created"][0]
            self.assertEqual(result["distinct_pairs"], 1)
            self.assertEqual(self._distinct_pairs(conn), [tuple(sorted([created, "acct-existing"]))])

    def test_the_assertion_survives_re_applying_the_same_mapping(self):
        # A connection's mapping is revisited, not applied once, and the second pass reuses the account
        # rather than creating another. The assertion must not be lost or duplicated by that.
        with database.get_db() as conn:
            self._existing_account(conn, "acct-existing", "Voyager Unlimited")
            self._record(conn)
            choice = {"mode": "new", "name": "Voyager (new)",
                      "distinct_from_account_ids": ["acct-existing"]}
            first = self._apply(conn, {"ext-card": choice})
            self._apply(conn, {"ext-card": choice})
            self.assertEqual(len(self._distinct_pairs(conn)), 1)
            self.assertEqual(self._distinct_pairs(conn),
                             [tuple(sorted([first["created"][0], "acct-existing"]))])

    def test_every_ruled_out_candidate_is_recorded_not_just_one(self):
        # The reason this is a list. The row shows every account the value could already be, and "give it
        # its own account" answers the question about all of them at once. Recording one pair left the
        # rest to come back as flagged transactions — the exact bug this whole mechanism exists to stop,
        # surviving in the case where the user was shown the most to rule out.
        with database.get_db() as conn:
            self._existing_account(conn, "acct-one", "Voyager Unlimited")
            self._existing_account(conn, "acct-two", "Voyager Unlimited 2")
            self._existing_account(conn, "acct-three", "Voyager Rise")
            self._record(conn)
            result = self._apply(conn, {
                "ext-card": {"mode": "new", "name": "Voyager (new)",
                             "distinct_from_account_ids": ["acct-one", "acct-two", "acct-three"]},
            })
            created = result["created"][0]
            self.assertEqual(result["distinct_pairs"], 3)
            self.assertEqual(
                sorted(self._distinct_pairs(conn)),
                sorted(tuple(sorted([created, other])) for other in ("acct-one", "acct-two", "acct-three")),
            )

    def test_a_repeated_or_self_referential_candidate_is_ignored(self):
        # The list is assembled in the browser from what the row rendered, so it is not guaranteed clean.
        # A duplicate must not be counted twice, a blank must not count at all, and the new account naming
        # *itself* must not produce a self-pair — `record_account_pair_distinct` refuses that one anyway,
        # but silently, so a miscount would be the only trace it had been attempted.
        #
        # `distinct_pairs` counts assertions in force, not rows inserted: re-applying a mapping re-asserts
        # the same pair idempotently (INSERT OR IGNORE) and still reports it, which is why the count here
        # is 1 rather than 0 on the second pass and the table is what pins "no duplicate row".
        with database.get_db() as conn:
            self._existing_account(conn, "acct-existing", "Voyager Unlimited")
            self._record(conn)
            first = self._apply(conn, {
                "ext-card": {"mode": "new", "name": "Voyager (new)",
                             "distinct_from_account_ids": ["acct-existing"]},
            })
            created = first["created"][0]
            again = self._apply(conn, {
                "ext-card": {"mode": "new", "name": "Voyager (new)",
                             "distinct_from_account_ids": ["acct-existing", "acct-existing", created, ""]},
            })
            self.assertEqual(again["distinct_pairs"], 1,
                             "one real pair — the repeat, the blank and the self-reference add nothing")
            self.assertEqual(len(self._distinct_pairs(conn)), 1)

    def test_the_other_answers_record_no_assertion(self):
        # 'existing' and 'group' are statements that the accounts ARE related, so a distinctness claim
        # alongside them would contradict the mode itself; 'skip' has no account to make one about.
        with database.get_db() as conn:
            self._existing_account(conn, "acct-existing", "Voyager Unlimited")
            self._record(conn)
            self._apply(conn, {
                "ext-card": {"mode": "existing", "target_account_id": "acct-existing",
                             "distinct_from_account_ids": ["acct-existing"]},
                "ext-checking": {"mode": "skip", "distinct_from_account_ids": ["acct-existing"]},
            })
            self.assertEqual(self._distinct_pairs(conn), [])

    def test_it_suppresses_the_flags_the_answer_was_about(self):
        # The whole point, end to end: with the answer recorded, the sweep that would have raised the
        # pile of flagged transactions finds the pair already settled and raises nothing.
        from backend.services.duplicate_detection import mark_import_suspects
        with database.get_db() as conn:
            self._existing_account(conn, "acct-existing", "Voyager Unlimited")
            self._record(conn)
            created = self._apply(conn, {
                "ext-card": {"mode": "new", "name": "Voyager (new)",
                             "distinct_from_account_ids": ["acct-existing"]},
            })["created"][0]
            conn.execute(
                "INSERT INTO import_batch (id, filename, row_count) VALUES ('batch-1', 'f.csv', 0)")
            for n, (day, amount) in enumerate((("2025-10-01", -10.0), ("2025-10-02", -20.0))):
                conn.execute(
                    "INSERT INTO txn (id, account_id, amount, merchant_name, raw_name, date,"
                    " is_pending) VALUES (?,?,?,?,?,?,0)",
                    (f"old-{n}", "acct-existing", amount, "P", "P", day),
                )
                conn.execute(
                    "INSERT INTO txn (id, account_id, amount, merchant_name, raw_name, date,"
                    " is_pending, import_batch_id) VALUES (?,?,?,?,?,?,0,'batch-1')",
                    (f"new-{n}", created, amount, "P", "P", day),
                )
            self.assertEqual(mark_import_suspects(conn, "batch-1"), 0,
                             "the user already answered this question at mapping time")
