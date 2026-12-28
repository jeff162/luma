# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Account-group identity — resolving an account reference to the group it belongs to *now*.

Merging account B into account A is deliberately non-destructive: it sets `B.parent_account_id = A`
and moves nothing. B's rows stay on B, and every row elsewhere that named B still names B — which is
exactly what lets `detach` reverse the merge. The group's identity is therefore its **root**,
`COALESCE(parent_account_id, id)`, and any account id is a reference into a graph that can change
under it.

That gives every account comparison two sides, and they must be resolved the same way:

  * the **row side** — the account a transaction sits on — which queries resolve with
    :func:`effective_account_id_sql`;
  * the **stored side** — an account id persisted in some *other* table as a matching scope
    (`category_rule.account_id`, `recurring_series.account_id`, `amazon_funding_map.funding_account_id`)
    — which must be resolved at read time, through :func:`effective_account_id` or the same SQL.

Comparing a raw stored id against a resolved row side is the failure this module exists to prevent.
It does not raise, log, or show anything: after the merge no transaction resolves to the stored child
any more, so the reference simply stops selecting rows. A rule quietly stops firing; an Amazon order
quietly stops finding its charge. The damage is proportional to how long it goes unnoticed, and
nothing about the stored row looks wrong when you read it.

**Resolve at read time; never repoint stored ids at merge time.** Rewriting references when the merge
happens would make the merge irreversible in exactly the way the parent/child model was designed to
avoid — detach restores the account but could not restore references that were rewritten away. The
one place repointing *is* correct is `reassign_account_references` (`services/account_references.py`),
where the account row is about to be deleted for good and the merge is no longer reversible.

**Deliberate exception.** Not every stored account id is a matching scope. `account_tag` attaches a
tag to one specific account row, and a merged child's own tags are *meant* to lie dormant until it is
detached (see `docs/architecture.md` → tags); that reference is resolved on the row side only. The
distinction to apply when adding a column that holds an account id: does it name a **scope to match
rows against** (resolve it) or a **specific account row** (leave it raw)? `tests/test_account_group_
references.py` makes that choice explicit and fails until a new column is classified.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Iterable, Optional


def effective_account_id_sql(account_expr: str) -> str:
    """The group root of `account_expr` as a SQL scalar — the canonical form of this comparison.

    `account_expr` is any SQL expression yielding an account id (`t.account_id`, `cr.account_id`, a
    bare `?`). Written as a correlated subquery rather than a join so it can be dropped into a WHERE
    clause, a projection, or a query that has no `account` join to hang `COALESCE(a.parent_account_id,
    a.id)` on. Where a query *does* already join the account it is comparing, that join form is
    equivalent and cheaper; both are the same one-level resolution, since the schema keeps groups one
    level deep (regrouping flattens rather than nesting — see `docs/data-model.md`).
    """
    return f"COALESCE((SELECT parent_account_id FROM account WHERE id = {account_expr}), {account_expr})"


def group_account_ids(conn: sqlite3.Connection, root_ids: Iterable[str]) -> list[str]:
    """Every account in the groups `root_ids` name, to select their rows from a large table with
    `t.account_id IN (?, …)`, which reads only those rows through the account index.

    Read first and bound as values rather than written as a subquery, because SQLite costs
    `IN (SELECT …)` as a couple of dozen values whatever it returns. Once each account holds more than a
    few percent of the ledger, that guess makes reading every transaction look cheaper than reading one
    group's, and the planner does. Given the ids, it knows how many accounts it is asked for. Comparing a
    joined account's root, `COALESCE(a.parent_account_id, a.id) = ?`, is worse still: it can only be
    tested after the join, so it always reads every row."""
    roots = sorted({str(root) for root in root_ids if root})
    if not roots:
        return []
    return [row[0] for row in conn.execute(
        f"SELECT id FROM account WHERE COALESCE(parent_account_id, id) IN ({','.join('?' * len(roots))}) "
        "ORDER BY id", roots)]


def group_accounts_sql(roots: str) -> str:
    """Every account in the groups `roots` selects (`= ?`, `IN (?, ?)`), as a subquery for
    `t.account_id IN ...`, for a filter built without a connection (the transaction facets).

    The planner does not know how many accounts the subquery returns, so it may read the whole table
    rather than the group's rows; :func:`group_account_ids` is the form to use where a connection is at
    hand. On a copy of a real ledger with ten times its history, the facet reads (the list, the trends and
    the summaries) took no longer this way than through the account index, since most of their cost is
    elsewhere. A facet read that turns out otherwise is the reason to give the facets a connection."""
    return f"(SELECT id FROM account WHERE COALESCE(parent_account_id, id) {roots})"


def group_owner_sql(account_expr: str) -> str:
    """The owner of the group `account_expr` belongs to, as a SQL scalar: its root's owner, which is a
    transaction's owner (`docs/data-model.md` -> *Owners*). A member's own `owner_id` lies dormant until
    it is detached, as its other root-read settings do. `account_expr` must not be a bare column of an
    `account` row in the enclosing query, which the subquery's own `account` would capture; alias it."""
    return f"(SELECT owner_id FROM account WHERE id = {effective_account_id_sql(account_expr)})"


def joined_group_owner_sql(member: str = "a", parent: str = "p") -> str:
    """:func:`group_owner_sql` for a query that already joins the row's account as `member` and its parent
    as `parent` (a LEFT JOIN on `member.parent_account_id`). Not a COALESCE: an unowned root owns its
    members' rows too."""
    return f"CASE WHEN {member}.parent_account_id IS NULL THEN {member}.owner_id ELSE {parent}.owner_id END"


def owners_compatible(shared_owner_id: Optional[str], a: Optional[str], b: Optional[str]) -> bool:
    """Whether rows owned by `a` and `b` can be one person's money: the same owner, either the shared owner
    (`shared_owner_id`, from `get_shared_owner_id`), or either unowned, which says nothing about whose it is.
    For matching across accounts; merging accounts has its own, stricter rule."""
    if a is None or b is None or a == b:
        return True
    return shared_owner_id is not None and shared_owner_id in (a, b)


def owners_compatible_sql(owner_expr: str, owner_id: Optional[str],
                          shared_owner_id: Optional[str]) -> tuple[str, list]:
    """:func:`owners_compatible` as a SQL condition on `owner_expr` (a group owner, as
    :func:`joined_group_owner_sql` gives it) against `owner_id`, with its parameters."""
    if owner_id is None or owner_id == shared_owner_id:
        return "1", []
    return (f"({owner_expr} IS NULL OR {owner_expr} = ? OR {owner_expr} = ?)",
            [owner_id, shared_owner_id])


def owner_accounts_sql(owner_count: int, unowned: bool = False) -> str:
    """Every account whose group is owned by one of `owner_count` owners bound as parameters, or by no one
    where `unowned`, as a subquery for `t.account_id IN ...`, for a filter built without a connection; see
    :func:`group_accounts_sql` for what that costs."""
    owned = [f"r.owner_id IN ({','.join('?' * owner_count)})"] if owner_count else []
    if unowned:
        owned.append("r.owner_id IS NULL")
    return ("(SELECT m.id FROM account m JOIN account r ON r.id = COALESCE(m.parent_account_id, m.id) "
            f"WHERE {' OR '.join(owned) or '0'})")


def effective_account_id(conn: sqlite3.Connection, account_id: Optional[str]) -> Optional[str]:
    """The group root of one account id, or None for a blank id. An id with no `account` row is
    returned unchanged — a dangling reference is the caller's business, not this function's, and
    silently turning it into None would hide it.

    Walks the parent chain with a visited set rather than reading one level: the schema keeps groups
    flat, so the walk normally terminates in one step, but a corrupt parent loop must not hang a
    request.
    """
    current = str(account_id or "").strip()
    if not current:
        return None
    seen: set[str] = set()
    while current not in seen:
        seen.add(current)
        row = conn.execute("SELECT parent_account_id FROM account WHERE id = ?", (current,)).fetchone()
        if not row or not row["parent_account_id"]:
            return current
        current = str(row["parent_account_id"])
    return current


def effective_account_ids(conn: sqlite3.Connection, account_ids: Iterable[Optional[str]]) -> dict:
    """`{account id → group root}` for many ids in one query. Ids with no row map to themselves, as in
    :func:`effective_account_id`; blanks are dropped."""
    ids = [str(a).strip() for a in dict.fromkeys(account_ids) if str(a or "").strip()]
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    resolved = {
        r["id"]: r["eff"]
        for r in conn.execute(
            f"""SELECT id, COALESCE(parent_account_id, id) AS eff
                FROM   account
                WHERE  id IN ({placeholders})""",
            ids,
        ).fetchall()
    }
    return {a: resolved.get(a, a) for a in ids}


def account_group_member_ids(conn: sqlite3.Connection, account_ids: Iterable[Optional[str]]) -> set:
    """Every account id in the groups the given ids belong to — each id's root plus that root's
    children. For the callers that must express the scope as `t.account_id IN (...)` (an id list built
    ahead of the query) rather than as an effective-account comparison in the WHERE clause. Prefer the
    comparison form where a query can use it: it needs no expansion and cannot go stale between the
    expansion and the query."""
    roots = set(effective_account_ids(conn, account_ids).values())
    if not roots:
        return set()
    placeholders = ",".join("?" * len(roots))
    rows = conn.execute(
        f"""SELECT id FROM account
            WHERE  id IN ({placeholders}) OR parent_account_id IN ({placeholders})""",
        [*roots, *roots],
    ).fetchall()
    return {r["id"] for r in rows} | roots


def set_account_parent(conn: sqlite3.Connection, account_ids: Iterable[str], parent_id: Optional[str]) -> list[str]:
    """Place accounts under `parent_id`, or take them out of their group when it is None. Every write of
    `account.parent_account_id` goes through here. Returns the ids whose group changed.

    Changing an account's group changes the effective account of every row on it, and recurring detection
    reads that twice: as a series' account scope, and as the test that a movement runs between two
    different accounts. Neither is confined to payees a scoped rescan could name, so a change to an
    account that holds transactions owes a full recurring scan, which the caller settles after commit.

    Raises when the result would not be one level deep. Every scope is `COALESCE(parent_account_id, id)`, so an
    account that is its own parent, or a member with members, drops out of the lists that start from the roots.

    A connection's stored choice to group the account follows it (`_mapping_follows_group`).
    """
    ids = [i for i in dict.fromkeys(account_ids) if i]
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    if parent_id is not None:
        if parent_id in ids:
            raise ValueError(f"account {parent_id} cannot be its own parent")
        if conn.execute("SELECT 1 FROM account WHERE id = ? AND parent_account_id IS NOT NULL",
                        (parent_id,)).fetchone():
            raise ValueError(f"account {parent_id} is a group member and cannot have members")
        if conn.execute(
            f"SELECT 1 FROM account WHERE parent_account_id IN ({placeholders}) AND id NOT IN ({placeholders})",
            [*ids, *ids],
        ).fetchone():
            raise ValueError("a group's root cannot become a member while its own members stay under it")
    changed = [
        r["id"] for r in conn.execute(
            f"SELECT id FROM account WHERE id IN ({placeholders}) AND parent_account_id IS NOT ?",
            [*ids, parent_id],
        ).fetchall()
    ]
    if not changed:
        return []
    conn.executemany("UPDATE account SET parent_account_id = ? WHERE id = ?", [(parent_id, i) for i in changed])
    _mapping_follows_group(conn, changed, parent_id)
    placeholders = ",".join("?" * len(changed))
    if conn.execute(f"SELECT 1 FROM txn WHERE account_id IN ({placeholders}) LIMIT 1", changed).fetchone():
        from backend.services.recurring_detection import owe_full_recurring_scan  # lazy: it imports this module
        owe_full_recurring_scan(conn)
    return changed


def _mapping_follows_group(conn: sqlite3.Connection, account_ids: list[str], parent_id: Optional[str]) -> None:
    """Keep a connection's `group` choice true to where its account now is, whichever page moved it. The choice
    is what rebuilds the account after a restore and what the mapping screen shows and saves again, so one left
    naming a group the account has since left would put it back there."""
    placeholders = ",".join("?" * len(account_ids))
    conn.execute(
        f"""UPDATE connection_account SET mapping_mode = ?, target_account_id = ?
            WHERE  mapping_mode = 'group' AND account_id IN ({placeholders})""",
        ["group" if parent_id else "new", parent_id, *account_ids],
    )


# The group's own settings. Each is read from the root, so a member's copy lies dormant until it is the root
# (`closed_on` is the exception: a member's own close is live, but a closed member is never made the root, so
# its copy is always empty when this applies).
ROOT_SETTINGS = ("owner_id", "exclude_from_balance_totals", "balance_totals_from", "wallet_match_text", "closed_on",
                 "skip_balance_reconcile")


def make_root(conn: sqlite3.Connection, account_id: str) -> Optional[str]:
    """Make a group member the group's root, and return the root it replaced; None when it is not a member.

    Only the group's shape changes: every other member, the old root included, becomes the new root's direct
    child, and no row moves, so no duplicate pairing changes. The group keeps its settings, because the new
    root takes the old root's (`ROOT_SETTINGS` and its tags) and leaves its own with the old root, where they
    lie dormant as a member's do; making the old root the root again restores both exactly. The group takes
    the new root's name, since a root's display name is its own name.
    """
    row = conn.execute("SELECT parent_account_id, name FROM account WHERE id = ?", (account_id,)).fetchone()
    old_root = row["parent_account_id"] if row else None
    if not old_root:
        return None
    others = [r["id"] for r in conn.execute(
        "SELECT id FROM account WHERE parent_account_id = ? AND id <> ?", (old_root, account_id))]
    set_account_parent(conn, [account_id], None)
    set_account_parent(conn, [old_root, *others], account_id)

    columns = ", ".join(ROOT_SETTINGS)
    assignments = ", ".join(f"{column} = ?" for column in ROOT_SETTINGS)
    old_settings = tuple(conn.execute(f"SELECT {columns} FROM account WHERE id = ?", (old_root,)).fetchone())
    new_settings = tuple(conn.execute(f"SELECT {columns} FROM account WHERE id = ?", (account_id,)).fetchone())
    conn.execute(f"UPDATE account SET {assignments} WHERE id = ?", (*old_settings, account_id))
    conn.execute(f"UPDATE account SET {assignments} WHERE id = ?", (*new_settings, old_root))

    tags = {
        account: [r["tag_id"] for r in conn.execute("SELECT tag_id FROM account_tag WHERE account_id = ?", (account,))]
        for account in (old_root, account_id)
    }
    conn.execute("DELETE FROM account_tag WHERE account_id IN (?, ?)", (old_root, account_id))
    conn.executemany("INSERT INTO account_tag (account_id, tag_id) VALUES (?, ?)",
                     [(account_id, tag) for tag in tags[old_root]] + [(old_root, tag) for tag in tags[account_id]])

    conn.execute("UPDATE account SET display_name = ? WHERE id = ? OR parent_account_id = ?",
                 (row["name"], account_id, account_id))
    return old_root


def replace_account_token(text: str, old_id: str, new_id: str) -> str:
    """`text` with each `:`- or `|`-delimited field equal to `old_id` replaced by `new_id`: the form a key
    that embeds an account id takes (`transfer:<from>:<to>`, a series fingerprint `payee|category|account`).
    Only whole fields match, so an id that happens to appear inside a payee name is left alone."""
    return re.sub(rf"(?<=[:|]){re.escape(old_id)}(?=[:|]|$)", new_id, text)
