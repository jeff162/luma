# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Transaction summary endpoints: the `/summary/*` reports behind the dashboard and the detail panels.

They share the transaction list's prefix and its filter helpers, but not its contract. `list_transactions`
(`routers/transactions.py`) is the raw ledger view, so it keeps pending rows. The summaries normalize
transactions into reporting semantics, which means pending rows drop out, reports keep both debits and
credits in the selected slice and roll them up as net totals, and group/category filters use subqueries
so the reporting joins do not accidentally change which transactions qualify.
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.db.database import get_db
from backend.routers.transactions import (
    append_date_window,
    append_single_account_filter,
    append_uncategorized_filter,
    require_calendar_date,
)
from backend.services.transaction_facets import (
    AmountFilter,
    TransactionFacets,
    UNCATEGORIZED_CATEGORY_ID,
    UNCATEGORIZED_EXPENSE_CATEGORY_ID,
    UNCATEGORIZED_INCOME_CATEGORY_ID,
    append_amount_filter,
    append_facets,
    append_totals_exclusion,
    coerce_facets,
    group_membership,
)
from backend.services.transaction_tags import effective_selected_tag_signature_sql
from backend.services.txn_splits import txn_effective_sql

router = APIRouter()

UNCATEGORIZED_EXPENSE_CATEGORY_NAME = "Uncategorized"
UNCATEGORIZED_INCOME_CATEGORY_NAME = "Other Income"


# Sign convention for monthly-trend and related reports:
# the chart's positive y-axis should always represent the natural direction for
# the queried scope. The DB stores expense amounts as positive and income
# amounts as negative, so income-type scopes get a -1 multiplier to make
# received income read as a positive bar, while reverses (refunds in expense
# categories, returns in income categories) appear as negative bars and the
# chart's y-axis spans both sides naturally.
def _resolve_category_is_income(conn, category_id: str) -> bool:
    if category_id == UNCATEGORIZED_INCOME_CATEGORY_ID:
        return True
    if category_id in (UNCATEGORIZED_EXPENSE_CATEGORY_ID, UNCATEGORIZED_CATEGORY_ID):
        return False
    row = conn.execute(
        """
        SELECT COALESCE(c.category_type, p.category_type)
        FROM   category c
        LEFT JOIN category p ON p.id = c.parent_id
        WHERE  c.id = ?
        """,
        [category_id],
    ).fetchone()
    return bool(row and row[0] == "income")


def _resolve_group_is_income(conn, group_id: str) -> bool:
    if group_id == UNCATEGORIZED_INCOME_CATEGORY_ID:
        return True
    if group_id in (UNCATEGORIZED_EXPENSE_CATEGORY_ID, UNCATEGORIZED_CATEGORY_ID):
        return False
    row = conn.execute("SELECT category_type FROM category WHERE id = ?", [group_id]).fetchone()
    return bool(row and row[0] == "income")


def _summary_uncategorized_id_sql(level: str) -> str:
    base_column = "c.id" if level == "category" else "COALESCE(p.id, c.id)"
    return (
        "CASE "
        f"WHEN t.category_id IS NULL AND t.amount < 0 THEN '{UNCATEGORIZED_INCOME_CATEGORY_ID}' "
        f"WHEN t.category_id IS NULL THEN '{UNCATEGORIZED_EXPENSE_CATEGORY_ID}' "
        f"ELSE {base_column} "
        "END"
    )


def _summary_uncategorized_name_sql(level: str) -> str:
    base_column = "c.name" if level == "category" else "COALESCE(p.name, c.name)"
    return (
        "CASE "
        f"WHEN t.category_id IS NULL AND t.amount < 0 THEN '{UNCATEGORIZED_INCOME_CATEGORY_NAME}' "
        f"WHEN t.category_id IS NULL THEN '{UNCATEGORIZED_EXPENSE_CATEGORY_NAME}' "
        f"ELSE {base_column} "
        "END"
    )


# **A leaf's type is inherited when it does not carry one of its own**, and every resolver of "is this
# income?" has to agree about that or a bucket gets selected by one rule and signed by another. A leaf
# with `category_type IS NULL` under an income group is the ordinary case, not an anomaly — the group
# skeleton carries the type and most leaves never set one — so reading the leaf's own column alone made
# the category level the sole dissenter among five resolvers (`_resolve_category_is_income`, the
# `view=income` scope clause, `by-tag-signature`'s per-row sign, and the group level here all
# COALESCE). The `view=income` drill therefore *listed* such a category's rows while the pie beside it
# signed them as expense, so received income read as a large negative, and a group's total stopped
# equalling the sum of its own slices.
#
# The precedence differs by level and both directions are deliberate: a category bucket prefers its own
# type and falls back to its group, while a group bucket is the group, so the group's type wins over any
# one child's. Callers must join `category p ON p.id = c.parent_id` for either.
def _summary_uncategorized_type_sql(level: str) -> str:
    base_column = ("COALESCE(c.category_type, p.category_type)" if level == "category"
                   else "COALESCE(p.category_type, c.category_type)")
    return (
        "CASE "
        "WHEN t.category_id IS NULL AND t.amount < 0 THEN 'income' "
        "WHEN t.category_id IS NULL THEN 'expense' "
        f"ELSE {base_column} "
        "END"
    )


# Every summary bucket counts DISTINCT transactions, not rows. The expansion seam fans a split
# transaction into one row per allocation, and a split may hold several allocations in the same
# category (two records bought in one order are two items, not one) — so a plain COUNT(*) would report
# a bucket's row count while its total reported money, and the two would disagree for the same
# transaction. The list endpoint deliberately keeps COUNT(*): its count drives pagination, so it has to
# count the rows it will actually return.
#
# Signed net for a summary bucket, following the sign convention documented at monthly_trend (see the
# "Sign convention" note): income-type buckets negate so received income reads positive, while reverses
# — refunds in an expense bucket, returns in an income bucket — stay negative. This deliberately replaces
# ABS(SUM(amount)): ABS hid a refund by flipping its sign, so a bucket that net-refunded a period read as
# positive "spending" and inflated the period total. `type_expr` must be constant within each GROUP BY
# bucket (true for the by-category/by-group buckets, whose type is a function of the bucket). Charts that
# can't render a negative magnitude (pie wedges, stacked bands) floor the geometry client-side while the
# displayed numbers keep this true sign.
def _summary_signed_total_sql(type_expr: str) -> str:
    return f"CASE WHEN ({type_expr}) = 'income' THEN -SUM(t.amount) ELSE SUM(t.amount) END"


def _append_summary_filters(clauses, params, *, account_id, facets: TransactionFacets, amount):
    """The row filters every summary takes from the FilterBar: the account, the facets and the amount."""
    append_single_account_filter(clauses, params, account_id=account_id, account_ids=facets.account_ids)
    append_facets(clauses, params, facets, expanded=True)   # every summary expands (services/txn_splits.py)
    append_amount_filter(clauses, params, amount)


def _summary_scope(*, month, date_start, date_end, account_id, facets: TransactionFacets, amount,
                   group_id: Optional[str] = None, exclude_income: bool = False,
                   exclude_expense: bool = False) -> tuple[list, list]:
    """The rows the period rollups (`by-category`, `by-tag-signature`, `by-group`, `by-category-in-group`)
    sum, as WHERE clauses and their params, so the views a dashboard toggles between see one slice.

    Without `group_id` the scope is a cross-cutting frame and drops `exclude_from_totals` categories
    (`append_totals_exclusion`). With it, the scope is that group's drill and keeps them: a group the user
    opens is one they asked for, as a named chip is, and the trend endpoints' group drill does the same.
    `exclude_income` / `exclude_expense` drop a type at query time for the views whose buckets carry no
    type column to filter on afterwards."""
    clauses = ["t.is_pending = 0", "t.trashed_at IS NULL"]
    params: list = []
    append_date_window(clauses, params, month=month, date_start=date_start, date_end=date_end)
    if group_id is not None:
        # Membership is tested on the row, apart from the display joins, so joining category metadata
        # for names cannot change which rows qualify.
        if group_id == UNCATEGORIZED_EXPENSE_CATEGORY_ID:
            clauses.extend(["t.category_id IS NULL", "t.amount > 0"])
        elif group_id == UNCATEGORIZED_INCOME_CATEGORY_ID:
            clauses.extend(["t.category_id IS NULL", "t.amount < 0"])
        else:
            clauses.append("t.category_id IN (SELECT id FROM category WHERE parent_id = ? OR id = ?)")
            params.extend([group_id, group_id])
    _append_summary_filters(clauses, params, account_id=account_id, facets=facets, amount=amount)
    if group_id is None:
        append_totals_exclusion(clauses, params, facets, group_alias="p")
    if exclude_income:
        clauses.append("((t.category_id IS NULL AND t.amount > 0) OR "
                       "COALESCE(c.category_type, p.category_type) != 'income')")
    if exclude_expense:
        clauses.append("((t.category_id IS NULL AND t.amount < 0) OR "
                       "COALESCE(c.category_type, p.category_type) != 'expense')")
    return clauses, params


@router.get("/summary/by-category")
def spending_by_category(
    month:              Optional[str] = Query(None, description="YYYY-MM"),
    date_start:         Optional[str] = Query(None),
    date_end:           Optional[str] = Query(None),
    account_id:         Optional[str] = Query(None),
    facets:      TransactionFacets = Depends(),
    amount:      AmountFilter = Depends(),
    exclude_income:     bool          = Query(False, description="omit income categories from results"),
    exclude_expense:    bool          = Query(False, description="omit expense categories from results"),
):
    # Direct (non-HTTP) callers may omit the dependency; over HTTP FastAPI always supplies it.
    facets = coerce_facets(facets) or TransactionFacets()
    clauses, params = _summary_scope(
        month=month, date_start=date_start, date_end=date_end, account_id=account_id, facets=facets,
        amount=amount, exclude_income=exclude_income, exclude_expense=exclude_expense,
    )

    with get_db() as conn:
        # Category rollups read the split-expansion seam: a split transaction contributes one row
        # per allocation, so every facet, sentinel and exclusion guard below applies per part
        # without being restated. See services/txn_splits.py.
        _expanded = txn_effective_sql(conn, expand=True)
        where = "WHERE " + " AND ".join(clauses)
        rows = conn.execute(
            f"""
            SELECT
                {_summary_uncategorized_id_sql('category')}   AS category_id,
                {_summary_uncategorized_name_sql('category')} AS category_name,
                NULL                                          AS category_color,
                COALESCE(p.id, c.id)                          AS group_id,
                COALESCE(p.name, c.name)                      AS group_name,
                {_summary_uncategorized_type_sql('category')} AS category_type,
                {_summary_signed_total_sql(_summary_uncategorized_type_sql('category'))} AS total,
                COUNT(DISTINCT t.id)                          AS count
            FROM   {_expanded} t
            LEFT JOIN category c ON c.id = t.category_id
            LEFT JOIN category p ON p.id = c.parent_id
            {where}
            -- GROUP BY the sentinel *expression*, not the `category_id` alias: the row source carries a
            -- real `category_id` column, and SQLite binds a bare name in GROUP BY to that column rather
            -- than to the output alias. Grouping on it merges the synthetic uncategorized income and
            -- expense buckets back into one (both have `t.category_id IS NULL`), which also breaks
            -- _summary_signed_total_sql's precondition that the type expression be constant within a
            -- bucket — leaving the merged row labelled and signed by whichever member SQLite picked.
            GROUP BY {_summary_uncategorized_id_sql('category')}
            ORDER BY total DESC
            """,
            params,
        ).fetchall()

    return [dict(r) for r in rows]


@router.get("/summary/by-tag-signature")
def spending_by_tag_signature(
    selected_tag_ids:   str           = Query("", description="comma-separated tag IDs the report is built from"),
    month:              Optional[str] = Query(None, description="YYYY-MM"),
    date_start:         Optional[str] = Query(None),
    date_end:           Optional[str] = Query(None),
    account_id:         Optional[str] = Query(None),
    facets:      TransactionFacets = Depends(),
    amount:      AmountFilter = Depends(),
    exclude_income:     bool          = Query(False, description="omit income categories from results"),
    exclude_expense:    bool          = Query(False, description="omit expense categories from results"),
):
    # Direct (non-HTTP) callers may omit the dependency; over HTTP FastAPI always supplies it.
    facets = coerce_facets(facets) or TransactionFacets()
    # The tag report's pie: buckets the scoped spending by *tag signature* — which of the report's
    # selected tags each transaction effectively carries — entirely in SQL. This replaces a client-side
    # aggregation over a /transactions fetch capped at 1000 rows, which silently truncated (and thus
    # undercounted every slice) on any period with more transactions than the cap. Its scope is
    # spending_by_category's (`_summary_scope`), so all three "Spending by" modes reconcile to one total.
    sel_ids = [i.strip() for i in selected_tag_ids.split(",") if i.strip()]
    clauses, params = _summary_scope(
        month=month, date_start=date_start, date_end=date_end, account_id=account_id, facets=facets,
        amount=amount, exclude_income=exclude_income, exclude_expense=exclude_expense,
    )

    # The signature subquery sits in the inner SELECT, so its placeholders (the selected tag ids) precede
    # the WHERE-clause params. When nothing is selected, every row's signature is the Other bucket.
    sig_sql = effective_selected_tag_signature_sql(len(sel_ids)) if sel_ids else "NULL"
    where = "WHERE " + " AND ".join(clauses)
    query_params = sel_ids + params

    # Sign each row by the convention in _summary_signed_total_sql before summing, so a signature that
    # mixes expense and income rows nets them along their natural direction (income negated to positive,
    # refunds/returns negative) rather than by raw stored sign. A whole signature can span both types, so
    # the sign is applied per row here, not per bucket.
    signed_amount = (
        "CASE WHEN (COALESCE(c.category_type, p.category_type) = 'income' "
        "OR (t.category_id IS NULL AND t.amount < 0)) THEN -t.amount ELSE t.amount END"
    )
    with get_db() as conn:
        # Category rollups read the split-expansion seam: a split transaction contributes one row
        # per allocation, so every facet, sentinel and exclusion guard below applies per part
        # without being restated. See services/txn_splits.py.
        _expanded = txn_effective_sql(conn, expand=True)
        rows = conn.execute(
            f"""
            SELECT sig, SUM(net) AS net, COUNT(DISTINCT txn_id) AS count FROM (
                SELECT {sig_sql} AS sig, {signed_amount} AS net, t.id AS txn_id
                FROM   {_expanded} t
                LEFT JOIN category c ON c.id = t.category_id
                LEFT JOIN category p ON p.id = c.parent_id
                {where}
            ) q
            GROUP BY sig
            """,
            query_params,
        ).fetchall()

    # Re-key by the canonical (sorted) signature — defensive against any GROUP_CONCAT ordering variance.
    # The bucket total is the signed net (no ABS): a signature whose refunds outweigh its spend reads
    # negative, exactly as it does in spending_by_category. An empty signature is the Other / Untagged
    # bucket. Naming, coloring, and sort order stay on the client.
    merged: dict[tuple, dict] = {}
    for r in rows:
        ids = tuple(sorted(r["sig"].split(","))) if r["sig"] else ()
        bucket = merged.get(ids)
        if bucket is None:
            bucket = {"signature_tag_ids": list(ids), "net": 0.0, "count": 0}
            merged[ids] = bucket
        bucket["net"] += float(r["net"] or 0)
        bucket["count"] += int(r["count"] or 0)
    return [
        {"signature_tag_ids": b["signature_tag_ids"], "total": b["net"], "count": b["count"]}
        for b in merged.values()
    ]


@router.get("/summary/by-group")
def spending_by_group(
    month:              Optional[str] = Query(None, description="YYYY-MM"),
    date_start:         Optional[str] = Query(None),
    date_end:           Optional[str] = Query(None),
    account_id:         Optional[str] = Query(None),
    facets:      TransactionFacets = Depends(),
    amount:      AmountFilter = Depends(),
):
    # Direct (non-HTTP) callers may omit the dependency; over HTTP FastAPI always supplies it.
    facets = coerce_facets(facets) or TransactionFacets()
    clauses, params = _summary_scope(
        month=month, date_start=date_start, date_end=date_end, account_id=account_id, facets=facets,
        amount=amount,
    )

    with get_db() as conn:
        # Category rollups read the split-expansion seam: a split transaction contributes one row
        # per allocation, so every facet, sentinel and exclusion guard below applies per part
        # without being restated. See services/txn_splits.py.
        _expanded = txn_effective_sql(conn, expand=True)
        where = "WHERE " + " AND ".join(clauses)
        rows = conn.execute(
            f"""
            SELECT
                {_summary_uncategorized_id_sql('group')}      AS group_id,
                {_summary_uncategorized_name_sql('group')}    AS group_name,
                NULL                                                        AS group_color,
                {_summary_uncategorized_type_sql('group')}                       AS category_type,
                {_summary_signed_total_sql(_summary_uncategorized_type_sql('group'))} AS total,
                COUNT(DISTINCT t.id)                                             AS count
            FROM   {_expanded} t
            LEFT JOIN category c  ON c.id  = t.category_id
            LEFT JOIN category p  ON p.id  = c.parent_id
            {where}
            GROUP BY group_id
            ORDER BY total DESC
            """,
            params,
        ).fetchall()

    return [dict(r) for r in rows]


@router.get("/summary/by-category-in-group")
def spending_by_category_in_group(
    month:       Optional[str] = Query(None, description="YYYY-MM"),
    date_start:  Optional[str] = Query(None),
    date_end:    Optional[str] = Query(None),
    group_id:    str           = Query(...),
    account_id:  Optional[str] = Query(None),
    facets:      TransactionFacets = Depends(),
    amount:      AmountFilter = Depends(),
):
    # Direct (non-HTTP) callers may omit the dependency; over HTTP FastAPI always supplies it.
    facets = coerce_facets(facets) or TransactionFacets()
    clauses, params = _summary_scope(
        month=month, date_start=date_start, date_end=date_end, account_id=account_id, facets=facets,
        amount=amount, group_id=group_id,
    )
    where = "WHERE " + " AND ".join(clauses)

    with get_db() as conn:
        # Category rollups read the split-expansion seam: a split transaction contributes one row
        # per allocation, so every facet, sentinel and exclusion guard below applies per part
        # without being restated. See services/txn_splits.py.
        _expanded = txn_effective_sql(conn, expand=True)
        rows = conn.execute(
            f"""
            SELECT
                {_summary_uncategorized_id_sql('category')}   AS category_id,
                {_summary_uncategorized_name_sql('category')} AS category_name,
                NULL                                AS category_color,
                {_summary_signed_total_sql(_summary_uncategorized_type_sql('category'))} AS total,
                COUNT(DISTINCT t.id)                AS count
            FROM   {_expanded} t
            LEFT JOIN category c ON c.id = t.category_id
            LEFT JOIN category p ON p.id = c.parent_id
            {where}
            -- GROUP BY the sentinel *expression*, not the `category_id` alias: the row source carries a
            -- real `category_id` column, and SQLite binds a bare name in GROUP BY to that column rather
            -- than to the output alias. Grouping on it merges the synthetic uncategorized income and
            -- expense buckets back into one (both have `t.category_id IS NULL`), which also breaks
            -- _summary_signed_total_sql's precondition that the type expression be constant within a
            -- bucket — leaving the merged row labelled and signed by whichever member SQLite picked.
            GROUP BY {_summary_uncategorized_id_sql('category')}
            ORDER BY total DESC
            """,
            params,
        ).fetchall()

    return [dict(r) for r in rows]

# The population and sign shared by the trend endpoints (`monthly-trend`, `range-trend`), which differ
# only in how they cut time. Signed totals (no ABS), so reverses against the natural direction of the
# queried scope appear as negative bars instead of being folded into a magnitude. Sign and
# transaction-filter selection:
#   - category_id or group_id given: ignore `view`; sign follows the category's or group's type so
#     income-type scopes flip to positive-on-receipt; the existing
#     category-membership filter limits which transactions count. `group_id` is the drill scope the
#     list feed and the group breakdowns take, so a drilled group's bars count the rows its figure did.
#   - payee given: ignore `view`; signed SUM, positive = paid them.
#   - neither: `view` selects the cross-cutting frame the caller wants:
#       * spending  -> filter to expense-side transactions, SUM
#       * income    -> filter to income-side transactions, -SUM
#       * cash_flow -> all transactions, -SUM (positive = net inflow)
def _trend_scope(category_id, payee, account_id, facets, amount, view, group_id=None):
    if payee:
        clauses = ["t.is_pending = 0", "t.trashed_at IS NULL",
                   "(t.display_name = ? OR t.merchant_name = ? OR t.raw_name = ?)"]
        params  = [payee, payee, payee]
    else:
        clauses = ["t.is_pending = 0", "t.trashed_at IS NULL"]
        params  = []
        if append_uncategorized_filter(clauses, params, category_id=category_id):
            pass
        elif group_id:
            group_scope = group_membership([group_id])
            clauses.append(group_scope[0])
            params.extend(group_scope[1])
        elif category_id:
            clauses.append("t.category_id = ?")
            params.append(category_id)
        # Spending/income trends classify by category_type, so transactions in a *type-less* category
        # (imported labels parked under `Unassigned`, not yet organized) do NOT appear in these trends —
        # only uncategorized rows get a sign-based fallback. This is why such a trend can read lower than
        # the headline total, which counts the Unassigned group via by-group's NET. Do NOT "fix" this by
        # extending the sign fallback to type-less categorized rows: Unassigned is dominated by offsetting
        # transfers (e.g. card payments) that net small per-group but gross up enormously per-transaction
        # (measured ~12x). The real resolution is organizing/ typing the imported categories.
        elif view == "spending":
            clauses.append(
                "(COALESCE(c.category_type, p.category_type) = 'expense' "
                "OR (t.category_id IS NULL AND t.amount > 0))"
            )
        elif view == "income":
            clauses.append(
                "(COALESCE(c.category_type, p.category_type) = 'income' "
                "OR (t.category_id IS NULL AND t.amount < 0))"
            )
        # cash_flow: no category-type filter

        if not category_id and not group_id:
            # In cross-cutting dashboard frames the bars represent total
            # spending/income/cash flow, so categories marked exclude_from_totals
            # (transfers etc.) are removed. Detail-panel scopes (category_id) keep
            # showing their own activity unfiltered so the user can still see what
            # is in an excluded category when they ask for it explicitly.
            append_totals_exclusion(clauses, params, facets, group_alias="p")

    _append_summary_filters(clauses, params, account_id=account_id, facets=facets, amount=amount)

    needs_category_join = bool(category_id or group_id) or (not payee)
    join_sql = (
        "LEFT JOIN category c ON c.id = t.category_id "
        "LEFT JOIN category p ON p.id = c.parent_id"
        if needs_category_join else ""
    )
    return clauses, params, join_sql


def _trend_sign_factor(conn, category_id, payee, view, group_id=None) -> int:
    if category_id:
        return -1 if _resolve_category_is_income(conn, category_id) else 1
    if group_id:
        return -1 if _resolve_group_is_income(conn, group_id) else 1
    if payee:
        return 1
    return -1 if view in ("income", "cash_flow") else 1


@router.get("/summary/monthly-trend")
def monthly_trend(
    category_id: Optional[str] = Query(None),
    group_id:    Optional[str] = Query(None, description="one breakdown group (or synthetic uncategorized bucket), as a drill opens it; ANDs with every facet"),
    payee:       Optional[str] = Query(None),
    account_id:  Optional[str] = Query(None),
    facets:      TransactionFacets = Depends(),
    amount:      AmountFilter = Depends(),
    months:      int            = Query(18, le=120),
    date_start:  Optional[str] = Query(None),
    date_end:    Optional[str] = Query(None),
    anchor:      Optional[str] = Query(None, description="'latest' slides the rolling window to end at the scope's most recent transaction instead of today"),
    view:        str            = Query("cash_flow", description="spending | income | cash_flow (used only when no category/payee scope)"),
):
    # Direct (non-HTTP) callers may omit the dependency; over HTTP FastAPI always supplies it.
    facets = coerce_facets(facets) or TransactionFacets()
    # A direct (non-HTTP) call leaves an unset Query default as a truthy FieldInfo.
    group_id = group_id if isinstance(group_id, str) else None
    # Payee detail drawers want the merchant's full visible history by default, so the rolling month
    # window is suppressed for a payee scope unless the caller supplied an explicit date filter.
    clauses, params, join_sql = _trend_scope(category_id, payee, account_id, facets, amount, view, group_id)

    if date_start:
        clauses.append("t.date >= ?")
        params.append(date_start)
    if date_end:
        clauses.append("t.date <= ?")
        params.append(date_end)

    # `anchor='latest'` slides the rolling window to end at the scope's most recent transaction
    # (resolved below, inside the db session) instead of today, so a category whose activity is all
    # older than `months` still shows its most recent N months of history rather than nothing.
    anchor_latest = anchor == "latest" and not date_start and not date_end and not payee

    if (not date_start and not date_end and not payee and not account_id and not facets.account_ids
            and not anchor_latest):
        # The generic trends view stays bounded by a rolling window so dashboards do not turn into unbounded
        # all-history scans unless the caller explicitly asked for that.
        clauses.append("t.date >= date('now', ? || ' months')")
        params.append(f"-{months}")

    where = "WHERE " + " AND ".join(clauses)

    with get_db() as conn:
        # Category rollups read the split-expansion seam: a split transaction contributes one row
        # per allocation, so every facet, sentinel and exclusion guard below applies per part
        # without being restated. See services/txn_splits.py.
        _expanded = txn_effective_sql(conn, expand=True)
        if anchor_latest:
            anchor_row = conn.execute(
                f"SELECT MAX(t.date) AS m FROM {_expanded} t {join_sql} {where}",
                params,
            ).fetchone()
            anchor_date = anchor_row["m"] if anchor_row else None
            if anchor_date:
                clauses.append("t.date >= date(?, ? || ' months')")
                params.extend([anchor_date, f"-{months}"])
                clauses.append("t.date <= ?")
                params.append(anchor_date)
                where = "WHERE " + " AND ".join(clauses)

        sign_factor = _trend_sign_factor(conn, category_id, payee, view, group_id)

        rows = conn.execute(
            f"""
            SELECT
                strftime('%Y-%m', t.date) AS month,
                ({sign_factor} * SUM(t.amount)) AS total,
                COUNT(DISTINCT t.id)      AS count,
                MIN(t.date)               AS first_date,
                MAX(t.date)               AS last_date
            FROM   {_expanded} t
            {join_sql}
            {where}
            GROUP BY month
            ORDER BY month
            """,
            params,
        ).fetchall()

    return [dict(r) for r in rows]


# The most ranges one `range-trend` call may ask for — the single-period chart's same-span window
# needs a fraction of this.
RANGE_TREND_MAX_RANGES = 64


# The `monthly-trend` population and sign, totalled over caller-supplied day-precise date ranges
# instead of calendar months. It exists because a bar has to equal the total its own range would give
# when selected, and a month-grained series cannot honour that for a range that does not start and end
# on month boundaries (Jan 1 – Oct 7 in each prior year; the 8th to the 7th of each month).
#
# `ranges` is `start:end` pairs (inclusive ISO dates), comma-separated. One row comes back per range,
# in the order asked, including a zero row for a range nothing fell in — the caller asked about that
# range, so "nothing" is its answer. Ranges may overlap; a transaction counts in every range holding it.
@router.get("/summary/range-trend")
def range_trend(
    ranges:      str           = Query(..., description="comma-separated start:end inclusive ISO date pairs"),
    category_id: Optional[str] = Query(None),
    group_id:    Optional[str] = Query(None, description="one breakdown group (or synthetic uncategorized bucket), as a drill opens it; ANDs with every facet"),
    payee:       Optional[str] = Query(None),
    account_id:  Optional[str] = Query(None),
    facets:      TransactionFacets = Depends(),
    amount:      AmountFilter = Depends(),
    view:        str           = Query("cash_flow", description="spending | income | cash_flow (used only when no category/payee scope)"),
):
    facets = coerce_facets(facets) or TransactionFacets()
    # A direct (non-HTTP) call leaves an unset Query default as a truthy FieldInfo.
    group_id = group_id if isinstance(group_id, str) else None
    spans = []
    for part in (ranges or "").split(","):
        if not part.strip():
            continue
        start_text, sep, end_text = part.partition(":")
        if not sep:
            raise HTTPException(status_code=400, detail="each range must be start:end")
        start, end = require_calendar_date(start_text), require_calendar_date(end_text)
        if start > end:
            raise HTTPException(status_code=400, detail=f"range {start}:{end} ends before it starts")
        spans.append((start, end))
    if not spans:
        raise HTTPException(status_code=400, detail="at least one range is required")
    if len(spans) > RANGE_TREND_MAX_RANGES:
        raise HTTPException(status_code=400, detail=f"at most {RANGE_TREND_MAX_RANGES} ranges")

    clauses, params, join_sql = _trend_scope(category_id, payee, account_id, facets, amount, view, group_id)
    # The overall bounds let the date index prune before the per-range join does its work.
    clauses.append("t.date >= ?")
    params.append(min(s for s, _ in spans))
    clauses.append("t.date <= ?")
    params.append(max(e for _, e in spans))
    where = "WHERE " + " AND ".join(clauses)

    values_sql = ", ".join("(?, ?, ?)" for _ in spans)
    range_params = [v for i, (s, e) in enumerate(spans) for v in (i, s, e)]

    with get_db() as conn:
        # The same split-expansion seam monthly-trend reads, so a split counts per allocation here too.
        _expanded = txn_effective_sql(conn, expand=True)
        sign_factor = _trend_sign_factor(conn, category_id, payee, view, group_id)
        rows = conn.execute(
            f"""
            WITH r(idx, lo, hi) AS (VALUES {values_sql})
            SELECT
                r.idx                           AS idx,
                ({sign_factor} * SUM(t.amount)) AS total,
                COUNT(DISTINCT t.id)            AS count
            FROM   {_expanded} t
            JOIN   r ON t.date >= r.lo AND t.date <= r.hi
            {join_sql}
            {where}
            GROUP BY r.idx
            """,
            range_params + params,
        ).fetchall()

    found = {r["idx"]: r for r in rows}
    return [
        {
            "start": start,
            "end": end,
            "total": found[i]["total"] if i in found else 0,
            "count": found[i]["count"] if i in found else 0,
        }
        for i, (start, end) in enumerate(spans)
    ]


# Monthly cash flow, split into the two sides the trend chart draws as diverging bars.
#
# **The atom is a category's net for the month, not a transaction's sign.** A month's `inflow` is the
# sum of the categories that net money *in* that month and `outflow` the sum of those that net money
# *out*, so a refund inside an expense category reduces that month's outflow instead of appearing as
# income. That is the same rule the single-period Sankey applies to decide which side a node sits on
# (a link cannot have a negative width), which is what makes a month's bars equal the sides of that
# month's diagram. The alternative — bucketing raw transaction signs — reports a larger gross both
# ways for the same net and would not reconcile against the diagram.
#
# `net` is `inflow - outflow` (positive = net inflow), and equals `/summary/monthly-trend`'s
# `view=cash_flow` total for the same filters: netting per bucket and then re-summing is the same
# arithmetic as summing the whole month. That equality is the contract between the two frames.
#
# `granularity=year` applies the same atom to a calendar year — a category's net for the *year* — and
# returns `year` in place of `month`. It cannot be had by summing a year's monthly rows: a category that
# nets money in one month and out the next sits on both sides there and on neither here, so the summed
# sides would overstate the year's diagram while the net still agreed.
#
# No `count`: an accurate one is `COUNT(DISTINCT t.id)` per month, which cannot be recovered by summing
# per-bucket counts (the expansion seam puts a split transaction in several buckets), and reading the
# source a second time to get it is the cost the seam itself was shaped to avoid. Callers that need a
# count have `/summary/monthly-trend` over the same population.
@router.get("/summary/monthly-cash-flow")
def monthly_cash_flow(
    months:      int           = Query(24, le=240),
    account_id:  Optional[str] = Query(None),
    facets:      TransactionFacets = Depends(),
    amount:      AmountFilter = Depends(),
    date_start:  Optional[str] = Query(None),
    date_end:    Optional[str] = Query(None),
    granularity: str           = Query("month", description="month | year — the period each row covers"),
):
    # Direct (non-HTTP) callers may omit the dependency; over HTTP FastAPI always supplies it.
    facets = coerce_facets(facets) or TransactionFacets()
    if granularity not in ("month", "year"):
        raise HTTPException(status_code=400, detail="granularity must be month or year")
    clauses = [
        "t.is_pending = 0",
        "t.trashed_at IS NULL",
    ]
    params: list = []

    _append_summary_filters(clauses, params, account_id=account_id, facets=facets, amount=amount)
    # Cash flow is a cross-cutting dashboard frame, so the transfer exclusion that governs every
    # other such frame governs it too — and it is the *only* exclusion axis the design allows.
    # See docs/data-model.md -> "Reporting assumptions" -> "Cash flow".
    append_totals_exclusion(clauses, params, facets, group_alias="p")

    if date_start:
        clauses.append("t.date >= ?")
        params.append(date_start)
    if date_end:
        clauses.append("t.date <= ?")
        params.append(date_end)
    if not date_start and not date_end:
        clauses.append("t.date >= date('now', ? || ' months')")
        params.append(f"-{months}")

    where = "WHERE " + " AND ".join(clauses)
    bucket_sql = _summary_uncategorized_id_sql('category')
    # The literal SQL for each choice, so nothing caller-supplied reaches the query text.
    period_sql = "strftime('%Y', t.date)" if granularity == "year" else "strftime('%Y-%m', t.date)"

    with get_db() as conn:
        # Category rollups read the split-expansion seam: a split transaction contributes one row
        # per allocation, so every facet, sentinel and exclusion guard below applies per part
        # without being restated. See services/txn_splits.py.
        _expanded = txn_effective_sql(conn, expand=True)
        rows = conn.execute(
            f"""
            SELECT
                period,
                SUM(CASE WHEN bucket_net < 0 THEN -bucket_net ELSE 0 END) AS inflow,
                SUM(CASE WHEN bucket_net > 0 THEN  bucket_net ELSE 0 END) AS outflow,
                -SUM(bucket_net)                                          AS net,
                MIN(bucket_first) AS first_date,
                MAX(bucket_last)  AS last_date
            FROM (
                SELECT
                    {period_sql}  AS period,
                    {bucket_sql}  AS bucket,
                    SUM(t.amount) AS bucket_net,
                    MIN(t.date)   AS bucket_first,
                    MAX(t.date)   AS bucket_last
                FROM   {_expanded} t
                LEFT JOIN category c ON c.id = t.category_id
                LEFT JOIN category p ON p.id = c.parent_id
                {where}
                GROUP BY period, bucket
            )
            GROUP BY period
            ORDER BY period
            """,
            params,
        ).fetchall()

    return [
        {granularity: r["period"], "inflow": r["inflow"], "outflow": r["outflow"], "net": r["net"],
         "first_date": r["first_date"], "last_date": r["last_date"]}
        for r in rows
    ]

@router.get("/summary/monthly-by-group")
def monthly_by_group(
    # The Trends view fetches its full visible history through this one window. The bound stays generous
    # rather than unbounded (20 years) so the multi-year trend/annual charts can reach every year in the
    # data without turning into an open-ended all-history scan.
    months:      int           = Query(24, le=240),
    account_id:  Optional[str] = Query(None),
    facets:      TransactionFacets = Depends(),
    amount:      AmountFilter = Depends(),
    group_id:    Optional[str] = Query(None),
):
    # Direct (non-HTTP) callers may omit the dependency; over HTTP FastAPI always supplies it.
    facets = coerce_facets(facets) or TransactionFacets()
    clauses = [
        "t.is_pending = 0",
        "t.trashed_at IS NULL",
        "t.date >= date('now', ? || ' months')",
        "strftime('%Y-%m', t.date) IS NOT NULL",
    ]
    params = [f"-{months}"]

    _append_summary_filters(clauses, params, account_id=account_id, facets=facets, amount=amount)
    if not group_id:
        # A group's own series is a drill the user asked for, so it keeps `exclude_from_totals` rows, as
        # `_summary_scope` and `_trend_scope` do for a group.
        append_totals_exclusion(clauses, params, facets, group_alias="p")

    if group_id == UNCATEGORIZED_EXPENSE_CATEGORY_ID:
        clauses.extend(["t.category_id IS NULL", "t.amount > 0"])
    elif group_id == UNCATEGORIZED_INCOME_CATEGORY_ID:
        clauses.extend(["t.category_id IS NULL", "t.amount < 0"])
    elif group_id:
        clauses.append("(c.parent_id = ? OR (c.parent_id IS NULL AND c.id = ?))")
        params.extend([group_id, group_id])

    where = "WHERE " + " AND ".join(clauses)

    if group_id == UNCATEGORIZED_EXPENSE_CATEGORY_ID:
        select_id   = f"'{UNCATEGORIZED_EXPENSE_CATEGORY_ID}' AS series_id"
        select_name = f"'{UNCATEGORIZED_EXPENSE_CATEGORY_NAME}' AS series_name"
        select_col  = "NULL AS series_color"
        type_expr   = "'expense'"
        join        = "LEFT JOIN category c ON c.id = t.category_id LEFT JOIN category p ON p.id = c.parent_id"
    elif group_id == UNCATEGORIZED_INCOME_CATEGORY_ID:
        select_id   = f"'{UNCATEGORIZED_INCOME_CATEGORY_ID}' AS series_id"
        select_name = f"'{UNCATEGORIZED_INCOME_CATEGORY_NAME}' AS series_name"
        select_col  = "NULL AS series_color"
        type_expr   = "'income'"
        join        = "LEFT JOIN category c ON c.id = t.category_id LEFT JOIN category p ON p.id = c.parent_id"
    elif group_id:
        # Drill-down switches the series identity from top-level groups to the group's leaf categories without
        # changing the payload shape, so the trends UI can reuse one charting pipeline for both levels.
        select_id   = f"{_summary_uncategorized_id_sql('category')}   AS series_id"
        select_name = f"{_summary_uncategorized_name_sql('category')} AS series_name"
        select_col  = "NULL                                AS series_color"
        type_expr   = _summary_uncategorized_type_sql('category')
        # Keep the parent join available because the shared reporting filters above still
        # read parent-group metadata such as exclude-from-totals and system category type.
        join        = "LEFT JOIN category c ON c.id = t.category_id LEFT JOIN category p ON p.id = c.parent_id"
    else:
        select_id   = f"{_summary_uncategorized_id_sql('group')}   AS series_id"
        select_name = f"{_summary_uncategorized_name_sql('group')} AS series_name"
        select_col  = "NULL                                          AS series_color"
        type_expr   = _summary_uncategorized_type_sql('group')
        join        = "LEFT JOIN category c ON c.id = t.category_id LEFT JOIN category p ON p.id = c.parent_id"

    select_type = f"{type_expr} AS series_category_type"
    # Signed net per series (see _summary_signed_total_sql): a group that *net-refunded* a month reduces
    # that month's total instead of inflating it, so the Trends "Total per month" bar agrees with the
    # single-period spending total. The stacked by-group area chart floors each band at zero client-side
    # for readable stacking; every numeric total keeps this true sign.
    select_total = f"{_summary_signed_total_sql(type_expr)} AS total"

    with get_db() as conn:
        # Category rollups read the split-expansion seam: a split transaction contributes one row
        # per allocation, so every facet, sentinel and exclusion guard below applies per part
        # without being restated. See services/txn_splits.py.
        _expanded = txn_effective_sql(conn, expand=True)
        rows = conn.execute(
            f"""
            SELECT
                strftime('%Y-%m', t.date) AS month,
                {select_id},
                {select_name},
                {select_col},
                {select_type},
                {select_total},
                MIN(t.date) AS first_date,
                MAX(t.date) AS last_date
            FROM   {_expanded} t
            {join}
            {where}
            GROUP BY month, series_id
            ORDER BY month, total DESC
            """,
            params,
        ).fetchall()

    return [dict(r) for r in rows]
