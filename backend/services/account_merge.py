# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Merging an account into another's group and taking it out again: what is refused, and everything that changes.

Shared by the Accounts page and by a connection mapping that groups an account Luma already has or gives it
back an account of its own, because both say the same thing about the accounts and have to leave the same
state behind.

For a merge the caller asks `merge_refusal` before it writes anything, then calls `merge_into_group` inside its
transaction. Two things remain the caller's: comparing the group's rows for duplicates (a merge scans the
group, a mapping re-judges the whole connection), and, once committed, `settle_account_change` for the
accounts returned.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from backend.db.database import SHARED_OWNER_ID
from backend.services.account_groups import set_account_parent
from backend.services.account_settings_followups import accounts_with_changed_settings, applied_settings
from backend.services.duplicate_detection import (
    clear_account_pair_distinct_for_merge, restore_auto_merged_after_detach,
)
from backend.services.group_root_change import move_series_keys


def _account(conn: sqlite3.Connection, account_id: str):
    return conn.execute(
        "SELECT id, name, display_name, type, owner_id, parent_account_id, trashed_at FROM account WHERE id = ?",
        (account_id,),
    ).fetchone()


def group_member_ids(conn: sqlite3.Connection, account_id: str) -> list[str]:
    """What a merge of this account moves: the account, then its members when it is a root."""
    return [r["id"] for r in conn.execute(
        """SELECT id FROM account WHERE id = ? OR parent_account_id = ?
           ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, id""",
        (account_id, account_id, account_id),
    )]


def merge_refusal(conn: sqlite3.Connection, account_id: str, parent_id: str) -> Optional[str]:
    """Why these two existing accounts cannot be merged, in the user's terms, or None when they can."""
    account, parent = _account(conn, account_id), _account(conn, parent_id)
    if account["trashed_at"] or parent["trashed_at"]:
        return "Restore trashed accounts before regrouping them"
    if account["id"] == parent["id"]:
        return "An account cannot be merged into itself"
    if parent["parent_account_id"]:
        return "Only top-level accounts can accept merged children"
    # Owners are compatible if they match exactly, or if either account belongs to the shared owner.
    source_owner = (account["owner_id"] or "").strip()
    parent_owner = (parent["owner_id"] or "").strip()
    if source_owner != parent_owner and SHARED_OWNER_ID not in (source_owner, parent_owner):
        return "Only accounts with the same owner can be merged"
    if (account["type"] or "").strip().lower() != (parent["type"] or "").strip().lower():
        return "Only accounts with the same type can be merged"
    return None


def merge_into_group(conn: sqlite3.Connection, account_id: str, parent_id: str) -> list[str]:
    """Move the account, and its members when it is a root, under the root `parent_id`. Returns the accounts
    whose rows now answer to different settings, for `settle_account_change` after the commit."""
    account, parent = _account(conn, account_id), _account(conn, parent_id)
    moving = group_member_ids(conn, account_id)
    before = applied_settings(conn, moving)
    set_account_parent(conn, moving, parent_id)
    # A whole group merged in takes the target's root, and its series keys go with it. A member moved out
    # of another group takes none: they stay with the group it left (`services/group_root_change.py`).
    if not account["parent_account_id"]:
        move_series_keys(conn, account_id, parent_id)
    conn.executemany(
        "UPDATE account SET display_name = ? WHERE id = ?",
        [(parent["display_name"] or parent["name"], member_id) for member_id in moving],
    )
    # The user may have said these accounts were distinct; the merge contradicts that, so it wins.
    clear_account_pair_distinct_for_merge(conn, [*moving, parent_id])
    return accounts_with_changed_settings(conn, before)


def detach_from_group(conn: sqlite3.Connection, account_id: str) -> tuple[list[str], int]:
    """Take a member out of its group, restoring its rows that the merge confirmed as duplicates of the group's.
    Returns the accounts to settle, as `merge_into_group` does, and how many rows were restored."""
    account = _account(conn, account_id)
    # Read before the account leaves: the rows it was matched against are on the accounts that stay.
    root = account["parent_account_id"]
    remaining = [i for i in group_member_ids(conn, root) if i != account_id] if root else []
    before = applied_settings(conn, [account_id])
    set_account_parent(conn, [account_id], None)
    conn.execute("UPDATE account SET display_name = name, trashed_at = NULL WHERE id = ?", (account_id,))
    restored = restore_auto_merged_after_detach(conn, account_id, remaining)
    return accounts_with_changed_settings(conn, before), restored
