# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
What the account's own statement says about a data problem's transactions (`docs/data-model.md` → *Data
problems*).

- **Two verdicts.** `wrong`: the statement contradicts the source, by lacking an extra transaction or by
  giving another date or amount. `as_sent`: the statement has the transaction as the source sent it.
- **No verdict means the statement does not cover the transaction**, and another one is needed. Lacking a
  transaction proves nothing by itself, because a statement for another account or period lacks it too. A
  statement counts as the account's only once it states a real transaction of that account.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable
from datetime import date

from backend.services.amount_text import DECIMAL_SEPARATORS, parse_amount_text

WRONG, AS_SENT = "wrong", "as_sent"

# How far a statement can date a transaction from the source: a weekend between charging and posting.
NEAR_DAYS = 3
# The most lines kept for one transaction, for a day with a great many.
MAX_LINES = 40

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = rf"({'|'.join(_MONTHS)})[a-z]*\.?"
_YEAR_FIRST = re.compile(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b")
# Only a slash marks a date without its year: `12.10` is as likely an amount.
_YEAR_LAST = re.compile(r"\b(\d{1,2})(?:/(\d{1,2})(?:/(\d{4}|\d{2}))?|[-.](\d{1,2})[-.](\d{4}|\d{2}))\b")
_MONTH_DAY = re.compile(rf"\b{_MONTH}\s+(\d{{1,2}})\b(?:,?\s+(\d{{4}})\b)?", re.IGNORECASE)
_DAY_MONTH = re.compile(rf"\b(\d{{1,2}})[\s-]+{_MONTH}(?:[\s-]+(\d{{4}})\b)?", re.IGNORECASE)

# Which way the money moved, signed as the ledger signs amounts. A card's name is not a direction.
_DIRECTIONS = {"debit": 1, "dr": 1, "credit": -1, "cr": -1}
_DIRECTION_WORD = re.compile(r"\b(debit|credit)\b(?!\s+(?:card|crd|union))", re.IGNORECASE)
_TRANSFER_WORD = re.compile(r"\btransfer\s+(to|from)\b", re.IGNORECASE)

# An account number, which a report to someone else should not carry whole.
_LONG_NUMBER = re.compile(r"(?<!\d)\d{5,}(\d{4})(?!\d)")


def judge(text: str, *, is_csv: bool, suspects: list[dict], beside: dict[str, dict]) -> dict[str, dict]:
    """The verdict on each suspect the statement covers, by its id: `{"verdict", "lines"}`, each line
    `{"page", "text"}` with a null page for a CSV file. `beside` is the real row by suspect id."""
    lines = _read(text, is_csv=is_csv)
    stated = {suspect["id"]: _matching(lines, *_right(suspect, beside.get(suspect["id"]))) for suspect in suspects}
    accounts = {suspect["external_account_id"] for suspect in suspects
                if suspect["external_account_id"] and stated[suspect["id"]]}
    out = {}
    for suspect in suspects:
        right, received = stated[suspect["id"]], _matching(lines, *_received(suspect))
        if _is_extra(suspect):
            if received:
                verdict, shown = AS_SENT, received
            else:
                # Every line of the day, since what proves the transaction absent is the whole day without it.
                days = _days(suspect)
                shown = [line for line in lines
                         if line in right or any(_days_apart(found, day) == 0 for found in line["dates"] for day in days)]
                verdict = WRONG
                if not right and suspect["external_account_id"] not in accounts:
                    continue
        else:
            verdict, shown = (WRONG, right) if right else (AS_SENT, received)
        if shown:
            out[suspect["id"]] = {"verdict": verdict, "lines": [
                {"page": line["page"], "text": _LONG_NUMBER.sub(r"x\1", line["text"])} for line in shown[:MAX_LINES]]}
    return out


# ---- what a line would have to say ----------------------------------------


def _is_extra(suspect: dict) -> bool:
    return not suspect["expected_date"] and suspect["expected_amount"] is None


def _days(row: dict) -> list[date]:
    return [date.fromisoformat(day) for day in {row["date"], row["posted_date"]} if day]


def _received(suspect: dict) -> tuple:
    """The amount, direction, days and leeway of a line that has the suspect as it was sent."""
    if suspect["expected_date"]:
        return suspect["amount"], True, [date.fromisoformat(suspect["date"])], 0
    # A garbled amount can have the wrong sign as well, so its direction rules nothing out.
    return suspect["amount"], False, _days(suspect), NEAR_DAYS


def _right(suspect: dict, real: dict | None) -> tuple:
    """The same for a line that has what the source should have sent."""
    if suspect["expected_date"]:
        # The user gives the day itself, and a repeat charge can be a day or two away.
        return suspect["amount"], True, [date.fromisoformat(suspect["expected_date"])], 0
    if suspect["expected_amount"] is not None:
        return suspect["expected_amount"], True, _days(suspect), NEAR_DAYS
    return (real["amount"], True, _days(real), NEAR_DAYS) if real else (None, True, [], 0)


def _matching(lines: list[dict], amount: float | None, signed: bool, days: list[date], leeway: int) -> list[dict]:
    if amount is None:
        return []
    cents, direction = round(abs(amount) * 100), 1 if amount > 0 else -1
    return [line for line in lines
            if cents in line["cents"]
            and not (signed and line["direction"] and line["direction"] != direction)
            and any(_days_apart(found, day) <= leeway for found in line["dates"] for day in days)]


# ---- reading the statement ------------------------------------------------


def _read(text: str, *, is_csv: bool) -> list[dict]:
    """The lines that print a date and an amount, as `{"page", "text", "cents", "direction", "dates"}`."""
    day_first = _day_first(text)
    if is_csv:
        raw = text.splitlines()
        # The separator is on every line. A decimal comma is not on the header, so it loses to a semicolon.
        delimiter = max(";\t,", key=lambda mark: sum(mark in line for line in raw))
        # A row's cells are whole values, so a number written without its cents (`42`, `42.5`) counts, where
        # in running text it could be part of a date or a reference.
        rows = [(None, line.strip(), next(csv.reader([line], delimiter=delimiter), [])) for line in raw]
    else:
        rows = [(page, re.sub(r"\s{2,}", "  ", line.strip()), None)
                for page, page_text in enumerate(text.split("\f"), start=1) for line in page_text.splitlines()]
    out = []
    for page, line, cells in rows:
        dates = _line_dates(line, day_first)
        cents = {c for cell in cells for c in _cell_cents(cell)} if cells is not None else _text_cents(line)
        if dates and cents:
            out.append({"page": page, "text": line, "cents": cents, "dates": dates,
                        "direction": _direction(line, cells or [])})
    return out


def _cell_cents(cell: str) -> Iterable[int]:
    """The amount a cell states, in cents, read with a decimal point and with a decimal comma."""
    number = re.sub(r"\s*(?:CR|DR)\s*$", "", cell, flags=re.IGNORECASE)
    for separator in DECIMAL_SEPARATORS:
        try:
            yield round(abs(parse_amount_text(number, separator)) * 100)
        except ValueError:
            continue


def _text_cents(line: str) -> set[int]:
    """The amounts in running text, in cents. Matched on digits, so the currency sign, separators and how a
    debit is marked do not matter."""
    cents = set()
    for token in re.findall(r"\d[\d.,'\u00a0\u202f ]*[.,]\d{2}(?!\d)", line):
        # Columns stand apart by spaces, and a single one can be a thousands separator, so both are read.
        cents |= {int(re.sub(r"\D", "", part)) for part in (token, *token.split(" ")) if re.search(r"[.,]\d{2}$", part)}
    return cents


def _direction(line: str, cells: list[str]) -> int | None:
    for cell in cells:
        if cell.strip().lower() in _DIRECTIONS:
            return _DIRECTIONS[cell.strip().lower()]
    if word := _DIRECTION_WORD.search(line):
        return _DIRECTIONS[word[1].lower()]
    if word := _TRANSFER_WORD.search(line):
        return 1 if word[1].lower() == "to" else -1
    return None


def _day_first(text: str) -> bool | None:
    """Whether the file writes the day before the month, or None when none of its dates shows which."""
    firsts = seconds = 0
    for first, slash_second, _, second, _ in _YEAR_LAST.findall(text):
        firsts += 12 < int(first) <= 31
        seconds += 12 < int(slash_second or second) <= 31
    return None if firsts == seconds else firsts > seconds


def _line_dates(text: str, day_first: bool | None) -> list[tuple[int | None, int, int]]:
    """The dates in a line, `(year, month, day)`, with no year where none is printed. Read in both orders
    when the file does not show which it uses."""
    found = list(_YEAR_FIRST.findall(text))
    for first, slash_second, slash_year, second, year in _YEAR_LAST.findall(text):
        a, b, y = first, slash_second or second, slash_year or year
        found += [(y, b, a)] if day_first else [(y, a, b)] if day_first is False else [(y, a, b), (y, b, a)]
    found += [(y, _MONTHS.index(name.lower()) + 1, d) for name, d, y in _MONTH_DAY.findall(text)]
    found += [(y, _MONTHS.index(name.lower()) + 1, d) for d, name, y in _DAY_MONTH.findall(text)]
    return [(int(y) + (2000 if len(y) == 2 else 0) if y else None, int(m), int(d))
            for y, m, d in found if 1 <= int(m) <= 12 and 1 <= int(d) <= 31]


def _days_apart(found: tuple[int | None, int, int], day: date) -> int:
    year, month, day_of_month = found
    apart = []
    for candidate in [year] if year else [day.year - 1, day.year, day.year + 1]:
        try:
            apart.append(abs((date(candidate, month, day_of_month) - day).days))
        except ValueError:    # 30 February, or a year out of range
            continue
    return min(apart, default=NEAR_DAYS + 1)
