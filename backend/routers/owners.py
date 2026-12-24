# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Owners model household attribution across accounts, categories, rules, and reports.

This router maintains the special "Shared" semantics the UI depends on: it is a
built-in bucket rather than a normal user record, and it is collapsed away again
when the household no longer has enough personal owners to make shared ownership meaningful.
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional
import uuid
from backend.db.database import SHARED_OWNER_NAME, ensure_shared_owner, get_db, get_shared_owner_id
from backend.routers.rules import delete_rules_permanently
from backend.services.account_settings_followups import settle_account_change

router = APIRouter()


class OwnerCreate(BaseModel):
    name: str
    color: str = "#6366f1"


class OwnerUpdate(BaseModel):
    name: Optional[str] = None
    color: Optional[str] = None
    # Whether this owner's transactions arrive flagged for review (`services/review_flagging.py`).
    flag_new_for_review: Optional[bool] = None
    # Whether this owner's uncategorized transactions count toward the Tasks reminder (`routers/tasks.py`).
    count_uncategorized_in_tasks: Optional[bool] = None


@router.get("")
def list_owners():
    with get_db() as conn:
        ensure_shared_owner(conn)
        rows = conn.execute(
            """
            SELECT id, name, color, flag_new_for_review, count_uncategorized_in_tasks,
                   CASE WHEN LOWER(name) = LOWER(?) THEN 1 ELSE 0 END AS is_shared
            FROM owner
            ORDER BY CASE WHEN LOWER(name) = LOWER(?) THEN 0 ELSE 1 END, name
            """,
            (SHARED_OWNER_NAME, SHARED_OWNER_NAME),
        ).fetchall()
    return [dict(r) for r in rows]


@router.post("")
def create_owner(body: OwnerCreate):
    if body.name.strip().lower() == SHARED_OWNER_NAME.lower():
        raise HTTPException(status_code=400, detail="Shared is a built-in owner")
    new_id = str(uuid.uuid4())
    with get_db() as conn:
        conn.execute(
            "INSERT INTO owner (id, name, color, flag_new_for_review, count_uncategorized_in_tasks) VALUES (?, ?, ?, 1, 1)",
            (new_id, body.name.strip(), body.color),
        )
    return {"id": new_id, "name": body.name.strip(), "color": body.color, "flag_new_for_review": 1,
            "count_uncategorized_in_tasks": 1}


@router.patch("/{owner_id}")
def update_owner(owner_id: str, body: OwnerUpdate):
    with get_db() as conn:
        row = conn.execute("SELECT id, name FROM owner WHERE id = ?", (owner_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Owner not found")
        # Shared keeps its built-in name and color, but how its rows are flagged and counted is a choice
        # like any other owner's.
        is_shared = row["name"].strip().lower() == SHARED_OWNER_NAME.lower()
        if is_shared and (body.name is not None or body.color is not None):
            raise HTTPException(status_code=400, detail="Shared is a built-in owner")
        if body.flag_new_for_review is not None:
            conn.execute(
                "UPDATE owner SET flag_new_for_review = ? WHERE id = ?",
                (1 if body.flag_new_for_review else 0, owner_id),
            )
        if body.count_uncategorized_in_tasks is not None:
            conn.execute(
                "UPDATE owner SET count_uncategorized_in_tasks = ? WHERE id = ?",
                (1 if body.count_uncategorized_in_tasks else 0, owner_id),
            )
        if body.name is not None:
            if body.name.strip().lower() == SHARED_OWNER_NAME.lower():
                raise HTTPException(status_code=400, detail="Shared is a built-in owner")
            conn.execute("UPDATE owner SET name = ? WHERE id = ?", (body.name.strip(), owner_id))
        if body.color is not None:
            conn.execute("UPDATE owner SET color = ? WHERE id = ?", (body.color, owner_id))
    return {"ok": True}


def _owners_released_by_deleting(conn, owner_id: str) -> list[str]:
    """The owner ids nothing may name once `owner_id` is deleted: the owner, and Shared when at most one
    person would remain, since Shared means something only between several."""
    row = conn.execute("SELECT id, name FROM owner WHERE id = ?", (owner_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Owner not found")
    if row["name"].strip().lower() == SHARED_OWNER_NAME.lower():
        raise HTTPException(status_code=400, detail="Shared is a built-in owner")
    remaining = conn.execute(
        "SELECT COUNT(*) FROM owner WHERE id <> ? AND LOWER(name) <> LOWER(?)", (owner_id, SHARED_OWNER_NAME),
    ).fetchone()[0]
    shared_owner_id = get_shared_owner_id(conn)
    return [owner_id, shared_owner_id] if shared_owner_id and remaining <= 1 else [owner_id]


def _held_by(conn, owner_id: str) -> dict:
    """What deleting the owner releases or removes. A merged account's own owner is dormant, so only the
    accounts shown are counted."""
    return dict(conn.execute(
        """
        SELECT (SELECT COUNT(*) FROM account WHERE owner_id = :o AND parent_account_id IS NULL) AS accounts,
               (SELECT COUNT(*) FROM category_rule WHERE owner_id = :o) AS rules,
               (SELECT COUNT(*) FROM category_rule WHERE owner_id = :o AND deleted_at IS NOT NULL) AS trashed_rules,
               (SELECT COUNT(*) FROM recurring_series rs JOIN category_rule cr ON cr.id = rs.rule_id
                WHERE cr.owner_id = :o) AS recurring_series
        """,
        {"o": owner_id},
    ).fetchone())


@router.get("/{owner_id}/deletion-preview")
def owner_deletion_preview(owner_id: str):
    """What deleting this owner would release and remove, for the confirmation. `shared` is null unless the
    deletion clears Shared too."""
    with get_db() as conn:
        _, *shared = _owners_released_by_deleting(conn, owner_id)
        return {**_held_by(conn, owner_id), "shared": _held_by(conn, shared[0]) if shared else None}


@router.delete("/{owner_id}")
def delete_owner(owner_id: str):
    """Delete an owner. Their accounts are left with no owner. The rules limited to them are deleted, because
    without the owner a rule would apply to everyone's transactions."""
    with get_db() as conn:
        orphaned: list[str] = []
        for released in _owners_released_by_deleting(conn, owner_id):
            orphaned += [r["id"] for r in conn.execute("SELECT id FROM account WHERE owner_id = ?", (released,))]
            conn.execute("UPDATE account SET owner_id = NULL WHERE owner_id = ?", (released,))
            delete_rules_permanently(
                conn, [r["id"] for r in conn.execute("SELECT id FROM category_rule WHERE owner_id = ?", (released,))])
        conn.execute("DELETE FROM owner WHERE id = ?", (owner_id,))
    # The accounts' owner changed, which changes what rules and PayPal pairings see.
    settle_account_change(orphaned)
    return {"ok": True}
