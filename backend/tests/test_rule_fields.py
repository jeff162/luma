"""
Every condition and action a rule can have is considered everywhere one of them could be forgotten.

`services/rule_fields.py` lists them. A new `category_rule` column fails here until it is in one of its lists,
and a new condition or action fails until it has a case below. Each case is then run through the places that
have to consider it: whether the rule does anything, collision merges, the stale-rule date, the checkup's offer
to delete a rule, and reverting a deleted rule's transactions. All data is fabricated.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from backend.db.database import get_db, init_db, reset_current_db_path, set_current_db_path
from backend.routers.import_export.rule_suggestion_actions import _ActionEffects, _settle_rule_conflict
from backend.routers.recurring import suppress_series
from backend.routers.rules import (
    RuleCreate, RuleUpdate, _rule_affected_txn_ids, cleanup_candidates, create_rule_core, delete_rule,
    update_rule_core,
)
from backend.services import rule_alerts, rule_conflicts
from backend.services.categorizer import recategorize_all
from backend.services.recurring_detection import scan_and_store
from backend.services.rule_fields import (
    MATCH_CONDITIONS, OTHER_COLUMNS, RULE_ACTIONS, live_rule_with_matcher, rule_has_action, rule_tag_ids,
)
from backend.services.rule_overlaps import find_rule_overlaps
from backend.services.transaction_tags import list_visible_transaction_tags

# What a rule taking only this action is created with.
ACTIONS = {
    "category": {"category_id": "cat-a"},
    "rename": {"clean_name": "Market"},
    "tags": {"tag_ids": ["tag-a"]},
    "recurring": {"is_recurring": True},
    "alert": {"alert": True, "alert_message": "Look at this"},
}

# (broader rule, narrower rule, a transaction only the narrower one matches). Apart from the condition named,
# the narrower rule sits inside the broader one, so a check that ignores the condition calls it surplus.
_BROAD, _NARROW = {"keyword": "northgate"}, {"keyword": "northgate prime"}
ESCAPES = {
    "keyword": ({"keyword": "harborline"}, _NARROW, {}),
    "match_expr": ({"keyword": "", "clauses": ["northgate", "harborline"]}, _NARROW, {}),
    "owner_id": ({**_BROAD, "owner_id": "own-b"}, _NARROW, {}),
    "account_id": ({**_BROAD, "account_id": "acc-b"}, _NARROW, {}),
    "account_type": ({**_BROAD, "account_type": "depository"}, _NARROW, {}),
    "amount_min": ({**_BROAD, "amount_min": 50}, _NARROW, {}),
    "amount_max": ({**_BROAD, "amount_max": 5}, _NARROW, {}),
    "debit_credit": ({**_BROAD, "debit_credit": "credit"}, _NARROW, {}),
    "match_source_text": (_BROAD, {**_NARROW, "match_source_text": True},
                          {"name": "POS 1234", "source_text": "northgate prime"}),
}


class RuleFieldsTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self._fresh()

    def _fresh(self):
        self.databases = getattr(self, "databases", 0) + 1
        self.db_path = Path(self.tempdir.name) / f"rules-{self.databases}.db"
        init_db(str(self.db_path))
        with self._db() as conn:
            group = conn.execute("SELECT id FROM category WHERE system_key = 'unassigned'").fetchone()["id"]
            for category_id in ("cat-a", "cat-b"):
                conn.execute("INSERT INTO category (id, parent_id, name) VALUES (?, ?, ?)",
                             (category_id, group, category_id))
            for owner_id in ("own-a", "own-b"):
                conn.execute("INSERT INTO owner (id, name) VALUES (?, ?)", (owner_id, owner_id))
            for account_id, kind, owner_id in (("acc-a", "credit", "own-a"), ("acc-b", "depository", "own-b")):
                conn.execute("INSERT INTO account (id, provider, name, display_name, type, owner_id) "
                             "VALUES (?, 'manual', ?, ?, ?, ?)", (account_id, account_id, account_id, kind, owner_id))
            for tag_id in ("tag-a", "tag-b"):
                conn.execute("INSERT INTO tag (id, name, color) VALUES (?, ?, '#888888')", (tag_id, tag_id))

    @contextmanager
    def _path(self):
        token = set_current_db_path(str(self.db_path))
        try:
            yield
        finally:
            reset_current_db_path(token)

    @contextmanager
    def _db(self):
        with self._path(), get_db() as conn:
            yield conn

    def _rule(self, *, on_existing="reject", **fields) -> dict:
        with self._db() as conn:
            return create_rule_core(conn, RuleCreate(**{"keyword": "northgate", **fields}), on_existing)

    def _txn(self, name="NORTHGATE PRIME 0412", source_text=None) -> str:
        with self._db() as conn:
            conn.execute(
                """INSERT INTO txn (id, account_id, date, amount, merchant_name, display_name, display_name_source,
                                    raw_name, import_evidence_json)
                   VALUES ('t1', 'acc-a', date('now', '-10 days'), 20, ?, ?, 'import', ?, ?)""",
                (name, name, name, json.dumps({"description": {"value": source_text}}) if source_text else None))
        return "t1"

    def _row_in(self, conn, rule_id):
        return conn.execute("SELECT * FROM category_rule WHERE id = ?", (rule_id,)).fetchone()

    def _row(self, rule_id):
        with self._db() as conn:
            return self._row_in(conn, rule_id)

    def _findings(self) -> list[dict]:
        with self._db() as conn:
            return find_rule_overlaps(conn)["findings"]

    # --- The lists are complete --------------------------------------------------------------------

    def test_every_rule_column_is_declared(self):
        with self._db() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(category_rule)")}
        declared = [*MATCH_CONDITIONS, *OTHER_COLUMNS, *(c for action in RULE_ACTIONS for c in action.columns)]
        self.assertEqual(len(declared), len(set(declared)), "a column is declared twice")
        self.assertEqual(columns, set(declared),
                         "Declare a new category_rule column in backend/services/rule_fields.py")

    def test_every_action_and_condition_has_a_case_here(self):
        self.assertEqual(set(ACTIONS), {action.name for action in RULE_ACTIONS})
        self.assertEqual(set(ESCAPES), set(MATCH_CONDITIONS))

    # --- Actions -----------------------------------------------------------------------------------

    def test_a_rule_with_one_action_has_an_action_and_without_it_has_none(self):
        for name, fields in ACTIONS.items():
            with self.subTest(name):
                self._fresh()
                rule_id = self._rule(**fields)["id"]
                with self._db() as conn:
                    rule, tags = self._row(rule_id), rule_tag_ids(conn, rule_id)
                self.assertTrue(rule_has_action(rule, tags))
                self.assertFalse(rule_has_action(rule, tags, without=name))

    def test_a_merge_carries_every_action_to_the_surviving_rule(self):
        base = {"tag_ids": ["tag-b"]}
        for name, fields in ACTIONS.items():
            with self.subTest(name):
                self._fresh()
                survivor = self._rule(**base)["id"]
                edited = self._rule(keyword="northgate prime", **{**base, **fields})["id"]
                with self._db() as conn:
                    result, _, _ = update_rule_core(conn, edited, RuleUpdate(keyword="northgate"), on_existing="merge")
                    self.assertEqual((result["status"], result["relation"]), ("merged", "mergeable"))
                    action = next(a for a in RULE_ACTIONS if a.name == name)
                    rule = conn.execute("SELECT * FROM category_rule WHERE id = ?", (survivor,)).fetchone()
                    self.assertTrue(action.is_set(rule, set(rule_tag_ids(conn, survivor)) - {"tag-b"}))

    def test_replacing_a_rule_from_a_suggestion_carries_every_action(self):
        for name, fields in ACTIONS.items():
            with self.subTest(name):
                self._fresh()
                existing = self._rule(category_id="cat-b", tag_ids=["tag-b"])["id"]
                proposed = RuleCreate(**{"keyword": "northgate", "category_id": "cat-a", **fields})
                with self._db() as conn:
                    conflict = create_rule_core(conn, proposed, "merge")
                    self.assertEqual(conflict["status"], "conflict")
                    replaced = _settle_rule_conflict(
                        conn, "s1", None, proposed, conflict, replace_existing=True,
                        summary={"replaced": 0, "conflicts": [], "reconciled_rule_ids": []}, effects=_ActionEffects({}))
                    self.assertEqual(replaced, existing)
                    rule, tags = self._row_in(conn, existing), set(rule_tag_ids(conn, existing))
                self.assertEqual(rule["category_id"], "cat-a")
                self.assertIn("tag-b", tags)
                action = next(a for a in RULE_ACTIONS if a.name == name)
                self.assertTrue(action.is_set(rule, tags - {"tag-b"}))
                if name == "alert":
                    self.assertEqual(rule["alert_message"], fields["alert_message"])

    def test_every_action_counts_as_the_rule_being_used(self):
        for name, fields in ACTIONS.items():
            with self.subTest(name):
                self._fresh()
                rule_id = self._rule(**fields)["id"]
                txn_id = self._txn()
                self._arrive(txn_id)
                self.assertIsNotNone(self._row(rule_id)["last_effect_date"])
                with self._path():
                    self.assertEqual(cleanup_candidates("2000-01-01")["count"], 0)

    def test_deleting_and_reverting_a_rule_undoes_every_action(self):
        for name, fields in ACTIONS.items():
            with self.subTest(name):
                self._fresh()
                txn_id = self._txn()
                before = self._shown(txn_id)
                rule_id = self._rule(**fields)["id"]
                self._arrive(txn_id)
                self.assertNotEqual(self._shown(txn_id), before)
                with self._path():
                    delete_rule(rule_id, reconcile=True)
                self.assertEqual(self._shown(txn_id), before)

    def _arrive(self, txn_id):
        """What an arriving row goes through: the rules, their alerts and the recurring series."""
        with self._db() as conn:
            recategorize_all(conn)
            rule_alerts.record_arrivals(conn, [txn_id])
            scan_and_store(conn)

    def _shown(self, txn_id) -> dict:
        with self._db() as conn:
            row = conn.execute("SELECT category_id, category_source, display_name, display_name_source, "
                               "recurring_series_id FROM txn WHERE id = ?", (txn_id,)).fetchone()
            return {**dict(row), "tags": [t["id"] for t in list_visible_transaction_tags(conn, txn_id)],
                    "alerts": len(rule_alerts.open_alerts(conn))}

    def test_the_checkup_offers_no_rule_whose_action_would_be_lost(self):
        base = {"tag_ids": ["tag-b"]}
        for name, fields in ACTIONS.items():
            with self.subTest(name):
                self._fresh()
                self._txn()
                self._rule(**base)
                extra = {**fields, "tag_ids": ["tag-b", *fields.get("tag_ids", [])]}
                narrow = self._rule(keyword="northgate prime", **extra)["id"]
                self.assertNotIn(narrow, [f["removable_rule_id"] for f in self._findings()])

    def test_the_checkup_never_offers_a_rule_that_owns_a_series(self):
        # Both track one, so neither lacks the action, but each series has its own name and cadence.
        self._txn()
        self._rule(category_id="cat-a", is_recurring=True)
        self._rule(keyword="northgate prime", category_id="cat-a", is_recurring=True)
        findings = self._findings()
        self.assertEqual([f["kind"] for f in findings], ["matcher_nesting"])
        self.assertIsNone(findings[0]["removable_rule_id"])

    def test_a_series_marked_not_recurring_keeps_a_rule_that_still_does_something(self):
        for name, fields in ACTIONS.items():
            with self.subTest(name):
                self._fresh()
                rule_id = self._rule(**{**fields, "is_recurring": True})["id"]
                with self._db() as conn:
                    series_id = conn.execute("SELECT id FROM recurring_series").fetchone()["id"]
                with self._path():
                    suppress_series(series_id)
                trashed = self._row(rule_id)["deleted_at"] is not None
                self.assertEqual(trashed, name == "recurring")

    def test_a_create_that_disagrees_is_a_conflict_even_when_it_adds_a_series(self):
        existing = self._rule(category_id="cat-a")["id"]
        result = self._rule(category_id="cat-b", is_recurring=True, on_existing="merge")
        self.assertEqual((result["status"], result["existing_rule_id"]), ("conflict", existing))
        rule = self._row(existing)
        self.assertEqual((rule["category_id"], rule["is_recurring"]), ("cat-a", 0))

    # --- Conditions --------------------------------------------------------------------------------

    def test_a_rule_inside_another_on_every_condition_is_offered_for_deletion(self):
        self._txn()
        self._rule(category_id="cat-a")
        narrow = self._rule(keyword="northgate prime", category_id="cat-a")["id"]
        self.assertEqual([f["removable_rule_id"] for f in self._findings()], [narrow])

    def test_the_checkup_offers_no_rule_that_escapes_the_other_on_a_condition(self):
        for name, (broad, narrow, row) in ESCAPES.items():
            with self.subTest(name):
                self._fresh()
                txn_id = self._txn(**row)
                broad_id = self._rule(**broad, category_id="cat-a")["id"]
                narrow_id = self._rule(**narrow, category_id="cat-a")["id"]
                with self._db() as conn:
                    self.assertEqual(_rule_affected_txn_ids(conn, self._row(broad_id)), [])
                    self.assertEqual(_rule_affected_txn_ids(conn, self._row(narrow_id)), [txn_id])
                self.assertEqual([f for f in self._findings() if f["removable_rule_id"]], [])

    def test_each_condition_makes_a_different_matcher(self):
        values = {"keyword": "other", "match_expr": '{"op":"and","clauses":[]}', "owner_id": "own-a",
                  "account_id": "acc-a", "account_type": "credit", "amount_min": 1, "amount_max": 9,
                  "debit_credit": "debit", "match_source_text": 1}
        self.assertEqual(set(values), set(MATCH_CONDITIONS))
        rule = self._row(self._rule(category_id="cat-a")["id"])
        with self._db() as conn:
            self.assertEqual(live_rule_with_matcher(conn, rule)["id"], rule["id"])
            self.assertIsNone(live_rule_with_matcher(conn, rule, exclude_id=rule["id"]))
            for name, value in values.items():
                with self.subTest(name):
                    self.assertIsNone(live_rule_with_matcher(conn, {**dict(rule), name: value}))

    # --- Pairs precedence cannot separate ------------------------------------------------------------

    def _merged_account_pair(self, **second) -> list[str]:
        first = self._rule(category_id="cat-a", account_id="acc-a")["id"]
        other = self._rule(account_id="acc-b", **second)["id"]
        with self._db() as conn:
            conn.execute("UPDATE account SET parent_account_id = 'acc-a' WHERE id = 'acc-b'")
        return sorted([first, other])

    def test_rules_on_accounts_since_merged_are_reported_and_recorded(self):
        self._txn()
        pair = self._merged_account_pair(category_id="cat-b")
        finding, = self._findings()
        self.assertEqual((finding["kind"], finding["dismissible"], sorted(finding["rule_ids"])),
                         ("matcher_tie", False, pair))
        with self._db() as conn:
            recategorize_all(conn)
            self.assertEqual([c["kind"] for c in rule_conflicts.open_conflicts(conn)], ["matcher_tie"])
            winner = finding["winner_rule_id"]
            category = conn.execute("SELECT category_id FROM category_rule WHERE id = ?", (winner,)).fetchone()[0]
            self.assertEqual(conn.execute("SELECT category_id FROM txn").fetchone()[0], category)

    def test_rules_differing_only_in_reading_the_import_text_are_reported(self):
        self._rule(category_id="cat-a")
        self._rule(category_id="cat-b", match_source_text=True)
        self.assertEqual([f["kind"] for f in self._findings()], ["matcher_tie"])

    def test_a_tie_that_changes_nothing_is_information_with_one_rule_to_spare(self):
        self._txn()
        self._merged_account_pair(category_id="cat-a")
        finding, = self._findings()
        self.assertEqual((finding["kind"], finding["dismissible"]), ("matcher_tie_benign", True))
        self.assertNotIn(finding["removable_rule_id"], (None, finding["winner_rule_id"]))

    def test_a_priority_or_direction_settles_a_tie(self):
        for settled in ({"priority_level": -1}, {"debit_credit": "debit"}):
            with self.subTest(settled):
                self._fresh()
                self._merged_account_pair(category_id="cat-b", **settled)
                self.assertEqual(self._findings(), [])


if __name__ == "__main__":
    unittest.main()
