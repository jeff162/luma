# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Checking what a connection delivered against a file from somewhere else (`docs/data-model.md` → *Data
validation*). Nothing is imported, and no transaction changes. What the account holder's own file shows of a
problem already recorded is kept with it as evidence.

Each file row is paired one-to-one with a transaction of the same account group by its exact amount and the
nearest date. What is left on either side is the finding, and one left on each side that look like the same
transaction are shown together as a possible wrong amount.

- **Only the days a connection covers are judged**, from its first transaction in the account on. Before that
  the ledger rests on imported files, which may be the very source being compared.
- **The last few days are not judged**, because a source can deliver a transaction days late.
- **Rows outside the judged days still take part in the pairing**, so a transaction that the two sources date
  on either side of an edge is not reported on both.
- **Exchanged dates show only as a combination.** Two equal charges whose charge and posting dates were crossed
  have the same dates on both sides, so they pair, and are found by comparing which dates go together.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

from backend.services.balance_reconciliation import REPORT_AFTER_DAYS
from backend.services.data_problems import (
    CORRECTABLE,
    KIND_DATE,
    KIND_EXTRA,
    KIND_MISSING,
    SETTLED,
    description_words,
    keep_verdicts,
    mark_key,
    missing_mark_prefix,
    sent_near,
)
from backend.services.statement_evidence import AS_SENT, MAX_LINES, WRONG, mask_numbers, side_by_side, stated_line

# How far apart two sources can date one transaction.
MATCH_DAYS = 5

# Words that say how money moved and not with whom, so sharing one does not make two descriptions alike.
_GENERIC_WORDS = frozenset(
    "ach and atm bill card check com credit debit deposit electronic for from inc llc mobile online pay payment pos "
    "purchase recurring the transaction transfer visa mastercard web withdrawal".split())


@dataclass(frozen=True)
class FileRow:
    """One row of the file, its amount signed as the ledger signs amounts. `cells` is the row as written, and
    `posted_date` is None where the file has one date."""
    row: int
    date: str
    amount: float
    description: str
    cells: dict[str, str] = field(default_factory=dict)
    posted_date: str | None = None

    @property
    def day(self) -> str:
        return self.posted_date or self.date


def checkable_accounts(conn) -> list[dict]:
    """The account groups a connection has delivered to: `since` is its first transaction there, `through` the
    last day it can be expected to have delivered in full."""
    names = defaultdict(set)
    through: dict[str, str] = {}
    for row in conn.execute(
        """
        SELECT COALESCE(a.parent_account_id, a.id) AS root_id, ca.provider_name, ca.coverage_through_date AS through
        FROM   connection_account ca JOIN account a ON a.id = ca.account_id
        WHERE  COALESCE(ca.mapping_mode, 'skip') != 'skip' AND ca.coverage_through_date IS NOT NULL
        """):
        names[row["root_id"]].add(row["provider_name"] or "")
        through[row["root_id"]] = max(through.get(row["root_id"], ""), row["through"][:10])
    out = []
    for row in conn.execute(
        """
        SELECT COALESCE(a.parent_account_id, a.id) AS root_id, MIN(COALESCE(t.posted_date, t.date)) AS since
        FROM   txn t JOIN import_batch b ON b.id = t.import_batch_id JOIN account a ON a.id = t.account_id
        WHERE  b.connection_id IS NOT NULL
        GROUP  BY root_id
        """):
        root = conn.execute("SELECT COALESCE(NULLIF(display_name, ''), name) AS name FROM account WHERE id = ?",
                            (row["root_id"],)).fetchone()
        if row["root_id"] in through and root:
            settled = date.fromisoformat(through[row["root_id"]]) - timedelta(days=REPORT_AFTER_DAYS)
            out.append({"id": row["root_id"], "name": root["name"], "source_names": sorted(names[row["root_id"]] - {""}),
                        "since": row["since"], "through": settled.isoformat()})
    return sorted(out, key=lambda account: account["name"].lower())


def check(conn, rows_by_account: dict[str, list[FileRow]], *, from_holder: bool = False) -> list[dict]:
    """The findings for each account the file has rows for, in the order of `checkable_accounts`. A file
    `from_holder` is kept as evidence for the problems it covers."""
    return [_check_account(conn, account, rows_by_account[account["id"]], from_holder)
            for account in checkable_accounts(conn) if rows_by_account.get(account["id"])]


def _check_account(conn, account: dict, rows: list[FileRow], from_holder: bool) -> dict:
    ledger = [dict(row) for row in conn.execute(
        """
        SELECT t.id, t.date, t.posted_date, t.amount, t.is_pending, t.trashed_at, t.rejection_reason,
               COALESCE(b.connection_id, b.profile_id) IS NOT NULL AS from_source,
               t.raw_name, t.merchant_name, t.external_transaction_id,
               COALESCE(NULLIF(t.display_name, ''), NULLIF(t.merchant_name, ''), t.raw_name) AS description
        FROM   txn t JOIN account a ON a.id = t.account_id LEFT JOIN import_batch b ON b.id = t.import_batch_id
        WHERE  COALESCE(a.parent_account_id, a.id) = ? AND COALESCE(t.posted_date, t.date) >= ?
        ORDER  BY COALESCE(t.posted_date, t.date), t.rowid
        """, (account["id"], _shift(account["since"], -2 * MATCH_DAYS)))]
    recorded = _recorded(conn, account["id"])
    problem_of = {entry["txn_id"]: entry["kind"] for entry in recorded if entry["txn_id"]}
    fine = {row["mark_key"] for row in conn.execute("SELECT mark_key FROM data_problem_mark WHERE mark = ?", (SETTLED,))}
    for txn in ledger:
        txn["problem"], txn["fine"] = problem_of.get(txn["id"]), mark_key(txn) in fine
    first = max(account["since"], min(row.day for row in rows))
    last = min(account["through"], max(row.day for row in rows))
    result = {"account_id": account["id"], "account_name": account["name"], "since": account["since"],
              "through": account["through"], "from": first, "to": last,
              "too_recent": sum(row.day > account["through"] for row in rows), "matched": 0, "reversed": False,
              "doubtful": False, "recorded": 0, "evidence_for": 0,
              "missing": [], "trashed": [], "extra": [], "wrong_amounts": [], "exchanged": []}
    if last < first:
        return {**result, "from": None, "to": None}

    near = [row for row in rows if row.day >= _shift(first, -MATCH_DAYS)]
    live = [txn for txn in ledger if not txn["trashed_at"]]
    pairs = _pair(near, live)
    # Card exports often write a charge as a positive amount, where most files mean money in.
    if len(pairs) * 2 < len(near):
        flipped = [replace(row, amount=-row.amount) for row in near]
        flipped_pairs = _pair(flipped, live)
        if len(flipped_pairs) * 2 > len(near):
            near, pairs, result["reversed"] = flipped, flipped_pairs, True

    # Those outside the judged days are kept as well, for one side of a wrong amount can be there.
    unpaired = [row for row in near if row.row not in pairs]
    trashed = _pair(unpaired, [txn for txn in ledger if txn["trashed_at"]])
    result["matched"] = sum(first <= row.day <= last for row in near if row.row in pairs)
    in_period = sum(first <= row.day <= last for row in near)
    # Most of an account's own file matches, so one where most does not is probably another account's.
    result["doubtful"] = result["matched"] * 2 < in_period
    known = _pair_recorded(unpaired, recorded, {txn["id"] for txn in live}, {txn["id"] for txn in pairs.values()})
    covered = [entry for entry in recorded if first <= (entry["posted_date"] or entry["date"]) <= last]
    result["recorded"] = len(covered)
    if from_holder and not result["doubtful"]:
        verdicts = _verdicts(conn, covered, near, pairs, known)
        result["evidence_for"] = sum(len(found) for found in verdicts.values())
        for problem_id, found in verdicts.items():
            keep_verdicts(conn, problem_id, found)
    unpaired = [row for row in unpaired if row.row not in known]
    called_fine = _pair(unpaired, _missing_called_fine(conn, account["id"]))
    in_file = {}
    for row in unpaired:
        judged = first <= row.day <= last
        entry = {"row": row.row, "date": row.date, "amount": row.amount, "description": row.description, "judged": judged}
        if txn := trashed.get(row.row):
            if judged:
                result["trashed"].append({**entry, "txn_id": txn["id"], "as_duplicate": bool(txn["rejection_reason"])})
        else:
            in_file[row.row] = {**entry, "record": row.cells, "fine": row.row in called_fine}
    paired_ids = {txn["id"] for txn in pairs.values()}
    extra = [txn for txn in live if txn["id"] not in paired_ids and not txn["is_pending"]
             and _shift(first, -MATCH_DAYS) <= _day(txn) <= _shift(last, MATCH_DAYS)]
    in_luma = {txn["id"]: _ledger_entry(txn, date=_day(txn), judged=first <= _day(txn) <= last) for txn in extra}

    same = _pair_wrong_amounts([row for row in unpaired if row.row in in_file], extra)
    same = {number: txn_id for number, txn_id in same.items() if in_file[number]["judged"] or in_luma[txn_id]["judged"]}
    result["wrong_amounts"] = [{"in_luma": in_luma[txn_id], "in_file": in_file[number],
                                "fine": in_luma[txn_id]["fine"]} for number, txn_id in same.items()]
    result["missing"] = [entry for number, entry in in_file.items() if entry["judged"] and number not in same]
    result["extra"] = [entry for txn_id, entry in in_luma.items() if entry["judged"] and txn_id not in same.values()
                       and problem_of.get(txn_id) is None]
    result["exchanged"] = _exchanged([(row, pairs[row.row]) for row in near if row.row in pairs], first, last)
    return result


def _ledger_entry(txn: dict, **values) -> dict:
    return {"txn_id": txn["id"], "amount": txn["amount"], "description": txn["description"],
            "in_problems": txn["problem"] is not None, "fine": txn["fine"],
            # Data problems follows a source, so it takes only what one sent.
            "can_report": bool(txn["from_source"]), **values}


# ---- a wrong amount ---------------------------------------------------------


def _pair_wrong_amounts(rows: list[FileRow], txns: list[dict]) -> dict[int, str]:
    """The leftover transaction each leftover file row may be with another amount, by row number. Only a pair in
    which each is the other's single best choice counts, since a guess would hide two real differences."""
    found: dict[int, str] = {}
    choices: dict[tuple, list] = defaultdict(list)
    for row in rows:
        for txn in txns:
            if txn["problem"] is not None:
                continue
            days, _ = _apart(row, txn)
            alike, garbled = _same_party(row, txn), _garbled(row.amount, txn["amount"])
            if days <= MATCH_DAYS and (alike or garbled):
                rank = (not (alike and garbled), days)
                choices["row", row.row].append((rank, txn["id"]))
                choices["txn", txn["id"]].append((rank, row.row))
    for (side, number), options in choices.items():
        if side == "row" and (txn_id := _single_best(options)) and _single_best(choices["txn", txn_id]) == number:
            found[number] = txn_id
    return found


def _single_best(options: list[tuple]):
    best = min(rank for rank, _ in options)
    chosen = [other for rank, other in options if rank == best]
    return chosen[0] if len(chosen) == 1 else None


def _party_words(text: str | None) -> frozenset[str]:
    return description_words(text) - _GENERIC_WORDS


def _same_party(row: FileRow, txn: dict) -> bool:
    """Whether both descriptions name someone in common, for money moving the same way. A refund is not its
    purchase with a wrong amount, but an equal amount the other way may be a wrong sign."""
    if row.amount * txn["amount"] < 0 and abs(row.amount + txn["amount"]) >= 0.005:
        return False
    own = _party_words(" ".join(str(txn[name] or "") for name in ("raw_name", "merchant_name", "description")))
    return bool(own & _party_words(row.description))


def _garbled(one: float, other: float) -> bool:
    """Whether one amount is the other with its cents lost or its decimal point moved. Both keep at least two
    digits in common, since any two round amounts would agree on one."""
    if one * other <= 0:
        return False
    small, large = sorted((round(abs(one) * 100), round(abs(other) * 100)))
    digits = str(small).rstrip("0")
    return ((len(digits) >= 2 and digits == str(large).rstrip("0"))
            or (small >= 1000 and small % 100 == 0 and small // 100 == large // 100))


# ---- exchanged dates --------------------------------------------------------


def _exchanged(pairs: list[tuple[FileRow, dict]], first: str, last: str) -> list[dict]:
    """Groups of equal amounts that have the same charge dates and the same posting dates on both sides,
    combined differently. A date that merely differs is not one, since sources often date a charge a day apart.

    The posting date says which transaction is which, so what is wrong is read as the charge date. Across
    different merchants that does not hold, and the group is shown without being reportable."""
    by_cents = defaultdict(list)
    for row, txn in pairs:
        if row.posted_date and txn["posted_date"] and (row.date, row.posted_date) != (txn["date"], txn["posted_date"]):
            by_cents[round(txn["amount"] * 100)].append((row, txn))
    groups = []
    for alike in by_cents.values():
        for group in _sharing_dates(alike):
            rows, txns = [row for row, _ in group], [txn for _, txn in group]
            if (Counter(row.date for row in rows) != Counter(txn["date"] for txn in txns)
                    or Counter(row.posted_date for row in rows) != Counter(txn["posted_date"] for txn in txns)
                    or not any(first <= row.day <= last for row in rows)):
                continue
            charged = defaultdict(list)
            for row in sorted(rows, key=lambda row: row.date):
                charged[row.posted_date].append(row.date)
            wrong = []
            for txn in txns:
                if txn["date"] in charged[txn["posted_date"]]:
                    charged[txn["posted_date"]].remove(txn["date"])
                else:
                    wrong.append(txn)
            if not wrong or all(txn["problem"] for txn in wrong):
                continue
            words = [_party_words(row.description) for row in rows]
            one_merchant = bool(frozenset.intersection(*words)) or len({row.description for row in rows}) == 1
            entries = [_ledger_entry(txn, date=txn["date"], posted_date=txn["posted_date"],
                                     expected_date=charged[txn["posted_date"]].pop(0)) for txn in wrong]
            groups.append({"transactions": sorted(entries, key=lambda entry: (entry["posted_date"], entry["date"])),
                           "fine": any(entry["fine"] for entry in entries),
                           "can_report": one_merchant and all(entry["can_report"] for entry in entries)})
    return sorted(groups, key=lambda group: group["transactions"][0]["posted_date"])


def _sharing_dates(pairs: list[tuple[FileRow, dict]]) -> list[list[tuple[FileRow, dict]]]:
    """The pairs split into groups that have no date in common."""
    groups: list[tuple[set, list]] = []
    for row, txn in pairs:
        dates = {("charged", row.date), ("charged", txn["date"]),
                 ("posted", row.posted_date), ("posted", txn["posted_date"])}
        members = [(row, txn)]
        apart = []
        for group in groups:
            if group[0] & dates:
                dates |= group[0]
                members = group[1] + members
            else:
                apart.append(group)
        groups = [*apart, (dates, members)]
    return [members for _, members in groups]


# ---- pairing ----------------------------------------------------------------


def _recorded(conn, root: str) -> list[dict]:
    """The transactions of the account group that are already in a data problem."""
    return [dict(row) for row in conn.execute(
        """
        SELECT p.id, p.problem_id, p.txn_id, p.date, p.posted_date, p.amount, p.description, p.expected_date,
               p.expected_amount, p.result, d.kind
        FROM   data_problem_txn p JOIN data_problem d ON d.id = p.problem_id
        LEFT   JOIN txn t ON t.id = p.txn_id
        JOIN   account a ON a.id = COALESCE(
            t.account_id, (SELECT id FROM account WHERE external_account_id = p.external_account_id))
        WHERE  p.role = 'suspect' AND COALESCE(a.parent_account_id, a.id) = ?
        ORDER  BY p.rowid
        """, (root,))]


def _missing_called_fine(conn, root: str) -> list[dict]:
    """The missing transactions the user has settled, in the shape `_pair` takes."""
    return [_as_txn(row["mark_key"], row["date"], row["amount"]) for row in conn.execute(
        "SELECT mark_key, date, amount FROM data_problem_mark WHERE mark = ? AND substr(mark_key, 1, ?) = ?",
        (SETTLED, len(missing_mark_prefix(root)), missing_mark_prefix(root)))]


def _as_txn(entry_id: str, day: str, amount: float) -> dict:
    return {"id": entry_id, "date": day, "posted_date": None, "amount": amount, "problem": None}


def _pair_recorded(rows: list[FileRow], recorded: list[dict], live: set[str], paired: set[str]) -> dict[int, str]:
    """The recorded problem each leftover file row belongs to, by row number: a transaction recorded as missing
    that the ledger still lacks, or the right version of a live one whose date or amount is recorded as wrong."""
    wanted = [_as_txn(entry["id"], entry["expected_date"] or entry["date"],
                      entry["amount"] if entry["expected_amount"] is None else entry["expected_amount"])
              for entry in recorded
              if (entry["txn_id"] not in live and entry["result"] != "fixed" if entry["kind"] == KIND_MISSING
                  else entry["kind"] in CORRECTABLE and entry["txn_id"] in live - paired)]
    return {number: txn["id"] for number, txn in _pair(rows, wanted).items()}


# ---- evidence for what is already recorded ----------------------------------


def _verdicts(conn, recorded: list[dict], rows: list[FileRow], pairs: dict[int, dict],
              known: dict[int, str]) -> dict[str, dict]:
    """What the file shows of each recorded transaction in its period: `{problem id: {entry id: verdict}}`, as
    `statement_evidence.judge` gives them. The file is known to be the account's and to reach either side of the
    day, so lacking a transaction counts even where it has nothing that day."""
    by_number = {row.row: row for row in rows}
    paired_with = {txn["id"]: by_number[number] for number, txn in pairs.items()}
    row_of = {entry_id: by_number[number] for number, entry_id in known.items()}
    out: dict[str, dict] = defaultdict(dict)
    for entry in recorded:
        shown, verdict, around, sides = [], WRONG, False, None
        if entry["kind"] == KIND_MISSING:
            shown = [row_of.get(entry["id"]) or paired_with.get(entry["txn_id"]) or _closest(rows, entry, entry["amount"])]
        elif entry["kind"] == KIND_EXTRA:
            free = [row for row in rows if row.row not in pairs]
            if like := paired_with.get(entry["txn_id"]) or _closest(free, entry, entry["amount"]):
                shown, verdict = [like], AS_SENT
            else:
                shown, around = _lines_of_day(rows, entry)
                if not around:
                    sides = side_by_side(entry, sent_near(conn, entry["id"]), [
                        stated_line(_line_text(row), row.amount, {row.date, row.day}) for row in rows])
        else:
            right = (_dated(rows, entry, entry["expected_date"]) if entry["kind"] == KIND_DATE
                     else _closest(rows, entry, entry["expected_amount"]))
            if right:
                shown = [right]
            else:
                verdict = AS_SENT
                shown = [_dated(rows, entry, entry["date"]) if entry["kind"] == KIND_DATE
                         else _closest(rows, entry, entry["amount"])]
        if lines := [{"page": None, "text": mask_numbers(_line_text(row))} for row in shown if row]:
            out[entry["problem_id"]][entry["id"]] = {
                "verdict": verdict, "lines": lines[:MAX_LINES], **({"around": True} if around else {}),
                **({"sides": sides} if sides else {})}
    return out


def _line_text(row: FileRow) -> str:
    return ", ".join(row.cells.values())


def _closest(rows: list[FileRow], entry: dict, amount: float) -> FileRow | None:
    near = [(_apart(row, entry), row.row, row) for row in rows if abs(row.amount - amount) < 0.005]
    best = min(near, key=lambda option: option[:2], default=None)
    return best[2] if best and best[0][0] <= MATCH_DAYS else None


def _dated(rows: list[FileRow], entry: dict, day: str) -> FileRow | None:
    """The row of the entry's amount charged on `day`, the one with its posting date where several are."""
    found = [row for row in rows if abs(row.amount - entry["amount"]) < 0.005 and row.date == day]
    return min(found, key=lambda row: row.posted_date != entry["posted_date"], default=None)


def _lines_of_day(rows: list[FileRow], entry: dict) -> tuple[list[FileRow], bool]:
    """Every row of the entry's days, or the ones on either side when there are none, and whether it is those."""
    days = {entry["date"], entry["posted_date"]} - {None}
    if on_day := [row for row in rows if {row.date, row.posted_date} & days]:
        return on_day, False
    day, ordered = entry["posted_date"] or entry["date"], sorted(rows, key=lambda row: row.day)
    before = [row for row in ordered if row.day < day][-1:]
    return before + [row for row in ordered if row.day > day][:1], True


def _pair(rows: Iterable[FileRow], txns: list[dict]) -> dict[int, dict]:
    """The transaction each file row is, by row number. Every same-day pair is made before any looser one, so
    a repeat charge does not take its neighbour's transaction."""
    by_cents = defaultdict(list)
    for txn in txns:
        by_cents[round(txn["amount"] * 100)].append(txn)
    options = []
    for row in rows:
        for txn in by_cents[round(row.amount * 100)]:
            apart = _apart(row, txn)
            if apart[0] <= MATCH_DAYS:
                # Between two alike, the one already suspected of being wrong is the one left over.
                options.append((apart, txn["problem"] in (KIND_EXTRA, *CORRECTABLE), row.row, txn["id"], txn))
    pairs: dict[int, dict] = {}
    taken = set()
    for _, _, number, txn_id, txn in sorted(options, key=lambda option: option[:4]):
        if number not in pairs and txn_id not in taken:
            pairs[number] = txn
            taken.add(txn_id)
    return pairs


def _apart(row: FileRow, txn: dict) -> tuple[int, int]:
    """The days between a file row and a transaction by their closest dates, then by all of them. A file with one
    date does not say which it is, so it is held against both of the transaction's."""
    if row.posted_date and txn["posted_date"]:
        dates = [(row.date, txn["date"]), (row.posted_date, txn["posted_date"])]
    else:
        dates = [(row.date, own) for own in (txn["date"], txn["posted_date"]) if own]
    days = [abs((date.fromisoformat(own) - date.fromisoformat(other)).days) for own, other in dates]
    return min(days), sum(days)


def _day(txn: dict) -> str:
    return txn["posted_date"] or txn["date"]


def _shift(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()
