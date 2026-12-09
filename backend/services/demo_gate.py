"""The refusal every data-adding route gives while the demo ledger is loaded.

Clearing the demo wipes the tenant's data database, so anything real added on top of it would be erased
with it; the routes that add data refuse instead (`docs/architecture.md` → *First run and demo data*).
"""
import sqlite3

from fastapi import HTTPException

from backend.db.demo_data import is_demo_data_loaded


def require_no_demo_data(conn: sqlite3.Connection, action: str) -> None:
    """Raise the 409 `demo_data_loaded` refusal when the demo ledger is loaded; `action` completes
    "Clear the demo data before …"."""
    if is_demo_data_loaded(conn):
        raise HTTPException(status_code=409, detail={
            "code": "demo_data_loaded",
            "message": f"Clear the demo data before {action}.",
        })
