# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Whether an account group's stated balances reconcile with its transactions, allowing for lag
(`docs/data-model.md` → *Balance reconciliation*).

A stated balance is a snapshot taken at some moment, not a day's close. Between the bank and the ledger a
row can be dated days before the balance reflects it, or arrive days after the balance already has
(`docs/building-a-connector.md` → *Balances*). So a snapshot is not compared with the rows posted through
its own date alone: it reconciles at an opening level if the ledger's balance at the close of any day
within `RECONCILE_LAG_DAYS` of it, worked from that level, equals it. A run of snapshots that share a
level reconciles; a snapshot no lag can explain starts a new run. A run that ends with the snapshots
returning to the level before it was lag or a correction and is dropped, so what is left is the level
changing and staying changed: a row missing, or one too many.

A group the user set not to be checked, or whose balance never moves while its rows do (`passes_through`),
is not reconciled at all.

Only data is judged here; whether a finding has been shown long enough, or was dismissed, is decided by
the callers (`shown_discrepancies`), since the first depends on today and the second on the user.
"""

import json
from bisect import bisect_right
from datetime import date, timedelta
from typing import Optional

from backend.db.epochs import BALANCE_HISTORY_EPOCH_KEY, db_meta_epoch
from backend.services.account_balances import BALANCE_DAY_SQL
from backend.services.account_groups import group_account_ids
from backend.services.cache_fill import MISS, fill_once
from backend.services.signal_dismissals import dismissed_keys

# How many days a stated balance and the dates of the rows it reflects may be apart, in either direction.
# Set from observed SimpleFIN data, where a bank dated rows up to a day before its balance reflected them.
RECONCILE_LAG_DAYS = 2

# How long a difference must last before it is reported, and before its Task becomes an alert. Separate
# from the date lag because what it waits for is delivery: a source has sent the rows behind a balance up to
# three days after the balance moved, and they reach the ledger only at the next sync.
REPORT_AFTER_DAYS = 4
ESCALATE_AFTER_DAYS = 2 * REPORT_AFTER_DAYS

# The dismissal store's kind and key prefix for a discrepancy (`services/signal_dismissals.py`).
RECONCILE_KIND = "balance_reconcile"


def reconcile_key(root_id: str, since: str) -> str:
    """A discrepancy's dismissal key. It names the day the difference began, so a later, different one on the
    same group is reported afresh."""
    return f"{RECONCILE_KIND}:{root_id}:{since}"


def _cents(value: float) -> int:
    return int(round(value * 100))


def _partial_sums(amounts: list) -> set:
    """What the rows of one day can add up to, taken any number at a time, in cents: a snapshot taken partway
    through a day holds some of its rows and not others. A busy day is taken whole or not at all, since its
    combinations grow too fast to list."""
    if len(amounts) > _PARTIAL_DAY_ROW_CAP:
        return {0, sum(amounts)}
    sums = {0}
    for amount in amounts:
        sums |= {value + amount for value in sums}
    return sums


# The most rows a day may have for every combination of them to be tried (see `_partial_sums`).
_PARTIAL_DAY_ROW_CAP = 8


class _Ledger:
    """A group's live, posted rows by posting day, in cents, with what the rows before each day moved."""

    def __init__(self, rows: list):
        by_day = {}
        for row in rows:
            by_day.setdefault(row["day"], []).append(_cents(row["amount"]))
        self.days = sorted(by_day)
        self.before = [0]
        for day in self.days:
            self.before.append(self.before[-1] + sum(by_day[day]))
        self.partial = {day: _partial_sums(by_day[day]) for day in self.days}

    def levels(self, day: str, balance: float) -> tuple[set, int]:
        """The opening levels a snapshot is consistent with, and the one it gives taken as its own day's close.

        It may hold every row through any day within `RECONCILE_LAG_DAYS` either side of its date, and some of
        the day after (from none of the earliest day's rows to all of the latest's): an opening level is the
        balance plus what those rows moved, since a transaction's amount is positive for money out."""
        stated = _cents(balance)
        snapshot = date.fromisoformat(day)
        levels = set()
        for shift in range(-RECONCILE_LAG_DAYS - 1, RECONCILE_LAG_DAYS):
            through = (snapshot + timedelta(days=shift)).isoformat()
            index = bisect_right(self.days, through)
            base = stated + self.before[index]
            following = self.days[index] if index < len(self.days) else None
            if following and following <= (snapshot + timedelta(days=shift + 1)).isoformat():
                levels |= {base + value for value in self.partial[following]}
            else:
                levels.add(base)
        return levels, stated + self.before[bisect_right(self.days, day)]


def discrepancies(stated: list, ledger: _Ledger) -> list[dict]:
    """Where a group's stated balances (one per date, oldest first) stopped reconciling with its
    transactions, oldest first.

    Each is `{since, amount, since_balance, agreed_on, agreed_balance}`: the first stated balance no lag
    explains, how much higher (positive) or lower the balances have stood than the transactions account for
    since, and that balance; then the last stated balance before it that the transactions do account for,
    and that one. The row missing or extra lies between the two, give or take the lag. The first run's level
    is the baseline whatever it is, because rows dated just before the first stated balance may not be in it
    yet."""
    runs = []
    for row in stated:
        levels, closing = ledger.levels(row["as_of_date"], row["balance"])
        shared = runs[-1]["levels"] & levels if runs else set()
        if shared:
            runs[-1].update(levels=shared, closing=closing, last=row)
        else:
            runs.append({"first": row, "last": row, "levels": levels, "closing": closing})
        # A run the snapshots have left to return to the level before it changed nothing.
        while len(runs) >= 3 and runs[-3]["levels"] & runs[-1]["levels"]:
            after = runs.pop()
            runs.pop()
            runs[-1].update(levels=runs[-1]["levels"] & after["levels"], closing=after["closing"], last=after["last"])

    def level(run):
        # Of the levels a run allows, the one nearest its last snapshot taken as its day's close.
        return min(run["levels"], key=lambda value: (abs(value - run["closing"]), value))

    return [{
        "since": later["first"]["as_of_date"],
        "amount": (level(later) - level(earlier)) / 100,
        "since_balance": later["first"]["balance"],
        "agreed_on": earlier["last"]["as_of_date"],
        "agreed_balance": earlier["last"]["balance"],
    } for earlier, later in zip(runs, runs[1:])]


def with_rows_window(item: dict, rows: list) -> dict:
    """`item` with `rows_from` and `rows_to`, the transaction dates a list shows to hold the row behind it.

    A stated balance may reflect rows posted up to `RECONCILE_LAG_DAYS` either side of its date, so the row
    posted between that many days before `agreed_on` and after `since`. A list filters on a row's date, which
    can be days before its posting date, so the window starts at the earliest date among the rows posted in
    it."""
    start = (date.fromisoformat(item["agreed_on"]) - timedelta(days=RECONCILE_LAG_DAYS)).isoformat()
    end = (date.fromisoformat(item["since"]) + timedelta(days=RECONCILE_LAG_DAYS)).isoformat()
    dated = [row["date"] for row in rows if start <= row["day"] <= end and row["date"]]
    return {**item, "rows_from": min([start, *dated]), "rows_to": end}


def passes_through(stated: list, rows: list) -> bool:
    """Whether a group's balance stays put while its transactions move it, which says the feed sends only one
    side of what happens on the account: a wallet that pays from a bank, whose payments arrive but whose
    funding does not. Its transactions cannot account for its balance, so it is not reconciled. Judged from
    the data, so it stops applying once the balance moves.

    Every stated balance must be the same, over at least `REPORT_AFTER_DAYS`, with a row of some amount posted
    between the first and the last."""
    first, last = stated[0]["as_of_date"], stated[-1]["as_of_date"]
    if len({_cents(row["balance"]) for row in stated}) != 1:
        return False
    if (date.fromisoformat(last) - date.fromisoformat(first)).days < REPORT_AFTER_DAYS:
        return False
    return any(first < row["day"] <= last and _cents(row["amount"]) for row in rows)


def _every_discrepancy(conn) -> dict:
    """`{root_id: [discrepancy, ...]}` for every group with two or more stated balances, from data alone, served
    from db_meta while `BALANCE_HISTORY_EPOCH_KEY` has not moved: it watches the rows, the stated balances
    and the account fields this reads, and a Tasks poll asks on every page change."""
    def read():
        row = conn.execute("SELECT value FROM db_meta WHERE key = ?", (_CACHE_KEY,)).fetchone()
        if row:
            try:
                cached = json.loads(row["value"])
                if cached.get("epoch") == db_meta_epoch(conn, BALANCE_HISTORY_EPOCH_KEY):
                    return cached["found"]
            except (TypeError, ValueError, KeyError, AttributeError):
                pass
        return MISS

    def fill() -> dict:
        # Read before computing, so a write landing meanwhile leaves the result stamped older than it.
        epoch = db_meta_epoch(conn, BALANCE_HISTORY_EPOCH_KEY)
        found = _compute(conn)
        held = conn.in_transaction
        conn.execute(
            "INSERT INTO db_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_CACHE_KEY, json.dumps({"epoch": epoch, "found": found})),
        )
        if not held:
            conn.commit()
        return found

    return fill_once(conn, _CACHE_KEY, read, fill)


# A change to the shape of what is cached needs a migration that deletes this key, since an upgrade does not
# move the epoch (migration 110).
_CACHE_KEY = "balance_reconcile_discrepancies"


def _compute(conn, only_roots: Optional[set] = None, without: frozenset = frozenset()) -> dict:
    # The latest recorded figure stands for each date, as it does for `current_balances`' anchor.
    stated = {}
    for row in conn.execute(
        """
        SELECT COALESCE(a.parent_account_id, a.id) AS root_id, b.as_of_date, b.balance
        FROM account_balance b
        JOIN account a ON a.id = b.account_id
        JOIN account r ON r.id = COALESCE(a.parent_account_id, a.id)
        WHERE r.trashed_at IS NULL AND r.skip_balance_reconcile = 0
        ORDER BY b.as_of_date, b.recorded_at
        """):
        stated.setdefault(row["root_id"], {})[row["as_of_date"]] = row
    stated = {root_id: [by_date[day] for day in sorted(by_date)]
              for root_id, by_date in stated.items() if len(by_date) >= 2 and (only_roots is None or root_id in only_roots)}
    if not stated:
        return {}
    rows = {}
    members = group_account_ids(conn, stated)
    for row in conn.execute(
        f"""
        SELECT t.id, COALESCE(a.parent_account_id, a.id) AS root_id, {BALANCE_DAY_SQL["posted"]} AS day, t.date,
               t.amount
        FROM txn t
        JOIN account a ON a.id = t.account_id
        WHERE t.account_id IN ({",".join("?" * len(members))})
          AND t.trashed_at IS NULL AND t.is_pending = 0
        """, members):
        if row["id"] not in without:
            rows.setdefault(row["root_id"], []).append(row)
    found = {}
    for root_id, snapshots in stated.items():
        group_rows = rows.get(root_id, [])
        if passes_through(snapshots, group_rows):
            continue
        items = [with_rows_window(item, group_rows) for item in discrepancies(snapshots, _Ledger(group_rows))]
        if items:
            found[root_id] = items
    return found


def reconciles_without(conn, root_ids: set, txn_ids: set) -> dict:
    """For each group whose stated balances do not reconcile, whether they would without the given rows:
    `{root_id: "explains" | "reduces"}`, and nothing for a group the rows make no difference to."""
    every = _every_discrepancy(conn)
    roots = {root_id for root_id in root_ids if every.get(root_id)}
    if not roots:
        return {}
    left = _compute(conn, roots, frozenset(txn_ids))
    return {root_id: "explains" if not left.get(root_id) else "reduces"
            for root_id in roots if len(left.get(root_id, [])) < len(every[root_id])}


def shown_discrepancies(conn, root_ids: Optional[list] = None, today: Optional[date] = None) -> dict:
    """`{root_id: [discrepancy, ...]}` for the groups (every one when `root_ids` is None) with a discrepancy to
    report, newest first.

    One is reported once it has lasted `REPORT_AFTER_DAYS`, so rows a source has yet to deliver are not, and
    until it is dismissed. Each carries `days`, how long it has lasted, which the Tasks escalate on, and
    `key`, its dismissal key."""
    today = today or date.today()
    every = _every_discrepancy(conn)
    dismissed = dismissed_keys(conn)
    shown = {}
    for root_id in (every if root_ids is None else root_ids):
        items = []
        for item in every.get(root_id, []):
            days = (today - date.fromisoformat(item["since"])).days
            key = reconcile_key(root_id, item["since"])
            if days >= REPORT_AFTER_DAYS and key not in dismissed:
                items.append({**item, "days": days, "key": key})
        if items:
            shown[root_id] = items[::-1]
    return shown


def account_discrepancies(conn, root_id: str, today: Optional[date] = None) -> list:
    """The group's discrepancies to report, newest first, or an empty list."""
    return shown_discrepancies(conn, [root_id], today).get(root_id, [])
