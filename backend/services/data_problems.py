# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Wrong data from a source, tracked until the source is right (`docs/data-model.md` → *Data problems*).

A problem is listed here by the garbled-copy check or by the user, keeps the source's own records as
evidence, and for a connection is checked against the provider again. Nothing here blocks an arriving row
or corrects one unasked: a suspect stays in the ledger until the user removes it.

- **What is compared is the ledger row's values as they were when it was listed** (`data_problem_txn`),
  since the ledger row may since have been removed or redated. What goes in a report is the source's record.
- **A problem and its evidence are deleted when it is closed.** A `data_problem_mark` is what stays, so a row
  already dealt with is neither listed again nor brought back by a sync.
- **A missing transaction is one the source never sent**, so its suspect has no provider id. It is fixed when a
  record the source had not sent before matches it (`_find_arrival`).
- **No write transaction is held across a provider request** (`check_problems`).
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import date, timedelta

from backend.app_logging import log_warning
from backend.services.providers.base import provider_merchant_name
from backend.services.recurring_detection import owe_recurring_rescan, payee_keys_for_ids
from backend.services.reimbursements import reimbursements_for_txn
from backend.services import statement_evidence
from backend.services.statement_evidence import AS_SENT
from backend.services.txn_trash import trash_txns

KIND_EXTRA, KIND_DATE, KIND_AMOUNT, KIND_MISSING = "extra", "wrong_date", "wrong_amount", "missing"
# The kinds that are about a transaction the source sent.
KINDS = (KIND_EXTRA, KIND_DATE, KIND_AMOUNT)
# Those with a right value, which the ledger row can be given.
CORRECTABLE = (KIND_DATE, KIND_AMOUNT)

FOUND, REPORTED, CLAIMED_FIXED, FIXED = "found", "reported", "claimed_fixed", "fixed"

SETTLED, KEEP_OUT = "settled", "keep_out"

# How many times the other row's amount a whole-number amount has to be before it reads as a garbling.
FAR_TOO_LARGE = 100
# How long after a check a sync leaves a problem alone. Under a day, so a daily sync checks every time.
CHECK_INTERVAL_HOURS = 20
# Days asked for either side of the dates in a problem, so a record whose date moved a little is still seen.
CHECK_MARGIN_DAYS = 5
# Dates further apart than this are asked for separately rather than with everything between them.
CHECK_JOIN_DAYS = 30

_MONTHS = frozenset(
    "january february march april may june july august september october november december".split())
_CHUNK = 500


class ProblemError(ValueError):
    """A request the problem's state does not allow, worded for the user."""


def _in(values: list) -> str:
    return ",".join("?" * len(values))


def _chunks(values: Iterable) -> Iterable[list]:
    values = list(values)
    for start in range(0, len(values), _CHUNK):
        yield values[start:start + _CHUNK]


# ---- recognizing a garbled copy -------------------------------------------


def description_words(text: str | None) -> frozenset[str]:
    return frozenset(re.findall(r"[^\W\d_]{3,}", (text or "").lower())) - _MONTHS


def looks_garbled(amount: float, other: float) -> bool:
    """Whether `amount` could be a garbling of `other`: its cents cut off, or far too large."""
    if abs(amount - round(amount)) > 0.001 or abs(amount - other) < 0.005 or not other:
        return False
    if amount * other > 0 and abs(other) > abs(amount) and math.trunc(other) == round(amount):
        return True
    return abs(amount) >= FAR_TOO_LARGE * abs(other)


_ROW_SQL = """
    SELECT t.id, t.account_id, t.external_transaction_id, t.date, t.posted_date, t.amount, t.trashed_at,
           COALESCE(NULLIF(t.raw_name, ''), t.merchant_name) AS description,
           COALESCE(t.posted_date, t.date) AS day, a.external_account_id,
           b.connection_id, b.profile_id, COALESCE(b.connection_id, b.profile_id) AS source_id
    FROM   txn t
    JOIN   import_batch b ON b.id = t.import_batch_id
    JOIN   account a ON a.id = t.account_id
"""


def mark_key(row) -> str:
    """What a mark names a row by: the provider's id, or for a file's row its own."""
    return row["external_transaction_id"] or f"txn:{row['id']}"


def _garbled_pairs(rows: list) -> list[tuple]:
    """`(suspect, the row beside it)` among rows of any accounts and days."""
    groups = defaultdict(list)
    for row in rows:
        words = description_words(row["description"])
        if words and row["source_id"]:
            groups[(row["source_id"], row["account_id"], row["day"], words)].append(row)
    pairs = []
    for group in groups.values():
        if len(group) < 2:
            continue
        for row in group:
            if row["trashed_at"]:
                continue
            others = [other for other in group if other is not row and looks_garbled(row["amount"], other["amount"])]
            if others:
                pairs.append((row, min(others, key=lambda other: abs(other["amount"] - row["amount"]))))
    return pairs


def find_garbled(conn, txn_ids: Iterable[str] | None = None) -> list[tuple]:
    """The garbled pairs among the given arrivals and the rows of their days, or among every connection's
    rows. A pair counts when either of its rows arrived, since the real copy can come second."""
    arrived = None if txn_ids is None else set(txn_ids)
    if arrived is None:
        rows = conn.execute(f"{_ROW_SQL} WHERE b.connection_id IS NOT NULL AND t.is_pending = 0").fetchall()
        return _garbled_pairs(rows)
    by_account = defaultdict(set)
    for chunk in _chunks(arrived):
        for row in conn.execute(
            f"SELECT account_id, COALESCE(posted_date, date) AS day FROM txn WHERE id IN ({_in(chunk)})", chunk,
        ):
            by_account[row["account_id"]].add(row["day"])
    rows = []
    for account_id, days in by_account.items():
        for chunk in _chunks(days):
            rows += conn.execute(
                f"{_ROW_SQL} WHERE t.account_id = ? AND t.is_pending = 0"
                f" AND COALESCE(t.posted_date, t.date) IN ({_in(chunk)})", (account_id, *chunk),
            ).fetchall()
    return [pair for pair in _garbled_pairs(rows) if pair[0]["id"] in arrived or pair[1]["id"] in arrived]


def list_garbled(conn, txn_ids: Iterable[str] | None = None, *, file_lines: dict | None = None) -> int:
    """Add each garbled copy not already dealt with to its source's open problem, returning how many.
    `file_lines` is `{txn id: record}` for a file import, whose line is the only evidence there will be."""
    pairs = find_garbled(conn, txn_ids)
    if not pairs:
        return 0
    marked = {row["mark_key"] for row in conn.execute("SELECT mark_key FROM data_problem_mark")}
    listed = {row["txn_id"] for row in conn.execute("SELECT txn_id FROM data_problem_txn WHERE role = 'suspect'")}
    added = 0
    for suspect, beside in pairs:
        if suspect["id"] in listed or mark_key(suspect) in marked:
            continue
        problem_id = _open_problem(conn, KIND_EXTRA, suspect)
        add_transaction(conn, problem_id, suspect, beside=beside, file_lines=file_lines)
        listed.add(suspect["id"])
        added += 1
    return added


# ---- building a problem ---------------------------------------------------


def _open_problem(conn, kind: str, row) -> str:
    """The source's `found` problem of this kind, made if there is none."""
    existing = conn.execute(
        "SELECT id FROM data_problem WHERE kind = ? AND status = ? AND source_id = ?",
        (kind, FOUND, row["source_id"]),
    ).fetchone()
    if existing:
        return existing["id"]
    if row["connection_id"]:
        source = conn.execute(
            "SELECT provider, COALESCE(NULLIF(nickname, ''), institution, provider) AS name"
            " FROM connection WHERE id = ?", (row["connection_id"],)).fetchone()
    else:
        source = conn.execute(
            "SELECT NULL AS provider, name FROM csv_import_profile WHERE id = ?", (row["profile_id"],)).fetchone()
    problem_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO data_problem (id, kind, status, source_id, connection_id, provider, source_name)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (problem_id, kind, FOUND, row["source_id"], row["connection_id"],
         source["provider"] if source else None, source["name"] if source else None),
    )
    return problem_id


def add_transaction(conn, problem_id: str, row, *, beside=None, expected_date: str | None = None,
                    expected_amount: float | None = None, file_lines: dict | None = None) -> None:
    """Put a row in a problem as a suspect, with the real one beside it where there is one."""
    suspect_id = str(uuid.uuid4())
    for entry_id, entry, role in ((suspect_id, row, "suspect"), (str(uuid.uuid4()), beside, "beside")):
        if entry is None:
            continue
        record = (file_lines or {}).get(entry["id"])
        conn.execute(
            """
            INSERT INTO data_problem_txn
                (id, problem_id, role, suspect_id, txn_id, external_transaction_id, external_account_id,
                 date, posted_date, amount, description, expected_date, expected_amount, record_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (entry_id, problem_id, role, None if role == "suspect" else suspect_id, entry["id"],
             entry["external_transaction_id"], entry["external_account_id"], entry["date"], entry["posted_date"],
             entry["amount"], entry["description"], expected_date if role == "suspect" else None,
             expected_amount if role == "suspect" else None,
             json.dumps({"record": record}) if record is not None else None),
        )


def _row_for(conn, *, txn_id: str | None = None, provider_id: str | None = None) -> dict:
    """A ledger row, or one a sync set aside as a duplicate, described as `_ROW_SQL` does."""
    if txn_id:
        row = conn.execute(f"{_ROW_SQL} WHERE t.id = ?", (txn_id,)).fetchone()
        if not row:
            raise ProblemError("Only a transaction that came from a connection or a file can be reported.")
        return dict(row)
    wanted = (provider_id or "").strip()
    if not wanted:
        raise ProblemError("Choose a transaction or give its id.")
    # A provider's own id is the tail of the stored one, which carries Luma's prefix.
    row = conn.execute(
        f"{_ROW_SQL} WHERE t.external_transaction_id = ? OR substr(t.external_transaction_id, -?) = ?",
        (wanted, len(wanted) + 1, f":{wanted}")).fetchone()
    if row:
        return dict(row)
    held = conn.execute(
        """
        SELECT d.txn_payload_json, b.connection_id
        FROM   import_batch_duplicate d JOIN import_batch b ON b.id = d.batch_id
        WHERE  b.connection_id IS NOT NULL AND json_valid(d.txn_payload_json)
          AND  (json_extract(d.txn_payload_json, '$.external_transaction_id') = ?
                OR substr(json_extract(d.txn_payload_json, '$.external_transaction_id'), -?) = ?)
        """, (wanted, len(wanted) + 1, f":{wanted}")).fetchone()
    if not held:
        raise ProblemError(f"No transaction with the id {wanted} has been received.")
    payload = json.loads(held["txn_payload_json"])
    account = conn.execute(
        "SELECT external_account_id FROM account WHERE id = ?", (payload.get("account_id"),)).fetchone()
    return {
        "id": None, "account_id": payload.get("account_id"),
        "external_transaction_id": payload["external_transaction_id"],
        "external_account_id": account["external_account_id"] if account else None,
        "date": payload.get("date"), "posted_date": payload.get("posted_date"), "amount": payload.get("amount"),
        "description": payload.get("raw_name") or payload.get("merchant_name"), "trashed_at": None,
        "connection_id": held["connection_id"], "profile_id": None, "source_id": held["connection_id"],
    }


def report_by_hand(conn, kind: str, *, txn_id: str | None = None, provider_id: str | None = None,
                   expected_date: str | None = None, expected_amount: float | None = None) -> str:
    """List a transaction the user says is wrong, returning the problem's id."""
    if kind not in KINDS:
        raise ProblemError("Unknown kind of problem.")
    if kind == KIND_DATE:
        try:
            expected_date = date.fromisoformat(expected_date or "").isoformat()
        except ValueError:
            raise ProblemError("Enter the correct date.") from None
    if kind == KIND_AMOUNT and expected_amount is None:
        raise ProblemError("Enter the correct amount.")
    row = _row_for(conn, txn_id=txn_id, provider_id=provider_id)
    if not row["source_id"]:
        raise ProblemError("Only a transaction that came from a connection or a saved file source can be reported.")
    if kind == KIND_DATE and expected_date == row["date"]:
        raise ProblemError("That is the date the transaction already has.")
    if kind == KIND_AMOUNT and abs(expected_amount - row["amount"]) < 0.005:
        raise ProblemError("That is the amount the transaction already has.")
    already = conn.execute(
        "SELECT 1 FROM data_problem_txn WHERE role = 'suspect' AND"
        " (txn_id = ? OR external_transaction_id = ?)", (row["id"], row["external_transaction_id"])).fetchone()
    if already:
        raise ProblemError("This transaction is already in a data problem.")
    if row["id"]:
        # The user is raising again what was once called fine.
        conn.execute("DELETE FROM data_problem_mark WHERE mark_key = ?", (mark_key(row),))
    beside = None
    if kind == KIND_EXTRA and row["id"]:
        words = description_words(row["description"])
        same_day = conn.execute(
            f"{_ROW_SQL} WHERE t.account_id = ? AND t.id != ? AND COALESCE(t.posted_date, t.date) = ?",
            (row["account_id"], row["id"], row["day"])).fetchall()
        beside = next((other for other in same_day
                       if other["source_id"] == row["source_id"]
                       and description_words(other["description"]) == words), None)
    problem_id = _open_problem(conn, kind, row)
    add_transaction(conn, problem_id, row, beside=beside,
                    expected_date=expected_date if kind == KIND_DATE else None,
                    expected_amount=expected_amount if kind == KIND_AMOUNT else None)
    return problem_id


# ---- what the source left out ---------------------------------------------


def report_missing(conn, *, account_id: str, day: str, amount: float, description: str, record: dict[str, str],
                   from_holder: bool = False, service: str | None = None) -> tuple[str, str]:
    """List a transaction another export of the account has and its connection did not send, returning the
    problem's id and the suspect's. `record` is the export's row, which is the evidence. The export is the
    account holder's own (`from_holder`) or that of `service`."""
    root = _root_of(conn, account_id)
    evidence = {name: statement_evidence.mask_numbers(value) for name, value in record.items() if value.strip()}
    return _list_missing(conn, root, day, amount, description, {
        "record": evidence, "from_holder": from_holder, "service": (service or "").strip() or None})


def report_missing_side(conn, *, account_id: str, other_id: str, day: str) -> tuple[str, str]:
    """List the side of a transfer that the account's connection did not send, going by the side another account
    has (`other_id`). That one is the evidence, named by the source's own ids where the same source sent it."""
    root = _root_of(conn, account_id)
    # Not `_row_for`, which has only what a source sent: the other side can have been entered by hand.
    other = conn.execute(
        """
        SELECT t.amount, t.category_id, t.external_transaction_id, COALESCE(NULLIF(t.raw_name, ''), t.merchant_name) AS description,
               COALESCE(t.posted_date, t.date) AS day, a.external_account_id, b.connection_id,
               COALESCE(NULLIF(r.display_name, ''), r.name) AS account_name
        FROM   txn t JOIN account a ON a.id = t.account_id JOIN account r ON r.id = COALESCE(a.parent_account_id, a.id)
        LEFT   JOIN import_batch b ON b.id = t.import_batch_id
        WHERE  t.id = ?
        """, (other_id,)).fetchone()
    if not other:
        raise ProblemError("The transfer is no longer in the ledger.")
    held = {"Date": other["day"], "Amount": f"{abs(other['amount']):.2f} {'out' if other['amount'] > 0 else 'in'}",
            "Description": statement_evidence.mask_numbers(other["description"] or "")}
    source = feeding_connection(conn, root)
    if source and other["connection_id"] == source["connection_id"] and other["external_transaction_id"]:
        held = {"Account": (other["external_account_id"] or "").rsplit(":", 1)[-1], "Id": _bare_id(other), **held}
    return _list_missing(conn, root, day, -other["amount"],
                         f"Transfer {'from' if other['amount'] > 0 else 'to'} {other['account_name']}",
                         {"record": {key: value for key, value in held.items() if value}, "other_side": True,
                          "category_id": other["category_id"]})


def feeding_connection(conn, root: str):
    """The connection account that delivers to an account group, or None."""
    return conn.execute(
        """
        SELECT ca.connection_id, ca.external_account_id
        FROM   connection_account ca JOIN account a ON a.id = ca.account_id
        WHERE  COALESCE(a.parent_account_id, a.id) = ? AND COALESCE(ca.mapping_mode, 'skip') != 'skip'
        ORDER  BY ca.coverage_through_date DESC LIMIT 1
        """, (root,)).fetchone()


# A mark on a missing transaction, found by its account group, amount and a date near it.
_MISSING_MARK_SQL = """
    SELECT mark_key FROM data_problem_mark
    WHERE  mark_key LIKE ? AND ABS(amount - ?) < 0.005 AND ABS(julianday(date) - julianday(?)) <= ?
    ORDER  BY ABS(julianday(date) - julianday(?)) LIMIT 1
"""


def _missing_mark_params(root: str, day: str, amount: float) -> tuple:
    return (f"{missing_mark_prefix(root)}%", amount, day, CHECK_MARGIN_DAYS, day)


def missing_state(conn, root: str, day: str, amount: float) -> str | None:
    """Whether a transaction the source did not send is already in a problem (`listed`) or was settled
    (`fine`), else None."""
    if conn.execute(
        """
        SELECT 1 FROM data_problem_txn p JOIN data_problem d ON d.id = p.problem_id
        JOIN   account a ON a.external_account_id = p.external_account_id
        WHERE  d.kind = ? AND COALESCE(a.parent_account_id, a.id) = ? AND ABS(p.amount - ?) < 0.005
          AND  ABS(julianday(p.date) - julianday(?)) <= ?
        """, (KIND_MISSING, root, amount, day, CHECK_MARGIN_DAYS)).fetchone():
        return "listed"
    return "fine" if conn.execute(_MISSING_MARK_SQL, _missing_mark_params(root, day, amount)).fetchone() else None


def _list_missing(conn, root: str, day: str, amount: float, description: str, held: dict) -> tuple[str, str]:
    source = feeding_connection(conn, root)
    if not source:
        raise ProblemError("Only a transaction of an account that a connection delivers to can be missing.")
    try:
        day = date.fromisoformat(day).isoformat()
    except ValueError:
        raise ProblemError("The transaction needs a date.") from None
    if not round(amount * 100):
        raise ProblemError("The transaction needs an amount.")
    # The user is raising again what was once called fine.
    conn.execute(f"DELETE FROM data_problem_mark WHERE mark_key = ({_MISSING_MARK_SQL})",
                 _missing_mark_params(root, day, amount))
    problem_id = _open_problem(conn, KIND_MISSING, {
        "source_id": source["connection_id"], "connection_id": source["connection_id"], "profile_id": None})
    entry_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO data_problem_txn (id, problem_id, role, external_account_id, date, amount, description, record_json)"
        " VALUES (?, ?, 'suspect', ?, ?, ?, ?, ?)",
        (entry_id, problem_id, source["external_account_id"], day, round(amount, 2), description.strip(),
         json.dumps({**held, "known": _ids_already_sent(conn, root, day, amount)})))
    return problem_id, entry_id


def _root_of(conn, account_id: str) -> str:
    row = conn.execute("SELECT COALESCE(parent_account_id, id) AS root FROM account WHERE id = ?", (account_id,)).fetchone()
    if not row:
        raise ProblemError("That account no longer exists.")
    return row["root"]


def _ids_already_sent(conn, root: str, day: str, amount: float) -> list[str]:
    """The provider ids already received for the same amount around that day, wherever they ended up. They are
    other transactions, such as an equal charge the day before, so none of them is the missing one arriving."""
    ids = {row["id"] for row in conn.execute(
        """
        SELECT t.external_transaction_id AS id FROM txn t JOIN account a ON a.id = t.account_id
        WHERE  COALESCE(a.parent_account_id, a.id) = ? AND ABS(t.amount - ?) < 0.005
          AND  t.external_transaction_id IS NOT NULL AND ABS(julianday(COALESCE(t.posted_date, t.date)) - julianday(?)) <= ?
        UNION
        SELECT json_extract(d.txn_payload_json, '$.external_transaction_id') FROM import_batch_duplicate d
        WHERE  json_valid(d.txn_payload_json) AND ABS(json_extract(d.txn_payload_json, '$.amount') - ?) < 0.005
        UNION
        SELECT mark_key FROM data_problem_mark WHERE ABS(amount - ?) < 0.005
        """, (root, amount, day, 2 * CHECK_MARGIN_DAYS, amount, amount))}
    return sorted(ids - {None})


def _find_arrival(conn, entry: dict, rows: Iterable[dict]) -> dict | None:
    """The row that is a missing transaction sent at last: its amount, a date within the check's margin, and
    an id neither received before it was listed nor already taken as another one's arrival."""
    taken = {json.loads(row["latest_json"])["row"]["external_transaction_id"] for row in conn.execute(
        "SELECT p.latest_json FROM data_problem_txn p JOIN data_problem d ON d.id = p.problem_id"
        " WHERE d.kind = ? AND p.latest_json IS NOT NULL AND p.id != ?", (KIND_MISSING, entry["id"]))}
    excluded = taken | set(json.loads(entry["record_json"])["known"])
    day, near = date.fromisoformat(entry["date"]), []
    for row in rows:
        if row["external_transaction_id"] in excluded or row["is_pending"] or abs(row["amount"] - entry["amount"]) >= 0.005:
            continue
        apart = min(abs((date.fromisoformat(sent) - day).days) for sent in (row["date"], row["posted_date"]) if sent)
        if apart <= CHECK_MARGIN_DAYS:
            near.append((apart, row["external_transaction_id"], row))
    return min(near, key=lambda found: found[:2])[2] if near else None


def _set_arrival(conn, entry: dict, arrived: dict) -> None:
    conn.execute("UPDATE data_problem_txn SET result = 'fixed', latest_json = ? WHERE id = ?",
                 (json.dumps(arrived, default=str), entry["id"]))


def settle_arrivals(conn, txn_ids: Iterable[str]) -> None:
    """Mark the missing transactions that are among rows a connection just delivered."""
    entries = [dict(row) for row in conn.execute(
        """
        SELECT p.*, COALESCE(a.parent_account_id, a.id) AS root
        FROM   data_problem_txn p JOIN data_problem d ON d.id = p.problem_id
        JOIN   account a ON a.external_account_id = p.external_account_id
        WHERE  d.kind = ? AND p.result IS NOT 'fixed' ORDER BY p.rowid
        """, (KIND_MISSING,))]
    if not entries:
        return
    arrived = defaultdict(list)
    for chunk in _chunks(txn_ids):
        for row in conn.execute(
            f"""
            SELECT t.external_transaction_id, t.amount, t.date, t.posted_date, t.raw_name, t.merchant_name, t.is_pending,
                   COALESCE(a.parent_account_id, a.id) AS root
            FROM   txn t JOIN import_batch b ON b.id = t.import_batch_id JOIN account a ON a.id = t.account_id
            WHERE  b.connection_id IS NOT NULL AND t.external_transaction_id IS NOT NULL AND t.id IN ({_in(chunk)})
            """, chunk):
            arrived[row["root"]].append(dict(row))
    settled = set()
    for entry in entries:
        if row := _find_arrival(conn, entry, arrived[entry["root"]]):
            _set_arrival(conn, entry, {"row": row})
            settled.add(entry["problem_id"])
    _settle_statuses(conn, sorted(settled))


def _missing(conn, problem_id: str, entry_id: str) -> dict:
    problem, entry = _problem(conn, problem_id), _suspect(conn, problem_id, entry_id)
    if problem["kind"] != KIND_MISSING:
        raise ProblemError("Only a missing transaction can be added.")
    return entry


def _delivered_id(conn, entry: dict) -> str | None:
    """The live ledger row a missing transaction arrived as."""
    if not entry["latest_json"]:
        return None
    row = conn.execute("SELECT id FROM txn WHERE external_transaction_id = ? AND trashed_at IS NULL",
                       (json.loads(entry["latest_json"])["row"]["external_transaction_id"],)).fetchone()
    return row["id"] if row else None


def add_to_ledger(conn, problem_id: str, entry_id: str) -> None:
    """Enter a missing transaction by hand. The problem keeps hold of the row, because duplicate detection does
    not compare a hand-entered one with its own account's: this is what notices when the source sends it too.
    The caller settles the recurring rescan it owes."""
    from backend.services.hand_entry import enter_transaction

    entry = _missing(conn, problem_id, entry_id)
    if _delivered_id(conn, entry) or _live_row(conn, entry):
        raise ProblemError("The transaction is already in the ledger.")
    account = conn.execute("SELECT id FROM account WHERE external_account_id = ? AND trashed_at IS NULL",
                           (entry["external_account_id"],)).fetchone()
    if not account:
        raise ProblemError("The account is no longer there.")
    # A transfer's side takes the other side's category, or it would count as income or spending.
    category = conn.execute("SELECT id FROM category WHERE id = ?",
                            (json.loads(entry["record_json"]).get("category_id"),)).fetchone()
    txn_id = enter_transaction(conn, account_id=_root_of(conn, account["id"]), date=entry["date"],
                               amount=entry["amount"], payee=entry["description"] or "Unknown",
                               category_id=category["id"] if category else None)
    conn.execute("UPDATE data_problem_txn SET txn_id = ? WHERE id = ?", (txn_id, entry_id))


def drop_added_copy(conn, problem_id: str, entry_id: str) -> None:
    """Keep the row the source sent in place of the one entered by hand, with the user's edits."""
    from backend.services.duplicate_detection import confirm_duplicate

    entry = _missing(conn, problem_id, entry_id)
    delivered = _delivered_id(conn, entry)
    added = _live_row(conn, entry)
    if not delivered or not added:
        raise ProblemError("The ledger does not have it twice.")
    confirm_duplicate(conn, keep_id=delivered, drop_id=added["id"], reason=None)


def _id_and_value(line: str) -> tuple[str, str] | None:
    """Split a line into the provider's id and the value after it. The value is the last word and the id
    is everything before the spaces or commas ahead of it, so an id may contain either. A line with no
    whitespace splits at its first comma. Whitespace at either end, such as a pasted non-breaking space, is
    ignored. None when there is no value.

    Split with string methods: the pattern `(.+?)[\\s,]+(\\S+)` took time in the square of the line's length
    on a line with no value, and the text box takes 50,000 characters."""
    line = line.strip()
    parts = line.rsplit(None, 1)
    if len(parts) == 2:
        head, value = parts
    else:
        head, _comma, value = line.partition(",")
    value = value.lstrip(",")
    end = len(head)
    while end and (head[end - 1].isspace() or head[end - 1] == ","):
        end -= 1
    if not end or not value:
        return None
    return head[:end], value


def report_by_ids(conn, kind: str, text: str) -> list[str]:
    """List the transactions named in `text`, one a line: the provider's id, then the right date or amount
    for a kind that has one. Raises naming every line that failed, for the caller to roll back the rest. An
    amount is written without a sign and takes the direction of the transaction as received."""
    failures, problem_ids = [], []
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip(" \t,")
        if not line:
            continue
        try:
            provider_id, value = line, None
            if kind != KIND_EXTRA:
                split = _id_and_value(line)
                if not split:
                    raise ProblemError("Enter the transaction id and the correct date, such as 2026-03-04."
                                       if kind == KIND_DATE else
                                       "Enter the transaction id and the correct amount, such as 42.17.")
                provider_id, value = split
            expected_amount = None
            if kind == KIND_AMOUNT:
                if not re.fullmatch(r"\d+(\.\d{1,2})?", value):
                    raise ProblemError("Enter the correct amount as digits only, such as 1042.17.")
                expected_amount = math.copysign(float(value), _row_for(conn, provider_id=provider_id)["amount"])
            problem_ids.append(report_by_hand(
                conn, kind, provider_id=provider_id, expected_date=value if kind == KIND_DATE else None,
                expected_amount=expected_amount))
        except ProblemError as e:
            failures.append(f"Line {number}: {e}")
    if failures:
        raise ProblemError("Nothing was added. " + " ".join(failures))
    if not problem_ids:
        raise ProblemError("Enter at least one transaction id.")
    return problem_ids


# ---- marks ----------------------------------------------------------------


def _set_mark(conn, entry, mark: str) -> None:
    key = entry["external_transaction_id"] or f"txn:{entry['txn_id']}"
    conn.execute(
        "INSERT OR REPLACE INTO data_problem_mark (mark_key, mark, txn_id, amount, posted_date, date, description)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (key, mark, entry["txn_id"], entry["amount"], entry["posted_date"], entry["date"], entry["description"]),
    )


def missing_mark_prefix(root: str) -> str:
    """How the marks of one account group's missing transactions begin. There is no received row to name."""
    return f"missing:{root}:"


def _settle(conn, problem: dict, entry: dict) -> None:
    """Keep a suspect from being listed again. A missing transaction the ledger has by now needs no mark."""
    if problem["kind"] != KIND_MISSING:
        _set_mark(conn, entry, SETTLED)
        return
    account = conn.execute("SELECT id FROM account WHERE external_account_id = ?", (entry["external_account_id"],)).fetchone()
    if account and not _delivered_id(conn, entry) and not _live_row(conn, entry):
        conn.execute(
            "INSERT OR REPLACE INTO data_problem_mark (mark_key, mark, amount, date, description) VALUES (?, ?, ?, ?, ?)",
            (missing_mark_prefix(_root_of(conn, account["id"])) + entry["id"], SETTLED, entry["amount"], entry["date"],
             entry["description"]))


def _live_row(conn, entry: dict):
    return conn.execute("SELECT * FROM txn WHERE id = ? AND trashed_at IS NULL", (entry["txn_id"],)).fetchone()


def kept_out_rows(conn) -> dict[str, dict]:
    """The removed copies a sync leaves out, by provider id."""
    return {row["mark_key"]: dict(row) for row in conn.execute(
        "SELECT * FROM data_problem_mark WHERE mark = ?", (KEEP_OUT,))}


def is_kept_out(marks: dict[str, dict], t: dict) -> bool:
    """Whether an arriving row is a removed copy sent again unchanged. A changed one may be the correction."""
    mark = marks.get(t["external_transaction_id"])
    return bool(mark) and _same_values(mark, {
        "amount": t["amount"], "date": t["date"], "posted_date": t.get("posted_date"),
        "description": t.get("raw_name") or t.get("merchant_name"),
    })


def release_marks(conn, txn_ids: Iterable[str]) -> None:
    """Forget that restored rows were removed, so the check asks about them again."""
    for chunk in _chunks(txn_ids):
        conn.execute(f"DELETE FROM data_problem_mark WHERE mark = ? AND txn_id IN ({_in(chunk)})",
                     (KEEP_OUT, *chunk))


# ---- what the user does with one ------------------------------------------


def _problem(conn, problem_id: str) -> dict:
    row = conn.execute("SELECT * FROM data_problem WHERE id = ?", (problem_id,)).fetchone()
    if not row:
        raise ProblemError("That data problem is no longer open.")
    return dict(row)


def _suspect(conn, problem_id: str, entry_id: str) -> dict:
    row = conn.execute(
        "SELECT * FROM data_problem_txn WHERE id = ? AND problem_id = ? AND role = 'suspect'",
        (entry_id, problem_id)).fetchone()
    if not row:
        raise ProblemError("That transaction is no longer in the problem.")
    return dict(row)


def _drop_suspect(conn, entry: dict) -> None:
    conn.execute("DELETE FROM data_problem_txn WHERE id = ? OR suspect_id = ?", (entry["id"], entry["id"]))
    conn.execute(
        "DELETE FROM data_problem WHERE id = ? AND NOT EXISTS"
        " (SELECT 1 FROM data_problem_txn WHERE problem_id = data_problem.id)", (entry["problem_id"],))


def call_fine(conn, problem_id: str, entry_id: str) -> None:
    problem, entry = _problem(conn, problem_id), _suspect(conn, problem_id, entry_id)
    _settle(conn, problem, entry)
    _drop_suspect(conn, entry)


def remove_from_ledger(conn, problem_id: str, entry_id: str) -> None:
    """Send a suspect extra copy to the Trash and keep later syncs from bringing it back. The problem stays
    open, since the source is still sending it. The caller settles the recurring rescan it owes."""
    problem, entry = _problem(conn, problem_id), _suspect(conn, problem_id, entry_id)
    if problem["kind"] != KIND_EXTRA:
        raise ProblemError("Only an extra transaction is removed.")
    if not entry["txn_id"] or not trash_txns(conn, [entry["txn_id"]]):
        raise ProblemError("The transaction is not in the ledger.")
    _set_mark(conn, entry, KEEP_OUT)


def _amount_blocked(conn, row) -> str | None:
    """Why a ledger row's amount cannot change, or None: other figures rest on it."""
    if row["is_split"]:
        return "The amount of a split transaction cannot change. Remove the split first."
    if reimbursements_for_txn(conn, row["id"]):
        return "The amount of a transaction that is part of a reimbursement cannot change."
    return None


def correct_in_ledger(conn, problem_id: str, entry_id: str) -> None:
    """Give a ledger row its right date or amount: the source's own correction once a check has found one, else
    the value recorded with the problem. The problem stays open, since the source may still be wrong. The caller
    settles the recurring rescan it owes."""
    from backend.routers.import_export.core import make_hash  # lazy: core pulls in many services

    problem, entry = _problem(conn, problem_id), _suspect(conn, problem_id, entry_id)
    row = _live_row(conn, entry)
    if problem["kind"] not in CORRECTABLE or not row:
        raise ProblemError("There is nothing to correct in the ledger.")
    if entry["result"] == "fixed" and _source_differs(entry, row):
        update_from_source(conn, problem_id, entry_id)
        return
    if _has_right_value(entry, row):
        raise ProblemError("The ledger already has the correct value.")
    amount, day, source = row["amount"], row["date"], row["date_source"]
    if problem["kind"] == KIND_AMOUNT:
        if blocked := _amount_blocked(conn, row):
            raise ProblemError(blocked)
        amount = entry["expected_amount"]
    else:
        # Marked as the user's, so a source that sends the row again does not put its own date back.
        day, source = entry["expected_date"], "manual"
    prior_keys = payee_keys_for_ids(conn, [row["id"]])
    batch = conn.execute("SELECT source_kind FROM import_batch WHERE id = ?", (row["import_batch_id"],)).fetchone()
    digest = row["content_hash"]
    # A marketplace row's is made from its order id and stays as it is (`routers/transactions.py`).
    if digest and not (batch and (batch["source_kind"] or "").startswith("marketplace:")):
        digest = make_hash(day, amount, row["raw_name"] or row["merchant_name"] or "")
    conn.execute("UPDATE txn SET amount = ?, date = ?, date_source = ?, content_hash = ? WHERE id = ?",
                 (amount, day, source, digest, row["id"]))
    owe_recurring_rescan(conn, [row["id"]], prior_payee_keys=prior_keys)


def _source_differs(entry: dict, row) -> bool:
    """Whether the last check received other values than the ledger row has."""
    latest = (json.loads(entry["latest_json"]) if entry["latest_json"] else {}).get("row")
    return bool(latest) and (abs(latest["amount"] - row["amount"]) >= 0.005 or latest["date"] != row["date"]
                             or latest.get("posted_date") != row["posted_date"])


def _has_right_value(entry: dict, row) -> bool:
    if entry["expected_date"]:
        return row["date"] == entry["expected_date"]
    return abs(row["amount"] - entry["expected_amount"]) < 0.005


def update_from_source(conn, problem_id: str, entry_id: str) -> None:
    """Write the values a check received onto the ledger row. The caller settles the rescan it owes."""
    from backend.routers.import_export.core import make_hash  # lazy: core pulls in many services
    from backend.services.categorizer import recategorize_all

    problem, entry = _problem(conn, problem_id), _suspect(conn, problem_id, entry_id)
    if problem["kind"] == KIND_MISSING:
        raise ProblemError("There is nothing to update.")
    latest = (json.loads(entry["latest_json"]) if entry["latest_json"] else {}).get("row")
    row = conn.execute("SELECT * FROM txn WHERE id = ?", (entry["txn_id"],)).fetchone()
    if not latest or not row or row["trashed_at"]:
        raise ProblemError("There is nothing to update.")
    if abs(latest["amount"] - row["amount"]) >= 0.005 and (blocked := _amount_blocked(conn, row)):
        raise ProblemError(blocked)
    holder = conn.execute("SELECT id FROM txn WHERE external_transaction_id = ? AND id != ?",
                          (latest["external_transaction_id"], row["id"])).fetchone()
    if holder:
        raise ProblemError("The corrected transaction has already arrived as a new one. Trash the wrong one instead.")
    prior_keys = payee_keys_for_ids(conn, [row["id"]])
    conn.execute(
        "UPDATE txn SET external_transaction_id = ?, amount = ?, date = ?, date_source = NULL, posted_date = ?, merchant_name = ?,"
        " raw_name = ?, content_hash = ? WHERE id = ?",
        (latest["external_transaction_id"], latest["amount"], latest["date"], latest["posted_date"],
         provider_merchant_name(latest), latest["raw_name"],
         make_hash(latest["date"], latest["amount"], latest["raw_name"] or latest["merchant_name"] or ""), row["id"]),
    )
    recategorize_all(conn, txn_ids=[row["id"]])
    owe_recurring_rescan(conn, [row["id"]], prior_payee_keys=prior_keys)


def _chosen(conn, problem_id: str, entry_ids: Iterable[str] | None) -> list[dict]:
    """The suspects a report covers: those named, or all of them."""
    suspects = [dict(row) for row in conn.execute(
        "SELECT * FROM data_problem_txn WHERE problem_id = ? AND role = 'suspect'"
        " ORDER BY COALESCE(posted_date, date), rowid", (problem_id,))]
    if entry_ids is None:
        return suspects
    wanted = set(entry_ids)
    if not wanted:
        raise ProblemError("Choose at least one transaction.")
    if wanted - {entry["id"] for entry in suspects}:
        raise ProblemError("One of these transactions is no longer in the problem.")
    return [entry for entry in suspects if entry["id"] in wanted]


def _verdicts(problem: dict) -> dict[str, dict]:
    """What the statements read so far say about a problem's suspects, by suspect id."""
    return json.loads(problem["statement_json"] or "{}").get("verdicts", {})


def _split_off(conn, problem: dict, chosen: list[dict]) -> str:
    """Move some of a problem's suspects to a problem of their own, returning its id. What is left keeps the
    original, so a `found` problem goes on taking new suspects."""
    new_id = str(uuid.uuid4())
    moved = {entry["id"] for entry in chosen}
    rest = [entry for entry in _chosen(conn, problem["id"], None) if entry["id"] not in moved]
    verdicts = _verdicts(problem)
    copied = {**problem, "id": new_id}
    conn.execute(f"INSERT INTO data_problem ({', '.join(copied)}) VALUES ({_in(list(copied))})", list(copied.values()))
    for chunk in _chunks(moved):
        conn.execute(f"UPDATE data_problem_txn SET problem_id = ? WHERE id IN ({_in(chunk)})"
                     f" OR suspect_id IN ({_in(chunk)})", (new_id, *chunk, *chunk))
    for problem_id, suspects in ((new_id, chosen), (problem["id"], rest)):
        _save_verdicts(conn, problem_id, {e["id"]: verdicts[e["id"]] for e in suspects if e["id"] in verdicts})
    return new_id


def _report_day(value: str | None) -> str | None:
    """The day a report was sent, as given. One day ahead is allowed, for a server behind the user's clock."""
    if not value:
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise ProblemError("Enter the date the report was sent.") from None
    if day > date.today() + timedelta(days=1):
        raise ProblemError("The date the report was sent is in the future.")
    return day.isoformat()


def mark_reported(conn, problem_id: str, text: str, *, entry_ids: Iterable[str] | None = None,
                  ticket: str | None = None, reported_on: str | None = None) -> str:
    """Record a report, sent now or on `reported_on`, returning the id of the problem it is about. A report on
    some of the suspects gives those a problem of their own, since each report is answered and fixed apart."""
    problem, day = _problem(conn, problem_id), _report_day(reported_on)
    chosen = _chosen(conn, problem_id, entry_ids)
    if len(chosen) < len(_chosen(conn, problem_id, None)):
        problem_id = _split_off(conn, problem, chosen)
    conn.execute(
        "UPDATE data_problem SET status = ?, report_text = ?, still_wrong_at = NULL, ticket = COALESCE(?, ticket),"
        " reported_at = COALESCE(?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) WHERE id = ?",
        (REPORTED, text, (ticket or "").strip() or None, day, problem_id))
    return problem_id


def edit_report(conn, problem_id: str, *, text: str, ticket: str | None, reported_on: str | None) -> None:
    """Correct what is recorded about a report already sent, such as a ticket number that came with the reply."""
    if not _problem(conn, problem_id)["reported_at"]:
        raise ProblemError("This problem has not been reported.")
    conn.execute(
        "UPDATE data_problem SET report_text = ?, ticket = ?, reported_at = COALESCE(?, reported_at) WHERE id = ?",
        (text, (ticket or "").strip() or None, _report_day(reported_on), problem_id))


def mark_claimed_fixed(conn, problem_id: str) -> None:
    _problem(conn, problem_id)
    conn.execute(
        "UPDATE data_problem SET status = ?, still_wrong_at = NULL, last_checked_at = NULL,"
        " claimed_fixed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?", (CLAIMED_FIXED, problem_id))


def close_problem(conn, problem_id: str) -> None:
    """Delete a problem and all its evidence. What the ledger still has wrong or lacks is settled, so it is not
    listed again at the next check; a row removed already carries its own mark."""
    problem = _problem(conn, problem_id)
    for entry in _chosen(conn, problem_id, None):
        if problem["kind"] == KIND_MISSING or _live_row(conn, entry):
            _settle(conn, problem, entry)
    conn.execute("DELETE FROM data_problem WHERE id = ?", (problem_id,))


def drop_vanished(conn) -> None:
    """Drop the unreported suspects whose rows left the ledger without being removed here, such as with an
    undone import: there is nothing left to ask about."""
    for entry in conn.execute(
        """
        SELECT p.* FROM data_problem_txn p JOIN data_problem d ON d.id = p.problem_id
        WHERE  d.status = ? AND d.kind != ? AND p.role = 'suspect' AND p.txn_id IS NOT NULL
          AND  NOT EXISTS (SELECT 1 FROM txn t WHERE t.id = p.txn_id)
          AND  NOT EXISTS (SELECT 1 FROM data_problem_mark m WHERE m.txn_id = p.txn_id)
        """, (FOUND, KIND_MISSING)).fetchall():
        _drop_suspect(conn, dict(entry))


# ---- asking the provider again --------------------------------------------


def _same_values(held: dict, sent: dict) -> bool:
    return (abs(held["amount"] - sent["amount"]) < 0.005 and held["date"] == sent["date"]
            and held["posted_date"] == sent["posted_date"]
            and (held["description"] or "").strip() == (sent["description"] or "").strip())


def _sent_values(row: dict) -> dict:
    return {"amount": row["amount"], "date": row["date"], "posted_date": row.get("posted_date"),
            "description": row.get("raw_name") or row.get("merchant_name")}


def judge(kind: str, entry: dict, records: dict[str, dict], *, complete: bool, witness_ids: set[str],
          held_ids: set[str]) -> tuple[str, dict | None]:
    """What the provider's answer says about one suspect: `(result, the record it rests on)`. `records` is the
    account's, by id; `witness_ids` the other rows of the same day, whose presence makes an absence mean
    something; `held_ids` the ids the ledger holds, which belong to other transactions."""

    def corrected(sent: dict) -> bool:
        if kind == KIND_DATE:
            return sent["date"] == entry["expected_date"]
        return kind == KIND_AMOUNT and abs(sent["amount"] - entry["expected_amount"]) < 0.005

    sent = records.get(entry["external_transaction_id"])
    if sent:
        values = _sent_values(sent["row"])
        if corrected(values):
            return "fixed", sent
        return ("unchanged" if _same_values(entry, values) else "changed"), sent
    for other_id, other in records.items():
        if other_id in held_ids:
            continue
        values = _sent_values(other["row"])
        if _same_values(entry, values):
            return "unchanged", other
        # Corrected under a new id: everything but the corrected value is as it was.
        if kind != KIND_EXTRA and corrected(values) and _same_values(
            {**entry, "posted_date": values["posted_date"],
             "date": values["date"] if kind == KIND_DATE else entry["date"],
             "amount": values["amount"] if kind == KIND_AMOUNT else entry["amount"]}, values):
            return "fixed", other
    if complete and witness_ids & records.keys():
        return ("fixed" if kind == KIND_EXTRA else "gone"), None
    return "unknown", None


def _date_ranges(days: Iterable[str]) -> list[tuple[date, date]]:
    margin, ranges = timedelta(days=CHECK_MARGIN_DAYS), []
    for day in sorted({date.fromisoformat(day[:10]) for day in days if day}):
        if ranges and (day - ranges[-1][1]).days <= CHECK_JOIN_DAYS:
            ranges[-1][1] = day
        else:
            ranges.append([day, day])
    return [(start - margin, min(end + margin, date.today())) for start, end in ranges]


def due_problem_ids(conn, connection_id: str) -> list[str]:
    """The connection's problems a sync should check now."""
    return [row["id"] for row in conn.execute(
        "SELECT id FROM data_problem WHERE connection_id = ? AND status != ? AND"
        " (last_checked_at IS NULL OR julianday(last_checked_at) <= julianday('now', ?)) ORDER BY created_at",
        (connection_id, FIXED, f"-{CHECK_INTERVAL_HOURS} hours"))]


def check_problems(conn, problem_ids: list[str], fetch: Callable[[str, date, date], dict]) -> None:
    """Check problems of one connection against the provider, through `fetch(account, start, end)`, which
    answers `{"records": [{"row", "record"}], "complete": bool}`. Each account is asked once for all of them.
    Commits before every request and after the results."""
    entries = [dict(row) for chunk in _chunks(problem_ids) for row in conn.execute(
        f"SELECT p.*, d.kind FROM data_problem_txn p JOIN data_problem d ON d.id = p.problem_id"
        f" WHERE p.problem_id IN ({_in(chunk)})", chunk)]
    # Recorded as attempted first, so a provider that keeps failing is not asked again at every sync.
    conn.executemany("UPDATE data_problem SET last_checked_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                     [(problem_id,) for problem_id in problem_ids])
    by_account = defaultdict(list)
    for entry in entries:
        if entry["external_account_id"] and (entry["external_transaction_id"] or entry["kind"] == KIND_MISSING):
            by_account[entry["external_account_id"]].append(entry)
    for account_id, group in by_account.items():
        records, complete = {}, True
        for start, end in _date_ranges(
                day for entry in group for day in (entry["date"], entry["posted_date"], entry["expected_date"])):
            conn.commit()
            answer = fetch(account_id, start, end)
            complete = complete and answer["complete"]
            for record in answer["records"]:
                records[record["row"]["external_transaction_id"]] = record
        _record_results(conn, group, records, complete)
    _settle_statuses(conn, problem_ids)
    conn.commit()


def _record_results(conn, group: list[dict], records: dict[str, dict], complete: bool) -> None:
    suspect_ids = {entry["external_transaction_id"] for entry in group if entry["role"] == "suspect"}
    sent_ids = list(records)
    held_ids = {row["external_transaction_id"] for chunk in _chunks(sent_ids) for row in conn.execute(
        f"SELECT external_transaction_id FROM txn WHERE external_transaction_id IN ({_in(chunk)})", chunk)}
    for entry in group:
        if entry["kind"] == KIND_MISSING:
            _record_missing(conn, entry, records, complete)
            continue
        day = entry["posted_date"] or entry["date"]
        if entry["role"] == "suspect":
            # A real row beside it is the witness where there is one; otherwise any other row of the day.
            beside = {other["external_transaction_id"] for other in group if other["suspect_id"] == entry["id"]}
            witnesses = beside or {row["external_transaction_id"] for row in conn.execute(
                "SELECT t.external_transaction_id FROM txn t JOIN account a ON a.id = t.account_id"
                " WHERE a.external_account_id = ? AND COALESCE(t.posted_date, t.date) = ?"
                " AND t.external_transaction_id IS NOT NULL", (entry["external_account_id"], day))}
            result, latest = judge(entry["kind"], entry, records, complete=complete,
                                   witness_ids=witnesses - suspect_ids, held_ids=held_ids | suspect_ids)
        else:
            latest = records.get(entry["external_transaction_id"])
            result = "sent" if latest else "unknown"
        stored = json.dumps(latest, default=str) if latest else None
        conn.execute(
            "UPDATE data_problem_txn SET result = ?, latest_json = ?, record_json = COALESCE(record_json, ?)"
            " WHERE id = ?", (result, stored, stored, entry["id"]))


def _record_missing(conn, entry: dict, records: dict[str, dict], complete: bool) -> None:
    if entry["result"] == "fixed":
        return
    if row := _find_arrival(conn, entry, (record["row"] for record in records.values())):
        _set_arrival(conn, entry, records[row["external_transaction_id"]])
        return
    # Its absence counts only where the answer reaches back to its day, as another row on or before it shows.
    earliest = (date.fromisoformat(entry["date"]) - timedelta(days=CHECK_MARGIN_DAYS)).isoformat()
    reaches = any(earliest <= (record["row"].get("posted_date") or record["row"]["date"]) <= entry["date"]
                  for record in records.values())
    conn.execute("UPDATE data_problem_txn SET result = ? WHERE id = ?",
                 ("unchanged" if complete and reaches else "unknown", entry["id"]))


def _settle_statuses(conn, problem_ids: list[str]) -> None:
    """Move each checked problem to what its suspects' results say."""
    for problem_id in problem_ids:
        results = [row["result"] for row in conn.execute(
            "SELECT result FROM data_problem_txn WHERE problem_id = ? AND role = 'suspect'", (problem_id,))]
        if results and all(result == "fixed" for result in results):
            conn.execute("UPDATE data_problem SET status = ?, still_wrong_at = NULL WHERE id = ?", (FIXED, problem_id))
        elif any(result in ("unchanged", "changed", "gone") for result in results):
            conn.execute(
                "UPDATE data_problem SET status = ?, still_wrong_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
                " WHERE id = ? AND status = ?", (REPORTED, problem_id, CLAIMED_FIXED))


def check_after_sync(open_connection, connection_id: str, fetch) -> None:
    """The automatic check, after a sync has saved its rows. A failure is logged and never the sync's."""
    try:
        with open_connection() as conn:
            due = due_problem_ids(conn, connection_id)
            if due:
                check_problems(conn, due, fetch)
    except Exception as e:
        log_warning(f"[data problems] could not check connection {connection_id}: {e}")


# ---- reading --------------------------------------------------------------


def task_counts(conn) -> dict[str, int]:
    """How many suspects each Task is about, and how many are `open` in all. Suspects are counted and not
    problems, because one problem gathers all of a source's and the list shows each. A vanished one is left
    out, since opening the list drops it (`drop_vanished`)."""
    row = conn.execute(
        """
        SELECT COALESCE(SUM(d.status = 'found'), 0) AS found,
               COALESCE(SUM(d.status = 'fixed'), 0) AS fixed,
               COALESCE(SUM(d.still_wrong_at IS NOT NULL AND p.result IS NOT 'fixed'), 0) AS still_wrong,
               COUNT(*) AS open
        FROM   data_problem d
        JOIN   data_problem_txn p ON p.problem_id = d.id AND p.role = 'suspect'
        WHERE  d.status != 'found' OR d.kind = 'missing' OR p.txn_id IS NULL
           OR  EXISTS (SELECT 1 FROM txn t WHERE t.id = p.txn_id)
           OR  EXISTS (SELECT 1 FROM data_problem_mark m WHERE m.txn_id = p.txn_id)
        """).fetchone()
    return dict(row)


def problem_of(conn, txn_id: str) -> dict | None:
    """The open problem a transaction is a suspect in, for the transaction's own panel."""
    row = conn.execute(
        "SELECT d.id, d.kind, d.status, d.ticket FROM data_problem_txn p JOIN data_problem d ON d.id = p.problem_id"
        " WHERE p.txn_id = ? AND p.role = 'suspect'", (txn_id,)).fetchone()
    return dict(row) if row else None


def list_problems(conn, can_check: Callable[[str], bool]) -> list[dict]:
    """Every open problem, newest first, with its suspects and the row beside each."""
    from backend.services.balance_reconciliation import reconciles_without

    entries = defaultdict(list)
    for row in conn.execute(
        """
        SELECT p.*, t.id AS ledger_id, t.trashed_at, t.amount AS ledger_amount, t.date AS ledger_date,
               t.posted_date AS ledger_posted_date, t.is_split AS ledger_is_split,
               COALESCE(NULLIF(a.display_name, ''), a.name) AS account_name, t.account_id,
               COALESCE(a.parent_account_id, a.id) AS root_id
        FROM   data_problem_txn p
        LEFT JOIN txn t ON t.id = p.txn_id
        LEFT JOIN account a ON a.id = COALESCE(
            t.account_id, (SELECT id FROM account WHERE external_account_id = p.external_account_id))
        ORDER  BY COALESCE(p.posted_date, p.date) DESC, p.rowid
        """):
        entries[row["problem_id"]].append(dict(row))
    out = []
    for row in conn.execute(
        "SELECT d.*, c.id AS live_connection FROM data_problem d"
        " LEFT JOIN connection c ON c.id = d.connection_id ORDER BY d.created_at DESC").fetchall():
        problem = dict(row)
        group = entries[problem["id"]]
        suspects = [entry for entry in group if entry["role"] == "suspect"]
        verdicts = _verdicts(problem)
        live = [entry for entry in suspects if entry["ledger_id"] and not entry["trashed_at"]]
        balance = reconciles_without(conn, {e["root_id"] for e in live}, {e["ledger_id"] for e in live}) \
            if problem["kind"] == KIND_EXTRA and live else {}
        out.append({
            **{key: problem[key] for key in (
                "id", "kind", "status", "provider", "source_name", "created_at", "reported_at", "claimed_fixed_at",
                "last_checked_at", "still_wrong_at", "report_text", "ticket")},
            "from_connection": bool(problem["connection_id"]),
            "can_check": bool(problem["live_connection"]) and can_check(problem["provider"]),
            "transactions": [{
                **_entry_view(entry),
                **_ledger_view(conn, problem["kind"], entry),
                **(_missing_view(conn, entry) if problem["kind"] == KIND_MISSING else {}),
                "balance": balance.get(entry["root_id"]) if entry in live else None,
                "statement": verdicts.get(entry["id"]),
                "beside": next((_entry_view(other) for other in group if other["suspect_id"] == entry["id"]), None),
            } for entry in suspects],
        })
    return out


def _missing_view(conn, entry: dict) -> dict:
    """What a missing transaction's row offers. `ledger` is about the copy entered by hand."""
    added, delivered = bool(entry["ledger_id"]) and not entry["trashed_at"], _delivered_id(conn, entry) is not None
    return {"can_update": False, "can_add": not added and not delivered, "in_ledger_twice": added and delivered,
            "ledger_right": added != delivered, "other_side": bool(json.loads(entry["record_json"]).get("other_side"))}


def _ledger_view(conn, kind: str, entry: dict) -> dict:
    """Whether the ledger is right about a transaction the source sent, whatever the source still sends, and
    whether it can be corrected here."""
    live = bool(entry["ledger_id"]) and not entry["trashed_at"]
    if kind not in CORRECTABLE or not live:
        return {"ledger_right": not live, "can_correct": False, "correct_blocked": None}
    row = {"id": entry["ledger_id"], "amount": entry["ledger_amount"], "date": entry["ledger_date"],
           "posted_date": entry["ledger_posted_date"], "is_split": entry["ledger_is_split"]}
    right = _has_right_value(entry, row)
    can_correct = not right or (entry["result"] == "fixed" and _source_differs(entry, row))
    return {"ledger_right": right, "can_correct": can_correct,
            "correct_blocked": _amount_blocked(conn, row) if kind == KIND_AMOUNT and not right else None}


def _entry_view(entry: dict) -> dict:
    latest = json.loads(entry["latest_json"]) if entry["latest_json"] else None
    sent = _sent_values(latest["row"]) if latest else None
    in_ledger = "gone" if not entry["ledger_id"] else "trash" if entry["trashed_at"] else "live"
    return {
        **{key: entry[key] for key in (
            "id", "txn_id", "external_transaction_id", "date", "posted_date", "amount", "description",
            "expected_date", "expected_amount", "account_name", "result")},
        "ledger": in_ledger,
        "has_record": bool(entry["record_json"]),
        "record": json.loads(entry["record_json"]).get("record") if entry["record_json"] else None,
        "sent": sent,
        # The provider now says something the ledger does not, and it is not the correction expected.
        "can_update": in_ledger == "live" and entry["result"] == "changed" and _source_differs(entry, {
            "amount": entry["ledger_amount"], "date": entry["ledger_date"], "posted_date": entry["ledger_posted_date"]}),
    }


# ---- the account's statement ----------------------------------------------


def read_statement(conn, problem_id: str, text: str, *, is_csv: bool) -> int:
    """Keep what a statement says about the problem's transactions, beside what earlier ones said, returning
    how many it covers."""
    problem = _problem(conn, problem_id)
    entries = [dict(row) for row in conn.execute(
        "SELECT * FROM data_problem_txn WHERE problem_id = ? ORDER BY COALESCE(posted_date, date), rowid", (problem_id,))]
    suspects = [entry for entry in entries if entry["role"] == "suspect"]
    found = statement_evidence.judge(
        text, is_csv=is_csv, suspects=suspects,
        beside={entry["suspect_id"]: entry for entry in entries if entry["role"] == "beside"},
        missing=problem["kind"] == KIND_MISSING,
        sent={entry["id"]: sent_near(conn, entry["id"]) for entry in suspects} if problem["kind"] == KIND_EXTRA else None)
    keep_verdicts(conn, problem_id, found)
    return len(found)


def sent_near(conn, suspect_id: str) -> list[dict]:
    """What else a suspect's source sent for its account around its days. One in the Trash was still sent."""
    suspect = conn.execute(
        """
        SELECT p.txn_id, p.date, COALESCE(p.posted_date, p.date) AS posted_date, d.source_id,
               COALESCE(t.account_id, (SELECT id FROM account WHERE external_account_id = p.external_account_id)) AS account_id
        FROM   data_problem_txn p JOIN data_problem d ON d.id = p.problem_id LEFT JOIN txn t ON t.id = p.txn_id
        WHERE  p.id = ?
        """, (suspect_id,)).fetchone()
    days = sorted((suspect["date"], suspect["posted_date"]))
    reach = timedelta(days=statement_evidence.NEAR_DAYS)
    first, last = (date.fromisoformat(days[0]) - reach).isoformat(), (date.fromisoformat(days[1]) + reach).isoformat()
    return [dict(row) for row in conn.execute(
        f"{_ROW_SQL} WHERE t.account_id = ? AND COALESCE(b.connection_id, b.profile_id) = ? AND t.is_pending = 0"
        " AND t.id IS NOT ? AND (t.date BETWEEN ? AND ? OR t.posted_date BETWEEN ? AND ?)"
        " ORDER BY day, t.rowid",
        (suspect["account_id"], suspect["source_id"], suspect["txn_id"], first, last, first, last))]


def keep_verdicts(conn, problem_id: str, found: dict[str, dict]) -> None:
    """Add verdicts to a problem's. One that has a transaction as sent outranks one that contradicts it."""
    verdicts = _verdicts(_problem(conn, problem_id))
    for entry_id, verdict in found.items():
        if verdicts.get(entry_id, {}).get("verdict") != AS_SENT:
            verdicts[entry_id] = verdict
    _save_verdicts(conn, problem_id, verdicts)


def clear_statements(conn, problem_id: str) -> None:
    _problem(conn, problem_id)
    _save_verdicts(conn, problem_id, {})


def _save_verdicts(conn, problem_id: str, verdicts: dict[str, dict]) -> None:
    conn.execute("UPDATE data_problem SET statement_json = ? WHERE id = ?",
                 (json.dumps({"verdicts": verdicts}) if verdicts else None, problem_id))


# ---- the report -----------------------------------------------------------

_KIND_TEXT = {
    KIND_EXTRA: "The data contains transactions that the account does not have.",
    KIND_DATE: "The data gives these transactions the wrong date.",
    KIND_AMOUNT: "The data gives these transactions the wrong amount.",
    KIND_MISSING: "The data lacks transactions that the account has.",
}

_KIND_WORD = {KIND_EXTRA: "Extra", KIND_MISSING: "Missing"}

# What the statement says of a transaction, by whether it has it as sent. `account` is the user's name for the
# account, since the user has to find the statement: SimpleFIN asks for a picture of it.
_STATEMENT_TEXT = {
    False: {
        KIND_EXTRA: "It is missing from the {account} statement, which for that day contains:",
        KIND_DATE: "The {account} statement has the correct date:",
        KIND_AMOUNT: "The {account} statement has the correct amount:",
        KIND_MISSING: "The {account} statement contains:",
    },
    True: dict.fromkeys(KINDS, "The {account} statement contains a transaction like the one sent:"),
}


# Where the statement has nothing at all on the day, so the lines are the ones on either side of it.
_AROUND_TEXT = ("It is missing from the {account} statement, which has nothing for that day."
                " The transactions before and after it:")


def _missing_evidence_title(entry: dict, account: str) -> str:
    held = json.loads(entry["record_json"])
    if held.get("other_side"):
        return "The other side of the transfer, in another account:"
    if held.get("from_holder"):
        return f"As it appears on the {account} statement:"
    name = held.get("service") or "another service's data"
    return f"As it appears in {name}:"


def _bare_id(entry) -> str:
    """The provider's own id, without the prefix it is stored under."""
    return (entry["external_transaction_id"] or "").rsplit(":", 1)[-1]


def _account_names(conn, problem: dict, entry: dict) -> tuple[str | None, str]:
    """The provider's name for a transaction's account, which the source can look up, and the user's."""
    sent = conn.execute(
        "SELECT provider_name FROM connection_account WHERE connection_id = ? AND external_account_id = ?",
        (problem["connection_id"], entry["external_account_id"])).fetchone()
    held = conn.execute(
        "SELECT COALESCE(NULLIF(display_name, ''), name) AS name FROM account WHERE id = COALESCE("
        " (SELECT account_id FROM txn WHERE id = ?), (SELECT id FROM account WHERE external_account_id = ?))",
        (entry["txn_id"], entry["external_account_id"])).fetchone()
    mask = statement_evidence.mask_numbers
    return mask(sent["provider_name"] or "") if sent else None, mask(held["name"] or "") if held else ""


def report_text(conn, problem_id: str, entry_ids: Iterable[str] | None = None) -> str:
    """The text of a report to the source on some or all of a problem, built from the source's own records."""
    problem = _problem(conn, problem_id)
    entries = [dict(row) for row in conn.execute(
        "SELECT * FROM data_problem_txn WHERE problem_id = ? ORDER BY COALESCE(posted_date, date), rowid",
        (problem_id,))]
    suspects = _chosen(conn, problem_id, entry_ids)
    if any(not entry["record_json"] for entry in suspects):
        raise ProblemError(
            "The report needs the source's data for every transaction. Get the provider's data first."
            if problem["connection_id"] else
            "The line from the file was not kept for every transaction, so there is no evidence to report.")
    verdicts = {entry["id"]: verdict for entry in suspects if (verdict := _verdicts(problem).get(entry["id"]))}
    lines = [_KIND_TEXT[problem["kind"]], ""]
    if problem["last_checked_at"] and any(entry["result"] not in (None, "unknown") for entry in suspects):
        lines += [f"Last checked: {problem['last_checked_at'][:10]}", ""]
    names = {entry["id"]: _account_names(conn, problem, entry) for entry in suspects}
    for number, entry in enumerate(suspects, start=1):
        sent_name, account = names[entry["id"]][0], names[entry["id"]][1] or "account"
        beside = next((other for other in entries if other["suspect_id"] == entry["id"]), None)
        lines.append(f"{number}. {_KIND_WORD.get(problem['kind'], 'Wrong')} transaction")
        if entry["external_transaction_id"]:
            lines.append(f"   Id: {_bare_id(entry)}")
        if entry["external_transaction_id"] or problem["kind"] == KIND_MISSING:
            account_id = (entry["external_account_id"] or "").rsplit(":", 1)[-1]
            lines.append("   Account: " + ", ".join(dict.fromkeys(filter(None, (sent_name, account_id)))))
        if entry["expected_date"]:
            lines.append(f"   Date sent: {entry['date']}. Correct date: {entry['expected_date']}")
        if entry["expected_amount"] is not None:
            sent = json.loads(entry["record_json"])["record"].get("amount")
            lines.append(f"   Amount sent: {sent if sent is not None else 'see the record'}."
                         f" Correct amount (positive is money out): {entry['expected_amount']:.2f}")
        if problem["kind"] == KIND_MISSING:
            lines += [f"   Date: {entry['date']}", f"   Amount (positive is money out): {entry['amount']:.2f}",
                      f"   {_missing_evidence_title(entry, account)}", _indented(entry["record_json"])]
        else:
            lines += ["   As sent:", _indented(entry["record_json"])]
        if beside and beside["record_json"]:
            lines += ["   The real transaction, as sent:", _indented(beside["record_json"])]
        if verdict := verdicts.get(entry["id"]):
            text = _AROUND_TEXT if verdict.get("around") else _STATEMENT_TEXT[verdict["verdict"] == AS_SENT][problem["kind"]]
            lines.append("   " + text.format(account=account))
            lines += [f"      {'' if line['page'] is None else 'page %d: ' % line['page']}{line['text']}"
                      for line in verdict["lines"]]
        elif verdicts:
            lines.append(f"   [Add what the {account} statement shows for this one here]")
        lines.append("")
    if not verdicts:
        accounts = sorted({account for _, account in names.values() if account})
        lines.append(f"[Add the matching lines of the {' and '.join(accounts) or 'account'}"
                     f" statement{'s' if len(accounts) > 1 else ''} here]")
    return "\n".join(lines).rstrip("\n") + "\n"


def _indented(record_json: str) -> str:
    text = json.dumps(json.loads(record_json)["record"], indent=2, ensure_ascii=False)
    return "\n".join(f"      {line}" for line in text.splitlines())


_STATUS_TEXT = {FOUND: "Not reported", REPORTED: "Reported", CLAIMED_FIXED: "Said to be fixed", FIXED: "Fixed"}
_RESULT_TEXT = {
    "fixed": "fixed", "unchanged": "still sent unchanged", "changed": "sent with other values",
    "gone": "no longer sent", "unknown": "could not be checked",
}
_MISSING_RESULT_TEXT = {**_RESULT_TEXT, "fixed": "now sent", "unchanged": "still not sent"}


def closing_summary(conn, problem_id: str) -> str:
    """The record of a problem to save before closing it, which deletes the rest."""
    problem = _problem(conn, problem_id)
    lines = [f"Data problem: {problem['source_name'] or 'unknown source'}", _KIND_TEXT[problem["kind"]], "",
             f"Status: {_STATUS_TEXT[problem['status']]}"]
    if problem["ticket"]:
        lines.append(f"Ticket: {problem['ticket']}")
    for label, value in (("Found", problem["created_at"]), ("Reported", problem["reported_at"]),
                         ("Said to be fixed", problem["claimed_fixed_at"]), ("Last checked", problem["last_checked_at"])):
        if value:
            lines.append(f"{label}: {value[:10]}")
    lines.append("")
    result_text = _MISSING_RESULT_TEXT if problem["kind"] == KIND_MISSING else _RESULT_TEXT
    for entry in conn.execute(
        "SELECT * FROM data_problem_txn WHERE problem_id = ? AND role = 'suspect'"
        " ORDER BY COALESCE(posted_date, date), rowid", (problem_id,)):
        right = entry["expected_date"] or (
            f"{entry['expected_amount']:.2f}" if entry["expected_amount"] is not None else None)
        lines.append("  ".join(part for part in (
            entry["date"], f"{entry['amount']:.2f}", entry["description"], _bare_id(dict(entry)),
            f"should be {right}" if right else None, result_text.get(entry["result"])) if part))
    if problem["report_text"]:
        lines += ["", "Report sent:", "", problem["report_text"].rstrip()]
    return "\n".join(lines) + "\n"
