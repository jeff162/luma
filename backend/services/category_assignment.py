# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Which categories something can be filed into: an active category, never a group.

A row filed in a deleted category still counts, under a name the Categories page does not show, and one filed in
a group is in no category a report breaks the group into. So every path that takes a category from a request asks
`require_assignable_category`, and one that puts back a category saved earlier asks `live_categorization`, since
the category may have been deleted meanwhile (`docs/data-model.md` → *Categories*).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Optional

from fastapi import HTTPException

from backend.json_utils import safe_json_dict
from backend.services.categorizer import FEATURE_OWNED_CATEGORY_SOURCES, category_lock_for


def _category(conn: sqlite3.Connection, category_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT parent_id, is_active FROM category WHERE id = ?", (category_id,)).fetchone()


def require_assignable_category(conn: sqlite3.Connection, category_id: Optional[str]) -> None:
    """Refuse a category nothing can be filed into. No category at all is the caller's to judge."""
    if not category_id:
        return
    row = _category(conn, category_id)
    if not row:
        raise HTTPException(status_code=404, detail="Category not found")
    if row["parent_id"] is None:
        raise HTTPException(status_code=400, detail="Choose a category, not a group.")
    if not row["is_active"]:
        raise HTTPException(status_code=400, detail="That category has been deleted. Choose another.")


def live_categorization(conn: sqlite3.Connection, saved: dict) -> tuple[Optional[str], Optional[str], int]:
    """The `(category_id, category_source, category_overridden)` to write when putting `saved` back. A category
    deleted since leaves the row uncategorized and unlocked, as the delete would have left it."""
    category_id, source = saved.get("category_id"), saved.get("category_source")
    if category_id:
        row = _category(conn, category_id)
        if not row or not row["is_active"]:
            return None, None, 0
    return category_id, source, category_lock_for(source, saved.get("category_overridden"))


def _repointed(value, gone: set, replacement: Optional[str]):
    """`value` with every category in `gone` that a saved categorization names moved to `replacement`, or cleared."""
    if isinstance(value, list):
        return [_repointed(item, gone, replacement) for item in value]
    if not isinstance(value, dict):
        return value
    moved = {key: _repointed(item, gone, replacement) for key, item in value.items()}
    if moved.get("category_id") in gone:
        moved["category_id"] = replacement
        # A split allocation has no source of its own, and a split, a refund or a held row keeps the one it has,
        # as the live row does.
        if "category_source" in moved and moved["category_source"] not in FEATURE_OWNED_CATEGORY_SOURCES:
            moved["category_source"] = "rule" if replacement else None
            moved["category_overridden"] = 0
    return moved


def repoint_saved_categories(conn: sqlite3.Connection, category_ids, replacement: Optional[str]) -> None:
    """Make the category a link keeps for a row follow a category that is being deleted. A link saves what its row
    held so it can put it back (`services/link_kinds.py`), and the row would otherwise return to the deleted one."""
    gone = set(category_ids)
    for link in conn.execute("SELECT id, metadata_json FROM txn_link WHERE metadata_json LIKE '%category_id%'").fetchall():
        saved = safe_json_dict(link["metadata_json"])
        moved = _repointed(saved, gone, replacement)
        if moved != saved:
            conn.execute("UPDATE txn_link SET metadata_json = ? WHERE id = ?", (json.dumps(moved), link["id"]))
