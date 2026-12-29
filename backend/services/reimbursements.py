# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Reimbursable expenses — money that leaves as an expense and comes back later.

Three $250 concert tickets on one $750 card charge, two of them for friends who will pay their portion
back. A work expense paid personally and claimed afterwards. The ledger already records both movements
correctly; what it cannot say is that February's $750 was really $250 of spending, because the $500 that
offsets it does not arrive until July. The netting is right, it just crosses a period boundary.

The fix is a **holding category** rather than a restatement: the reimbursable portion is allocated (via
``txn_split``) to a leaf under the seeded, excluded ``Reimbursable`` group, and the later inflow lands
against the same group instead of against income. February then reports its own spending correctly on
its own, July reports no income, and the outstanding balance is simply the group's sum.

**A reimbursement tracks a *portion of* a transaction, not the transaction.** This is the load-bearing
decision and it was got wrong first time round. Splits exist so that one ledger row can mean several
things, so a consumer that treats a row as meaning one thing to it is fighting the feature it is built
on — and the cases that break are ordinary, not exotic:

- one $750 charge split three ways, two portions owed by *different* friends, is two separate debts that
  must be namable, repayable and settleable independently;
- one ATM deposit split across several buckets can carry repayments for two different debts at once.

So a link records a **claim** per transaction — how much of that row's receivable belongs to *this*
reimbursement — and a transaction may appear in as many reimbursements as it has receivable money to
divide between them. ``txn_link_member`` is keyed ``(link_id, txn_id)``, so several links over one
transaction need no schema change; the claims live in the link's ``metadata_json``, which is exactly
what that blob is for.

**Claims are stored as amounts, deliberately, not as split-part ids.** ``save_split`` deletes and
reinserts a transaction's parts on every edit, so part ids are not stable across an ordinary
re-split and a claim keyed on one would break the first time the user adjusted an amount. A part is
still how the *user* picks a portion — the picker offers "Dave's ticket $250" — but what is written down
is the amount, with the part's label kept alongside as display provenance that no arithmetic reads.

**The invariant is per portion, not per row.** A transaction's claims across all reimbursements may not
exceed its receivable, and what is left over is *unclaimed* — which is what the outstanding report lists
as loose and what the link picker offers. "At most one reimbursement per transaction" was the earlier
rule and is exactly what could not express the two cases above; do not reintroduce it.

**Completing is the terminal act, and it is not the same thing as settling a residual.** A
reimbursement that was repaid in full has nothing to move and still needs to be finishable — otherwise
it sits on the open list forever, which is precisely what happened when "already square" was an error
rather than the easy case. So `complete` means *this is finished*: it moves a residual where there is
one and simply closes where there is not. `reopen` reverses either.

**The residual is the feature.** A repayment is not reliably equal to the expense — tickets bought for
$250 may be sold on for $225 or $275 — so the receivable rarely closes cleanly, and what is left is the
point: repaid short leaves a real cost genuinely incurred, repaid over leaves a genuine gain, and not
repaid at all leaves money still outstanding. A short repayment and an unpaid one are indistinguishable
by amount and only the user can tell them apart, which is what makes **settling** an explicit act.

**Where a residual lands is decided by its sign, not by preference.** The residual is a category balance
rather than a row, so moving it means rewriting the allocations of a transaction that already exists:

- **positive** (repaid short, or never repaid) settles on an **expense** — the shortfall is money
  genuinely spent, and only an outbound row points the right way to absorb it. This restates the
  original period, deliberately.
- **negative** (repaid over) settles on a **repayment** — the surplus came back when the overpayment
  arrived, not when the tickets were bought.

That asymmetry is also why this feature needs no mixed-sign split. Settling *everything* on the expense
is the uniform-looking trap: a surplus larger than the buyer's own portion would drive the expense's real
category part negative, which ``txn_splits.validate_parts`` refuses by design. Sending a surplus to the
repayment instead is legal at any magnitude. Do not reach for a mixed-sign relaxation on this
feature's behalf.

**Roles are derived, never stated.** A member's role follows the sign of its claim — positive is an
expense, negative a repayment — so there is no second truth to drift from the ledger.

Follows the ``txn_link`` contract: the link never mutates what it joins. Settlement is performed here
and recorded in ``metadata_json`` — the target's prior allocations *and* the prior claims — so it can be
reversed exactly while the transaction has not been changed since.

See ``docs/data-model.md`` -> *Reimbursable expenses* for the model, its invariants and the reminder
rules; ``docs/mechanism-index.md`` for the neighbouring mechanisms this is not.
"""

from __future__ import annotations

import sqlite3
from datetime import date as date_cls, datetime, timedelta, timezone
from typing import Iterable, Optional, Sequence

from backend.json_utils import safe_json_dict
from backend.services.account_groups import group_owner_sql
from backend.services.categorizer import category_lock_for
from backend.services.excluded_categories import reimbursable_leaf_ids
from backend.services.preferences import get_shared_preference, set_shared_preference
from backend.services.recurring_detection import owe_recurring_rescan
from backend.services.txn_links import (
    add_member,
    create_link,
    delete_link,
    get_link,
    get_links,
    remove_member,
    set_metadata,
)
from backend.services.txn_splits import (
    SplitValidationError,
    get_split_parts,
    get_split_parts_map,
    save_split,
    validate_parts,
)

# The `txn_link.kind` this feature owns, and the two roles its members carry.
REIMBURSEMENT_LINK_KIND = "reimbursement"
EXPENSE_ROLE = "expense"
REPAYMENT_ROLE = "repayment"

# The record's name — a person, an employer, an occasion. Bounded because it is a name, not a
# description, and has to fit a row marker's tooltip on one line.
MAX_COUNTERPARTY_LENGTH = 120
# Display provenance for a claim ("Dave's ticket"), copied from the split part the user picked. Capped
# like a split label, which is where it comes from.
MAX_CLAIM_LABEL_LENGTH = 200

# Money reconciles at cent precision; comparing floats for equality would reject a claim that
# round-tripped through JSON. Mirrors `txn_splits._CENT`.
_CENT = 0.005

# How long a receivable is left alone before it is worth mentioning, and where that answer is kept.
#
# **Measured from the transaction's own date, never from when the record was made.** A reimbursement
# entered today for a charge in February is already seven months old, and dating the clock from the
# record would reset it every time the user got round to tidying up — the one action that must not
# postpone the reminder.
#
# 30 days rather than 45: the cost of firing early is one click to push it out, and the cost of firing
# late is the whole point of the feature, since an unsettled receivable is under-reported spending for
# as long as it sits there. Ledger-level rather than per-user (see `preferences.SHARED_SCOPE_ID`) —
# one ledger has one answer, and the reminders are shown to everyone regardless of whose accounts they
# are on.
DEFAULT_REMINDER_DAYS = 30
REMINDER_DAYS_PREF_KEY = "reimbursements.reminder_days"
# The ceiling is a sanity bound rather than a policy: a reminder further out than a few years is not a
# reminder. 0 means "never remind by default", which is the disable switch — a record may still carry a
# date of its own, which is what stops disabling the default from being a dead end.
MAX_REMINDER_DAYS = 3650


class ReimbursementError(ValueError):
    """A requested change would break one of this module's invariants. Carries a user-facing message."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_text(value: Optional[str], limit: int) -> Optional[str]:
    text = (value or "").strip()
    return text[:limit] if text else None


def _round(value) -> float:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        raise ReimbursementError("That is not an amount.")


def _same_direction(a: float, b: float) -> bool:
    return (a > 0) == (b > 0)


def _today() -> str:
    return date_cls.today().isoformat()


def _clean_date(value: Optional[str]) -> Optional[str]:
    """An ISO date, or None. Anything unparseable is refused rather than stored: a reminder that never
    fires because its date is nonsense is worse than no reminder, since the screen still shows one."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        return date_cls.fromisoformat(text[:10]).isoformat()
    except ValueError:
        raise ReimbursementError("That is not a date.")


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------

def default_reminder_days(conn: sqlite3.Connection) -> int:
    """The household's default gap, clamped. An unreadable stored value falls back to the default rather
    than raising: this is read on the Tasks path, and a bad preference must not take the page down."""
    raw = get_shared_preference(conn, REMINDER_DAYS_PREF_KEY)
    if raw is None:
        return DEFAULT_REMINDER_DAYS
    try:
        days = int(str(raw).strip().strip('"'))
    except (TypeError, ValueError):
        return DEFAULT_REMINDER_DAYS
    return max(0, min(days, MAX_REMINDER_DAYS))


def set_default_reminder_days(conn: sqlite3.Connection, days: int) -> int:
    try:
        value = int(days)
    except (TypeError, ValueError):
        raise ReimbursementError("That is not a number of days.")
    if value < 0 or value > MAX_REMINDER_DAYS:
        raise ReimbursementError(f"Choose between 0 and {MAX_REMINDER_DAYS} days.")
    set_shared_preference(conn, REMINDER_DAYS_PREF_KEY, str(value))
    return value


def _default_due_date(from_date: Optional[str], days: int) -> Optional[str]:
    """When a receivable dated `from_date` starts being worth mentioning, or None where the default is
    switched off. Kept separate from the stored per-record date because they answer different questions:
    this one is derived and moves if the default changes, that one is a decision the user made."""
    if not days or not from_date:
        return None
    try:
        start = date_cls.fromisoformat(str(from_date)[:10])
    except ValueError:
        return None
    return (start + timedelta(days=days)).isoformat()


# ---------------------------------------------------------------------------
# Receivable money, and how much of it is spoken for
# ---------------------------------------------------------------------------

def receivable_amounts(conn: sqlite3.Connection, txn_ids: Sequence[str]) -> dict[str, float]:
    """Per transaction, how much of it sits in the receivable group.

    Keys on whether allocation rows **matched**, not on `txn.is_split`, for the same reason the split
    expansion seam does: a row flagged split with no parts, or parts with no flag, must not be able to
    make money appear or vanish. A transaction with parts is read entirely from its parts; one without
    is read from its own category.
    """
    ids = _unique(txn_ids)
    if not ids:
        return {}
    leaves = reimbursable_leaf_ids(conn)
    if not leaves:
        return {txn_id: 0.0 for txn_id in ids}

    id_places = ",".join("?" for _ in ids)
    leaf_places = ",".join("?" for _ in leaves)
    rows = conn.execute(
        f"""
        SELECT t.id AS txn_id,
               COALESCE(
                   sp.receivable,
                   CASE WHEN t.category_id IN ({leaf_places}) THEN t.amount ELSE 0 END
               ) AS receivable
        FROM   txn t
        LEFT   JOIN (
                   SELECT txn_id,
                          SUM(CASE WHEN category_id IN ({leaf_places}) THEN amount ELSE 0 END) AS receivable
                   FROM   txn_split
                   WHERE  txn_id IN ({id_places})
                   GROUP  BY txn_id
               ) sp ON sp.txn_id = t.id
        WHERE  t.id IN ({id_places})
        """,
        [*leaves, *leaves, *ids, *ids],
    ).fetchall()
    found = {row["txn_id"]: round(float(row["receivable"] or 0.0), 2) for row in rows}
    return {txn_id: found.get(txn_id, 0.0) for txn_id in ids}


def receivable_parts(conn: sqlite3.Connection, txn_id: str) -> list[dict]:
    """The receivable portions of one transaction, as the picker offers them.

    A split row yields one entry per receivable allocation — which is what lets two portions of a single
    charge belong to two different people — while an unsplit row yields the single portion it is. The
    entries carry no durable identity on purpose: they are a way to *choose* an amount, and what gets
    stored is the amount (see the module docstring).
    """
    return receivable_parts_map(conn, [txn_id]).get(txn_id, [])


def receivable_parts_map(conn: sqlite3.Connection, txn_ids: Sequence[str]) -> dict[str, list[dict]]:
    """`receivable_parts` for many transactions in three queries, keyed by id; every id is present."""
    ids = _unique(txn_ids)
    leaves = set(reimbursable_leaf_ids(conn))
    if not ids or not leaves:
        return {txn_id: [] for txn_id in ids}
    split_parts = get_split_parts_map(conn, ids)
    parts: dict[str, list[dict]] = {
        txn_id: [
            {"amount": round(float(part["amount"]), 2), "label": part["label"] or part["category_name"]}
            for part in split_parts[txn_id]
            if part["category_id"] in leaves
        ]
        for txn_id in ids
        if split_parts.get(txn_id)
    }
    unsplit = [txn_id for txn_id in ids if txn_id not in parts]
    for start in range(0, len(unsplit), 500):
        chunk = unsplit[start:start + 500]
        for row in conn.execute(
            f"SELECT id, amount, category_id FROM txn WHERE id IN ({','.join('?' for _ in chunk)})", chunk,
        ):
            if row["category_id"] in leaves:
                parts[row["id"]] = [{"amount": round(float(row["amount"]), 2), "label": None}]
    return {txn_id: parts.get(txn_id, []) for txn_id in ids}


def _claims_by_txn(conn: sqlite3.Connection, txn_ids: Sequence[str]) -> dict[str, list[dict]]:
    """Every reimbursement claim standing against these transactions, whichever link holds it."""
    ids = _unique(txn_ids)
    if not ids:
        return {}
    places = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""SELECT DISTINCT l.id AS link_id, l.metadata_json
            FROM   txn_link l
            JOIN   txn_link_member m ON m.link_id = l.id
            WHERE  l.kind = ? AND m.txn_id IN ({places})""",
        [REIMBURSEMENT_LINK_KIND, *ids],
    ).fetchall()
    wanted = set(ids)
    claimed: dict[str, list[dict]] = {}
    for row in rows:
        for txn_id, claim in _read_claims(row["metadata_json"]).items():
            if txn_id in wanted:
                claimed.setdefault(txn_id, []).append({"link_id": row["link_id"], **claim})
    return claimed


def claimed_amounts(conn: sqlite3.Connection, txn_ids: Sequence[str]) -> dict[str, float]:
    """Per transaction, how much of its receivable is already spoken for by some reimbursement."""
    by_txn = _claims_by_txn(conn, txn_ids)
    return {
        txn_id: round(sum(claim["amount"] for claim in by_txn.get(txn_id, [])), 2)
        for txn_id in _unique(txn_ids)
    }


def claimed_txn_ids(conn: sqlite3.Connection, txn_ids: Sequence[str]) -> set[str]:
    """Which of these transactions have a reimbursement claim standing against them.

    One query for the whole set (`_claims_by_txn`), so a bulk path can narrow to the rows that need the
    per-row receivable question instead of asking it for every row it was handed — claimed rows are a
    handful even in a ledger full of them, and a selection can be thousands.
    """
    return {
        txn_id
        for txn_id, claims in _claims_by_txn(conn, txn_ids).items()
        if abs(round(sum(claim["amount"] for claim in claims), 2)) >= _CENT
    }


class ClaimedRows:
    """The rows any reimbursement claims money in, loaded once for a pass that writes categories.

    A category written by a rule, a file or a link has nobody to refuse to (`receivable_change_refusal` is for an
    edit), so the pass leaves the row where it is."""

    def __init__(self, conn: sqlite3.Connection):
        self.ids = {
            txn_id
            for row in conn.execute("SELECT metadata_json FROM txn_link WHERE kind = ?", (REIMBURSEMENT_LINK_KIND,))
            for txn_id in _read_claims(row["metadata_json"])
        }
        self._leaves = set(reimbursable_leaf_ids(conn)) if self.ids else set()

    def holds(self, txn_id: str, category_id: Optional[str]) -> bool:
        """Whether filing the whole row in this category, or in none, would take claimed money out of the
        Reimbursable group. Another category in the group still covers every claim."""
        return txn_id in self.ids and category_id not in self._leaves


def links_claiming(conn: sqlite3.Connection, txn_ids: Sequence[str]) -> set[str]:
    """The reimbursements holding a claim against any of these transactions, open or completed."""
    return {claim["link_id"] for claims in _claims_by_txn(conn, txn_ids).values() for claim in claims}


def unclaimed_amounts(conn: sqlite3.Connection, txn_ids: Sequence[str]) -> dict[str, float]:
    """Per transaction, the receivable money no reimbursement has claimed yet.

    This is the figure the outstanding report lists as loose and the link picker offers, and it is what
    makes a split ATM deposit work: claim $250 of it for one debt and $350 is still there to claim for
    another.
    """
    receivable = receivable_amounts(conn, txn_ids)
    claimed = claimed_amounts(conn, txn_ids)
    return {
        txn_id: round(receivable.get(txn_id, 0.0) - claimed.get(txn_id, 0.0), 2)
        for txn_id in _unique(txn_ids)
    }


def receivable_change_refusal(
    conn: sqlite3.Connection, txn_id: str, receivable_after: Optional[float]
) -> Optional[str]:
    """Why this transaction's receivable may not become `receivable_after`, or None where it may.

    **The claim invariant is checked when a claim is made, and the receivable can move afterwards.**
    `_resolve_claims` holds every record's claims inside what the row has in the holding group, but what
    the row has there is decided by its category or its allocations — and recategorizing it, re-splitting
    it or un-splitting it changes that with the claims left standing. The failure is silent and it moves
    money: a record claiming more than its row still holds reports a residual nobody owes, and a row with
    no receivable left drops out of the outstanding report altogether while its record stays live, so the
    headline figure reads as nothing owed. That figure is the whole feature.

    This refuses the edits that would break it and only those. Reducing a receivable to a figure that
    still covers every claim is an ordinary correction and passes, which is why the question is "what
    would be left" rather than "is this row claimed" — the latter is what `_amount_edit_refusal` asks,
    and it can afford to, because an amount is never legitimately corrected downward past a claim.

    Phrased as sentences because they are what the editor shows, and stated here once so the write sites
    cannot drift: a split save, an un-split, a single category edit, an uncategorize, and the bulk
    category edit — which declines the row and counts it rather than refusing the whole batch.
    """
    claimed = claimed_amounts(conn, [txn_id]).get(txn_id, 0.0)
    if abs(claimed) < _CENT:
        return None
    after = round(float(receivable_after or 0.0), 2)
    owed = f"{abs(claimed):.2f}"
    if abs(after) < _CENT:
        return (
            f"A reimbursement claims {owed} of this transaction. Leave that much in the Reimbursable "
            "group, or detach it from the reimbursement first."
        )
    if not _same_direction(after, claimed):
        return (
            f"A reimbursement claims {owed} of this transaction in the other direction. Detach it from "
            "the reimbursement before moving the money the other way."
        )
    if abs(claimed) - abs(after) > _CENT:
        return (
            f"A reimbursement claims {owed} of this transaction, and this would leave "
            f"{abs(after):.2f} in the Reimbursable group. Reduce the claim first, or leave at least "
            f"{owed} there."
        )
    return None


def receivable_of_allocations(
    conn: sqlite3.Connection, allocations: Sequence[dict]
) -> float:
    """How much of a proposed allocation set would sit in the holding group — the `receivable_after` a
    split save is asking for, computed before anything is written."""
    leaves = set(reimbursable_leaf_ids(conn))
    return round(
        sum(
            float(part.get("amount") or 0.0)
            for part in allocations
            if part.get("category_id") in leaves
        ),
        2,
    )


def receivable_of_category(conn: sqlite3.Connection, category_id: Optional[str], amount) -> float:
    """The receivable a *whole* transaction of `amount` filed at `category_id` would hold — the shape a
    single category edit and an un-split ask about, where the row carries one category."""
    if not category_id or category_id not in set(reimbursable_leaf_ids(conn)):
        return 0.0
    return round(float(amount or 0.0), 2)


def _unique(txn_ids: Iterable[str]) -> list[str]:
    """De-duplicate while keeping the caller's order — a repeated id is a selection artifact."""
    seen: set[str] = set()
    ordered: list[str] = []
    for txn_id in txn_ids or []:
        if txn_id and txn_id not in seen:
            seen.add(txn_id)
            ordered.append(txn_id)
    return ordered


def _role_for(amount: float) -> str:
    return EXPENSE_ROLE if amount > 0 else REPAYMENT_ROLE


# ---------------------------------------------------------------------------
# The link's own payload
# ---------------------------------------------------------------------------

def _read_claims(metadata) -> dict[str, dict]:
    """The claims out of a link's metadata, tolerant of a payload written by an older build.

    A link with no claims block is read as claiming nothing rather than as claiming everything: an
    unreadable payload must not be able to silently absorb a transaction's whole receivable into a
    reimbursement nobody said it belonged to.
    """
    data = safe_json_dict(metadata)
    raw = data.get("claims")
    if not isinstance(raw, dict):
        return {}
    claims: dict[str, dict] = {}
    for txn_id, value in raw.items():
        if not isinstance(value, dict):
            continue
        try:
            amount = round(float(value.get("amount")), 2)
        except (TypeError, ValueError):
            continue
        if abs(amount) < _CENT:
            continue
        claims[str(txn_id)] = {"amount": amount, "label": value.get("label")}
    return claims


def _standing_residual(metadata, live_ids: set[str]) -> float:
    """What the claims on the transactions still in the ledger add up to."""
    return round(sum(claim["amount"] for txn_id, claim in _read_claims(metadata).items() if txn_id in live_ids), 2)


def _is_completed(metadata, live_ids: set[str]) -> bool:
    """Whether a record is finished: it was completed, and its claims still balance.

    Completing leaves them balanced, so a transaction trashed, deleted or restored since shows as a residual, and
    the record is open while there is one. Worked out on every read, so no path that removes a transaction has to
    remember it, and restoring the transaction finishes the record again."""
    return bool(safe_json_dict(metadata).get("completion")) and abs(_standing_residual(metadata, live_ids)) < _CENT


def _shown_claims(metadata, live_ids: set[str]) -> dict[str, dict]:
    """The claims a record is displayed with: for a completed one, those it was completed on.

    Completing reduces a claim by what it moved, to nothing for a full write-off, and nothing else records what was
    written off. Arithmetic reads `_read_claims`."""
    if not _is_completed(metadata, live_ids):
        return _read_claims(metadata)
    return _read_claims({"claims": safe_json_dict(metadata)["completion"].get("prior_claims")})


def _read_remind_on(metadata) -> Optional[str]:
    """The record's own reminder date, if it has been given one. Absent means *use the household
    default*; the explicit string `""` means the user turned this record's reminder off, which is a
    different answer and has to survive as one — collapsing them would make "no reminder" revert to the
    default on the next save."""
    # `get_link` hands back an already-parsed dict, which `safe_json_dict` passes through — reading only
    # the string form is what once made every stored reminder read as absent, so a switched-off one
    # quietly returned to following the default on the next save. The tolerance lives in the helper now
    # rather than in a guard here, because the same mistake was live in three other subsystems.
    data = safe_json_dict(metadata)
    if "remind_on" not in data:
        return None
    value = data.get("remind_on")
    return "" if not value else str(value)[:10]


def _metadata(
    claims: dict[str, dict],
    completion: Optional[dict] = None,
    remind_on: Optional[str] = None,
    amount_changes: Optional[list[dict]] = None,
) -> dict:
    """The link's stored blob: its claims, the settlement record once it has one, the reminder, and what a
    revised amount did to it (`_revise_claim`). Completing or reopening it by hand drops the last. A change to the
    claims drops the completion of a record that is open again (`_is_completed`), since it described other claims.

    A free-text **note** used to ride here too. It was removed because it earned nothing: the record's
    name is free text already and appears everywhere the record does, while the note reached exactly one
    surface. Nothing migrates — metadata is a JSON blob, so a note stored by an earlier version simply
    stops being read.
    """
    data: dict = {"claims": {
        txn_id: {"amount": claim["amount"], "label": claim.get("label")}
        for txn_id, claim in claims.items()
    }}
    if completion is not None:
        data["completion"] = completion
    # Written only when the record has an answer of its own, so an untouched record keeps following the
    # household default rather than being frozen at whatever it happened to be on the day it was made.
    if remind_on is not None:
        data["remind_on"] = remind_on
    if amount_changes:
        data["amount_changes"] = amount_changes
    return data


def _read_amount_changes(metadata) -> list[dict]:
    raw = safe_json_dict(metadata).get("amount_changes")
    return [entry for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []


# ---------------------------------------------------------------------------
# Reading a reimbursement
# ---------------------------------------------------------------------------

def _member_rows(conn: sqlite3.Connection, links: Sequence[dict]) -> dict[str, list[dict]]:
    """Each link's transactions, oldest first, keyed by link id — each carrying **that link's claim**
    rather than the row's whole receivable, which is the difference that lets one charge serve two
    reimbursements.

    Read for all the links at once: the outstanding report and a ledger page each summarize many
    reimbursements, and a few queries per link made the Tasks poll issue one round of them per
    receivable.
    """
    txn_ids = _unique(member["txn_id"] for link in links for member in link.get("members", []))
    if not txn_ids:
        return {link["id"]: [] for link in links}
    rows: dict[str, sqlite3.Row] = {}
    for start in range(0, len(txn_ids), 500):
        chunk = txn_ids[start:start + 500]
        places = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"""
            SELECT t.id AS txn_id, t.date, t.amount, t.trashed_at, o.id AS owner_id,
                   COALESCE(NULLIF(t.display_name, ''), NULLIF(t.merchant_name, ''), NULLIF(t.raw_name, ''), '') AS payee,
                   COALESCE(a.display_name, a.name, '') AS account_name,
                   o.name AS owner_name, o.color AS owner_color
            FROM   txn t
            LEFT   JOIN account a ON a.id = t.account_id
            LEFT   JOIN owner   o ON o.id = {group_owner_sql("t.account_id")}
            WHERE  t.id IN ({places})
            """,
            chunk,
        ):
            rows[row["txn_id"]] = row
    receivable = receivable_amounts(conn, txn_ids)
    by_link: dict[str, list[dict]] = {}
    for link in links:
        linked = [rows[txn_id] for txn_id in _unique(m["txn_id"] for m in link.get("members", [])) if txn_id in rows]
        live_ids = {row["txn_id"] for row in linked if row["trashed_at"] is None}
        claims = _shown_claims(link.get("metadata"), live_ids)
        standing = _read_claims(link.get("metadata"))
        members = []
        for row in sorted(linked, key=lambda r: (r["date"] or "", r["txn_id"])):
            claim = claims.get(row["txn_id"])
            if not claim:
                continue
            still_claimed = standing.get(row["txn_id"], {"amount": 0.0})["amount"]
            members.append({
                "txn_id": row["txn_id"],
                "date": row["date"],
                "amount": row["amount"],
                "payee": row["payee"],
                "account_name": row["account_name"],
                "owner_id": row["owner_id"],
                "owner_name": row["owner_name"],
                "owner_color": row["owner_color"],
                "trashed": row["trashed_at"] is not None,
                "claim": claim["amount"],
                "claim_label": claim.get("label"),
                # What the whole row holds, so the panel can say "$250 of this $750 charge" without a
                # second request — and so a claim that has outgrown its row is visible rather than silent.
                # Includes what completing moved out, since the claim shown does too.
                "receivable": round(receivable.get(row["txn_id"], 0.0) + claim["amount"] - still_claimed, 2),
                "role": _role_for(claim["amount"]),
            })
        by_link[link["id"]] = members
    return by_link


def _summarize(link: dict, members: Sequence[dict]) -> dict:
    """The reimbursement as every read path returns it.

    The residual is the sum of this link's standing claims — its slice of the receivable balance — which is why
    no role special-casing appears in the arithmetic: an expense portion contributes what is owed and a
    repayment portion what came back, already signed.

    Trashed members are excluded from the figures but kept in the list: a transaction that silently
    vanishes from a reimbursement is worse than one shown as removed, and trash is reversible.
    """
    metadata = link.get("metadata") or {}
    live = [member for member in members if not member["trashed"]]
    owed = round(sum(m["claim"] for m in live if m["claim"] > 0), 2)
    repaid = round(sum(m["claim"] for m in live if m["claim"] < 0), 2)
    live_ids = {m["txn_id"] for m in live}
    remind_on = _read_remind_on(metadata)
    # The record's clock starts at its **oldest expense**, not at its creation or its earliest member of
    # any kind: a repayment arriving is progress, and letting it restart the clock would postpone the
    # reminder every time something came back. Where nothing is owed yet — a credit recorded on its own
    # — there is nothing to be waiting for, so there is no date to derive.
    expense_dates = sorted(m["date"] for m in live if m["claim"] > 0 and m.get("date"))
    return {
        "id": link["id"],
        "counterparty": link.get("external_ref"),
        "owed": owed,
        "repaid": repaid,
        "residual": _standing_residual(metadata, live_ids),
        # Kept on a record that is open again, which is how a surface can say why.
        "completion": metadata.get("completion"),
        "completed": _is_completed(metadata, live_ids),
        "created_at": link.get("created_at"),
        # `None` means "follow the household default", `""` means the user switched this one off, and a
        # date means they chose it. The three are distinct on purpose — see `_read_remind_on`.
        "remind_on": remind_on,
        "amount_changes": _read_amount_changes(metadata),
        "expense_date": expense_dates[0] if expense_dates else None,
        "members": list(members),
    }


def _load(conn: sqlite3.Connection, link_id: str) -> dict:
    loaded = _load_many(conn, [link_id])
    if link_id not in loaded:
        raise ReimbursementError("No such reimbursement.")
    return loaded[link_id]


def _load_many(conn: sqlite3.Connection, link_ids: Iterable[str]) -> dict[str, dict]:
    """The reimbursements among `link_ids`, summarized and keyed by id; an id that is not one is absent."""
    links = [link for link in get_links(conn, link_ids).values() if link["kind"] == REIMBURSEMENT_LINK_KIND]
    members = _member_rows(conn, links)
    return {link["id"]: _summarize(link, members[link["id"]]) for link in links}


def get_reimbursement(conn: sqlite3.Connection, link_id: str) -> dict:
    return _load(conn, link_id)


def reimbursements_for_txn(conn: sqlite3.Connection, txn_id: str) -> list[dict]:
    """Every reimbursement this transaction has a portion in — a list, because a split row may serve
    several. Newest last, so the panel reads in the order they were created."""
    rows = conn.execute(
        """SELECT l.id
           FROM   txn_link l
           JOIN   txn_link_member m ON m.link_id = l.id
           WHERE  m.txn_id = ? AND l.kind = ?
           ORDER  BY l.created_at, l.rowid""",
        (txn_id, REIMBURSEMENT_LINK_KIND),
    ).fetchall()
    loaded = _load_many(conn, [row["id"] for row in rows])
    return [loaded[row["id"]] for row in rows if row["id"] in loaded]


# ---------------------------------------------------------------------------
# Building and editing a reimbursement
# ---------------------------------------------------------------------------

def _normalize_claims(raw_claims: Iterable[dict]) -> dict[str, dict]:
    """A caller's requested claims, de-duplicated by transaction and with amounts rounded.

    A repeated transaction is a selection artifact rather than a request to claim it twice, so the last
    entry wins — the alternative, summing them, would silently double a portion the user only meant once.
    """
    normalized: dict[str, dict] = {}
    for entry in raw_claims or []:
        txn_id = (entry or {}).get("txn_id")
        if not txn_id:
            continue
        amount = entry.get("amount")
        normalized[str(txn_id)] = {
            "amount": None if amount is None else _round(amount),
            "label": _clean_text(entry.get("label"), MAX_CLAIM_LABEL_LENGTH),
        }
    return normalized


def _resolve_claims(
    conn: sqlite3.Connection,
    requested: dict[str, dict],
    *,
    excluding_link_id: Optional[str] = None,
) -> dict[str, dict]:
    """Turn requested claims into stored ones, or say why they cannot stand.

    An amount left unstated claims whatever of that row is still going spare, which is the whole answer
    for the ordinary case — an expense with one receivable portion and nothing else laying claim to it.
    Where an amount *is* stated it must point the same way as the row's receivable and must fit inside
    what is unclaimed, since two reimbursements between them may not claim more of a row than it holds.
    """
    if not requested:
        raise ReimbursementError("Select the transactions this reimbursement covers.")

    txn_ids = list(requested)
    places = ",".join("?" for _ in txn_ids)
    found = {
        row["id"]: row["trashed_at"]
        for row in conn.execute(
            f"SELECT id, trashed_at FROM txn WHERE id IN ({places})", txn_ids
        )
    }
    if [txn_id for txn_id in txn_ids if txn_id not in found]:
        raise ReimbursementError("One of the selected transactions no longer exists.")
    if any(found[txn_id] is not None for txn_id in txn_ids):
        raise ReimbursementError("A transaction in the trash cannot be added to a reimbursement.")

    receivable = receivable_amounts(conn, txn_ids)
    standing = _claims_by_txn(conn, txn_ids)

    resolved: dict[str, dict] = {}
    for txn_id, request in requested.items():
        total = receivable.get(txn_id, 0.0)
        if abs(total) < _CENT:
            raise ReimbursementError(
                "Every transaction in a reimbursement needs an amount in the Reimbursable group — "
                "split the expense so the part owed back lands there, and categorize the repayment "
                "to it."
            )
        # Claims held by *other* links; this link's own are being replaced by what is passed.
        others = round(
            sum(
                claim["amount"]
                for claim in standing.get(txn_id, [])
                if claim["link_id"] != excluding_link_id
            ),
            2,
        )
        available = round(total - others, 2)
        if abs(available) < _CENT:
            raise ReimbursementError(
                "Every part of that transaction is already claimed by another reimbursement."
            )
        amount = request["amount"]
        if amount is None:
            amount = available
        if abs(amount) < _CENT:
            raise ReimbursementError("A claim on a transaction cannot be zero.")
        if not _same_direction(amount, total):
            raise ReimbursementError(
                "A portion has to move money the same direction as the transaction it comes from."
            )
        if abs(amount) - abs(available) > _CENT:
            raise ReimbursementError(
                f"Only {abs(available):.2f} of that transaction is still unclaimed."
            )
        resolved[txn_id] = {"amount": amount, "label": request["label"]}
    return resolved


def _requested_reminder(
    *,
    remind_on: Optional[str] = None,
    clear_reminder: bool = False,
    follow_default_reminder: bool = False,
    current: Optional[str] = None,
) -> Optional[str]:
    """The stored reminder a request asks for: `None` follows the default, `""` is off, a date is chosen.
    A request that names none of the three keeps `current`."""
    if follow_default_reminder:
        return None
    if clear_reminder:
        return ""
    if remind_on is not None:
        return _clean_date(remind_on)
    return current


def create_reimbursement(
    conn: sqlite3.Connection,
    claims: Iterable[dict],
    *,
    counterparty: Optional[str] = None,
    remind_on: Optional[str] = None,
    clear_reminder: bool = False,
) -> dict:
    """Start tracking a reimbursement over these portions. Never touches the transactions themselves.

    A single expense portion with no repayment yet is a perfectly good reimbursement — it is the "nobody
    has paid me back" case and the state most of them live in — so there is deliberately no minimum.

    The reminder is accepted here so an editor that is drafting a record can save its name and reminder
    in the same write that creates it. Passing neither leaves the record following the household default.
    """
    resolved = _resolve_claims(conn, _normalize_claims(claims))
    link_id = create_link(
        conn,
        REIMBURSEMENT_LINK_KIND,
        [(txn_id, _role_for(claim["amount"])) for txn_id, claim in resolved.items()],
        external_ref=_clean_text(counterparty, MAX_COUNTERPARTY_LENGTH),
        # No reminder of its own unless one was asked for: a new record follows the household default,
        # measured from its own oldest expense. Stamping a date here would freeze it at today's setting.
        metadata=_metadata(
            resolved,
            remind_on=_requested_reminder(remind_on=remind_on, clear_reminder=clear_reminder),
        ),
    )
    return _load(conn, link_id)


def update_reimbursement(
    conn: sqlite3.Connection,
    link_id: str,
    *,
    counterparty: Optional[str] = None,
    remind_on: Optional[str] = None,
    clear_reminder: bool = False,
    follow_default_reminder: bool = False,
) -> dict:
    """Rewrite the reimbursement's name and reminder. Both are replaced with what is passed, so clearing
    a name is sending it empty — a partial update would leave no way to remove one that was wrong.
    Claims and the settlement record are preserved: they describe what was done rather than what was
    typed.

    **The reminder has three states rather than two**, which is why it takes three arguments instead of
    one nullable date. A record can carry a date of its own, can be switched off (`clear_reminder`), or
    can go back to following the household default (`follow_default_reminder`). Collapsing "off" and
    "follow the default" into a single empty value is what would make turning a reminder off silently
    undo itself the next time the default was consulted.

    Allowed after completion on purpose: a name is documentation, not an accounting fact, and a finished
    record nobody named is exactly the one worth labelling."""
    existing = _load(conn, link_id)
    link = get_link(conn, link_id)
    next_reminder = _requested_reminder(
        remind_on=remind_on,
        clear_reminder=clear_reminder,
        follow_default_reminder=follow_default_reminder,
        current=_read_remind_on(link.get("metadata")),
    )
    conn.execute(
        "UPDATE txn_link SET external_ref = ? WHERE id = ?",
        (_clean_text(counterparty, MAX_COUNTERPARTY_LENGTH), link_id),
    )
    set_metadata(
        conn,
        link_id,
        _metadata(
            _read_claims(link.get("metadata")),
            existing.get("completion"),
            next_reminder,
            _read_amount_changes(link.get("metadata")),
        ),
    )
    return _load(conn, link_id)


def add_claims(conn: sqlite3.Connection, link_id: str, claims: Iterable[dict]) -> dict:
    """Attach more portions — the "the repayment finally arrived" path."""
    _require_open(_load(conn, link_id), "add transactions to")
    link = get_link(conn, link_id)
    existing = _read_claims(link.get("metadata"))
    resolved = _resolve_claims(
        conn, _normalize_claims(claims), excluding_link_id=link_id
    )
    # A transaction already in this link has its claim replaced rather than added to, which is what
    # makes re-picking a portion a correction instead of a silent doubling.
    merged = {**existing, **resolved}
    for txn_id, claim in resolved.items():
        add_member(conn, link_id, txn_id, _role_for(claim["amount"]))
    set_metadata(
        conn, link_id,
        _metadata(
            merged, None, _read_remind_on(link.get("metadata")),
            # A portion claimed again answers the note that said it was released.
            [c for c in _read_amount_changes(link.get("metadata")) if c.get("txn_id") not in resolved],
        )
    )
    return _load(conn, link_id)


def remove_transaction(conn: sqlite3.Connection, link_id: str, txn_id: str) -> Optional[dict]:
    """Detach one portion. Removing the last one drops the link, which would otherwise describe nothing."""
    _require_open(_load(conn, link_id), "change")
    link = get_link(conn, link_id)
    claims = _read_claims(link.get("metadata"))
    if txn_id not in claims:
        raise ReimbursementError("That transaction is not part of this reimbursement.")
    if len(claims) <= 1:
        delete_link(conn, link_id)
        return None
    claims.pop(txn_id)
    remove_member(conn, link_id, txn_id)
    set_metadata(
        conn, link_id,
        _metadata(
            claims, None, _read_remind_on(link.get("metadata")),
            _read_amount_changes(link.get("metadata")),
        )
    )
    return _load(conn, link_id)


def move_claim(conn: sqlite3.Connection, link_id: str, txn_id: str, from_link_id: str) -> dict:
    """Take a portion another reimbursement is holding and attach it to this one instead.

    **Why this needs an operation of its own.** Claims are exclusive — what one record holds, another
    cannot — so the ordinary picker offers only *unclaimed* money. That is right for adding, and it
    leaves a row whose receivable is entirely spoken for unreachable: attaching it somewhere else meant
    releasing it from its current record first, and a record with nothing left is deleted on the way, so
    the release and the re-attach could not be one act. Rows landing on the wrong record are ordinary —
    a repayment matched to the wrong friend — and the fix should not be two destructive steps.

    Order is load-bearing: the claim is released **before** it is re-attached, because the invariant
    counts claims across every record and the add would otherwise be refused as an over-claim of a row
    that is merely mid-move. Both halves ride the caller's transaction, so a failure on the second
    leaves the first unwritten rather than stranding the portion between records.
    """
    if link_id == from_link_id:
        raise ReimbursementError("That portion is already part of this reimbursement.")
    _require_open(_load(conn, link_id), "move a transaction into")
    source = _require_open(_load(conn, from_link_id), "move a transaction out of")
    claims = _read_claims(get_link(conn, from_link_id).get("metadata"))
    claim = claims.get(txn_id)
    if not claim:
        raise ReimbursementError("That transaction is not part of the reimbursement it is being moved from.")
    # A record holds at most one claim per transaction, so an add here would *replace* what is already
    # there rather than accumulate — silently discarding money the target was tracking.
    if _read_claims(get_link(conn, link_id).get("metadata")).get(txn_id):
        raise ReimbursementError(
            "This reimbursement already covers part of that transaction — change the amount here instead."
        )
    amount, label = claim["amount"], claim.get("label")
    remove_transaction(conn, from_link_id, txn_id)
    add_claims(conn, link_id, [{"txn_id": txn_id, "amount": amount, "label": label}])
    # Named for the caller's benefit: the source may have been deleted by the removal, and a surface
    # showing it needs to know rather than re-fetching a record that is gone.
    result = _load(conn, link_id)
    result["moved_from"] = {
        "id": from_link_id,
        "counterparty": source.get("counterparty"),
        "deleted": len(claims) <= 1,
    }
    return result


def delete_reimbursement(conn: sqlite3.Connection, link_id: str) -> None:
    """Stop tracking it. The transactions stay exactly as they were — the link never changed them.

    A completed reimbursement is refused rather than silently unlinked: completing it may have moved
    money between categories, and its record is the only thing that can put that back.
    """
    _require_open(_load(conn, link_id), "delete")
    delete_link(conn, link_id)


# ---------------------------------------------------------------------------
# A claimed transaction whose source revised its amount (`services/amount_revision.py`)
# ---------------------------------------------------------------------------

def settle_claims_on_amount(
    conn: sqlite3.Connection, txn_id: str, before: float, after: float
) -> tuple[Optional[str], list[dict]]:
    """Fit the claims on an unsplit transaction to its new amount. Returns what the user has to be told, or
    None, and the claims it is about."""
    claims = _claims_by_txn(conn, [txn_id]).get(txn_id, [])
    if not claims:
        return None, []
    if len(claims) == 1 and abs(claims[0]["amount"] - before) < _CENT and before * after > 0:
        claim, reopened = _revise_claim(conn, claims[0]["link_id"], txn_id, before, after)
        return ("record_reopened", [claim]) if reopened else (None, [])
    claimed = round(sum(claim["amount"] for claim in claims), 2)
    if claimed * after > 0 and abs(claimed) <= abs(after) + _CENT:
        return None, []
    return "claims_released", release_claims(conn, txn_id, before)


def release_claims(conn: sqlite3.Connection, txn_id: str, before: float) -> list[dict]:
    """Take this transaction off every reimbursement that claims part of it, and say what each one claimed."""
    return [
        _revise_claim(conn, claim["link_id"], txn_id, before, None)[0]
        for claim in _claims_by_txn(conn, [txn_id]).get(txn_id, [])
    ]


def _revise_claim(
    conn: sqlite3.Connection, link_id: str, txn_id: str, before: float, claim_after: Optional[float]
) -> tuple[dict, bool]:
    """Set one record's claim on this transaction, or release it with None. Returns the claim as it was and
    whether a completed record was reopened.

    **A completed record is reopened, because the amounts it was completed on no longer hold, and what completing
    moved stays where it is.** `reopen` puts that back, which can fail, and a sync has nobody to tell. The claims
    already leave out what was settled, so the record is right without it: only the change is left to settle.
    """
    link = get_link(conn, link_id)
    metadata = link.get("metadata")
    claims = _read_claims(metadata)
    claim = claims.pop(txn_id)
    described = {"counterparty": link.get("external_ref"), "amount": claim["amount"]}
    reopened = bool(safe_json_dict(metadata).get("completion"))
    if claim_after is None:
        if len(link["members"]) <= 1:
            delete_link(conn, link_id)
            return described, False
        remove_member(conn, link_id, txn_id)
    else:
        claims[txn_id] = {**claim, "amount": claim_after}
    changes = [entry for entry in _read_amount_changes(metadata) if entry.get("txn_id") != txn_id]
    if claim_after is None or reopened:
        row = conn.execute(
            "SELECT date, COALESCE(NULLIF(display_name, ''), NULLIF(merchant_name, ''), NULLIF(raw_name, ''), '') AS payee "
            "FROM txn WHERE id = ?", (txn_id,)).fetchone()
        changes.append({
            "txn_id": txn_id, "payee": row["payee"], "date": row["date"], "from": before,
            "released": claim["amount"] if claim_after is None else None, "reopened": reopened,
        })
    set_metadata(conn, link_id, _metadata(claims, None, _read_remind_on(metadata), changes))
    return described, reopened


# ---------------------------------------------------------------------------
# A claimed transaction replaced by its duplicate (`services/txn_handover.py`)
# ---------------------------------------------------------------------------

def _links_of(conn: sqlite3.Connection, txn_id: str) -> list[str]:
    return [r["id"] for r in conn.execute(
        "SELECT l.id FROM txn_link l JOIN txn_link_member m ON m.link_id = l.id WHERE l.kind = ? AND m.txn_id = ?",
        (REIMBURSEMENT_LINK_KIND, txn_id))]


def has_reimbursement(conn: sqlite3.Connection, txn_id: str) -> bool:
    """Whether any reimbursement, open or completed, lists this transaction."""
    return bool(_links_of(conn, txn_id))


def move_transaction_claims(conn: sqlite3.Connection, from_id: str, to_id: str) -> None:
    """Put `to_id` in the place of `from_id` in every reimbursement, where none lists `to_id`. A completed record
    also names the transaction in what it keeps for reopening. The caller gives `to_id` the money claimed."""
    def renamed(claims):
        return {to_id if txn_id == from_id else txn_id: claim for txn_id, claim in (claims or {}).items()}

    for link_id in _links_of(conn, from_id):
        link = get_link(conn, link_id)
        metadata = safe_json_dict(link["metadata"])
        metadata["claims"] = renamed(metadata.get("claims"))
        completion = metadata.get("completion")
        if completion:
            completion["prior_claims"] = renamed(completion.get("prior_claims"))
        for entry in (completion or {}, *_read_amount_changes(metadata)):
            if entry.get("txn_id") == from_id:
                entry["txn_id"] = to_id
        set_metadata(conn, link_id, metadata)
        role = next(member["role"] for member in link["members"] if member["txn_id"] == from_id)
        remove_member(conn, link_id, from_id)
        add_member(conn, link_id, to_id, role)


def _require_open(reimbursement: dict, action: str) -> dict:
    if reimbursement.get("completed"):
        raise ReimbursementError(
            f"This reimbursement is complete. Reopen it before trying to {action} it."
        )
    return reimbursement


# ---------------------------------------------------------------------------
# Settling
# ---------------------------------------------------------------------------

def _current_allocations(conn: sqlite3.Connection, txn_id: str) -> tuple[float, list[dict]]:
    """A transaction's amount and its allocations, with an unsplit row read as its single allocation.

    Treating "not split" as one allocation is what lets settlement be a single algorithm instead of
    four cases: a wholly reimbursable expense, a partially reimbursable one, a repayment categorized
    straight to the holding group, and one split across several all reduce to the same list-rewrite.
    """
    row = conn.execute("SELECT amount, category_id FROM txn WHERE id = ?", (txn_id,)).fetchone()
    if not row:
        raise ReimbursementError("That transaction no longer exists.")
    parts = get_split_parts(conn, txn_id)
    if parts:
        allocations = [
            {"category_id": p["category_id"], "amount": round(float(p["amount"]), 2), "label": p["label"]}
            for p in parts
        ]
    else:
        allocations = [
            {"category_id": row["category_id"], "amount": round(float(row["amount"]), 2), "label": None}
        ]
    return round(float(row["amount"]), 2), allocations


def _capture_state(conn: sqlite3.Connection, txn_id: str) -> dict:
    """Everything settlement is about to overwrite on a transaction, in the form `_restore_state` puts
    back. Recorded on the link because after the move nothing in the ledger says what the allocation
    used to be — the same reason an excluded Amazon charge stashes its prior category in link metadata.
    """
    row = conn.execute(
        "SELECT category_id, category_source, category_overridden, is_split FROM txn WHERE id = ?",
        (txn_id,),
    ).fetchone()
    if not row:
        raise ReimbursementError("That transaction no longer exists.")
    return {
        "category_id": row["category_id"],
        "category_source": row["category_source"],
        "category_overridden": row["category_overridden"],
        "is_split": row["is_split"],
        "parts": [
            {"category_id": p["category_id"], "amount": round(float(p["amount"]), 2), "label": p["label"]}
            for p in get_split_parts(conn, txn_id)
        ],
    }


def _restore_state(conn: sqlite3.Connection, txn_id: str, state: dict) -> None:
    """Put a transaction back exactly as `_capture_state` found it, allocations and provenance both."""
    conn.execute("DELETE FROM txn_split WHERE txn_id = ?", (txn_id,))
    if state.get("parts"):
        try:
            save_split(conn, txn_id, state["parts"])
        except SplitValidationError as exc:
            raise ReimbursementError(str(exc)) from exc
    conn.execute(
        "UPDATE txn SET is_split = ?, category_id = ?, category_source = ?, category_overridden = ? "
        "WHERE id = ?",
        (
            1 if state.get("is_split") else 0,
            state.get("category_id"),
            state.get("category_source"),
            category_lock_for(state.get("category_source"), state.get("category_overridden")),
            txn_id,
        ),
    )


def _write_allocations(conn: sqlite3.Connection, txn_id: str, allocations: Sequence[dict]) -> None:
    """Store a rewritten allocation list, collapsing a single remaining allocation back to a plain
    category rather than leaving a one-part split behind — which `txn_splits` refuses anyway, and which
    would report identically to an ordinary row while being skipped by every automatic pass."""
    if len(allocations) == 1:
        only = allocations[0]
        conn.execute("DELETE FROM txn_split WHERE txn_id = ?", (txn_id,))
        conn.execute(
            "UPDATE txn SET is_split = 0, category_id = ?, category_overridden = 1, "
            "category_source = 'manual', needs_review = 0 WHERE id = ?",
            (only["category_id"], txn_id),
        )
        return
    try:
        save_split(conn, txn_id, allocations)
    except SplitValidationError as exc:
        raise ReimbursementError(str(exc)) from exc


def _destination_category(conn: sqlite3.Connection, category_id: str) -> str:
    """Validate where a residual is being sent. A group is refused because a transaction may only ever
    be assigned to a leaf, and a receivable leaf because settling into the holding group would move the
    residual nowhere while reporting that the books had been made true."""
    if not category_id:
        raise ReimbursementError("Choose the category this residual belongs to.")
    row = conn.execute(
        "SELECT id, parent_id, is_active FROM category WHERE id = ?", (category_id,)
    ).fetchone()
    if not row:
        raise ReimbursementError("That category no longer exists.")
    if row["parent_id"] is None:
        raise ReimbursementError("Choose a category, not a group.")
    if "is_active" in row.keys() and not row["is_active"]:
        raise ReimbursementError("That category has been deleted.")
    if category_id in set(reimbursable_leaf_ids(conn)):
        raise ReimbursementError(
            "A residual has to move out of the Reimbursable group — choose the category the expense "
            "really belonged to."
        )
    return category_id


def _settlement_target(reimbursement: dict, residual: float, target_txn_id: Optional[str]) -> dict:
    """Which member carries the residual. The sign decides the *role*; the user decides which member
    when the role has more than one, because nothing in the ledger can say which expense fell short."""
    wanted_role = EXPENSE_ROLE if residual > 0 else REPAYMENT_ROLE
    candidates = [
        member
        for member in reimbursement["members"]
        if not member["trashed"] and member["role"] == wanted_role
    ]
    if not candidates:
        raise ReimbursementError(
            "There is no expense in this reimbursement to absorb the shortfall."
            if residual > 0
            else "There is no repayment in this reimbursement to carry the surplus."
        )
    if target_txn_id:
        for member in candidates:
            if member["txn_id"] == target_txn_id:
                return member
        raise ReimbursementError(
            "That transaction cannot carry this residual. A shortfall settles against an expense and a "
            "surplus against a repayment."
        )
    if len(candidates) > 1:
        raise ReimbursementError(
            "This reimbursement covers more than one transaction, so choose which one the residual "
            "belongs to."
        )
    return candidates[0]


def _settled_allocations(
    amount: float, allocations: Sequence[dict], residual: float, destination: str, leaves: set[str]
) -> Optional[list[dict]]:
    """A transaction's allocations once `residual` has moved from the Reimbursable group to `destination`, or None
    where the group holds less than that. `complete` writes this, and `reopen` works it out again to tell whether
    the transaction is still as completing left it."""
    remaining = residual
    rewritten: list[dict] = []
    for allocation in allocations:
        allocated = allocation["amount"]
        if allocation["category_id"] in leaves and abs(remaining) >= _CENT:
            taken = remaining if abs(remaining) <= abs(allocated) else allocated
            allocated = round(allocated - taken, 2)
            remaining = round(remaining - taken, 2)
        if abs(allocated) >= _CENT:
            rewritten.append({**allocation, "amount": allocated})
    if abs(remaining) >= _CENT:
        return None

    for allocation in rewritten:
        if allocation["category_id"] == destination:
            allocation["amount"] = round(allocation["amount"] + residual, 2)
            break
    else:
        rewritten.append({"category_id": destination, "amount": residual, "label": None})

    # The allocations must total the transaction exactly. Any cent of rounding drift is absorbed by the
    # destination, which is the allocation this operation created rather than one the user entered.
    drift = round(amount - sum(allocation["amount"] for allocation in rewritten), 2)
    if abs(drift) >= _CENT:
        for allocation in rewritten:
            if allocation["category_id"] == destination:
                allocation["amount"] = round(allocation["amount"] + drift, 2)
                break
    return rewritten


def complete(
    conn: sqlite3.Connection,
    link_id: str,
    *,
    category_id: Optional[str] = None,
    target_txn_id: Optional[str] = None,
) -> dict:
    """Finish a reimbursement: move whatever is left over into a real category, and close it.

    **A reimbursement with nothing left over completes with no move at all**, and that case is the
    reason this is "complete" rather than "settle". Repaid in full is the outcome the whole feature is
    aiming at; treating it as an error — which it was — left the commonest happy ending unreachable and
    the record stranded on the open list forever.

    Where there *is* a residual, moving it is the moment the books become true, and it is deliberately a
    user action: a repayment that fell short and one that never came look identical by amount.

    **The residual is drawn against this link's own claim, never against the whole row.** A charge whose
    other portion belongs to a different reimbursement must not have that portion consumed here, so the
    limit is the claim and the claim is reduced along with the allocation — which keeps the row's claims
    and its receivable in step. One consequence worth knowing: *which* receivable allocation shrinks is
    taken in order, so on a row holding two portions the labels are not evidence of whose money moved.
    Nothing reported anywhere depends on it — the row's receivable, each link's residual and every
    category total are the same either way — and the alternative is a durable part identity that
    `save_split` cannot provide.
    """
    reimbursement = _require_open(_load(conn, link_id), "complete")
    link = get_link(conn, link_id)
    prior_claims = _read_claims(link.get("metadata"))
    residual = reimbursement["residual"]

    if abs(residual) < _CENT:
        # Repaid in full: the two sides already cancel inside the excluded group, so there is nothing
        # to move and nothing to ask. The record of having finished is the whole of what changes.
        set_metadata(
            conn,
            link_id,
            _metadata(
                prior_claims,
                {
                    "txn_id": None,
                    "residual": 0.0,
                    "category_id": None,
                    "completed_at": _now(),
                    "prior": None,
                    "prior_claims": prior_claims,
                },
                _read_remind_on(link.get("metadata")),
            ),
        )
        return _load(conn, link_id)

    destination = _destination_category(conn, category_id)
    target = _settlement_target(reimbursement, residual, target_txn_id)

    if abs(target["claim"]) - abs(residual) < -_CENT:
        raise ReimbursementError(
            "This reimbursement's portion of that transaction is smaller than the residual. Settle the "
            "rest against another transaction in this reimbursement."
        )

    prior_state = _capture_state(conn, target["txn_id"])
    amount, allocations = _current_allocations(conn, target["txn_id"])
    leaves = set(reimbursable_leaf_ids(conn))

    rewritten = _settled_allocations(amount, allocations, residual, destination, leaves)
    if rewritten is None:
        raise ReimbursementError(
            "That transaction does not have enough left in the Reimbursable group to absorb the whole "
            "residual. Settle the rest against another transaction in this reimbursement."
        )

    _write_allocations(conn, target["txn_id"], rewritten)
    owe_recurring_rescan(conn, [target["txn_id"]])

    settled_claims = dict(prior_claims)
    reduced = round(settled_claims[target["txn_id"]]["amount"] - residual, 2)
    if abs(reduced) < _CENT:
        # The portion is fully accounted for, so the claim is spent and the membership stays: the record
        # goes on listing the transaction from `prior_claims` (`_shown_claims`).
        settled_claims[target["txn_id"]] = {**settled_claims[target["txn_id"]], "amount": 0.0}
    else:
        settled_claims[target["txn_id"]] = {**settled_claims[target["txn_id"]], "amount": reduced}

    set_metadata(
        conn,
        link_id,
        _metadata(
            settled_claims,
            {
                "txn_id": target["txn_id"],
                "residual": residual,
                "category_id": destination,
                "completed_at": _now(),
                "prior": prior_state,
                "prior_claims": prior_claims,
            },
            _read_remind_on(link.get("metadata")),
        ),
    )
    return _load(conn, link_id)


def _as_completed(
    completion: dict, amount: float, current: Sequence[dict], leaves: set[str]
) -> bool:
    """Whether the settled transaction still has the amount, categories and split that completing gave it."""
    prior = completion["prior"]
    before = prior["parts"] or [{"category_id": prior["category_id"], "amount": amount, "label": None}]
    if abs(round(sum(part["amount"] for part in before), 2) - amount) >= _CENT:
        return False
    expected = _settled_allocations(amount, before, completion["residual"], completion["category_id"], leaves)
    if expected is None:
        return False
    if len(expected) == 1:
        expected = [{**expected[0], "label": None}]
    return [(p["category_id"], round(p["amount"], 2), p["label"]) for p in expected] == [
        (p["category_id"], round(p["amount"], 2), p["label"]) for p in current
    ]


def _restorable_state(
    conn: sqlite3.Connection, prior: dict, amount: float, claimed: float
) -> Optional[dict]:
    """The saved copy in a form that can be stored now, or None where a category it needs is gone or it would no
    longer hold `claimed` in the Reimbursable group."""
    parts = prior["parts"]
    if parts:
        try:
            validate_parts(conn, amount, parts)
        except SplitValidationError:
            return None
        held = receivable_of_allocations(conn, parts)
        # The category from before the split only matters if the split is later removed, so one deleted since
        # leaves the row uncategorized then and does not stop this.
        usable = conn.execute(
            "SELECT 1 FROM category WHERE id = ? AND is_active = 1", (prior["category_id"],)
        ).fetchone()
        prior = prior if usable else {**prior, "category_id": None}
    else:
        held = receivable_of_category(conn, prior["category_id"], amount)
    fits = abs(claimed) < _CENT or (_same_direction(held, claimed) and abs(claimed) - abs(held) < _CENT)
    return prior if fits else None


def reopen(conn: sqlite3.Connection, link_id: str) -> dict:
    """Reopen a completed reimbursement, putting back what completing it moved.

    - **The transaction is as completing left it**: the saved copy is restored.
    - **It was changed since, and holds the money again**: only the claim comes back. The transaction keeps the
      change.
    - **Otherwise it is refused**, saying how much to put back, because restoring would discard the change.
    """
    reimbursement = _load(conn, link_id)
    completion = reimbursement.get("completion")
    if not completion:
        raise ReimbursementError("This reimbursement is not complete.")
    link = get_link(conn, link_id)
    # A transaction deleted for good since is no longer a member, and there is nothing left to claim.
    members = {member["txn_id"] for member in link["members"]}
    claims = {
        txn_id: claim
        for txn_id, claim in _read_claims({"claims": completion.get("prior_claims") or {}}).items()
        if txn_id in members
    }

    restore = None
    txn_id = completion.get("txn_id")
    if txn_id in claims:
        amount, current = _current_allocations(conn, txn_id)
        wanted = claims[txn_id]["amount"]
        others = round(sum(
            claim["amount"] for claim in _claims_by_txn(conn, [txn_id]).get(txn_id, []) if claim["link_id"] != link_id
        ), 2)
        unchanged = _as_completed(completion, amount, current, set(reimbursable_leaf_ids(conn)))
        if unchanged:
            restore = _restorable_state(conn, completion["prior"], amount, round(wanted + others, 2))
        if restore is None:
            claims[txn_id] = {
                **claims[txn_id],
                "amount": _claim_in_place(conn, reimbursement, txn_id, amount, wanted, others, unchanged),
            }

    if restore is not None:
        _restore_state(conn, txn_id, restore)
        owe_recurring_rescan(conn, [txn_id])
    set_metadata(
        conn,
        link_id,
        _metadata(
            claims,
            None,
            # The reminder is not part of what completing moved, so reopening leaves it alone. A record
            # reopened past its date is due again immediately, which is the honest reading: it is
            # outstanding once more.
            _read_remind_on(link.get("metadata")),
        ),
    )
    return _load(conn, link_id)


def _claim_in_place(
    conn: sqlite3.Connection,
    reimbursement: dict,
    txn_id: str,
    amount: float,
    wanted: float,
    others: float,
    unchanged: bool,
) -> float:
    """The claim to reopen with on a transaction that cannot be restored, from the Reimbursable money it holds now.
    Refused where it holds too little. A transaction now smaller than the claim can only be claimed whole."""
    payee = next((m["payee"] for m in reimbursement["members"] if m["txn_id"] == txn_id), "") or "A transaction"
    reason = (
        f"{payee} cannot be put back as it was, because a category it used has been deleted or moved."
        if unchanged
        else f"{payee} was changed after this reimbursement was completed."
    )
    room = round(amount - others, 2)
    if abs(room) < _CENT or not _same_direction(room, wanted):
        raise ReimbursementError(f"{reason} It no longer has an amount this reimbursement can claim.")
    claim = wanted if abs(wanted) <= abs(room) else room
    available = round(receivable_amounts(conn, [txn_id])[txn_id] - others, 2)
    missing = round((claim - available) * (1 if claim > 0 else -1), 2)
    if missing >= _CENT:
        raise ReimbursementError(f"{reason} Put {missing:.2f} back in the Reimbursable group, then reopen.")
    return claim


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def outstanding(conn: sqlite3.Connection) -> dict:
    """Everything currently sitting in the receivable group, as the report needs it.

    Two piles, and the split between them is what "pairing is optional and late" means in practice:
    **tracked** reimbursements are the ones the user has grouped, which is what completing requires, and
    **loose** money is receivable nobody has claimed yet. A loose row is not a defect — it is the normal
    state of a reimbursable between the purchase and the repayment.

    **Only open reimbursements are listed.** A completed one has no work left on it and is deliberately
    not offered as a second list to read; it is reached from a transaction it lists. The headline
    total is unaffected either way, because a completed reimbursement's claims sum to zero.

    Loose is measured per *portion*, not per row, so a $750 charge with one $250 portion already claimed
    still appears with the $500 that is not. The total is the two piles added together and therefore
    equals the receivable group's own balance, which is the property that lets the headline figure be
    trusted without anything being linked.
    """
    # Carried on the report so every surface derives "is this overdue?" from one number rather than
    # fetching the setting separately and drifting from the Tasks signal that counts the same rows.
    days = default_reminder_days(conn)
    leaves = reimbursable_leaf_ids(conn)
    if not leaves:
        return {"total": 0.0, "reimbursements": [], "loose": [], "reminder_days": days}

    leaf_places = ",".join("?" for _ in leaves)
    # The two kinds of holder are looked up apart: as one OR over `txn` no index serves it, and the Tasks
    # poll that runs this would read the whole ledger.
    holder_ids = [
        row["txn_id"]
        for row in conn.execute(
            f"""
            SELECT t.id AS txn_id
            FROM   txn t
            WHERE  t.trashed_at IS NULL
              AND  t.id IN (SELECT s.txn_id FROM txn_split s WHERE s.category_id IN ({leaf_places})
                            UNION
                            SELECT r.id FROM txn r WHERE r.is_split = 0 AND r.category_id IN ({leaf_places}))
            ORDER  BY t.rowid
            """,
            [*leaves, *leaves],
        )
    ]
    if not holder_ids:
        return {"total": 0.0, "reimbursements": [], "loose": [], "reminder_days": days}

    link_ids: list[str] = []
    for claims in _claims_by_txn(conn, holder_ids).values():
        for claim in claims:
            if claim["link_id"] not in link_ids:
                link_ids.append(claim["link_id"])
    loaded = _load_many(conn, link_ids)
    reimbursements = [loaded[link_id] for link_id in link_ids if link_id in loaded]
    reimbursements = [item for item in reimbursements if not item["completed"]]
    reimbursements.sort(key=lambda item: item.get("created_at") or "")

    unclaimed = unclaimed_amounts(conn, holder_ids)
    loose = _loose_rows(conn, [txn_id for txn_id in holder_ids if abs(unclaimed[txn_id]) >= _CENT], unclaimed)

    total = round(
        sum(item["residual"] for item in reimbursements) + sum(row["unclaimed"] for row in loose), 2
    )
    return {
        "total": total,
        "reimbursements": reimbursements,
        "loose": loose,
        "reminder_days": days,
    }


def _filter_members(record: dict) -> list[dict]:
    """The members a filter is tested against: the expense side, whose debt it is, or the repayments of a
    record that has no expense yet. Testing every member would let "not Jeff" keep Jeff's debt whenever
    the repayment landed in a shared account."""
    members = [member for member in record.get("members", []) if not member.get("trashed")]
    expenses = [member for member in members if member.get("claim", 0) > 0]
    return expenses or members


def entry_txn_ids(report: dict) -> list[str]:
    """Every transaction a filter has to be tested against to mark the report's entries."""
    ids = [member["txn_id"] for record in report["reimbursements"] for member in _filter_members(record)]
    return ids + [row["txn_id"] for row in report["loose"]]


def mark_filter_matches(report: dict, matched: set[str]) -> None:
    """Mark each entry with whether it matches the FilterBar, given the transactions that do.

    A record matches when one of its `_filter_members` does; a loose row when it does itself.
    """
    report["filtered"] = True
    for record in report["reimbursements"]:
        record["matches_filter"] = any(member["txn_id"] in matched for member in _filter_members(record))
    for row in report["loose"]:
        row["matches_filter"] = row["txn_id"] in matched


# ---------------------------------------------------------------------------
# Reminders that have come due
# ---------------------------------------------------------------------------

# The bucket a receivable on an account nobody owns falls into. `unassigned` rather than a null owner id
# because that is the token the transaction list's owner facet already understands, which is what lets a
# task deep-link to exactly the rows it counted.
UNASSIGNED_OWNER = "unassigned"


def _due_date_for_record(record: dict, days: int) -> Optional[str]:
    """When this record starts nagging, or None where it never does.

    A record's own date wins over the default, and an empty one means the user switched it off. Only
    money still *owed* is ever due: a surplus is a gain waiting to be booked rather than something to
    chase, and a record with nothing owed at all is a credit sitting on its own.
    """
    if record.get("completed") or record.get("residual", 0) < _CENT:
        return None
    own = record.get("remind_on")
    if own == "":
        return None
    if own:
        return own
    return _default_due_date(record.get("expense_date"), days)


def _record_owners(record: dict) -> list[tuple[Optional[str], Optional[str]]]:
    """Whose reminder this is: the owners of its **expense** members.

    The question a reminder asks is "has this come back yet?", so the person it concerns is the one the
    money left — the repayment side does not get a vote on who is owed. A record whose expenses sit on
    two people's accounts is genuinely both their business and appears under each; that is rare, and
    surfacing it twice is the failure worth having over hiding it from the person who is owed.
    """
    seen: list[tuple[Optional[str], Optional[str]]] = []
    for member in record.get("members", []):
        if member.get("trashed") or member.get("claim", 0) <= 0:
            continue
        key = (member.get("owner_id"), member.get("owner_name"))
        if key not in seen:
            seen.append(key)
    return seen or [(None, None)]


def owner_grouping_applies(conn: sqlite3.Connection) -> bool:
    """Whether this household has enough people for per-owner reminders to mean anything.

    The test is **more than one personal owner**, not "any owner exists". `ensure_shared_owner` mints a
    built-in *Shared* row the first time the Owners page is opened, so the looser test would split a
    single-person install into owner groups that all say the same thing. This is the same threshold
    `routers/owners.py` uses when it decides Shared has stopped being meaningful.
    """
    from backend.db.database import SHARED_OWNER_NAME

    personal = conn.execute(
        "SELECT COUNT(*) AS n FROM owner WHERE LOWER(name) <> LOWER(?)", (SHARED_OWNER_NAME,)
    ).fetchone()["n"]
    return personal > 1


def due_reminders(conn: sqlite3.Connection, *, today: Optional[str] = None) -> dict:
    """Receivables that have gone quiet for longer than they should have, grouped by whose they are.

    **Why this exists at all**: until a receivable is settled, spending is under-reported — the exact
    disease the flag-and-exclude model was rejected for. The only difference is that here the amount is
    visible, and a reminder is what makes someone go and look at it.

    Both piles are counted. A *record* is due against its own reminder date or the household default; a
    *loose* row has nowhere to store a date of its own, so it only ever answers to the default, and
    changing that is what "Track this" is for. Only money still owed is ever due — see
    `_due_date_for_record`.

    Grouping is by the owner of the transaction, its account group's, which is the axis every owner filter
    reads, so a task can deep-link to precisely the rows it counted.
    """
    now = today or _today()
    days = default_reminder_days(conn)
    report = outstanding(conn)

    # Keyed by owner so a record touching two of them lands in both; the value carries what the task
    # needs to describe itself and nothing more.
    groups: dict[str, dict] = {}

    def add(owner_id, owner_name, amount, due_on):
        key = owner_id or UNASSIGNED_OWNER
        group = groups.setdefault(key, {
            "owner_id": key,
            "owner_name": owner_name or "Unassigned",
            "count": 0,
            "amount": 0.0,
            "oldest_due": due_on,
        })
        group["count"] += 1
        group["amount"] = round(group["amount"] + abs(amount), 2)
        if due_on < (group["oldest_due"] or due_on):
            group["oldest_due"] = due_on

    for record in report["reimbursements"]:
        due_on = _due_date_for_record(record, days)
        if not due_on or due_on > now:
            continue
        for owner_id, owner_name in _record_owners(record):
            add(owner_id, owner_name, record["residual"], due_on)

    for row in report["loose"]:
        unclaimed = row.get("unclaimed", 0.0)
        if unclaimed < _CENT:
            continue
        due_on = _default_due_date(row.get("date"), days)
        if not due_on or due_on > now:
            continue
        add(row.get("owner_id"), row.get("owner_name"), unclaimed, due_on)

    ordered = sorted(groups.values(), key=lambda g: (-g["count"], g["owner_name"]))
    return {
        "grouped": owner_grouping_applies(conn),
        "total": sum(group["count"] for group in ordered),
        "groups": ordered,
    }


def _loose_rows(
    conn: sqlite3.Connection, txn_ids: Sequence[str], unclaimed: dict[str, float]
) -> list[dict]:
    """Receivable money no reimbursement has claimed, newest first, with the portions it is made of.

    The portions ride along because a row is often several: one charge split between two friends offers
    two of them to claim, and a picker that showed only the combined figure would be describing the
    model rather than the money — which is exactly the reading this feature had to be corrected out of.
    """
    if not txn_ids:
        return []
    places = ",".join("?" for _ in txn_ids)
    rows = conn.execute(
        f"""
        SELECT t.id AS txn_id, t.date, t.amount, o.id AS owner_id,
               COALESCE(NULLIF(t.display_name, ''), NULLIF(t.merchant_name, ''), NULLIF(t.raw_name, ''), '') AS payee,
               COALESCE(a.display_name, a.name, '') AS account_name,
               o.name AS owner_name, o.color AS owner_color
        FROM   txn t
        LEFT   JOIN account a ON a.id = t.account_id
        LEFT   JOIN owner   o ON o.id = {group_owner_sql("t.account_id")}
        WHERE  t.id IN ({places})
        ORDER  BY t.date DESC, t.id
        """,
        list(txn_ids),
    ).fetchall()
    receivable = receivable_amounts(conn, [row["txn_id"] for row in rows])
    parts = receivable_parts_map(conn, [row["txn_id"] for row in rows])
    return [
        {
            "txn_id": row["txn_id"],
            "date": row["date"],
            "amount": row["amount"],
            "payee": row["payee"],
            "account_name": row["account_name"],
            "owner_id": row["owner_id"],
            "owner_name": row["owner_name"],
            "owner_color": row["owner_color"],
            "receivable": receivable.get(row["txn_id"], 0.0),
            "unclaimed": unclaimed.get(row["txn_id"], 0.0),
            "parts": parts[row["txn_id"]],
            "role": _role_for(unclaimed.get(row["txn_id"], 0.0)),
        }
        for row in rows
    ]


def reimbursement_map_for(conn: sqlite3.Connection, txn_ids) -> dict[str, list[dict]]:
    """Per transaction, the reimbursements it has a portion in, as a ledger row needs them.

    A **list**, because a split row may serve several — the marker has to be able to say "2
    reimbursements" rather than picking one and hiding the other. Resolved for the whole page in a
    handful of indexed queries rather than one per row, the same call `split_parts`, `documents` and
    `purchases` already make.
    """
    ids = _unique(txn_ids)
    if not ids:
        return {}
    link_ids = [row["id"] for row in conn.execute(
        f"""SELECT DISTINCT l.id FROM txn_link l JOIN txn_link_member m ON m.link_id = l.id
            WHERE  l.kind = ? AND m.txn_id IN ({",".join("?" for _ in ids)})
            ORDER  BY l.created_at, l.rowid""",
        [REIMBURSEMENT_LINK_KIND, *ids],
    )]
    summaries = _load_many(conn, link_ids)
    wanted = set(ids)
    mapped: dict[str, list[dict]] = {}
    for link_id in link_ids:
        summary = summaries[link_id]
        for member in summary["members"]:
            if member["txn_id"] in wanted:
                mapped.setdefault(member["txn_id"], []).append({
                    "id": summary["id"],
                    "counterparty": summary["counterparty"],
                    "owed": summary["owed"],
                    "repaid": summary["repaid"],
                    "residual": summary["residual"],
                    "completed": summary["completed"],
                    "claim": member["claim"],
                    "claim_label": member["claim_label"],
                })
    return mapped
