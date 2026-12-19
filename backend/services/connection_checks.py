# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Asking a connection's provider for its own records, outside a sync.

`data_problems` decides what to ask for and what the answer means; this supplies the asking: the adapter,
the app settings, the decrypted credential and the request allowance, which is written back before each
request it pays for (`docs/building-a-connector.md` → *Request budgets and pausing*). The vault has to be
open, which the caller checks or a sync already holds.
"""

import json
from collections.abc import Callable
from datetime import date, datetime, timezone

from backend.db.database import get_db
from backend.services import crypto_service
from backend.services.providers import get_adapter, resolve_app_config


def write_request_budget(conn, connection_id: str, request_budget: dict) -> None:
    """Store a metered adapter's spend record with the time it was written. The record is opaque to
    everything but its adapter, so the time beside it is what lets a restore tell which of two copies is
    current (`provider_request_budget_at`)."""
    conn.execute(
        "UPDATE connection SET provider_request_budget = ?, provider_request_budget_at = ? WHERE id = ?",
        (json.dumps(request_budget) if request_budget else None,
         datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), connection_id),
    )


def can_refetch(provider: str) -> bool:
    try:
        return get_adapter(provider).can_refetch
    except ValueError:    # an unknown provider's own error is one
        return False


def record_fetcher(user: dict, connection_id: str) -> Callable[[str, date, date], dict]:
    """A `fetch(account, start, end)` for one connection. The credential is opened at the first request, so
    building one costs nothing when there is nothing to check."""
    opened: dict = {}

    def open_connection() -> None:
        with get_db() as conn:
            connection = conn.execute(
                "SELECT id, provider, external_id, credential, credential_enc FROM connection WHERE id = ?",
                (connection_id,)).fetchone()
        adapter = get_adapter(connection["provider"])
        app_config = resolve_app_config(user, connection["provider"]) if adapter.requires_app_config else {}
        if app_config is None:
            raise RuntimeError("This data provider has no configured app credentials.")
        credential = crypto_service.decrypt_connection_credential(
            user, connection["provider"], connection["external_id"],
            connection["credential"], connection["credential_enc"])
        opened.update(adapter=adapter, app_config=app_config, credential=credential)

    def fetch(external_account_id: str, start: date, end: date) -> dict:
        if not opened:
            open_connection()
        # Read for each request rather than kept, since a sync may be spending the same allowance.
        with get_db() as conn:
            stored = conn.execute(
                "SELECT provider_request_budget FROM connection WHERE id = ?", (connection_id,)).fetchone()
        try:
            budget = json.loads(stored["provider_request_budget"] or "{}")
        except ValueError:
            budget = {}

        def checkpoint() -> None:
            with get_db() as conn:
                write_request_budget(conn, connection_id, budget)

        return opened["adapter"].fetch_records(
            opened["app_config"], opened["credential"], external_account_id=external_account_id,
            start=start, end=end, request_budget=budget, budget_checkpoint=checkpoint)

    return fetch
