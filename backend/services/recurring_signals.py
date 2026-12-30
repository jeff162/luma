# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Anomaly and forecast signals over the recurring-series records.

The series subsystem (`recurring_detection.py`) answers "what recurs"; this module answers "and what
about it needs attention". Four signals: an **upcoming** charge (a forward view, deliberately not a
nag), a **missed** one, a **newly detected** series, and a **price change**.

A fifth once lived here — the charge that drifted outside an amount-gated rule's range. It reads as a
recurring finding because a drifted range costs the row its series, but both actions it offers edit a
*rule* and it never needed a series to exist at all, so it belongs to the rule set and is derived in
`rule_range_drift.py` for the Rules page. Only the dismissal store is still shared with it.

**Signals are derived on read, never stored.** The obvious home would have been the import/sync scan
(the scoped `scan_and_store`), which knows exactly which payees changed — but stored findings would be
wrong twice over here. Auto-detected series are deleted and re-minted with fresh ids on every scan,
so anything keyed to a series id would be orphaned within a day; and a finding written at import time
goes stale the moment the user recategorizes, trashes, or re-scopes a row. Deriving from the ledger
each time is self-healing and idempotent, and costs one pass over the (small) set of rows that are
series members.

Two consequences shape everything below:

- **The stored `amount_min`/`amount_max` band cannot detect a price change.** `_write_series_stats`
  rewrites it from exactly the rows the series owns, so a hiked charge is inside the band by the time
  anything could look. Price change is therefore computed against the occurrences *preceding* the
  latest one, which only a read-time derivation has access to.
- **"Missed" is judged against how current the data is, not against the calendar.** A ledger that
  has not been imported into for three weeks has no opinion about whether a charge arrived; comparing
  `next_due_date` to today would turn every active series into a false alarm. The reference "now" is
  the newest live transaction on the series' account (or in the ledger, for an account-agnostic
  series), which is also how the detector picks its own reference date.
- **A charge due after the series' account closed is neither upcoming nor missed**, since it cannot
  arrive there (`services/closed_accounts.py`).

The only persisted state is the user's dismissal of a signal, keyed by a fingerprint that is stable
across scans (the series' derived identity plus the date it concerns) rather than by a series id. The
store itself is `signal_dismissals.py`; a dismissal whose subject later disappears simply never matches
again.
"""

from __future__ import annotations

import sqlite3
import statistics
from datetime import date, timedelta

from backend.services import signal_dismissals
from backend.services.account_groups import replace_account_token
from backend.services.closed_accounts import closed_on_by_root
from backend.services.recurring_detection import SERIES_SCOPE_ACCOUNT_SQL, _amount_identity_key

# How far ahead the forward view looks. Upcoming is a budgeting aid rather than an anomaly, so it is
# surfaced as its own view and never as a task — a badge that counts ordinary life stops meaning
# anything.
UPCOMING_HORIZON_DAYS = 30

# How late a charge may be before it counts as missed. Proportional to the cadence (a weekly charge is
# late in days, an annual one in weeks) with a floor that keeps a weekly series from alarming over a
# weekend, and a ceiling so an annual series still reports inside the same season.
_MISSED_TOLERANCE_FRACTION = 0.25
_MISSED_TOLERANCE_FLOOR_DAYS = 3
_MISSED_TOLERANCE_CEILING_DAYS = 45

# Whole periods missed before a series is *presumed* ended. This only changes what the signal says and
# which action it offers — `status` is never written without the user, because silently freezing a
# confirmed series' next_due is invisible until it is wrong.
_PRESUMED_ENDED_PERIODS = 2

# A series whose past amounts are this tight (coefficient of variation) is treated as fixed-price, and
# judged by a step away from its trailing median. Anything looser is a variable bill, judged only when
# a charge lands outside its recent range and the amounts the user has accepted — a water bill that swings
# with the season must not report a price change every summer. Mirrors the detector's `_FALLBACK_AMOUNT_CV_MAX`.
_FIXED_AMOUNT_CV_MAX = 0.15
_FIXED_STEP_FRACTION = 0.15
_VARIABLE_STEP_FRACTION = 0.25
# Below this, a step is rounding rather than a price change, whatever the percentage says.
_STEP_MIN_ABSOLUTE = 1.00
# Occurrences before the latest that establish the baseline it is judged against.
_BASELINE_OCCURRENCES = 4
# Two consecutive charges at the same amount mean the step has settled — the change was real but it is
# no longer news, so it stops being reported rather than nagging until the median catches up.
_SETTLED_FRACTION = 0.02
# A series needs this many occurrences before its amounts say anything at all.
_MIN_OCCURRENCES_FOR_PRICE = 3

# How far from exactly a year back a charge may fall and still be the same bill a year earlier: half a
# cycle, so it is the nearest one, and never so far that it belongs to another season.
_YEAR_EARLIER_MAX_OFFSET_DAYS = 31

# How recently a series must have first been detected to count as new. Rests on `created_at` being
# carried across the auto-series re-mint (see `recurring_detection._insert_series`); without that it
# would mean "last rebuilt" and every daily catch-up would re-announce the whole list.
_NEW_SERIES_MAX_AGE_DAYS = 30

SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"

# Kinds that are anomalies (they reach the Tasks page). `upcoming` is deliberately absent.
ANOMALY_KINDS = ("missed", "price_change", "new_series")


def _parse_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _identity_key(series) -> str:
    """The stable identity of a series across scans: the tuple the detector itself dedupes candidates
    by. A series id cannot be used — auto series are re-minted on every scan — so any dismissal that
    must outlive a rebuild is fingerprinted with this instead. The price point is part of it only for a
    series that has one, or one payee's two subscriptions would share a key and one dismissal would
    silence both."""
    account_id = series["scope_account_id"] if "scope_account_id" in series.keys() else series["account_id"]
    parts = [str(series["payee_key"] or ""), str(series["category_id"] or ""), str(account_id or "")]
    amount_key = _amount_identity_key(series)
    if amount_key is not None:
        parts.append(f"{amount_key:.2f}")
    return "|".join(parts)


# The signal kinds whose key carries a series fingerprint, and through it the account ids a series is keyed by.
_FINGERPRINT_PREFIXES = ("upcoming:", "missed:", "new_series:")


def move_account_in_dismissals(conn: sqlite3.Connection, old_id: str, new_id: str) -> None:
    """Re-key the fingerprinted dismissals naming `old_id` to `new_id`, for a group whose root changed
    (`services/group_root_change.py`). A series' fingerprint names its account scope, which resolves to the
    group's root, so without this a signal already dismissed would be asked about again."""
    prefixes = " OR ".join("substr(signal_key, 1, ?) = ?" for _ in _FINGERPRINT_PREFIXES)
    params = [v for prefix in _FINGERPRINT_PREFIXES for v in (len(prefix), prefix)]
    rows = conn.execute(
        f"SELECT signal_key FROM recurring_signal_dismissal WHERE ({prefixes}) AND instr(signal_key, ?) > 0",
        (*params, old_id)).fetchall()
    for row in rows:
        moved = replace_account_token(row["signal_key"], old_id, new_id)
        if moved != row["signal_key"]:
            conn.execute("UPDATE OR REPLACE recurring_signal_dismissal SET signal_key = ? WHERE signal_key = ?",
                         (moved, row["signal_key"]))


def _missed_tolerance_days(period_days: float) -> int:
    raw = _MISSED_TOLERANCE_FRACTION * float(period_days or 0)
    return int(round(max(_MISSED_TOLERANCE_FLOOR_DAYS, min(raw, _MISSED_TOLERANCE_CEILING_DAYS))))


def _load_series(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every non-suppressed series, with the display fields the signal payloads carry. Suppressed series
    own no rows and mean "this is not recurring", so nothing about them can be a signal."""
    return conn.execute(
        f"""
        SELECT s.*, {SERIES_SCOPE_ACCOUNT_SQL}, c.name AS category_name, a.display_name AS account_name
        FROM   recurring_series s
        LEFT   JOIN category c ON c.id = s.category_id
        LEFT   JOIN account  a ON a.id = s.account_id
        WHERE  s.status != 'suppressed'
        """
    ).fetchall()


def _load_members(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """Each series' own occurrences, oldest first. Scoped by the membership link rather than re-derived,
    so a signal describes exactly the rows the series' card and drill-down show. A transfer owns both legs
    of each movement and is read by the paying one: with both, every movement would look like a repeat of
    itself at the same price, and a change in it would never be reported."""
    members: dict[str, list[dict]] = {}
    for row in conn.execute(
        """
        SELECT t.recurring_series_id AS series_id, t.id, t.date, t.amount
        FROM   txn t
        JOIN   recurring_series s ON s.id = t.recurring_series_id
        WHERE  t.recurring_series_id IS NOT NULL
          AND  t.trashed_at IS NULL
          AND  t.is_pending = 0
          AND  (s.counterpart_account_id IS NULL OR t.amount > 0)
        ORDER  BY t.recurring_series_id, t.date
        """
    ).fetchall():
        d = _parse_date(row["date"])
        if d is None:
            continue
        members.setdefault(row["series_id"], []).append(
            {"id": row["id"], "date": d, "amount": float(row["amount"] or 0.0)}
        )
    return members


def _load_freshness(conn: sqlite3.Connection) -> tuple[dict[str, date], date | None]:
    """How current the data is, per effective account and overall — the reference "now" for lateness.
    Accounts are folded to their group root so a merged child's rows still date its parent.

    Asked per account so that `idx_txn_account_date` answers each from that account's newest rows; a
    grouped MAX over the joined rows reads the whole ledger, on every Tasks check."""
    per_account: dict[str, date] = {}
    newest: date | None = None
    for row in conn.execute(
        """
        SELECT acct, MAX(newest) AS newest
        FROM   (SELECT COALESCE(a.parent_account_id, a.id) AS acct,
                       (SELECT MAX(t.date) FROM txn t
                        WHERE  t.account_id = a.id AND t.trashed_at IS NULL AND t.is_pending = 0) AS newest
                FROM   account a)
        WHERE  newest IS NOT NULL
        GROUP  BY acct
        """
    ).fetchall():
        d = _parse_date(row["newest"])
        if d is None:
            continue
        per_account[row["acct"]] = d
        if newest is None or d > newest:
            newest = d
    return per_account, newest


def _reference_now(series, per_account: dict[str, date], ledger_newest: date | None) -> date | None:
    """The date a series' lateness is measured from. An account-scoped series is judged by its own
    account's newest row — an account that stopped syncing has no opinion about a missing charge — and
    an account-agnostic one by the ledger as a whole. Never later than today: imported future-dated rows
    must not make a series look overdue."""
    account_id = series["scope_account_id"]
    ref = per_account.get(account_id) if account_id else ledger_newest
    if ref is None:
        return None
    today = date.today()
    return ref if ref < today else today


def _load_accepted_amounts(conn: sqlite3.Connection) -> dict[str, list[float]]:
    """Per series, the amounts of charges whose price-change warning the user has already dismissed.

    A dismissal is "seen it, that is fine", and for a **variable** series that is a statement about the
    amount, not just about that one charge: a gas bill that reaches $900 every January should say so
    once, not every January. Folding the dismissed amounts into the range a later charge is compared
    against makes the series' envelope converge on the truth — the seasonal shape is *learned* from what
    the user accepts rather than modelled from dates, which needs no calendar reasoning and no new state
    beyond the dismissals already stored.

    Deliberately not applied to a **fixed** series: there, a dismissal means "yes, the price went up",
    and the next charge at the new price is already silent under the settled rule. Widening a fixed
    series' band would mask the *next* hike, which is the one thing that signal exists to catch.

    The join reconstructs the fingerprint rather than storing the amount, so restoring a dismissal
    narrows the band again with no extra bookkeeping, and a charge that leaves the series takes its
    acceptance with it. Grouped by the transaction's *current* series, so the auto-series rebuild — which
    hands out new ids every scan — cannot strand these either.
    """
    accepted: dict[str, list[float]] = {}
    for row in conn.execute(
        """
        SELECT t.recurring_series_id AS series_id, t.amount
        FROM   recurring_signal_dismissal d
        JOIN   txn t ON t.id = substr(d.signal_key, length('price_change:') + 1)
        WHERE  d.kind = 'price_change'
          AND  d.one_off = 0
          AND  t.recurring_series_id IS NOT NULL
          AND  t.trashed_at IS NULL
          AND  t.is_pending = 0
        """
    ).fetchall():
        accepted.setdefault(row["series_id"], []).append(abs(float(row["amount"] or 0.0)))
    return accepted


def _load_one_off_charges(conn: sqlite3.Connection) -> set[str]:
    """The charges whose price-change warning was dismissed **as a one-off**: "fine this time, but the
    usual amount is still the usual amount" — a hike the merchant agreed to reverse, a promotional month.

    An ordinary dismissal on a fixed series accepts the new price, and the settled rule then keeps a
    repeat of it quiet. A one-off says the opposite, so these charges are left out of the history every
    later charge is judged against: the next charge is compared with what came *before* the exception,
    and a repeat of the excepted amount is reported as the step it is. For the same reason a one-off
    never teaches a variable series' range (`_load_accepted_amounts` skips it).

    Like the accepted amounts, derived by joining the dismissal back to its transaction rather than
    stored, so restoring the dismissal — or re-dismissing it the ordinary way — undoes it.
    """
    return {
        row["id"]
        for row in conn.execute(
            """
            SELECT t.id
            FROM   recurring_signal_dismissal d
            JOIN   txn t ON t.id = substr(d.signal_key, length('price_change:') + 1)
            WHERE  d.kind = 'price_change' AND d.one_off = 1
            """
        ).fetchall()
    }


def _series_payload(series) -> dict:
    """The series identification every signal carries, so a card can be rendered without a second
    lookup and a signal survives being read out of context."""
    return {
        "series_id": series["id"],
        "series_name": series["display_name"],
        "category_name": series["category_name"],
        "account_name": series["account_name"],
        "cadence": series["cadence"],
        "confirmed": bool(series["confirmed"]),
        "source": series["source"],
        "rule_id": series["rule_id"] if "rule_id" in series.keys() else None,
    }


def _is_user_owned(series) -> bool:
    """Whether the user has taken the series on — confirmed it, created it by hand, or declared it
    through a rule.

    **Everything except `new_series` is gated on this**, because the other three signals all speak about
    an obligation as though it were established: `missed` says a charge the user is owed did not arrive,
    `price_change` says one they pay went up, `upcoming` budgets for the next. About an unaccepted
    suggestion none of those is a statement the app is in a position to make — the series is a
    hypothesis, and reporting that a hypothesis nobody endorsed failed to come true is noise. It also
    produced a self-contradiction on screen: one auto candidate appeared in Suggested *and* raised a
    warning that its own predicted charge was missing, so the app proposed something and complained
    about it in the same breath.

    `new_series` is the deliberate opposite — it exists precisely to surface a suggestion — and it
    carries the inverse gate of its own.
    """
    return bool(series["confirmed"]) or series["source"] in ("manual", "rule")


def _due_after_close(series, due: date, closed_on: dict[str, str]) -> bool:
    """Whether a charge falls due after the series' account closed, when it cannot arrive there. An
    account-agnostic series is never closed."""
    account_close = closed_on.get(series["scope_account_id"]) if series["scope_account_id"] else None
    return bool(account_close) and due.isoformat() > account_close


def _upcoming(series, today: date, horizon_days: int, closed_on: dict[str, str]) -> dict | None:
    if not _is_user_owned(series) or series["status"] != "active" or not series["occurrence_count"]:
        return None
    due = _parse_date(series["next_due_date"])
    if due is None or due < today or due > today + timedelta(days=horizon_days) \
            or _due_after_close(series, due, closed_on):
        return None
    return {
        "kind": "upcoming",
        "key": f"upcoming:{_identity_key(series)}:{due.isoformat()}",
        "severity": SEVERITY_INFO,
        "due_date": due.isoformat(),
        "days_until": (due - today).days,
        "expected_amount": series["expected_amount"],
        **_series_payload(series),
    }


def _missed(series, ref_now: date | None, closed_on: dict[str, str]) -> dict | None:
    """An expected occurrence that never arrived. Measured from the data's own newest date (see the
    module docstring), and reported with how many whole periods have now gone by — two of them is what
    `presumed_ended` means, which is a statement the card makes and an action it offers, not a status
    the scan writes."""
    if not _is_user_owned(series) or series["status"] != "active" \
            or not series["occurrence_count"] or ref_now is None:
        return None
    due = _parse_date(series["next_due_date"])
    period = float(series["period_days"] or 0)
    if due is None or period <= 0 or _due_after_close(series, due, closed_on):
        return None
    tolerance = _missed_tolerance_days(period)
    late_days = (ref_now - due).days
    if late_days <= tolerance:
        return None
    periods_missed = int(late_days // period) + 1
    return {
        "kind": "missed",
        "key": f"missed:{_identity_key(series)}:{due.isoformat()}",
        "severity": SEVERITY_WARNING,
        "expected_date": due.isoformat(),
        "days_late": late_days,
        "periods_missed": periods_missed,
        "presumed_ended": periods_missed >= _PRESUMED_ENDED_PERIODS,
        "expected_amount": series["expected_amount"],
        **_series_payload(series),
    }


def _new_series(series, today: date) -> dict | None:
    """A series the detector has only just started proposing — the forgotten free trial that began
    billing. Distinct from the /recurring page's full Suggested list, which never empties on its own:
    this is the subset that was not there the last time the user looked."""
    if series["source"] != "auto" or series["confirmed"] or series["status"] != "active":
        return None
    first_seen = _parse_date(series["created_at"])
    if first_seen is None or (today - first_seen).days > _NEW_SERIES_MAX_AGE_DAYS:
        return None
    return {
        "kind": "new_series",
        "key": f"new_series:{_identity_key(series)}",
        "severity": SEVERITY_INFO,
        "first_seen": first_seen.isoformat(),
        "occurrence_count": series["occurrence_count"],
        "confidence": series["confidence"],
        "expected_amount": series["expected_amount"],
        "next_due_date": series["next_due_date"],
        **_series_payload(series),
    }


def _year_earlier(series, latest: dict, prior: list[dict]) -> dict | None:
    """The charge from about the same date a year before `latest`. It is context for the reader and does not
    decide whether a change is reported: a price rise that happens to match last year's amount is still a
    rise."""
    target = latest["date"] - timedelta(days=365)
    reach = min(float(series["period_days"] or 0) / 2, _YEAR_EARLIER_MAX_OFFSET_DAYS)
    nearest = min(prior, key=lambda o: abs((o["date"] - target).days), default=None)
    if nearest is None or abs((nearest["date"] - target).days) > reach:
        return None
    return {"date": nearest["date"].isoformat(), "amount": round(nearest["amount"], 2)}


def _price_change(series, occurrences: list[dict], accepted: list[float] | None = None,
                  one_offs: set[str] | None = None) -> dict | None:
    """The latest charge judged against the ones before it — the comparison the stored band cannot make.

    Which threshold applies depends on how tight the series' own history is, and **the tightness test reads
    the whole prior history, not a trailing window**. A seasonal bill is the case that forces it: four
    consecutive winter gas bills look tight in isolation, so a trailing window would classify the series as
    fixed-price and then report the following summer as a collapse. The median a step is measured from and
    the range a variable charge is compared with both come from the recent charges.

    - **Fixed** (tight history): a modest step from the recent median.
    - **Variable**: only a charge beyond the recent range *widened by `accepted`* — the amounts whose
      warnings the user has already dismissed. Deliberately not the whole history: an outlier the user
      never triaged would otherwise teach the band all by itself, and the point is that the band records
      what someone has actually accepted.

    Either way a step the *previous* charge already made is not reported again: the hike was news once.
    Excluding the latest charge from the series can therefore report the previous step in its place.

    Charges in `one_offs` (see `_load_one_off_charges`) are not part of the history a later charge is
    judged against — neither the baseline, the tightness test, nor the "previous" of the settled rule.
    """
    if not _is_user_owned(series) or series["status"] != "active":
        return None
    latest = occurrences[-1] if occurrences else None
    prior = [o for o in occurrences[:-1] if o["id"] not in (one_offs or ())]
    if latest is None or len(prior) + 1 < _MIN_OCCURRENCES_FOR_PRICE:
        return None
    history = [abs(o["amount"]) for o in prior]
    baseline_amounts = history[-_BASELINE_OCCURRENCES:]
    baseline = statistics.median(baseline_amounts)
    current = abs(latest["amount"])
    if baseline <= 0:
        return None

    previous = abs(prior[-1]["amount"])
    if previous > 0 and abs(current - previous) / previous <= _SETTLED_FRACTION:
        return None  # the step, if any, settled at the previous occurrence

    mean_amt = statistics.mean(history) if history else 0.0
    tight = mean_amt > 0 and len(history) >= 2 and (
        statistics.pstdev(history) / mean_amt) <= _FIXED_AMOUNT_CV_MAX
    delta = current - baseline
    if abs(delta) < _STEP_MIN_ABSOLUTE:
        return None

    if tight:
        if abs(delta) / baseline < _FIXED_STEP_FRACTION:
            return None
    else:
        # The recent range, widened by everything the user has said is fine. A seasonal bill's envelope
        # is therefore *learned* rather than modelled from dates: the first winter reports its peaks, and
        # once those are dismissed the following winter is silent. What a trailing window alone cannot do
        # is remember across a full cycle — by the next January the last one has long left the window.
        seen = baseline_amounts + list(accepted or [])
        low, high = min(seen), max(seen)
        if low - current < _VARIABLE_STEP_FRACTION * baseline and current - high < _VARIABLE_STEP_FRACTION * baseline:
            return None

    return {
        "kind": "price_change",
        "key": f"price_change:{latest['id']}",
        "severity": SEVERITY_WARNING if delta > 0 else SEVERITY_INFO,
        "txn_id": latest["id"],
        "txn_date": latest["date"].isoformat(),
        "amount": round(latest["amount"], 2),
        "baseline_amount": round(baseline, 2),
        "delta": round(abs(delta), 2),
        "percent": round(abs(delta) / baseline * 100, 1),
        "direction": "increase" if delta > 0 else "decrease",
        "amount_kind": "fixed" if tight else "variable",
        "year_earlier": None if tight else _year_earlier(series, latest, prior),
        # The gate, so the finding can offer to move it. Carried only on this signal (rather than on
        # every one via `_series_payload`) because it is the only one that proposes a band edit.
        #
        # `amount_kind` above and `amount_mode` here are different questions and both are wanted: the
        # first is how tight this series' *history* is, which picks the threshold the step was judged
        # against; the second is whether amount gates *membership*, which is what decides whether the
        # charge can join at all. A series can be judged fixed-price and gate on nothing.
        "amount_mode": _row_get(series, "amount_mode", "variable"),
        **_gate_band_payload(series),
        **_series_payload(series),
    }


def _gate_band_payload(series) -> dict:
    """The band a gated series matches within, and whether it is the user's or the scan's. The pinned
    band wins where set, mirroring `recurring_detection._series_amount_gate` — a finding that proposed
    an edit to the derived band while a pin was in force would describe a bound nothing is reading."""
    pinned_lo = _row_get(series, "expected_min")
    pinned_hi = _row_get(series, "expected_max")
    pinned = pinned_lo is not None and pinned_hi is not None
    lo = pinned_lo if pinned else series["amount_min"]
    hi = pinned_hi if pinned else series["amount_max"]
    return {
        "band_min": round(lo, 2) if lo is not None else None,
        "band_max": round(hi, 2) if hi is not None else None,
        "band_pinned": pinned,
    }


def _row_get(row, key, default=None):
    """`sqlite3.Row` has no `.get`, and these payloads are built from several SELECTs."""
    try:
        value = row[key]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


def compute_signals(conn: sqlite3.Connection, *, horizon_days: int = UPCOMING_HORIZON_DAYS,
                    include_dismissed: bool = False) -> dict:
    """Every open signal, plus per-kind counts, in one pass over the series and their members.

    A dismissal is keyed by the signal's own fingerprint rather than by any row id, so it survives the
    auto-series rebuild, and one whose subject later disappears simply stops matching anything."""
    today = date.today()
    series_rows = _load_series(conn)
    members = _load_members(conn)
    per_account, ledger_newest = _load_freshness(conn)
    accepted = _load_accepted_amounts(conn)
    one_offs = _load_one_off_charges(conn)
    closed_on = closed_on_by_root(conn)

    signals: list[dict] = []
    for series in series_rows:
        occurrences = members.get(series["id"], [])
        for signal in (
            _upcoming(series, today, horizon_days, closed_on),
            _missed(series, _reference_now(series, per_account, ledger_newest), closed_on),
            _new_series(series, today),
            _price_change(series, occurrences, accepted.get(series["id"]), one_offs),
        ):
            if signal is not None:
                signals.append(signal)

    dismissed = set() if include_dismissed else signal_dismissals.dismissed_keys(conn)
    open_signals = [s for s in signals if s["key"] not in dismissed]
    dismissed_count = len(signals) - len(open_signals)

    # Warnings first, then by date ascending: oldest finding first in the review, soonest charge first
    # in the Upcoming list, which reads the same array.
    #
    # The last two settle ties, which are ordinary rather than exotic: two series whose newest charge fell
    # on the same day produce two warnings the date cannot separate, and `_load_series` is unordered, so
    # the order would otherwise be however SQLite scanned the table that run. A list worked through top to
    # bottom that shuffles between reads is a defect in itself, and a test that clicks its first row is
    # testing whichever finding it drew. Name first because it is the one a reader can follow; the key
    # last because it is unique by construction, so no pair can reach the scan order.
    def _sort_key(s):
        when = s.get("txn_date") or s.get("expected_date") or s.get("due_date") or s.get("first_seen") or ""
        return (0 if s["severity"] == SEVERITY_WARNING else 1, str(when),
                str(s.get("series_name") or ""), s["key"])
    open_signals.sort(key=_sort_key)

    return _signals_payload(open_signals, dismissed_count=dismissed_count, horizon_days=horizon_days)


def _signals_payload(open_signals: list[dict], *, dismissed_count: int, horizon_days: int) -> dict:
    counts: dict[str, int] = {}
    for s in open_signals:
        counts[s["kind"]] = counts.get(s["kind"], 0) + 1
    return {
        "signals": open_signals,
        "counts": counts,
        "anomaly_count": sum(counts.get(k, 0) for k in ANOMALY_KINDS),
        "dismissed_count": dismissed_count,
        "horizon_days": horizon_days,
    }


def narrow_signals(payload: dict, series_ids: set[str]) -> dict:
    """`compute_signals`' answer kept to the signals about these series, with the counts taken again over
    what is left, so a badge never counts a finding its list does not show. The dismissed count is left
    whole: it opens the review of every dismissal, which is not narrowed."""
    kept = [s for s in payload["signals"] if s.get("series_id") in series_ids]
    return _signals_payload(kept, dismissed_count=payload["dismissed_count"], horizon_days=payload["horizon_days"])


def dismissed_signals(conn: sqlite3.Connection, *, horizon_days: int = UPCOMING_HORIZON_DAYS) -> list[dict]:
    """The signals a dismissal is currently hiding — what the review surface offers to bring back. Only
    signals that still compute are listed: a dismissal whose subject is gone has nothing to restore."""
    dismissed = signal_dismissals.dismissed_keys(conn)
    if not dismissed:
        return []
    everything = compute_signals(conn, horizon_days=horizon_days, include_dismissed=True)["signals"]
    one_off = signal_dismissals.one_off_keys(conn)
    return [{**s, "one_off": s["key"] in one_off} for s in everything if s["key"] in dismissed]
