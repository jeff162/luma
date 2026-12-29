# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Data problems — the API over `services/data_problems.py`, which holds every rule. Each write answers with
the whole list, since one action can change or close the problem it was taken on.
"""

from __future__ import annotations

import io
from contextlib import contextmanager
from typing import Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field
from pypdf import PdfReader
from starlette.concurrency import run_in_threadpool

from backend.db.database import get_db
from backend.routers.import_export.core import decode_import_text, read_import_upload
from backend.services import crypto_service, data_problems
from backend.services.connection_checks import can_refetch, record_fetcher
from backend.services.demo_gate import require_no_demo_data
from backend.services.paypal_statement import is_pdf
from backend.services.providers.base import ProviderCredentialRejected
from backend.services.recurring_detection import settle_owed_rescans
from backend.services.restore_state import require_no_pending_restore

router = APIRouter()


class ReportBody(BaseModel):
    kind: str
    # For one the source sent.
    txn_id: Optional[str] = None
    provider_id: Optional[str] = None
    expected_date: Optional[str] = None
    expected_amount: Optional[float] = None
    # For a missing one, from the file that has it.
    account_id: Optional[str] = None
    date: str = ""
    amount: float = 0    # signed as the ledger signs amounts
    description: str = Field("", max_length=2_000)
    record: dict[str, str] = {}
    from_holder: bool = False
    service: Optional[str] = Field(None, max_length=100)


class ReportSeveralBody(BaseModel):
    transactions: list[ReportBody] = Field(min_length=1, max_length=500)


class StatusBody(BaseModel):
    status: str
    text: Optional[str] = None
    # About a report: which transactions it covers (all when absent), and what is known of one sent earlier.
    entry_ids: Optional[list[str]] = None
    ticket: Optional[str] = Field(None, max_length=200)
    reported_on: Optional[str] = None


class ReportIdsBody(BaseModel):
    kind: str
    text: str = Field(max_length=50_000)


class ReportDetailsBody(BaseModel):
    text: str = ""
    ticket: Optional[str] = Field(None, max_length=200)
    reported_on: Optional[str] = None


@contextmanager
def _refusals():
    try:
        yield
    except data_problems.ProblemError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


def _listing(conn) -> dict:
    return {"problems": data_problems.list_problems(conn, can_refetch)}


@router.get("")
def list_data_problems():
    with get_db() as conn:
        data_problems.drop_vanished(conn)
        conn.commit()
        return _listing(conn)


@router.get("/count")
def count_data_problems():
    with get_db() as conn:
        return {"open": data_problems.task_counts(conn)["open"]}


@router.get("/for-transaction/{txn_id}")
def get_transaction_problem(txn_id: str):
    with get_db() as conn:
        return {"problem": data_problems.problem_of(conn, txn_id)}


@router.post("")
def report_transaction(body: ReportBody):
    with _refusals(), get_db() as conn:
        problem_id = data_problems.report_by_hand(
            conn, body.kind, txn_id=body.txn_id, provider_id=body.provider_id,
            expected_date=body.expected_date, expected_amount=body.expected_amount)
        return {**_listing(conn), "problem_id": problem_id}


@router.post("/several")
def report_transactions(body: ReportSeveralBody):
    """List several transactions at once, of any kinds, all or none."""
    with _refusals(), get_db() as conn:
        for one in body.transactions:
            if one.kind == data_problems.KIND_MISSING:
                data_problems.report_missing(
                    conn, account_id=one.account_id or "", day=one.date, amount=one.amount, description=one.description,
                    record=one.record, from_holder=one.from_holder, service=one.service)
                continue
            data_problems.report_by_hand(
                conn, one.kind, txn_id=one.txn_id, provider_id=one.provider_id,
                expected_date=one.expected_date, expected_amount=one.expected_amount)
        return _listing(conn)


@router.post("/by-id")
def report_by_ids(body: ReportIdsBody):
    """List several transactions at once, all or none."""
    if body.kind not in data_problems.KINDS:
        raise HTTPException(status_code=400, detail="Unknown kind of problem")
    with _refusals(), get_db() as conn:
        data_problems.report_by_ids(conn, body.kind, body.text)
        return _listing(conn)


@router.post("/{problem_id}/transactions/{entry_id}/add")
def add_to_ledger(problem_id: str, entry_id: str):
    with _refusals(), get_db() as conn:
        require_no_demo_data(conn, "adding your own transactions")
        data_problems.add_to_ledger(conn, problem_id, entry_id)
        listing = _listing(conn)
    settle_owed_rescans()
    return listing


@router.post("/{problem_id}/transactions/{entry_id}/drop-added")
def drop_added_copy(problem_id: str, entry_id: str):
    with _refusals(), get_db() as conn:
        data_problems.drop_added_copy(conn, problem_id, entry_id)
        listing = _listing(conn)
    settle_owed_rescans()
    return listing


@router.post("/{problem_id}/check")
def check_problem(problem_id: str, request: Request):
    """Ask the provider for the problem's transactions again. The ledger does not change."""
    with get_db() as conn:
        require_no_pending_restore(conn, "checking a data problem")
        problem = conn.execute(
            "SELECT d.connection_id, c.provider FROM data_problem d JOIN connection c ON c.id = d.connection_id"
            " WHERE d.id = ?", (problem_id,)).fetchone()
        if not problem or not can_refetch(problem["provider"]):
            raise HTTPException(status_code=409, detail="There is no connection to ask about this problem.")
    user = request.state.user
    if not crypto_service.is_unlocked(user["id"]):
        raise HTTPException(status_code=423, detail={
            "code": "vault_locked", "message": "Unlock the vault to fetch the original raw data."})
    with crypto_service.unlock_held(user["id"]), get_db() as conn:
        try:
            data_problems.check_problems(conn, [problem_id], record_fetcher(user, problem["connection_id"]))
        except (ProviderCredentialRejected, crypto_service.MissingCredential, crypto_service.VaultDecryptError) as e:
            raise HTTPException(status_code=409, detail="The connection needs to be reconnected first.") from e
        except (RuntimeError, OSError) as e:
            raise HTTPException(status_code=502, detail=f"The provider could not be asked: {e}") from e
        return _listing(conn)


@router.post("/{problem_id}/transactions/{entry_id}/fine")
def call_fine(problem_id: str, entry_id: str):
    with _refusals(), get_db() as conn:
        data_problems.call_fine(conn, problem_id, entry_id)
        return _listing(conn)


@router.post("/{problem_id}/transactions/{entry_id}/remove")
def remove_from_ledger(problem_id: str, entry_id: str):
    with _refusals(), get_db() as conn:
        data_problems.remove_from_ledger(conn, problem_id, entry_id)
        listing = _listing(conn)
    settle_owed_rescans()
    return listing


@router.post("/{problem_id}/transactions/{entry_id}/correct")
def correct_in_ledger(problem_id: str, entry_id: str):
    with _refusals(), get_db() as conn:
        data_problems.correct_in_ledger(conn, problem_id, entry_id)
        listing = _listing(conn)
    settle_owed_rescans()
    return listing


@router.post("/{problem_id}/transactions/{entry_id}/update")
def update_from_source(problem_id: str, entry_id: str):
    with _refusals(), get_db() as conn:
        data_problems.update_from_source(conn, problem_id, entry_id)
        listing = _listing(conn)
    settle_owed_rescans()
    return listing


@router.get("/{problem_id}/report")
def get_report(problem_id: str, entry: Optional[list[str]] = Query(None)):
    with _refusals(), get_db() as conn:
        return {"text": data_problems.report_text(conn, problem_id, entry)}


@router.put("/{problem_id}/report")
def edit_report(problem_id: str, body: ReportDetailsBody):
    with _refusals(), get_db() as conn:
        data_problems.edit_report(conn, problem_id, text=body.text, ticket=body.ticket, reported_on=body.reported_on)
        return _listing(conn)


@router.get("/{problem_id}/summary")
def get_summary(problem_id: str):
    with _refusals(), get_db() as conn:
        return {"text": data_problems.closing_summary(conn, problem_id)}


@router.post("/{problem_id}/status")
def set_status(problem_id: str, body: StatusBody):
    with _refusals(), get_db() as conn:
        if body.status == data_problems.REPORTED:
            data_problems.mark_reported(
                conn, problem_id, body.text or "", entry_ids=body.entry_ids, ticket=body.ticket,
                reported_on=body.reported_on)
        elif body.status == data_problems.CLAIMED_FIXED:
            data_problems.mark_claimed_fixed(conn, problem_id)
        else:
            raise HTTPException(status_code=400, detail="Unknown status")
        return _listing(conn)


def _statement_text(data: bytes) -> str:
    """A statement's text, pages separated by form feeds. Read with the printed columns in place, so a line
    of the statement stays one line."""
    if not is_pdf(data):
        return decode_import_text(data)
    try:
        return "\f".join(page.extract_text(extraction_mode="layout") or "" for page in PdfReader(io.BytesIO(data)).pages)
    except Exception as e:    # pypdf raises a wide and version-dependent range on malformed files
        raise HTTPException(status_code=400, detail="The PDF could not be read.") from e


def _read_statement(problem_id: str, filename: str, data: bytes) -> dict:
    text = _statement_text(data)
    if not text.strip():
        raise HTTPException(status_code=400, detail="The file has no text to read. It may be a scanned image.")
    with _refusals(), get_db() as conn:
        covered = data_problems.read_statement(
            conn, problem_id, text, is_csv=filename.lower().endswith(".csv") and not is_pdf(data))
        return {"covered": covered, **_listing(conn)}


@router.post("/{problem_id}/statement")
async def read_statement(problem_id: str, file: UploadFile = File(...)):
    """Read a statement for what it says about the problem's transactions, answering with how many it covers.
    The lines that show it are kept. The file is read in memory and dropped."""
    data = await read_import_upload(file)
    return await run_in_threadpool(_read_statement, problem_id, file.filename or "statement", data)


@router.delete("/{problem_id}/statement")
def clear_statements(problem_id: str):
    with _refusals(), get_db() as conn:
        data_problems.clear_statements(conn, problem_id)
        return _listing(conn)


@router.delete("/{problem_id}")
def close_problem(problem_id: str):
    with _refusals(), get_db() as conn:
        data_problems.close_problem(conn, problem_id)
        return _listing(conn)
