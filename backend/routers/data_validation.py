# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Data validation — the API over `services/data_validation.py`. A file is read exactly as an import would read it, by
the same parsers, and is not stored. A file from the account's own holder is evidence for the problems already
recorded, and what it shows of those is kept with them.
"""

from __future__ import annotations

from collections import defaultdict

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from backend.db.database import get_db
from backend.routers.import_export.core import (
    ColumnMap,
    decode_import_text,
    parse_amount,
    parse_csv_text,
    parse_date,
    parse_pending_flag,
    read_import_upload,
)
from backend.services import data_validation
from backend.services.amount_text import DECIMAL_POINT, DecimalSeparator
from backend.services.ledger_currency import currency_matches, get_ledger_currency

router = APIRouter()


class ValidationColumns(ColumnMap):
    # The posting date, in a file that has it as well as the charge date in `date`. An import takes one date.
    posted_date: str | None = None


class ValidationSettings(BaseModel):
    column_map: ValidationColumns
    date_format: str = "%m/%d/%Y"
    amount_convention: str = "single_signed"
    decimal_separator: DecimalSeparator = DECIMAL_POINT
    skip_rows: int = 0
    # The account each value of the file's account column is, keyed "" for a file with no such column. A value
    # left out is not checked.
    accounts: dict[str, str]
    # Whether the file comes from whoever holds the account. Only that is proof; another service can be wrong too.
    from_holder: bool = False


@router.get("/accounts")
def list_checkable_accounts():
    with get_db() as conn:
        return {"accounts": data_validation.checkable_accounts(conn)}


@router.post("")
async def check_file(file: UploadFile = File(...), settings: str = Form(...)):
    """Compare a file with what connections delivered. `unreadable` counts the rows that no import could read."""
    try:
        parsed_settings = ValidationSettings.model_validate_json(settings)
    except ValidationError as e:
        raise HTTPException(status_code=400, detail="The file's columns are not all chosen.") from e
    text = decode_import_text(await read_import_upload(file))
    return await run_in_threadpool(_check, text, parsed_settings)


def _check(text: str, settings: ValidationSettings) -> dict:
    parsed = parse_csv_text(text)
    columns = settings.column_map
    by_account = defaultdict(list)
    unreadable = 0
    with get_db() as conn:
        currency = get_ledger_currency(conn)
        for index, row in enumerate(parsed.rows):
            if index < settings.skip_rows:
                continue
            account_id = settings.accounts.get(str(row.get(columns.account) or "").strip() if columns.account else "")
            if not account_id or parse_pending_flag(row, columns):
                continue
            stated = row.get(columns.currency) if columns.currency else None
            day = parse_date(str(row.get(columns.date) or ""), settings.date_format)
            posted = parse_date(str(row.get(columns.posted_date) or ""), settings.date_format) if columns.posted_date else None
            amount = parse_amount(row, settings.amount_convention, columns, decimal_separator=settings.decimal_separator)
            if not day or amount is None or not currency_matches(currency, stated):
                unreadable += 1
            elif amount:
                by_account[account_id].append(data_validation.FileRow(
                    parsed.first_row_number + index, day, amount, str(row.get(columns.description) or "").strip(),
                    {name: cell for name, cell in row.items() if isinstance(name, str) and isinstance(cell, str) and cell.strip()},
                    posted or None))
        return {"accounts": data_validation.check(conn, by_account, from_holder=settings.from_holder), "unreadable": unreadable}
