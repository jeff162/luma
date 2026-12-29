# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
What probably explains a balance discrepancy (`docs/data-model.md` → *Balance reconciliation*): the one
transaction whose amount and dates fit it, which is either an extra one on the account or the missing other
side of a transfer.

An explanation is a guess from an amount, so there is one only when exactly one fits. It rests on categories,
data problems and the other accounts, which the cached discrepancies do not watch, so it is worked out when
they are read.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from backend.services import data_problems
from backend.services.account_balances import BALANCE_DAY_SQL
from backend.services.balance_reconciliation import (
    RECONCILE_LAG_DAYS, account_discrepancies, reconciles_without, shown_discrepancies,
)
from backend.services.excluded_categories import money_movement_sql
from backend.services.transfer_pairs import PAIR_WINDOW_DAYS

# How long before it posted a row can be dated, to find rows by the indexed date.
_POSTING_LAG_DAYS = 14


def explained_discrepancies(conn, root_ids: Optional[list] = None) -> dict:
    """`shown_discrepancies`, each with `likely`: its explanation, or None."""
    return {root_id: _explained(conn, root_id, items) for root_id, items in shown_discrepancies(conn, root_ids).items()}


def explained_account_discrepancies(conn, root_id: str) -> list:
    return _explained(conn, root_id, account_discrepancies(conn, root_id))


def list_as_problem(conn, root_id: str, since: str) -> None:
    """Add the transaction that explains the discrepancy which began on `since` to the data problems."""
    likely = next((item["likely"] for item in explained_account_discrepancies(conn, root_id) if item["since"] == since), None)
    if not likely:
        raise data_problems.ProblemError("Nothing explains this difference any more.")
    if likely["kind"] == data_problems.KIND_EXTRA:
        data_problems.report_by_hand(conn, data_problems.KIND_EXTRA, txn_id=likely["txn_id"])
        return
    if likely["listed"]:
        raise data_problems.ProblemError("This transaction is already in a data problem.")
    data_problems.report_missing_side(conn, account_id=root_id, other_id=likely["txn_id"], day=likely["day"])


def _explained(conn, root_id: str, items: list) -> list:
    return [{**item, "likely": _likely(conn, root_id, item)} for item in items]


def _shift(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def _likely(conn, root_id: str, item: dict) -> dict | None:
    # The days the row behind it can have posted on.
    first, last = _shift(item["agreed_on"], -RECONCILE_LAG_DAYS), _shift(item["since"], RECONCILE_LAG_DAYS)
    rows = _rows_of_amount(conn, item["amount"], first, last)
    # A row too many moves the calculated balance by the difference. One too few would have moved it back, so the
    # other side of that transfer has the difference's own sign as well.
    alike = [row for row in rows if row["amount"] * item["amount"] > 0 and not row["trashed_at"] and not row["is_pending"]]
    found = [_extra(row) for row in alike
             if row["root_id"] == root_id and first <= row["day"] <= last and not row["fine"]
             and reconciles_without(conn, {root_id}, {row["id"]})]
    for row in alike:
        if (row["root_id"] != root_id and row["movement"]
                and _shift(first, -PAIR_WINDOW_DAYS) <= row["day"] <= _shift(last, PAIR_WINDOW_DAYS)
                and not _has_other_side(row, rows, root_id)):
            day = min(max(row["day"], item["agreed_on"]), item["since"])
            known = data_problems.missing_state(conn, root_id, day, -row["amount"])
            if known != "fine":
                found.append({
                    "kind": data_problems.KIND_MISSING, "txn_id": row["id"], "date": row["date"], "day": day,
                    "amount": -row["amount"], "account_name": row["account_name"], "listed": known == "listed",
                    "can_list": known is None and data_problems.feeding_connection(conn, root_id) is not None})
    return found[0] if len(found) == 1 else None


def _extra(row) -> dict:
    return {"kind": data_problems.KIND_EXTRA, "txn_id": row["id"], "date": row["date"], "amount": row["amount"],
            "listed": bool(row["listed"]), "can_list": bool(row["source_id"]) and not row["listed"]}


def _has_other_side(transfer, rows: list, root_id: str) -> bool:
    """Whether any row could be the transfer's other side, whatever its category. One in the account's Trash
    counts, since the source did send it."""
    return any(
        row["amount"] * transfer["amount"] < 0 and row["root_id"] != transfer["root_id"]
        and (not row["trashed_at"] or row["root_id"] == root_id)
        and _shift(transfer["day"], -PAIR_WINDOW_DAYS) <= row["day"] <= _shift(transfer["day"], PAIR_WINDOW_DAYS)
        for row in rows)


def _rows_of_amount(conn, amount: float, first: str, last: str) -> list:
    """Every account's rows of that amount, in either direction, posted near those days."""
    return conn.execute(
        f"""
        SELECT t.id, t.date, {BALANCE_DAY_SQL["posted"]} AS day, t.amount, t.trashed_at, t.is_pending,
               r.id AS root_id, COALESCE(NULLIF(r.display_name, ''), r.name) AS account_name,
               COALESCE(b.connection_id, b.profile_id) AS source_id,
               {money_movement_sql(conn, "leaf", "grp")} AS movement,
               EXISTS (SELECT 1 FROM data_problem_txn p WHERE p.role = 'suspect' AND p.txn_id = t.id) AS listed,
               EXISTS (SELECT 1 FROM data_problem_mark m WHERE m.mark = ?
                       AND m.mark_key = COALESCE(t.external_transaction_id, 'txn:' || t.id)) AS fine
        FROM   txn t
        JOIN   account a ON a.id = t.account_id
        JOIN   account r ON r.id = COALESCE(a.parent_account_id, a.id)
        LEFT   JOIN category leaf ON leaf.id = t.category_id
        LEFT   JOIN category grp ON grp.id = leaf.parent_id
        LEFT   JOIN import_batch b ON b.id = t.import_batch_id
        WHERE  t.date BETWEEN ? AND ? AND ABS(ABS(t.amount) - ?) < 0.005
          AND  a.trashed_at IS NULL AND r.trashed_at IS NULL
        """, (data_problems.SETTLED, _shift(first, -2 * PAIR_WINDOW_DAYS - _POSTING_LAG_DAYS),
              _shift(last, 2 * PAIR_WINDOW_DAYS + _POSTING_LAG_DAYS), abs(amount))).fetchall()
