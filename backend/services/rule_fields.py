# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
What a rule is made of: the conditions that decide which transactions it matches, and the actions it takes.

Several places have to consider every condition or every action: whether a rule still does anything, whether
two rules are the same rule, whether one could be deleted without a loss. Each reads the lists here instead
of keeping its own, because a list that misses one gives a wrong answer that nothing reports.

- **`MATCH_CONDITIONS`** is the matcher's identity. At most one live rule may hold a given set of values.
- **`RULE_ACTIONS`** is everything a rule does. Tags are kept in `rule_tag`, so a rule is passed here with
  its tag ids alongside.
- **`OTHER_COLUMNS`** is what is neither.

`tests/test_rule_fields.py` fails when a `category_rule` column is in none of them, and holds a case for each
condition and each action that exercises the places above, so adding one means deciding what it does in each.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from backend.services.categorizer import normalize_clean_name

MATCH_CONDITIONS = (
    "keyword", "match_expr", "owner_id", "account_id", "account_type", "amount_min", "amount_max",
    "debit_credit", "match_source_text",
)

# `priority_level` ranks a rule against others and changes neither which rows it matches nor what it does.
OTHER_COLUMNS = ("id", "priority_level", "last_effect_date", "deleted_at", "trashed_series_json", "is_managed")


@dataclass(frozen=True)
class RuleAction:
    """`is_set(rule, tag_ids)` is whether the rule takes this action. `interchangeable(a, b, tags_a, tags_b)`
    is whether either of two rules could stand in for the other as far as this action goes, which is what
    deleting one of them rests on."""
    name: str
    columns: tuple[str, ...]
    is_set: Callable
    interchangeable: Callable


RULE_ACTIONS = (
    RuleAction(
        "category", ("category_id",),
        lambda rule, tags: bool(rule["category_id"]),
        lambda a, b, tags_a, tags_b: a["category_id"] == b["category_id"],
    ),
    RuleAction(
        "rename", ("clean_name",),
        lambda rule, tags: bool(normalize_clean_name(rule["clean_name"])),
        lambda a, b, tags_a, tags_b: normalize_clean_name(a["clean_name"]) == normalize_clean_name(b["clean_name"]),
    ),
    RuleAction(
        "tags", (),
        lambda rule, tags: bool(tags),
        lambda a, b, tags_a, tags_b: set(tags_a) == set(tags_b),
    ),
    # Two recurring rules are not interchangeable: each owns a series of its own, whose name, cadence and
    # removed transactions are the user's and go with the rule.
    RuleAction(
        "recurring", ("is_recurring",),
        lambda rule, tags: bool(rule["is_recurring"]),
        lambda a, b, tags_a, tags_b: not (a["is_recurring"] or b["is_recurring"]),
    ),
    RuleAction(
        "alert", ("alert", "alert_message"),
        lambda rule, tags: bool(rule["alert"]),
        lambda a, b, tags_a, tags_b: (bool(a["alert"]) == bool(b["alert"])
                                      and (a["alert_message"] or "") == (b["alert_message"] or "")),
    ),
)


def rule_has_action(rule, tag_ids: Iterable[str], *, without: Optional[str] = None) -> bool:
    """Does the rule do anything? `without` leaves one action out: would it still, with that one removed?"""
    tags = list(tag_ids or ())
    return any(action.is_set(rule, tags) for action in RULE_ACTIONS if action.name != without)


def rules_interchangeable(a, b, tags_a: Iterable[str], tags_b: Iterable[str]) -> bool:
    """Do the two rules take the same actions, so that deleting either loses nothing on a row both match?"""
    return all(action.interchangeable(a, b, tags_a, tags_b) for action in RULE_ACTIONS)


def rule_tag_ids(conn: sqlite3.Connection, rule_id: str) -> list[str]:
    return [row["tag_id"] for row in conn.execute("SELECT tag_id FROM rule_tag WHERE rule_id = ?", (rule_id,))]


def live_rule_with_matcher(conn: sqlite3.Connection, conditions, *,
                           exclude_id: Optional[str] = None) -> Optional[sqlite3.Row]:
    """The live rule that already holds this matcher, or None. The schema does not enforce one rule per
    matcher, so every write that creates a rule, changes its conditions or brings one back checks here.
    `match_expr` is canonical (`categorizer.build_match_expr`), so the order texts were typed in never
    makes a second rule. `IS` is SQLite's null-safe comparison."""
    where = " AND ".join(f"{column} IS ?" for column in MATCH_CONDITIONS)
    return conn.execute(
        f"SELECT * FROM category_rule WHERE deleted_at IS NULL AND id IS NOT ? AND {where}",
        (exclude_id, *(conditions[column] for column in MATCH_CONDITIONS)),
    ).fetchone()
