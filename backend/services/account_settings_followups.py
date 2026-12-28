# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Bring stored results up to date after an account's settings change.

Some results are worked out once, when a row arrives, from the settings of the account it lands on, and
then stored: a rule category (rules can be scoped by owner and account type) and a wallet pairing (which
reads account type, owner and wallet match text). A later edit to those settings leaves them stale, and no
ingest will revisit the rows. Every write that changes an account's type, owner or match text calls `settle_account_change` once it has
committed, and every stored result that reads those settings is brought up to date here — so a new one is
added in this one place rather than at each settings write. A result worked out when read (account groups,
the owner lens) needs nothing here. Merging or detaching an account calls it too for the accounts whose rows
now answer to different settings (`accounts_with_changed_settings`), since a row's owner and match text are
its group's (`docs/data-model.md` → *Owners*, *Type*). Rows moved to another account when theirs is removed
answer to that account's settings, and `settle_moved_rows` does the same for just those rows.

**Wallet pairing runs first**, so a pairing the change releases has its row's category restored before the
rules see it, and a pairing the change makes has its bank row excluded before the rules would recategorize
it (the rules leave a row a feature excluded alone).

**The rules re-apply as "Run categorization" does** (`recategorize_all`, retaining): a hand-set category, a
hand-typed name and a tag added or removed by hand are kept, and a rule category nothing matches any more
is kept too, so an owner flipped away and back loses nothing.

Each step is best-effort and in its own connection: the settings change has already committed and stands,
so a failure is logged rather than reported as the change failing.
"""

from __future__ import annotations

import sqlite3
from typing import Callable, Iterable

from backend.app_logging import log_error
from backend.db.database import get_db
from backend.services.account_groups import group_owner_sql
from backend.services.categorizer import recategorize_all
from backend.services.wallet_accounts import match_text_sql
from backend.services.wallet_pairs import pair_wallet_rows
from backend.services.recurring_detection import owe_full_recurring_scan, settle_owed_rescans


def applied_settings(conn: sqlite3.Connection, account_ids: Iterable[str]) -> dict[str, tuple]:
    """The settings the rows of each account answer to now, some of them its group's rather than its own."""
    ids = list(dict.fromkeys(account_ids))
    return {r["id"]: tuple(r)[1:] for r in conn.execute(
        f"""SELECT a.id, COALESCE(p.type, a.type), {group_owner_sql('a.id')}, {match_text_sql('a', 'p')}
            FROM   account a LEFT JOIN account p ON p.id = a.parent_account_id
            WHERE  a.id IN ({",".join("?" * len(ids))})""",
        ids,
    )}


def accounts_with_changed_settings(conn: sqlite3.Connection, before: dict[str, tuple]) -> list[str]:
    """The accounts whose rows answer to different settings than when `before` was read, for
    `settle_account_change` once the regrouping that changed them has committed."""
    after = applied_settings(conn, before)
    return [account_id for account_id in before if after.get(account_id) != before[account_id]]


def settle_account_change(account_ids: Iterable[str]) -> None:
    """Re-derive what the settings of `account_ids` decide, after the change to them has committed."""
    ids = sorted({i for i in account_ids if i})
    if not ids:
        return
    placeholders = ",".join("?" * len(ids))
    _settle(lambda conn: [r["id"] for r in conn.execute(
        f"""SELECT t.id FROM txn t JOIN account a ON a.id = t.account_id
            WHERE  a.id IN ({placeholders}) OR a.parent_account_id IN ({placeholders})""",
        (*ids, *ids),
    )])


def settle_moved_rows(txn_ids: list[str]) -> None:
    """Re-derive what an account's settings decide for rows that have just moved to it, once the move has
    committed. The account's other rows already answer to them."""
    if txn_ids:
        _settle(lambda conn: txn_ids)


def _settle(affected_ids: Callable[[sqlite3.Connection], list[str]]) -> None:
    try:
        with get_db() as conn:
            pair_wallet_rows(conn)
    except Exception as e:
        log_error(f"[account-change] wallet pairing failed: {e}", exc_info=e)
    try:
        with get_db() as conn:
            # A re-applied rule can rename a row as well as recategorize it, and a rename moves a row between
            # payee groups, which a scoped rescan does not re-derive — so, like "Run categorization", a
            # change owes the full scan.
            if recategorize_all(conn, txn_ids=affected_ids(conn)):
                owe_full_recurring_scan(conn)
    except Exception as e:
        log_error(f"[account-change] re-applying rules failed: {e}", exc_info=e)
    settle_owed_rescans()
