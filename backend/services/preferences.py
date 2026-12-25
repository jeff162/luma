# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
UI/layout preferences storage, in the data DB.

Non-sensitive preferences (page layouts, dashboard tag reports, collapse state, import drafts, …)
live in the data DB's `ui_preference` table keyed by `scope_id` — the authenticated user id (auth
mode) or the local-preference-profile id (local mode). This keeps them with the data they describe
and inside data backups. The control DB keeps only identity/secrets.

Values are stored verbatim (the `/preferences` API JSON-encodes them); this layer does not parse.
"""

from __future__ import annotations

from backend.db import control_database
from backend.db.database import get_db


def get_preferences(scope_id: str) -> dict[str, str]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT pref_key, pref_value FROM ui_preference WHERE scope_id = ?",
            (scope_id,),
        ).fetchall()
    return {row["pref_key"]: row["pref_value"] for row in rows}


def get_preference_values(scope_id: str, pref_keys: tuple[str, ...]) -> dict[str, str]:
    """The stored values of just these keys, for a server-side reader that needs one or two of them."""
    if not pref_keys:
        return {}
    placeholders = ",".join("?" * len(pref_keys))
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT pref_key, pref_value FROM ui_preference WHERE scope_id = ? AND pref_key IN ({placeholders})",
            (scope_id, *pref_keys),
        ).fetchall()
    return {row["pref_key"]: row["pref_value"] for row in rows}


def set_preference(scope_id: str, pref_key: str, pref_value: str) -> None:
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO ui_preference (scope_id, pref_key, pref_value, updated_at)
            VALUES (?, ?, ?, datetime('now'))
            ON CONFLICT(scope_id, pref_key)
            DO UPDATE SET pref_value = excluded.pref_value, updated_at = datetime('now')
            """,
            (scope_id, pref_key, pref_value),
        )


def clear_preferences(scope_id: str) -> None:
    with get_db() as conn:
        conn.execute("DELETE FROM ui_preference WHERE scope_id = ?", (scope_id,))


# The page each person last had open, which the shell returns them to when they next sign in. The key is the
# frontend's (`STARTUP_ROUTE_PREFERENCE_KEY` in `App.jsx`).
STARTUP_ROUTE_PREF_KEY = "ui.startupRoute"


def forget_startup_routes() -> None:
    """Everyone's next sign-in lands on the dashboard. A restore calls this: the page it remembered for the
    person restoring is the restore page, and the one a backup carries is from when it was taken."""
    with get_db() as conn:
        conn.execute("DELETE FROM ui_preference WHERE pref_key = ?", (STARTUP_ROUTE_PREF_KEY,))


# ---------------------------------------------------------------------------
# Ledger-level settings
# ---------------------------------------------------------------------------

# A reserved scope for settings that belong to the *ledger* rather than to a person: one data DB has one
# answer, and every user reads the same one. It is a `ui_preference` scope rather than a `db_meta` key on
# purpose. `db_meta` holds facts about this copy of the database — its identity, schema version, scan
# watermarks — and is deliberately left out of the backup payload, so a value stored there would not come
# across in a restore. These are user-chosen configuration, so they have to ride data backups the way the
# rest of the preferences do.
#
# Reserved rather than merely conventional: the scope is not a user id, so `clear_preferences` (only ever
# called with the caller's own scope) cannot reach it, and resetting one person's layout cannot take a
# household-wide setting with it.
SHARED_SCOPE_ID = "__ledger__"


def keep_preferences_of(conn, user_ids) -> None:
    """Delete the preferences of everyone not in `user_ids`. Preferences are keyed by user id and nothing
    else, so a row for someone who no longer exists can never be read again. The ledger-wide scope is
    not a person and always stays."""
    keep = [SHARED_SCOPE_ID, *user_ids]
    conn.execute(f"DELETE FROM ui_preference WHERE scope_id NOT IN ({', '.join('?' * len(keep))})", keep)


def forget_departed_users() -> None:
    """Delete the preferences of anyone no longer a user. Run at startup: deleting a user takes their
    preferences with it, and this clears what an older version left behind or an interrupted deletion
    missed."""
    with get_db() as conn:
        keep_preferences_of(conn, [user["id"] for user in control_database.list_users()])


# Both halves take the caller's connection. A service reading one of these is normally already inside a
# `get_db()` block, and opening a second connection to the same file from within an open write
# transaction is what SQLite reports as "database is locked" — so the store is read and written on the
# connection the caller already holds rather than on one of its own.
def get_shared_preference(conn, pref_key: str) -> str | None:
    row = conn.execute(
        "SELECT pref_value FROM ui_preference WHERE scope_id = ? AND pref_key = ?",
        (SHARED_SCOPE_ID, pref_key),
    ).fetchone()
    return row["pref_value"] if row else None


def set_shared_preference(conn, pref_key: str, pref_value: str) -> None:
    conn.execute(
        """
        INSERT INTO ui_preference (scope_id, pref_key, pref_value, updated_at)
        VALUES (?, ?, ?, datetime('now'))
        ON CONFLICT(scope_id, pref_key)
        DO UPDATE SET pref_value = excluded.pref_value, updated_at = datetime('now')
        """,
        (SHARED_SCOPE_ID, pref_key, pref_value),
    )
