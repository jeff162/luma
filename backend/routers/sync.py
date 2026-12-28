# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Sync is the reconciliation path between a provider's transaction stream and local state.

It uses the provider's cursor-based incremental API (Plaid `/transactions/sync`): each call pulls the
`added` / `modified` / `removed` changes since a stored per-connection cursor and reports the backfill
readiness (`update_status`), so the client can poll to completion without a webhook. Core invariants:
idempotence by provider transaction id, pending-to-posted advancement without rewriting local edits,
reuse of the shared categorization engine, and — for a connection's first (historical) pull — one
"initial import" card, with routine top-up syncs accreting onto monthly period cards.

Zero-amount rows are the provider's call, not this loop's. A $0 placeholder is worth nothing for itself —
the transaction is recorded when it settles — and is kept only where refusing it would lose the
settlement. A `modified` revision updates a row already held and ignores one naming a row that is not
(`_apply_modified` counts it `skipped_not_held`), so a provider that can settle a charge that way has its
placeholders kept. A posted row naming its pending predecessor (`pending_external_transaction_id`) is not
such a case: with the predecessor absent it is inserted as a new row. A provider whose settled charges
always arrive as rows of their own (SimpleFIN: no change feed) has its placeholders refused, exactly as a
CSV's are. Each adapter therefore declares
`zero_amount_rows` and `_insert_added` honors it; the rule for choosing, and the failure each way, is in
`services/source_capabilities.py` and `docs/building-a-connector.md`. A refusal is reported on the card
as a rejected row, never dropped silently.
"""

import copy
import functools
import hashlib
import json
import uuid
from collections import Counter
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, NamedTuple

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from backend.app_logging import log_error, log_warning
from backend.db.database import get_db, refresh_planner_statistics
from backend.services.demo_gate import require_no_demo_data
from backend.services.account_groups import group_owner_sql
from backend.services.amount_revision import revise_amount
from backend.services.restore_state import require_no_pending_restore
from backend.services import (
    connection_log, crypto_service, data_problems, ingest_followups, rule_alerts, rule_conflicts,
)
from backend.services.connection_names import card_title, connection_display_name, nicknamed_connections
from backend.services.providers import UnknownProviderError, get_adapter, resolve_app_config
from backend.services.providers.config import (
    set_sync_running, sync_outcome, unexplained_already_held,
)
from backend.services.ledger_currency import currency_matches, get_ledger_currency
from backend.services.wallet_pairs import pair_after_ingest
from backend.services.pending_supersession import oldest_held_pending_date, settle_vanished_pending
from backend.services.account_balances import record_provider_balances
from backend.services.providers.base import ProviderCredentialRejected, ProviderFeedChanged, provider_merchant_name
from backend.services.categorizer import (
    NOTHING_PROTECTED,
    RulePass,
    decide_rule_effects,
    preview_recategorize_count,
    recategorize_all,
    rule_scalar_effects,
)
from backend.services.connection_checks import record_fetcher, write_request_budget
from backend.services.connection_dedupe import build_connection_dedupe
from backend.services.duplicate_report_pairing import pair_report
from backend.services.held_sync_rows import held_rows_by_provider_id, remove_held_row, update_held_row
from backend.services.import_batch_totals import refresh_batch_coverage
from backend.services.source_capabilities import (
    CURRENCY_PER_TRANSACTION,
    ZERO_AMOUNT_REJECTION_KIND,
    ZERO_AMOUNT_REJECTION_REASON,
    rejects_zero_amount,
)
from backend.services.connection_mapping import (
    build_sync_evidence, provider_account_index, record_listed_accounts, record_provider_accounts,
    resolve_shared_account_claims,
)
from backend.services.duplicate_detection import evaluate_duplicate
from backend.services.recurring_detection import owe_full_recurring_scan, owe_recurring_rescan, settle_owed_rescans
from backend.services.review_flagging import owners_not_flagging
from backend.services.txn_trash import trash_txns
from backend.services.transaction_tags import sync_rule_tags_for_transaction

router = APIRouter()

# import_batch.source_kind marker for a data-source sync's period card. A sync groups its rows into one
# card per (connection, calendar month), so synced rows get an import_batch_id and a duplicate-review home
# like any imported file: record-first, then detection.
SYNC_SOURCE_KIND = "connection_sync"

# The fetch-depth (`days_requested`) used when a caller asks for "all available history" and the provider
# publishes no cap of its own. The connection module's guiding principle is to pull as much history as
# possible; the initial connect/refresh backfill uses this, while a user can pick a shallower window
# (persisted as their default) to bound the fetch. A provider that does publish a cap declares it as
# `max_history_days` — Plaid's ~24 months used to be hardcoded here, as though it were universal.
ALL_HISTORY_DAYS = 3650

# Ordering for the *display* status echoed back to the client, least→most complete. These are Plaid's
# `transactions_update_status` values: whether a backfill is finished is no longer read from them (the
# adapter answers that directly with `backfill_complete`), so an unrecognized or absent status simply
# sorts last and shows nothing.
_STATUS_ORDER = {"NOT_READY": 0, "INITIAL_UPDATE_COMPLETE": 1}


def _parse_txn_date(value):
    """A transaction's ISO date as a `date`, or None when the provider sent something unparseable."""
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _resolve_fetch_depth(adapter, *, days: int, is_range_pull: bool) -> int:
    """How far back this pull asks the provider to go.

    A routine sync on a provider with **no** cursor has to name a look-back window, because "everything"
    would re-walk the entire history on every sync — which for a metered provider is how a token gets
    disabled. A cursor provider is deliberately left alone: its feed says what is new, and `days_requested`
    there is the depth of the whole history, not a look-back.
    """
    cap = adapter.max_history_days or ALL_HISTORY_DAYS
    if not adapter.has_cursor and not is_range_pull:
        return min(adapter.routine_lookback_days, cap)
    return cap if days <= 0 else min(days, cap)


def resolve_initial_sync_batch(conn, connection) -> str:
    """The connection's single "initial import" card — one card for the whole first historical backfill
    (which can span up to ~24 months), rather than splitting it across monthly cards. Created lazily and
    reused across the paging/polling calls that make up the initial pull (keyed by the `initial_backfill`
    marker in config_snapshot). Once the backfill completes, later syncs use `resolve_sync_period_batch`."""
    row = conn.execute(
        """
        SELECT id FROM import_batch
        WHERE  connection_id = ?
          AND  source_kind = ?
          AND  json_extract(config_snapshot, '$.initial_backfill') = 1
        """,
        (connection["id"], SYNC_SOURCE_KIND),
    ).fetchone()
    if row:
        return row["id"]
    batch_id = str(uuid.uuid4())
    institution = connection["institution"] or connection["provider"] or "Connection"
    filename = f"{institution} · Initial import"
    conn.execute(
        """
        INSERT INTO import_batch (id, filename, status, source_kind, connection_id, provider, config_snapshot)
        VALUES (?, ?, 'completed', ?, ?, ?, ?)
        """,
        (batch_id, filename, SYNC_SOURCE_KIND, connection["id"], connection["provider"],
         json.dumps({"initial_backfill": True})),
    )
    return batch_id


def resolve_sync_period_batch(conn, connection, on_date: date) -> str:
    """Return the id of the (connection, calendar-month) period card, creating it lazily on first use.

    The period is keyed on the **transaction's own month**, not the month the fetch happened in. A card
    labelled "July 2026" therefore holds July's transactions, which is the one thing a user reads
    straight off it; keying on the fetch date filed a July 30th charge arriving August 2nd under
    "August". One fetch may touch more than one card as a result — the tallies below are all keyed by
    card id, so that costs nothing.
    ``sync_period`` in the config snapshot ('YYYY-MM') is the period identity; connection_id (indexed)
    narrows the lookup first.

    Card volume is unchanged for the daily-sync case this scheme exists for: a fetch touches the current
    month, plus the tail of the previous one for a few days after rollover.
    """
    period_key = on_date.strftime("%Y-%m")
    row = conn.execute(
        """
        SELECT id FROM import_batch
        WHERE  connection_id = ?
          AND  source_kind = ?
          AND  json_extract(config_snapshot, '$.sync_period') = ?
        """,
        (connection["id"], SYNC_SOURCE_KIND, period_key),
    ).fetchone()
    if row:
        return row["id"]
    batch_id = str(uuid.uuid4())
    institution = connection["institution"] or connection["provider"] or "Connection"
    filename = f"{institution} · {on_date.strftime('%B %Y')}"
    # A card's transaction-month span is NOT a coverage claim: a delta card can span all of July while
    # holding only the three July rows that happened to arrive. Coverage for a connection lives on
    # connection_account, and these cards deliberately record none (see _record_sync_coverage).
    conn.execute(
        """
        INSERT INTO import_batch (id, filename, status, source_kind, connection_id, provider, config_snapshot)
        VALUES (?, ?, 'completed', ?, ?, ?, ?)
        """,
        (batch_id, filename, SYNC_SOURCE_KIND, connection["id"], connection["provider"],
         json.dumps({"sync_period": period_key})),
    )
    return batch_id


_MAX_PAGES_PER_CALL = 50  # safety cap (≤ 25k txns/request) so a misbehaving has_more can't loop forever
# How many times one pull fetches a run of pages again because the provider's data changed during it
# (`ProviderFeedChanged`). Past it the pull fails, leaving the run to be fetched again by the next sync.
_MAX_PAGING_RESTARTS = 3

# How many row ids a sync may record on `connection.last_sync_summary` for its "review what just arrived"
# report. Above this the ids are dropped and the connection card's arrow opens the import card itself
# instead — which is the right answer by construction rather than a degradation: the only pull that
# exceeds the cap is a first backfill, and a backfill already lands on ONE dedicated "Initial import"
# card that isolates it exactly. A routine sync is tens of rows and never comes near this.
#
# The cap is a judgement about the *report*, not a limit of the query: past a few hundred rows nobody is
# categorizing them one by one in a drawer, they want the card. It also bounds a blob that rides
# `GET /api/providers`, which is polled while a sync runs — which is why `list_connections` sends only
# the count, never the ids (see `_last_sync_summary`).
_SCOPED_SYNC_ROW_CAP = 250


def _utcnow_iso() -> str:
    # Note %S before the fractional %f: Python's %f is *microseconds*, not SQLite's seconds.fraction, so
    # omitting %S yields an unparseable "HH:MM:<micros>Z" string (renders as "Invalid Date" in the viewer).
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# Nested counters for one sync call: `{subject: Counter(bucket -> n)}`. The subject is the **provider's**
# account id for the per-account tally — rather than the local one, because the account that most needs
# counting is the one with no local account at all, and any tally keyed on what the rows landed in can
# only ever count what landed — and a card id for the per-card one.
#
# `skipped` is deliberately several separate buckets rather than one number, because they carry unrelated
# meanings: a row whose account the user chose not to import, a row whose account has no mapping decision
# yet, a row we already hold (routine — the incremental overlap re-asks for recent days on purpose, so it
# is non-zero on every top-up), and a zero-amount row the provider's declared policy refuses. Summed into
# one figure it would cry wolf on every sync; kept apart, each reaches the surface that can act on it.
#
# **Nothing stores the sums.** They are added up wherever they are needed — the log row keeps the buckets
# and derives on read, and the card keeps its own totals in the CSV import vocabulary. A stored sum beside
# the thing it sums is what forced the sync log's zero-amount count to be recovered by subtraction in the
# browser, which in turn made every new bucket a breaking change.
def _bump(tally: dict | None, subject: str, key: str) -> None:
    if tally is None:
        return
    tally.setdefault(subject, Counter())[key] += 1


def _add_advisory(store: dict | None, message: str, *, count: int = 1, context: str | None = None) -> None:
    """Fold an advisory into a connection's running set, keyed on the message so the same remark from many
    requests is one entry with a count rather than many near-identical ones. The first `context` wins: it
    names a concrete request to go look at, and unlike a list it does not grow with the pull. Mirrors
    `_merge_advisories` in the SimpleFIN adapter, which does the same for one adapter's own windows."""
    if store is None or not message:
        return
    slot = store.get(message)
    if slot is None:
        store[message] = {"message": message, "count": count, "context": context}
    else:
        slot["count"] += count
        if slot.get("context") is None:
            slot["context"] = context


# How much of a resume token's value may be shown before it is elided. Anything longer than a date, a
# count, or a short status is assumed to be the opaque part and is never printed.
_FINGERPRINT_VALUE_CHARS = 24


def _cursor_fingerprint(cursor: str | None) -> str | None:
    """A short, non-reversible marker for a provider's resume token, so the log can show whether it was
    present and whether it advanced without persisting the token itself.

    Two shapes, because `transactions_cursor` holds two different things. Plaid's is an **opaque** paging
    token, where a length plus a leading slice is the only marker available and reads fine. A provider with
    no change feed stores its own **JSON checkpoint** there instead (see the SimpleFIN adapter), and slicing
    that yields `{"throug` — meaningless, and looking for all the world like a truncation bug, while hiding
    the fact actually worth having: how far the walk has reached. A checkpoint is therefore summarized as
    its own short scalars. What a metered provider has *spent* is not here and never was a cursor fact — it
    lives in `provider_request_budget`, which persists under the opposite rule (see the column comment).

    Values longer than `_FINGERPRINT_VALUE_CHARS` are elided rather than printed: a JSON token is not
    automatically non-secret just because it parses, so the "never store the whole token" rule holds for
    both shapes.

    An opaque token also carries a short digest of the whole value (`#…`), because a length and leading
    slice cannot say whether it advanced: Plaid's tokens share a long constant prefix, so two different
    tokens routinely print the same slice.
    """
    if not cursor:
        return None
    try:
        parsed = json.loads(cursor)
    except (TypeError, ValueError):
        parsed = None
    digest = hashlib.sha256(cursor.encode()).hexdigest()[:8]
    if not isinstance(parsed, dict):
        return f"len={len(cursor)}·{cursor[:8]}·#{digest}"
    parts = []
    for key, value in parsed.items():
        if not isinstance(value, (str, int, float, bool)):
            continue  # a nested structure has nothing short to say about itself
        text = str(value)
        parts.append(f"{key}={text}" if len(text) <= _FINGERPRINT_VALUE_CHARS else f"{key}=…")
    return ", ".join(parts) if parts else f"len={len(cursor)}·#{digest}"


def _card_counts(conn, card_added: dict, baseline: dict) -> list[dict]:
    """What this connection's pull wrote, per import card.

    `added` is one number for a whole call, but a sync files each row under its **own transaction month**,
    so one pull routinely lands on two or three cards — while the history page shows one card at a time. A
    total that reconciles against no card on screen reads as rows having gone missing, and the only way to
    tell that story straight is to name the cards and what each received.

    Differenced against a baseline snapshot rather than read directly, because the tallies accumulate across
    every connection in the call and this row describes one of them."""
    out = []
    for card_id, n in card_added.items():
        delta = n - baseline.get(card_id, 0)
        if delta <= 0:
            continue
        row = conn.execute(
            "SELECT filename, imported_at FROM import_batch WHERE id = ?", (card_id,)).fetchone()
        # The filename is the card's user-visible label ("SimpleFIN Bridge · August 2026"), which is the
        # whole point: this has to be matchable by eye against the history page. The id is a last resort for
        # a card deleted between the write and the read.
        #
        # `id`/`imported_at` ride along for the connection card's summary, which opens these cards directly
        # in the shared import-card ledger rather than sending the user to the history page to find them.
        # `imported_at` is the CARD's creation — when its month first received rows — not this sync's time:
        # a monthly card outlives the pull that opens it, and the ledger's header states the card's own age.
        out.append({
            "card":        row["filename"] if row else card_id,
            "added":       delta,
            "id":          card_id,
            "imported_at": row["imported_at"] if row else None,
        })
    return sorted(out, key=lambda c: (-c["added"], c["card"]))


def _write_sync_diagnostics(conn, rows: list[dict]) -> None:
    """Persist this sync's per-connection diagnostic rows and prune to the retention window.

    Written on every sync, not only under developer options — see the call site for why. Never lets a
    logging failure affect the sync itself.

    This table is a **diagnostic log**: pruned by age on every write (`services/connection_log.py`, which
    also records the other data-connection operations) and emptied wholesale by `DELETE /sync/diagnostics`.
    Nothing user-facing may derive from it, because both of those can remove the row it would be reading.
    The connection card's own summary lives on `connection` for exactly that reason
    (`services/providers/config.py`); this row is what a *developer* reads to explain a pull after the fact.
    """
    for r in rows:
        conn.execute(
            """
            INSERT INTO connection_sync_log
                (id, connection_id, provider, institution, event, started_at, finished_at, mode,
                 days_requested, cursor_before, cursor_after, pages, added, updated, removed, skipped,
                 status_sequence, final_status, became_complete, error, warnings, advisories,
                 skipped_no_account, skipped_already_held, account_counts, card_counts, requested_windows,
                 detail)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                str(uuid.uuid4()), r["connection_id"], r["provider"], r["institution"], connection_log.SYNC,
                r["started_at"],
                r["finished_at"], r["mode"], r["days_requested"], r["cursor_before"], r["cursor_after"],
                r["pages"], r["added"], r["updated"], r["removed"], r["skipped"],
                json.dumps(r["status_sequence"]), r["final_status"], 1 if r["became_complete"] else 0,
                r["error"],
                # Stated at the insert rather than left to a column default: the ALTER that added these to
                # an existing database carries no default, so every write has to supply the value.
                json.dumps(r["warnings"]) if r.get("warnings") else None,
                json.dumps(r["advisories"]) if r.get("advisories") else None,
                # Vestigial, written 0 and read by nothing. They held sums of `account_counts` — a column
                # summarizing another column in the same row — which is the shape this restructure exists
                # to remove; the breakdown is derived on read by `_skipped_breakdown` instead. Still
                # supplied rather than dropped from the INSERT because they are NOT NULL, and still
                # present rather than dropped from the table because a DDL rebuild of a prunable buffer
                # is the riskiest, least valuable step available here.
                0,
                0,
                json.dumps(r["account_counts"]) if r.get("account_counts") else None,
                json.dumps(r["card_counts"]) if r.get("card_counts") else None,
                json.dumps(r["requested_windows"]) if r.get("requested_windows") else None,
                json.dumps(r["detail"]) if r.get("detail") else None,
            ),
        )
    connection_log.prune(conn)


def record_sync_duplicate(conn, *, batch_id: str, txn: dict, merchant_name, content_hash: str,
                          evidence_json, verdict, account_id: str, source_label: str,
                          held: tuple[str, int] | None = None) -> tuple[str, int]:
    """Persist a hard-rejected synced row into its card's duplicate report, through the *same* writer a
    CSV import uses — so the existing per-batch report, "Import anyway", and Restore all work on a sync
    card with no changes.

    `row_number` is a running per-batch ordinal rather than a file line: a sync has no lines, but the
    column is half the report's primary key, so arrivals are counted instead.

    `held` is the record an earlier sync already wrote for this transaction, which is updated instead.
    Returns the (card, row number) the row is held at.
    """
    # Lazy, like `make_hash` in `_insert_added`: core.py pulls in many services, so it is imported only when a sync
    # actually has a duplicate to record.
    from backend.routers.import_export.core import save_batch_duplicate_rows

    entry = {
        "reason": verdict.reason,
        # `values` is what the report shows as "the row that was rejected". A CSV puts its raw columns
        # here; a sync has no columns, so it puts the fields the provider actually supplied.
        "values": {
            "Account": source_label,
            "Date": txn["date"],
            "Amount": txn["amount"],
            "Description": txn["raw_name"] or "",
            **({"Posted date": txn["posted_date"]} if txn.get("posted_date") else {}),
        },
        "matched_transaction": verdict.matched or {},
        # Enough to re-materialize the row if the user imports it anyway, in the shape a file import's
        # payload has — `_insert_imported_transaction` reads both, so the sync-only keys it would otherwise
        # miss (the provider id) are named there.
        "txn_payload": {
            "account_id": account_id,
            "date": txn["date"],
            "posted_date": txn.get("posted_date"),
            "amount": txn["amount"],
            "merchant_name": merchant_name,
            "display_name": merchant_name or txn["raw_name"],
            "raw_name": txn["raw_name"],
            "content_hash": content_hash,
            "import_evidence": json.loads(evidence_json) if evidence_json else None,
            "external_transaction_id": txn["external_transaction_id"],
            "display_name_source": "import",
        },
    }
    if held:
        update_held_row(conn, held, entry)
        return held
    next_row = int(conn.execute(
        "SELECT COALESCE(MAX(row_number), 0) + 1 AS n FROM import_batch_duplicate WHERE batch_id = ?",
        (batch_id,),
    ).fetchone()["n"])
    save_batch_duplicate_rows(conn, batch_id, [{**entry, "row": next_row}])
    return (batch_id, next_row)


# The columns a synced rejected row is shown under beyond the report's own date, description and amount —
# which a CSV fills from the file's mapped headers and a sync fills directly, having no file. The account is
# the one thing a sync row carries that those three do not, and naming the other three here as well would
# show each of them twice.
_SYNC_REJECTED_HEADERS = ["Account"]


def record_sync_zero_amount_rejection(conn, *, batch_id: str, txn: dict, source_label: str) -> None:
    """File a refused $0 row onto its card's not-imported report, through the writer CSV import uses.

    The counts **accumulate** rather than being written once. A CSV summarizes one file at the end of one
    import; a monthly sync period card is added to by every top-up for the rest of the month, so a summary
    that overwrote would silently reset the count on each sync and report only the latest one's rejects.
    The rows accumulate the same way, numbered by a running ordinal — a sync has no lines, but the report
    is keyed by row — and stop being stored at the cap a file's are, while the count carries on.
    """
    # Lazy for the same reason `record_sync_duplicate` is: core.py pulls in many services, and the key is
    # taken from it rather than restated here so the two reports cannot drift onto different snapshot keys.
    from backend.routers.import_export.core import (
        IMPORT_SUMMARY_KEY, MAX_STORED_REJECTED_ROWS, save_batch_rejected_rows,
    )

    snapshot = _card_config_snapshot(conn, batch_id)
    summary = snapshot.get(IMPORT_SUMMARY_KEY) or {}
    zero_amount_count = int(summary.get("zero_amount_count") or 0) + 1

    stored = conn.execute(
        "SELECT COUNT(*) AS n FROM import_batch_rejected_row WHERE batch_id = ?", (batch_id,),
    ).fetchone()["n"]
    if stored < MAX_STORED_REJECTED_ROWS:
        save_batch_rejected_rows(conn, batch_id, [{
            "row": zero_amount_count,
            "kind": ZERO_AMOUNT_REJECTION_KIND,
            "reason": ZERO_AMOUNT_REJECTION_REASON,
            "values": {"Account": source_label},
            "date": txn["date"],
            "description": txn["raw_name"] or txn.get("merchant_name") or "",
            "amount": txn["amount"],
        }])

    validation_error_count = int(summary.get("validation_error_count") or 0)
    summary.update({
        "zero_amount_count": zero_amount_count,
        "validation_error_count": validation_error_count,
        "rejected_count": zero_amount_count + validation_error_count,
        "rejected_headers": _SYNC_REJECTED_HEADERS,
    })
    snapshot[IMPORT_SUMMARY_KEY] = summary
    conn.execute("UPDATE import_batch SET config_snapshot = ? WHERE id = ?",
                 (json.dumps(snapshot), batch_id))


def record_sync_card_totals(conn, *, batch_id: str, imported: int, deduped: int,
                            account_skipped: int, rejected: int) -> None:
    """Fold one sync's contribution into a card's headline `import_summary` counts.

    A sync card is the same kind of record as a file card — "here is a bundle of transactions and where
    each one went" — so it reports in the same vocabulary rather than a sync-specific one. Every key here
    already exists on a CSV card (`core.py`, `_finalize_import`), and `account_skipped_count` in
    particular already means exactly what a sync's no-destination rows are: rows dropped because the
    account they name has nowhere to go. Writing a parallel set of sync-only counters was what left the
    two cards answering the same question in two different dialects, with `summarizeImportOutcome` papering
    over the difference by reconstructing the missing figures from whatever it could find.

    **Accumulates, never overwrites.** A monthly period card is added to by every top-up for the rest of
    the month, so a summary written whole would report only the latest sync's figures — the same reason
    `record_sync_zero_amount_rejection` accumulates, and the totals are re-derived from the accumulated
    values rather than added to independently so they cannot drift from their own parts.

    `rejected` counts refused rows toward `skipped_count` only. The rejected-row report itself — the
    count, the rows, the headers — belongs to `record_sync_zero_amount_rejection`, which is the writer
    that has the row in hand; splitting one summary between two writers is safe precisely because they
    own disjoint keys.
    """
    from backend.routers.import_export.core import IMPORT_SUMMARY_KEY

    snapshot = _card_config_snapshot(conn, batch_id)
    summary = snapshot.get(IMPORT_SUMMARY_KEY) or {}
    imported_count = int(summary.get("imported_count") or 0) + imported
    deduped_count = int(summary.get("deduped_count") or 0) + deduped
    account_skipped_count = int(summary.get("account_skipped_count") or 0) + account_skipped
    skipped_count = int(summary.get("skipped_count") or 0) + account_skipped + rejected
    summary.update({
        "imported_count": imported_count,
        "deduped_count": deduped_count,
        "account_skipped_count": account_skipped_count,
        "skipped_count": skipped_count,
        "total_rows": imported_count + skipped_count + deduped_count,
    })
    snapshot[IMPORT_SUMMARY_KEY] = summary
    conn.execute("UPDATE import_batch SET config_snapshot = ? WHERE id = ?",
                 (json.dumps(snapshot), batch_id))


def _card_config_snapshot(conn, batch_id: str) -> dict:
    """A card's `config_snapshot` as a dict. The card's identity markers (`initial_backfill`,
    `sync_period`) live in the same blob and are resolved by `json_extract`, so it is read and rewritten
    whole rather than replaced — dropping them would orphan the card from its own lookup."""
    row = conn.execute("SELECT config_snapshot FROM import_batch WHERE id = ?", (batch_id,)).fetchone()
    if not row or not row["config_snapshot"]:
        return {}
    try:
        snapshot = json.loads(row["config_snapshot"])
    except (TypeError, ValueError):
        return {}
    return snapshot if isinstance(snapshot, dict) else {}


def _record_sync_success(conn, connection_id: str, warnings: list) -> None:
    """Stamp a successful pull, and clear the failure state it disproves.

    `last_synced_at` records only *successful* pulls, so a connection erroring for a week honestly reads
    as stale rather than looking freshly synced because something was attempted. `consecutive_failures`
    resets here rather than being decremented: what the UI needs to distinguish is a one-off blip from a
    connection that has stopped working, and a single success settles that question.

    `last_sync_warnings` is replaced, never appended to — it describes the most recent pull. A bank that
    fixed its login should stop being reported the moment it delivers, without anyone dismissing anything.
    `reauth_required` clears for the same reason: a pull that returned data is proof the credential works,
    whatever was true before it.
    """
    conn.execute(
        """
        UPDATE connection
        SET    last_synced_at = ?, last_sync_error = NULL, last_sync_error_at = NULL,
               consecutive_sync_failures = 0, last_sync_warnings = ?, reauth_required = 0
        WHERE  id = ?
        """,
        (_utcnow_iso(), json.dumps(warnings) if warnings else None, connection_id),
    )


def _record_connection_last_sync(conn, entry: dict) -> None:
    """Store what this call did on the **connection**, from the same facts the log row is built from.

    The connection card reads this; `connection_sync_log` is a diagnostic that may be pruned or cleared at
    any moment, and a user-facing summary cannot rest on something a debugging action deletes. Fed the
    already-assembled diagnostic dict rather than the individual figures precisely so the two records
    cannot disagree about one call — the guarantee the card and the log had when both read the log row,
    kept now that only one of them does.

    Only the facts a card renders are kept. Everything else the pull knows — cursor fingerprints, request
    windows, the allowance it left behind, the status sequence — is diagnostic, belongs to the log, and is
    deliberately not copied here.
    """
    accounts = entry.get("account_counts") or {}
    # Computed once, here, and stored beside the outcome it decided. The card renders its chip from this
    # number and the outcome pill comes from the same call, so the two surfaces cannot disagree — they did,
    # for exactly as long as each re-derived the judgement from `mode`.
    unexplained = unexplained_already_held(accounts=accounts)
    outcome = sync_outcome(
        error=entry.get("error"), mode=entry.get("mode"),
        already_held=unexplained, became_complete=bool(entry.get("became_complete")),
    )
    # The cards this pull wrote to, so the connection card can open the import ledger in place. Kept as a
    # list because ONE pull routinely writes to two cards: a sync files each row under its own transaction
    # month, so for a few days after a rollover the tail of last month arrives alongside this month.
    cards = [
        {"id": c["id"], "label": c["card"], "added": c["added"], "imported_at": c.get("imported_at")}
        for c in (entry.get("card_counts") or []) if c.get("id")
    ]
    # The rows this pull added or revised, so the ledger can be scoped to "what just arrived" and the user
    # can categorize them where they are standing. Dropped wholesale past the cap rather than truncated: a
    # partial list is a report that quietly lies about its own extent, and the card it falls back to is the
    # better answer at that size anyway (see `_SCOPED_SYNC_ROW_CAP`).
    #
    # Deliberately NOT copied to `connection_sync_log`. That table keeps every pull within its retention,
    # so the ids would be retained once per pull for a report only the newest pull can serve; and a user-facing
    # report may not rest on something `DELETE /sync/diagnostics` erases — the same reason the outcome
    # word lives here rather than being derived from the log.
    #
    # Deduped: a walking adapter's overlapping pages can add a row and then revise it within one call, so
    # the same id reaches `touched_ids` twice. `dict.fromkeys` keeps arrival order, which is the order the
    # rows are most usefully read in.
    row_ids = list(dict.fromkeys(entry.get("row_ids") or []))
    summary = {
        "at":       entry.get("started_at"),
        "mode":     entry.get("mode"),
        "added":    entry.get("added") or 0,
        "updated":  entry.get("updated") or 0,
        "removed":  entry.get("removed") or 0,
        "accounts": accounts,
        # The one figure the card's "Already imported" chip is allowed to warn on. Stored rather than
        # re-derived because the card reads this summary and nothing else: it has no cursor, no per-call
        # row set, and no way to tell routine overlap from a collision on its own.
        "already_held_unexplained": unexplained,
        "cards":    cards,
        "row_ids":  row_ids if len(row_ids) <= _SCOPED_SYNC_ROW_CAP else None,
    }
    conn.execute(
        "UPDATE connection SET last_sync_outcome = ?, last_sync_summary = ? WHERE id = ?",
        (outcome, json.dumps(summary), entry["connection_id"]),
    )


def _record_sync_failure(conn, connection_id: str, message: str, *, reauth_required: bool = False) -> None:
    """Count a failed pull. `last_synced_at` is deliberately untouched — it is the freshness of the data,
    not the time of the last attempt — so the pair together says "last good data at X, failing since
    then, N times running", which is what the card needs to show without anyone opening it.

    `reauth_required` marks the one failure retrying cannot fix: the provider has stopped accepting the
    stored credential. It is kept apart from the failure *count* because they answer different questions —
    the count says how long something has been wrong, this says the user has to do something, and only one
    of the two can be acted on. Sticky until a pull succeeds (`_record_sync_success` clears it), so it
    survives the network errors that will follow it.
    """
    conn.execute(
        """
        UPDATE connection
        SET    last_sync_error = ?, last_sync_error_at = ?,
               consecutive_sync_failures = COALESCE(consecutive_sync_failures, 0) + 1,
               reauth_required = CASE WHEN ? THEN 1 ELSE reauth_required END
        WHERE  id = ?
        """,
        (str(message)[:500], _utcnow_iso(), 1 if reauth_required else 0, connection_id),
    )


def _currency_warnings(conn, connection_id: str, unsupported: dict, ledger_currency: str,
                       advisories: dict | None = None, *, currency_scope: str) -> list[str]:
    """Tell the user about mapped accounts whose transactions cannot be imported for their currency.

    **What can be said depends on what the provider states a currency on** (`currency_scope`, see
    `services/source_capabilities.py`):

    - **Per account.** Driven primarily by the **stored** `provider_currency`, recorded when the connection
      listed its accounts, rather than by what this particular pull happened to discard. The adapter's
      report (`unsupported`) is merged in but cannot be the source on its own: the walk narrows a request to
      a single account whenever only one still wants history, so an account excluded from that filter is
      simply absent from the response and nothing was discarded *this time*. A warning that appears or not
      depending on the shape of an unrelated fetch is worse than one that always appears — the user cannot
      tell whether its absence means the problem went away.
    - **Per transaction.** Only the mismatched rows were dropped and the account goes on filling, so the
      account's stated currency decides nothing and "held in GBP, so its transactions were not imported"
      is false — it is what one foreign subscription in a dollar wallet produced. The notice comes only from
      what this pull dropped and names the rows, so it appears with the pull that dropped them.

    Only mapped accounts produce a message. An unmapped or skipped provider account's rows are dropped
    regardless of currency, so there is nothing here its owner has lost and nothing to decide; those go to
    the log, which is where the question "why is this account empty" gets answered. A **mapped** account is
    the opposite case: the user asked for it, and it will sit permanently empty with nothing to say why.

    `advisories` is that log. The unmapped case used to reach the server console only, which answered the
    question for whoever could read the console and nobody else; it now also lands in the sync card's
    record. The card/log split is unchanged — this is still not a message, because there is still nothing
    for the user to act on — but "not worth a card" was never a reason to leave it unrecorded.
    """
    rows = conn.execute(
        """
        SELECT external_account_id, provider_name, provider_currency, mapping_mode, account_id
        FROM   connection_account WHERE connection_id = ?
        """,
        (connection_id,),
    ).fetchall()
    per_transaction = currency_scope == CURRENCY_PER_TRANSACTION
    messages, unmapped = [], []
    for r in rows:
        external_account_id = r["external_account_id"]
        dropped = unsupported.get(external_account_id)
        # The stored currency where there is one, the pull's own finding otherwise — which covers an
        # account discovered mid-sync, or one whose stored value predates the column.
        stated = (r["provider_currency"] or "").strip() or dropped
        if r["mapping_mode"] in (None, "skip") or not r["account_id"]:
            # Nothing of an unmapped account is imported whatever its rows are denominated in, so the
            # stated currency is a fair note for the log under either scope.
            if stated and not currency_matches(ledger_currency, stated):
                unmapped.append(f"{external_account_id} ({stated})")
            continue
        name = r["provider_name"] or external_account_id
        if not per_transaction:
            if stated and not currency_matches(ledger_currency, stated):
                messages.append(
                    f"{name} is held in {stated}, so its transactions were not imported — every amount in "
                    f"Luma is {ledger_currency}."
                )
            continue
        # Only what this pull dropped. The account's stated currency is no guide here: one stated in the
        # ledger's currency still carries the occasional foreign row, which is exactly the row to report.
        if dropped and not currency_matches(ledger_currency, dropped):
            messages.append(
                f"Some {name} transactions are in {dropped}, so they were not imported — every amount "
                f"in Luma is {ledger_currency}."
            )
    if unmapped:
        detail = (
            f"Unmapped non-{ledger_currency} accounts, nothing imported: {', '.join(unmapped)}"
        )
        log_warning(f"[sync] connection {connection_id}: {detail}")
        _add_advisory(advisories, detail)
    return messages


def _build_account_targets(conn, connection, *, target_start: date, ledger_currency: str) -> list[dict]:
    """Which of a connection's accounts still want older data, and how far back each needs to go.

    This is the whole of the history decision, and it lives here because the database is here. An account
    is a target unless it is already known to have **no** older data (`history_complete`) or its coverage
    already reaches the requested depth. Each target carries its own `reached` and `empty_streak`, so a pull
    resumes each account exactly where that account stopped — one further along does not re-fetch what it
    holds while another catches up.

    An account that joined the connection later needs nothing special: it simply has no coverage, so it is
    a target like any other. That is what makes a separate catch-up mechanism unnecessary.

    An account denominated in a currency the ledger cannot hold is excluded, and the exclusion has to be
    here rather than left to the adapter's drop. A target that can never receive rows would spend requests
    walking a history it discards, and — worse — would come back with `coverage_start_date` set and its
    empty-window streak climbing to `history_complete`, both of which assert the account has no data over a
    range where it plainly does. That is the over-claim shape that makes duplicate detection hard-reject
    genuine transactions later (`docs/data-model.md`). No target means no coverage claim, which is the
    honest record: nothing was fetched for it, so nothing is claimed about it.
    """
    rows = conn.execute(
        """
        SELECT external_account_id, coverage_start_date, history_complete, history_empty_streak,
               provider_currency
        FROM   connection_account
        WHERE  connection_id = ? AND mapping_mode IS NOT NULL AND mapping_mode != 'skip'
               AND account_id IS NOT NULL
        """,
        (connection["id"],),
    ).fetchall()
    targets = []
    for r in rows:
        if r["history_complete"] or not currency_matches(ledger_currency, r["provider_currency"]):
            continue
        reached = r["coverage_start_date"]
        if reached and reached <= target_start.isoformat():
            continue
        targets.append({
            "external_account_id": r["external_account_id"],
            "from_date":    target_start.isoformat(),
            "reached":      reached,
            "empty_streak": r["history_empty_streak"] or 0,
        })
    return targets


def _record_sync_coverage(conn, connection, *, synced_accounts: dict, account_coverage: dict | None = None,
                          covered_through: str | None = None, drained: bool = True,
                          history_received: bool = False) -> None:
    """Advance the connection's coverage claim after a page of a pull.

    The claim covers what was received, for each account, and nothing else: coverage that overstates itself
    makes duplicate detection hard-reject genuine transactions, such as a later CSV import of a period
    nothing ever fetched. A failed sync never reaches here, so its coverage stops advancing.

    An adapter that reports `account_coverage` governs its own claims: each account records the date it
    reached, and only accounts the pull touched are written. It also reports how far forward it fetched:
    `covered_through` for every account it holds, and a `through` on an account's own entry when a window for
    that account alone reached further. The edge moves to the later of the two and never back, and not at all
    when neither is given: a pull that paused before the recent window leaves it where it was.

    One that reports none (a cursor provider) cannot say how far back it went, and the depth it was asked for
    is not evidence. `history_received` marks the page that finished its history, and each account's claim
    then starts at the oldest transaction received for it. Its trailing edge moves to today once every page
    is in (`drained`). An account still owed its history (`history_owed`) has a gap, so nothing is claimed for
    it until that is fetched (`_fetch_owed_history`).
    """
    if account_coverage is not None:
        for external_account_id, reported in account_coverage.items():
            _extend_coverage_start(conn, connection["id"], external_account_id, reported["reached"])
            conn.execute(
                """
                UPDATE connection_account SET history_complete = ?, history_empty_streak = ?
                WHERE  connection_id = ? AND external_account_id = ?
                """,
                (1 if reported.get("complete") else 0, reported.get("empty_streak", 0),
                 connection["id"], external_account_id),
            )
            through = max(filter(None, (reported.get("through"), covered_through)), default=None)
            _advance_coverage_through(conn, connection["id"], external_account_id, through)
        # A pull routinely touches accounts the walk had nothing to say about: once every account's history
        # is complete there is no walk left, yet the recent top-up still fetched current rows for all of
        # them. Their trailing edge advanced even though their start did not, and only the trailing edge is
        # written here — extending a claim that was never established is what over-claims.
        for external_account_id in synced_accounts:
            if external_account_id in account_coverage:
                continue
            _advance_coverage_through(conn, connection["id"], external_account_id, covered_through,
                                      require_start=True)
        return
    if not drained:
        return
    owed = _accounts_owed_history(conn, connection["id"])
    for external_account_id in synced_accounts:
        if external_account_id in owed:
            continue
        if history_received:
            _extend_coverage_start(conn, connection["id"], external_account_id,
                                   _oldest_received(conn, connection["id"], external_account_id))
        _advance_coverage_through(conn, connection["id"], external_account_id, date.today().isoformat(),
                                  require_start=True)


def _accounts_owed_history(conn, connection_id: str) -> set[str]:
    return {r["external_account_id"] for r in conn.execute(
        "SELECT external_account_id FROM connection_account WHERE connection_id = ? AND history_owed = 1",
        (connection_id,))}


def _oldest_received(conn, connection_id: str, external_account_id: str) -> str | None:
    """The date of the oldest transaction the connection has received for a provider account: a row in the
    ledger or its Trash, or one held in a duplicate report. None when it has received nothing. The date is the
    provider's: a row the user has dated counts at its posting date, or not at all where it has none, since
    claiming too much would refuse other sources' rows."""
    return conn.execute(
        """
        SELECT MIN(received.date) FROM (
            SELECT t.account_id, CASE WHEN t.date_source = 'manual' THEN t.posted_date ELSE t.date END AS date
            FROM   txn t JOIN import_batch b ON b.id = t.import_batch_id
            WHERE  b.connection_id = :connection_id
            UNION ALL
            SELECT json_extract(d.txn_payload_json, '$.account_id'), json_extract(d.txn_payload_json, '$.date')
            FROM   import_batch_duplicate d JOIN import_batch b ON b.id = d.batch_id
            WHERE  b.connection_id = :connection_id AND json_valid(d.txn_payload_json)
        ) received
        JOIN connection_account ca ON ca.account_id = received.account_id
        WHERE ca.connection_id = :connection_id AND ca.external_account_id = :external_account_id
        """,
        {"connection_id": connection_id, "external_account_id": external_account_id},
    ).fetchone()[0]


def _extend_coverage_start(conn, connection_id: str, external_account_id: str, start: str | None) -> None:
    if not start:
        return
    conn.execute(
        """
        UPDATE connection_account SET coverage_start_date = ?
        WHERE  connection_id = ? AND external_account_id = ?
          AND  (coverage_start_date IS NULL OR coverage_start_date > ?)
        """,
        (start, connection_id, external_account_id, start),
    )


def _advance_coverage_through(conn, connection_id: str, external_account_id: str, through: str | None, *,
                              require_start: bool = False) -> None:
    if not through:
        return
    conn.execute(
        f"""
        UPDATE connection_account
        SET    coverage_through_date = ?
        WHERE  connection_id = ? AND external_account_id = ?
          AND  (coverage_through_date IS NULL OR coverage_through_date < ?)
          {"AND coverage_start_date IS NOT NULL" if require_start else ""}
        """,
        (through, connection_id, external_account_id, through),
    )


@router.post("")
def run_sync(days: int = 0, connection_id: str = None, provider: str = None,
             full_history: bool = False, request: Request = None):
    """Announce the run, do it, and always take the announcement back down.

    The marker is set and cleared **outside** the pull's own transaction, and the bracket is a `finally`
    rather than a trailing line: a sync that raises must not leave every connection it touched looking
    permanently busy, which would disable "Sync now" until the staleness bound expired — a worse failure
    than the concurrent sync the marker exists to prevent.
    """
    # Demo data blocks bringing new data in, and a sync is the most direct form of it. Nothing should be
    # able to reach here with the marker set — a demo tenant cannot have had a connection to begin with,
    # and the paths that could create one are all refused — so this is the backstop for that reasoning
    # rather than a live case, and it belongs beside the other four gates instead of being the one
    # new-data path that assumed it could never happen.
    with get_db() as conn:
        require_no_demo_data(conn, "syncing a data provider")
        require_no_pending_restore(conn, "syncing a data provider")

    marked = _connections_in_scope(connection_id, provider)
    set_sync_running(marked, True)
    try:
        # Held, because one pull can outlast the vault's idle window between two connections' credentials.
        with crypto_service.unlock_held(request.state.user["id"]):
            return _run_sync(days=days, connection_id=connection_id, provider=provider,
                             full_history=full_history, request=request)
    finally:
        set_sync_running(marked, False)


# A connection with nothing stored to authenticate with — the state a vault reset or a restore without the
# credentials leaves — is not part of a sync by provider or of everything. It cannot be pulled, and a run
# that tried would only record the same failure again; it is already flagged `reauth_required`, which is
# what tells the user. Named by id it is still attempted, so the refusal is reported to whoever asked.
# The SQL twin of `crypto_service.connection_has_credential`.
_HAS_CREDENTIAL = "(COALESCE(credential_enc, '') != '' OR COALESCE(credential, '') != '')"


def _connections_in_scope(connection_id: str | None, provider: str | None) -> list[str]:
    """The connection ids this call will touch. Read in its own short transaction, before the pull opens
    the long one — the ids are needed to announce the run, and the pull's own connection cannot publish
    anything until it commits."""
    where, params = f"WHERE {_HAS_CREDENTIAL}", []
    if connection_id:
        where, params = "WHERE id = ?", [connection_id]
    elif provider:
        where, params = f"WHERE provider = ? AND {_HAS_CREDENTIAL}", [provider]
    with get_db() as conn:
        return [r["id"] for r in conn.execute(f"SELECT id FROM connection {where}", params).fetchall()]


def _account_for(conn, external_account_id):
    """The local account a provider account maps to, with its group's owner, which owns the rows written
    to it."""
    return conn.execute(
        f"SELECT a.id, {group_owner_sql('a.id')} AS owner_id FROM account a WHERE a.external_account_id = ?",
        (external_account_id,),
    ).fetchone()


def _checkpoint_budget(conn, connection_id: str, request_budget: dict) -> None:
    """Make a debit durable before the request it paid for is issued.

    Called by a metered adapter the moment it spends, never afterwards, because the two orderings fail
    differently and only one of them is survivable. Recording after the request loses it on a crash in
    between, so the count reads *low* and the next sync over-spends a limit whose penalty may be the
    provider cutting the connection off. Recording first can only forfeit an allowance nothing used — and
    this provider's refills, so that heals itself.
    """
    write_request_budget(conn, connection_id, request_budget)
    conn.commit()


class _SyncCards:
    """One connection's import cards for one sync, each created lazily on the first actually-inserted row
    (a no-op sync leaves no empty card): the initial historical pull → one "initial import" card; a
    routine sync (backfill already complete) → a monthly period card."""

    def __init__(self, conn, connection, initial: bool):
        self._conn = conn
        self._connection = connection
        self._initial = initial
        self._initial_card: str | None = None
        self._period_cards: dict[str, str] = {}

    def card_for(self, txn_date=None) -> str:
        """The card a row belongs on. The initial backfill keeps ONE card for the whole historical pull
        (it is a single user-visible event, not 24 monthly ones); a routine delta files each row under its
        own transaction month, so a card's label matches what it holds even when a row arrives after its
        month has rolled over."""
        if self._initial:
            if self._initial_card is None:
                self._initial_card = resolve_initial_sync_batch(self._conn, self._connection)
            return self._initial_card
        on_date = _parse_txn_date(txn_date) or date.today()
        key = on_date.strftime("%Y-%m")
        if key not in self._period_cards:
            self._period_cards[key] = resolve_sync_period_batch(self._conn, self._connection, on_date)
        return self._period_cards[key]


@dataclass
class _SyncRun:
    """What one sync call has done so far, across every connection it pulls. It outlives the call's
    database connection: the after-sync passes and the response read it once the pull has committed."""
    added: int = 0
    updated: int = 0
    removed: int = 0
    skipped: int = 0
    deduped: int = 0
    discovered: int = 0
    # Rows this sync added or advanced — the scope for the recurring rescan. Append-only within a call.
    touched_ids: list[str] = field(default_factory=list)
    # The rows among them new to the ledger, which alone can set off a rule alert.
    added_ids: set[str] = field(default_factory=set)
    # How much of `touched_ids` is already owed its rescan (`_owe_touched`).
    owed_through: int = 0
    card_added: dict[str, int] = field(default_factory=dict)  # card_id -> rows added this call
    # Per-connection diagnostic rows (`_record`), persisted at the end of the run.
    diagnostics: list[dict] = field(default_factory=list)
    # Cards that received added rows (for the post-sync dedup sweep).
    cards_touched: set[str] = field(default_factory=set)
    # card_id -> the ids of the rows added this call. The duplicate sweep is told exactly these, because a
    # connection's first backfill files every call into ONE card: swept by card, each resumption
    # re-examines everything imported so far to check what this call added, and the cost climbs with the
    # card.
    card_added_ids: dict[str, list[str]] = field(default_factory=dict)
    # card_id -> rows hard-rejected as duplicates this call.
    card_dupes: dict[str, int] = field(default_factory=dict)
    # (card_id, csv_value) -> {account_id, count, skipped}. `count` is rows that landed, `skipped` is rows
    # dropped for having no local account to land in; a source value is one or the other within a sync,
    # but a card outlives a sync and can see both once an account is mapped after the fact.
    card_accounts: dict[tuple[str, str], dict] = field(default_factory=dict)
    # card_id -> Counter of the skip buckets attributable to that card, for its headline totals. Only the
    # skips a card can *report* are here: a dropped row is nowhere else, and a refused zero-amount row is
    # on the card's rejected report, but an already-held row is in the ledger already and the card would
    # only be restating the transaction list (see `_insert_added`).
    card_skipped: dict[str, Counter] = field(default_factory=dict)
    # Cards whose duplicate report changed, to be paired again whole.
    reports_changed: set[str] = field(default_factory=set)
    # The checks owed the rows committed so far (`ingest_followups`), settled once the run is over, and how
    # much of each card's `card_added_ids` they already cover.
    followups: list[int] = field(default_factory=list)
    card_owed_through: dict[str, int] = field(default_factory=dict)


def _owe_touched(conn, run: _SyncRun, rules: "_SyncRules") -> None:
    """Record the follow-up owed for the rows touched since the last call: their recurring rescan, rule
    conflicts, the credit to the rules that categorized them, the garbled-copy check and the marketplace
    link, and, for rows new to the ledger, rule alerts and each card's duplicate sweep. Called before each
    commit, so the rows a commit makes durable are owed their follow-up in that same commit, and a sync that
    stops partway still leaves the debt for the rows it kept (see `owe_recurring_rescan` and
    `ingest_followups`)."""
    rules.rule_pass.save_credit(conn)
    fresh = run.touched_ids[run.owed_through:]
    owe_recurring_rescan(conn, fresh)
    rule_conflicts.record_for_txns(conn, fresh)
    rule_alerts.record_arrivals(conn, [i for i in fresh if i in run.added_ids])
    for card_id, ids in run.card_added_ids.items():
        run.followups.append(ingest_followups.owe(
            conn, ingest_followups.DUPLICATE_SWEEP, batch_id=card_id,
            txn_ids=ids[run.card_owed_through.get(card_id, 0):]))
        run.card_owed_through[card_id] = len(ids)
    for check in (ingest_followups.GARBLED_COPIES, ingest_followups.MARKETPLACE_LINK):
        run.followups.append(ingest_followups.owe(conn, check, txn_ids=fresh))
    run.owed_through = len(run.touched_ids)


class _CommitPoint(NamedTuple):
    """What a pull had made durable at its last commit, in memory: the run's tallies and the pull's own
    claims about the ledger. A failure before the next commit returns them to this (`_fail_pull`)."""
    run: "_SyncRun"
    cursor: str | None
    account_tally: dict
    account_reach: dict


def _commit_point(conn, run: "_SyncRun", rules: "_SyncRules", pull: "_ConnectionPull") -> _CommitPoint:
    """Commit what the pull has applied, with the follow-up it owes, and copy what describes it.

    The copy is what lets a failure discard a part-applied page whole. Rolling the database back alone
    would leave the run counting rows that no longer exist, and naming a card the rollback deleted, which
    the end of the run then writes against."""
    _owe_touched(conn, run, rules)
    conn.commit()
    return _CommitPoint(copy.deepcopy(run), pull.cursor, copy.deepcopy(pull.account_tally),
                        copy.deepcopy(pull.account_reach))


def _discard_since(conn, run: "_SyncRun", rules: "_SyncRules", pull: "_ConnectionPull",
                   committed: _CommitPoint) -> None:
    """Undo what the pull wrote since `committed`, in the database and in memory.

    A failure partway through a page has applied some of its rows, and a row's own writes can stop
    between two statements. The page's cursor was not written, so the next pull fetches the page again."""
    conn.rollback()
    rules.rule_pass.discard_credit()
    restored = copy.deepcopy(committed.run)
    for f in fields(run):
        setattr(run, f.name, getattr(restored, f.name))
    pull.cursor = committed.cursor
    pull.account_tally = copy.deepcopy(committed.account_tally)
    pull.account_reach = copy.deepcopy(committed.account_reach)


def _fail_pull(conn, run: "_SyncRun", rules: "_SyncRules", pull: "_ConnectionPull", committed: _CommitPoint,
               message: str, *, error: str | None = None, reauth_required: bool = False,
               detail: dict | None = None) -> None:
    """End a pull that raised: discard its uncommitted work, then count the failure and describe the pull.
    `error` is what the run's log says, when it differs from the card's `message`."""
    _discard_since(conn, run, rules, pull, committed)
    _record_sync_failure(conn, pull.connection["id"], message, reauth_required=reauth_required)
    _record(conn, run, pull, error=error or message, detail=detail)


def _deferred_removals(connection) -> list[str]:
    """The removals a failed pull left for this one (`connection.deferred_removals`)."""
    try:
        stored = json.loads(connection["deferred_removals"] or "[]")
    except (TypeError, ValueError):
        log_warning(f"[sync] connection {connection['id']}: unreadable deferred removals dropped")
        return []
    return [i for i in stored if isinstance(i, str)] if isinstance(stored, list) else []


def _discover_new_provider_accounts(conn, connection, adapter, app_config, credential, seen_unknown,
                                    connection_advisories) -> int:
    """Record provider accounts that showed up in the data but that this connection has never
    offered — the case of an account added on the provider's side after the connection was built.

    Sync never asks a provider what accounts it has; it matches incoming transactions to accounts
    by external id. So without this, an account added later is invisible: its transactions match
    nothing, are counted as skipped, and are dropped, with no badge and no row to explain it.

    The guard is `connection_account`, **not** whether a local account exists. Those differ in
    exactly the case that matters: a provider account the user chose to `skip` has a row but no
    local account, so keying off the account would re-fetch the provider's list on every sync
    forever. Keyed off the row, the fetch happens once per genuinely new account.

    Deliberately stops at *recording*. The mapping decision is the user's — auto-creating a local
    account is the behaviour `services/connection_mapping.py` exists to replace, and it is what
    duplicate detection needs stated rather than guessed.
    """
    if not seen_unknown:
        return 0
    known = {
        r["external_account_id"] for r in conn.execute(
            "SELECT external_account_id FROM connection_account WHERE connection_id = ?",
            (connection["id"],),
        )
    }
    if not (seen_unknown - known):
        return 0
    # One extra request, and only when an unfamiliar account actually appears. Not metered against
    # a provider's request budget: doing that would mean threading per-connection state through
    # `fetch_accounts`, which every adapter implements, to bound a call that by construction
    # happens once per new account rather than once per sync.
    offered = adapter.fetch_accounts(app_config, credential)
    record_provider_accounts(conn, connection_id=connection["id"], accounts=offered)
    newly_recorded = {a["external_account_id"] for a in offered} & (seen_unknown - known)
    if newly_recorded:
        # Recorded as well as logged: "the provider started offering an account you have not
        # mapped" is one of the two stock answers to "why did this sync import nothing", and until
        # now it was only ever visible to whoever could read the server console.
        detail = (
            f"Discovered {len(newly_recorded)} new provider account(s); their transactions are "
            f"skipped until mapped"
        )
        log_warning(f"[sync] connection {connection['id']}: {detail}")
        _add_advisory(connection_advisories, detail)
    return len(newly_recorded)


def _date_to_keep(conn, txn_id: str, t: dict) -> str:
    """The date a held row takes when its provider sends it again: the provider's, unless the user set one."""
    row = conn.execute("SELECT date FROM txn WHERE id = ? AND date_source = 'manual'", (txn_id,)).fetchone()
    return row["date"] if row else t["date"]


def _refresh_provider_fields(conn, txn_id: str, t: dict) -> None:
    """Re-stamp the provider-owned fields of a row already held, leaving the user's category, display-name
    and tag edits untouched, and a date the user set by hand.

    Shared by the two paths that learn something new about a held row — an explicit `modified`, and a
    pending row the provider re-sends once it has settled — because both revise the same facts about the
    same charge. Keeping the second one narrower than the first was a real defect rather than an economy:
    it flipped `is_pending` alone, so a row settled with no `posted_date` and kept whatever else the
    pending version said, and its `content_hash` went on describing a state the provider had already
    superseded. A provider with no pending→posted pointer reaches here rather than through the in-place
    conversion in `_insert_added`, since for it the settled charge is the same transaction id, not a new
    one pointing back."""
    # Lazy, as in `_insert_added`: core.py pulls in many services.
    from backend.routers.import_export.core import make_hash

    day = _date_to_keep(conn, txn_id, t)
    conn.execute(
        """
        UPDATE txn SET date = ?, posted_date = ?, is_pending = ?, merchant_name = ?,
                       raw_name = ?, content_hash = ?
        WHERE  id = ?
        """,
        (day, t.get("posted_date"), 1 if t["is_pending"] else 0,
         provider_merchant_name(t), t["raw_name"],
         make_hash(day, t["amount"], t["raw_name"] or t["merchant_name"] or ""), txn_id),
    )
    revise_amount(conn, txn_id, t["amount"])


def _apply_modified(conn, run: _SyncRun, t: dict, tally=None) -> None:
    """A provider-side revision to a known transaction: refresh the provider-owned fields and the content
    hash, but leave the user's category and display-name edits intact. A modification for a row we don't
    have locally (outside our window, or dedup-dropped) is ignored."""
    existing = conn.execute(
        "SELECT id FROM txn WHERE external_transaction_id = ?", (t["external_transaction_id"],),
    ).fetchone()
    if not existing:
        run.skipped += 1
        # Its own bucket rather than folded into one of `_insert_added`'s: the row is not held and never
        # was (it fell outside our window, or dedupe dropped it), so ignoring the revision is correct and
        # it is neither a blocked import nor a re-fetch.
        _bump(tally, t["external_account_id"], "skipped_not_held")
        return
    _refresh_provider_fields(conn, existing["id"], t)
    run.updated += 1
    run.touched_ids.append(existing["id"])


def _apply_removed(conn, run: _SyncRun, external_transaction_id: str) -> None:
    """The provider dropped a transaction (a canceled pending charge, or a correction): trash the local row
    so it leaves the active ledger. No-op if we never had it. Tagged so the Trash can say the bank dropped
    it — untagged, it reads as a row the user deleted."""
    moved = trash_txns(conn, [
        r["id"] for r in conn.execute(
            "SELECT id FROM txn WHERE external_transaction_id = ?", (external_transaction_id,),
        ).fetchall()
    ])
    conn.executemany(
        "UPDATE txn SET rejection_reason = 'provider_removed' WHERE id = ?", [(i,) for i in moved],
    )
    run.removed += len(moved)


@dataclass
class _ConnectionPull:
    """One connection's pull within a sync call, as `_record` describes it. The status sequence across
    drained pages is what tells whether the historical backfill actually completed or the call stopped at
    the Initial Update."""
    connection: Any
    initial: bool
    is_range_pull: bool
    started_at: str
    cursor_before: str | None
    cursor: str | None
    # The run's totals when this pull began. They are call-wide and accumulate across connections, so
    # this pull's share is a difference; `touched_ids` is append-only within a call, so its share is the
    # slice from `touched0` on.
    added0: int
    updated0: int
    removed0: int
    skipped0: int
    card_added0: dict[str, int]
    touched0: int
    pages: int = 0
    final_status: Any = None
    status_sequence: list = field(default_factory=list)
    requested_windows: list = field(default_factory=list)
    # The depth the log records: None until the adapter has bounded a fetch with it — see where it is set.
    logged_depth: int | None = None
    # Non-fatal provider problems, for the card's badge.
    connection_warnings: list[str] = field(default_factory=list)
    # Everything that is not a failure and not the user's to act on: what the provider said about our own
    # requests, and the sync layer's own "nothing could be imported because…" notices. Counted, because
    # the same remark on every request of a walk means the whole walk, not a blip. Log-only by design —
    # see `_currency_warnings` for why these are not card messages.
    connection_advisories: dict[str, dict] = field(default_factory=dict)
    # {provider account id: Counter(added/updated/skipped_*)} for this call — see `_bump`.
    account_tally: dict[str, Counter] = field(default_factory=dict)
    # Provider ids of the skipped rows this connection's cards already count (`import_batch_sync_skip`).
    counted_skips: set[str] = field(default_factory=set)
    # How far back each account actually reached on THIS call, accumulated across pages. The same figures
    # go to `connection_account`, but that row holds only the current position: it is overwritten every
    # sync, so it can answer "where is this account now" and never "what did that pull achieve". A
    # per-call record needs its own copy.
    account_reach: dict[str, dict] = field(default_factory=dict)
    cards: _SyncCards | None = None
    # Provider accounts with no local account, accumulated across pages, not per page: it feeds account
    # discovery after the drain, and an unknown account seen on page 1 must still be discovered if page 3
    # is where the drain ends.
    seen_unknown: set[str] = field(default_factory=set)
    # Resolved once the pull starts, and read by `_insert_added` for every row.
    adapter: Any = None
    dedupe: Any = None
    provider_accounts: dict = field(default_factory=dict)
    held_rows: dict = field(default_factory=dict)
    kept_out: dict = field(default_factory=dict)


def _record(conn, run: _SyncRun, pull: _ConnectionPull, *, error=None, became_complete=False,
            detail=None) -> None:
    """Describe one connection's pull, in the run's diagnostics and on the connection's card."""
    entry = {
        "connection_id":  pull.connection["id"],
        "provider":       pull.connection["provider"],
        "institution":    pull.connection["institution"],
        # What the run reports it as; the log row keeps `institution` (`services/connection_names.py`).
        "name":           connection_display_name(pull.connection["institution"],
                                                  pull.connection["nickname"]),
        "started_at":     pull.started_at,
        "finished_at":    _utcnow_iso(),
        "mode":           "initial" if pull.initial else "routine",
        # A routine pull that reports its windows is described by them. SimpleFIN picks its own
        # from its last top-up, so the depth handed to it would state a reach nothing went to.
        "days_requested": None if pull.requested_windows and not pull.is_range_pull else pull.logged_depth,
        "cursor_before":  _cursor_fingerprint(pull.cursor_before),
        "cursor_after":   _cursor_fingerprint(pull.cursor),
        "pages":          pull.pages,
        "added":          run.added - pull.added0,
        "updated":        run.updated - pull.updated0,
        "removed":        run.removed - pull.removed0,
        "skipped":        run.skipped - pull.skipped0,
        "status_sequence": list(pull.status_sequence),
        "final_status":   pull.final_status,
        "became_complete": became_complete,
        "error":          error,
        # What the provider itself said about a failure, beside the readable `error`.
        "detail":         detail,
        # The card shows only `warnings`, and only the most recent pull's. The log keeps both
        # lists per call, which is what makes "it started failing three syncs ago" answerable.
        "warnings":       list(pull.connection_warnings),
        "advisories":     list(pull.connection_advisories.values()),
        # Row counts per account, merged with the depth each one reached on this call. They are
        # kept in one structure because they answer one question together: an account with no
        # rows and no advance is idle, one with no rows but a moved frontier genuinely had
        # nothing in the window, and telling those apart is the whole point of a per-account
        # breakdown. Accounts appear here if they had either.
        #
        # This is the *only* copy of the skip breakdown. The connection-level totals used to be
        # stored beside it as their own columns, which is to say the row stored sums of another
        # column in the same row — and the one bucket that never got a column had to be
        # reconstructed by subtracting the others in the browser, so adding a bucket silently
        # corrupted it. Every consumer now sums these on read (`_skipped_breakdown`).
        "account_counts": {
            a: {**dict(pull.account_tally.get(a) or {}), **(pull.account_reach.get(a) or {})}
            for a in {*pull.account_tally, *pull.account_reach}
        },
        # Where the rows went, and what was asked for to get them — the two facts a reader needs
        # to reconcile this row against the history page and against the provider's own limits.
        "card_counts":      _card_counts(conn, run.card_added, pull.card_added0),
        "requested_windows": list(pull.requested_windows),
        # The rows this connection added or revised, for the connection card's "review what
        # just arrived" report. `touched_ids` is exactly added + advanced-pending + modified,
        # and deliberately excludes `removed`, which trashes rows: a report cannot show them, and
        # offering to categorize a row that has left the ledger would be nonsense. Consumed only by
        # the connection summary; the log does not store it (see `_record_connection_last_sync`).
        "row_ids":          run.touched_ids[pull.touched0:],
    }
    run.diagnostics.append(entry)
    # The durable half, written now rather than with the log at the end of the run: the log is
    # best-effort and its write is swallowed on failure, while this is what the connection card
    # reads. Both are built from `entry`, so one call can only ever be described one way.
    _record_connection_last_sync(conn, entry)


@dataclass(frozen=True)
class _SyncRules:
    """The categorization inputs every inserted row is matched against. Rules are stable across a sync, so
    they are loaded once (`_load_sync_rules`)."""
    # A sync captures the same evidence shape an import does (`capture_fields`), so a `match_source_text`
    # rule sees a synced row's evidence as it sees an imported one's; otherwise the same rule would behave
    # differently by how the row arrived.
    rule_pass: RulePass
    unflagged_owner_ids: set


def _load_sync_rules(conn) -> _SyncRules:
    return _SyncRules(rule_pass=RulePass(conn), unflagged_owner_ids=owners_not_flagging(conn))


class _IncomingRow(NamedTuple):
    """What an incoming row is, once `_vet_incoming` has read it: the fields both the refusal and the
    insert write, and the duplicate ladder's verdict on it."""
    merchant_name: str | None
    source_label: str
    evidence_json: str | None
    content_hash: str
    verdict: Any
    held: Any  # the record an earlier sync's refusal left for this transaction, if any


def _counted_skips(conn, connection_id: str) -> set[str]:
    return {r["external_transaction_id"] for r in conn.execute(
        "SELECT s.external_transaction_id FROM import_batch_sync_skip s JOIN import_batch b ON b.id = s.batch_id "
        "WHERE b.connection_id = ?", (connection_id,))}


def _count_skip(conn, pull: _ConnectionPull, card_id: str, t: dict) -> None:
    """Record that a card counts this skipped row. The provider sends it again on every overlapping pull, and
    it is in no ledger to be found in, so without the record each pull would count it as another row."""
    pull.counted_skips.add(t["external_transaction_id"])
    conn.execute("INSERT OR IGNORE INTO import_batch_sync_skip (batch_id, external_transaction_id) VALUES (?, ?)",
                 (card_id, t["external_transaction_id"]))


def _skip_unmapped(conn, run: _SyncRun, pull: _ConnectionPull, t: dict) -> None:
    """A row whose provider account has no local account: counted, noted for discovery, and recorded on
    the card as a skipped source account, once however often it is received."""
    run.skipped += 1
    known = pull.provider_accounts.get(t["external_account_id"]) or {}
    # Split where it is counted, because the two carry opposite meanings and only one is worth
    # a reader's attention. `skip` is a decision the user made and the sync is honouring; every
    # other case — a row awaiting a mapping decision, or an account the provider added since —
    # is a gap, and one the "N to map" badge already reports from `connection_account`. Folding
    # them into a single count is what made a correctly-configured connection report a problem
    # on every sync, permanently, with nothing the user could do to clear it.
    _bump(pull.account_tally, t["external_account_id"],
          "skipped_by_choice" if known.get("mapping_mode") == "skip"
          else "skipped_unknown_account")
    # Noted rather than merely counted: an id with no local account is either an account the
    # user skipped or one the provider has added since — and only the second is worth acting
    # on. `_discover_new_provider_accounts` tells them apart after the page is applied.
    pull.seen_unknown.add(t["external_account_id"])
    if t["external_transaction_id"] in pull.counted_skips:
        return
    # Recorded on the card as a skipped source account, in exactly the shape a CSV import
    # writes for a source value the user chose not to map (`was_skipped = 1` plus the row
    # count it dropped). Without this the card lists only the accounts that contributed rows,
    # so a connection's card cannot answer "what arrived and where did it go" the way a file's
    # card already does — the accounts with nothing to show are the ones the question is about.
    #
    # The card is resolved here, which means a pull whose only content is skipped rows still
    # creates one. Same call `_refuse_zero_amount` makes, for the same reason: a sync
    # that received data and imported none of it has something to tell the user, and a card is
    # the only surface that says so per account.
    #
    # The label falls back to the opaque provider id for an account this connection has never
    # recorded — a provider-side addition, discovered only after the page is applied. That is
    # the honest name: at the moment these rows were dropped, nothing here knew any other.
    card_id = pull.cards.card_for(t["date"])
    _count_skip(conn, pull, card_id, t)
    entry = run.card_accounts.setdefault(
        (card_id, known.get("label") or t["external_account_id"]),
        {"account_id": None, "count": 0, "skipped": 0},
    )
    entry["skipped"] += 1
    # The card's own headline count, in the CSV vocabulary: `account_skipped_count` already
    # means "rows dropped because their account had no destination" on a file card, and this
    # is the same fact. Both kinds of no-destination row land in it — the card reports what
    # arrived and where it went, and on that question the reason is the per-account chip's
    # business, not the headline's.
    _bump(run.card_skipped, card_id, "account_skipped")


def _refuse_zero_amount(conn, run: _SyncRun, pull: _ConnectionPull, t: dict) -> None:
    """A $0 row from a provider whose zero-amount rows are refused: counted, and reported on the card
    exactly as a rejected CSV row is, rather than silently dropped — which is also why the card is
    resolved here: a sync whose only content is refusals still has something to tell the user.
    (Tentative: if an otherwise-empty card proves more noise than signal in practice, suppressing it is
    the intended alternative — see the doc.)"""
    run.skipped += 1
    # Its own bucket, never folded into the no-destination ones: those are about an account
    # with nowhere to put rows, and a refusal we chose is routine. Rides in `account_counts`.
    _bump(pull.account_tally, t["external_account_id"], "skipped_zero_amount")
    if t["external_transaction_id"] in pull.counted_skips:
        return
    card_id = pull.cards.card_for(t["date"])
    _count_skip(conn, pull, card_id, t)
    record_sync_zero_amount_rejection(
        conn, batch_id=card_id, txn=t,
        source_label=pull.dedupe.label_by_external.get(
            t["external_account_id"], t["external_account_id"]),
    )
    # Counted toward the card's `skipped_count` but NOT its `account_skipped_count`: the row's
    # account had a destination, so this is a rejected row, and the card already reports it as
    # one. `record_sync_zero_amount_rejection` keeps the rejected-row half of the summary.
    _bump(run.card_skipped, card_id, "rejected")
    # Deliberately not added to `cards_touched`: that drives the post-sync duplicate sweep,
    # and nothing was inserted for it to examine.


def _advance_pending(conn, run: _SyncRun, pull: _ConnectionPull, t: dict) -> bool:
    """Pending → posted: when this posted transaction supersedes a pending row we already hold, convert
    that row in place (new posted id + refreshed provider fields), preserving its category/name edits,
    tags, card, and identity — rather than trashing the pending (via the matching `removed`) and
    inserting a fresh posted row. Returns whether it did. Processing all `added` before all `removed`
    (`_run_sync`) makes the subsequent removed of the pending id a no-op, since its provider id has
    changed to the posted one.

    A row the user put in the Trash is converted there and stays there, or its posted version would come back as
    a new charge. One the provider itself dropped is over, and what posts is taken as new."""
    from backend.routers.import_export.core import make_hash  # lazy, as in `_vet_incoming`

    pending_id = t.get("pending_external_transaction_id")
    if not pending_id:
        return False
    pend = conn.execute(
        "SELECT id FROM txn WHERE external_transaction_id = ?"
        " AND (trashed_at IS NULL OR rejection_reason IS NOT 'provider_removed')",
        (pending_id,),
    ).fetchone()
    if not pend:
        return False
    day = _date_to_keep(conn, pend["id"], t)
    content_hash = make_hash(day, t["amount"], t["raw_name"] or t["merchant_name"] or "")
    conn.execute(
        """
        UPDATE txn SET external_transaction_id = ?, date = ?, posted_date = ?,
                       is_pending = ?, merchant_name = ?, raw_name = ?, content_hash = ?
        WHERE  id = ?
        """,
        (t["external_transaction_id"], day, t.get("posted_date"),
         1 if t["is_pending"] else 0, provider_merchant_name(t), t["raw_name"], content_hash,
         pend["id"]),
    )
    revise_amount(conn, pend["id"], t["amount"])
    run.updated += 1
    _bump(pull.account_tally, t["external_account_id"], "updated")
    run.touched_ids.append(pend["id"])
    return True


def _settle_already_held(conn, run: _SyncRun, pull: _ConnectionPull, t: dict) -> bool:
    """A row the ledger already holds under this provider id: a held pending row that has settled gets
    its provider fields refreshed, and anything else is counted as already held. Returns whether the row
    was held."""
    existing = conn.execute(
        """
        SELECT t.id, t.is_pending, b.connection_id AS source_connection_id
        FROM   txn t LEFT JOIN import_batch b ON b.id = t.import_batch_id
        WHERE  t.external_transaction_id = ?
        """,
        (t["external_transaction_id"],),
    ).fetchone()
    if not existing:
        return False
    if existing["is_pending"] and not t["is_pending"]:
        _refresh_provider_fields(conn, existing["id"], t)
        run.updated += 1
        _bump(pull.account_tally, t["external_account_id"], "updated")
        run.touched_ids.append(existing["id"])
        return True
    run.skipped += 1
    # Routine — the incremental overlap re-asks for days already held, a resumed backfill
    # re-covers its windows, and a restore puts this connection's own rows back before its
    # next pull. Only a row another connection brought in is a contradiction, and that is
    # the signal `sync_outcome` reads (see `unexplained_already_held`).
    #
    # Deliberately not attributed to a card, and deliberately not allowed to create one.
    # The other two skips are reported on a card because a card is the only place they
    # appear at all — a dropped row is nowhere, a refused row is in no ledger. This row IS
    # in the ledger; a card entry would restate what the transaction list already shows.
    # It is also the single most routine event a sync has (every top-up re-asks for recent
    # days on purpose), so resolving a card here would mint an empty one every month.
    _bump(pull.account_tally, t["external_account_id"], "skipped_already_held")
    # Counted apart, not derived by subtraction: a row whose card belongs to a different
    # connection is the only kind that can mean a transaction-id collision. A card with no
    # connection is this account's data from a connection since removed, which a reconnect
    # re-offers innocently. Storing it directly is the same rule the skip breakdown already
    # follows — a bucket recovered by subtracting the others is silently corrupted by the
    # next bucket anyone adds.
    source = existing["source_connection_id"]
    if source is not None and source != pull.connection["id"]:
        _bump(pull.account_tally, t["external_account_id"], "skipped_held_by_other_connection")
    return True


def _vet_incoming(pull: _ConnectionPull, t: dict, acc) -> _IncomingRow:
    """Read a row new to the ledger into the fields it would be written with, and run it through the
    same duplicate ladder a CSV import runs."""
    # Lazy import: content_hash uses the same helper CSV import does, kept as the single source of
    # truth. core.py is heavy and imports many services, so pull it in only when a sync actually runs.
    from backend.routers.import_export.core import make_hash

    merchant_name = provider_merchant_name(t)
    # The fallback is the provider's opaque account id, and it reaching a card means two lookups
    # disagreed: `_account_for` resolved this row to a local account through the durable
    # `account.external_account_id`, while `label_by_external` — built from `connection_account`,
    # per connection — had no entry for it. The row imports correctly either way; only its source
    # label is unreadable, which is why this records rather than refuses.
    #
    # Recorded as an **advisory**, not a warning: advisories are log-only, and this is a developer
    # diagnostic about Luma's own bookkeeping that the user cannot act on — `last_sync_warnings`
    # is shown on the card and must stay for things they can. Observed once on a connection whose
    # `connection_account` rows were missing for reasons that could not be recovered afterwards
    # (the connection was deleted, cascading them away), so this exists to make a recurrence
    # diagnosable rather than to assert a cause.
    source_label = pull.dedupe.label_by_external.get(t["external_account_id"])
    if source_label is None:
        source_label = t["external_account_id"]
        _add_advisory(
            pull.connection_advisories,
            "A transaction was imported for a provider account this connection has no record of, "
            "so its import card shows the raw provider id as the source. The row itself landed in "
            "the right account.",
            context=f"external_account_id={t['external_account_id']} account_id={acc['id']}",
        )
    evidence_json = build_sync_evidence(
        t, source_label=source_label, captured_fields=pull.dedupe.captured_fields,
    )
    content_hash = make_hash(t["date"], t["amount"], t["raw_name"] or t["merchant_name"] or "")
    txn_payload = {
        "merchant_name": merchant_name,
        "display_name": merchant_name or t["raw_name"],
        "raw_name": t["raw_name"],
        "import_evidence": json.loads(evidence_json) if evidence_json else None,
    }

    # The same ladder a CSV import runs. Before this, a sync only checked provider-transaction-id
    # idempotence, which by construction can never see a row that arrived from another source —
    # so a charge already imported from a CSV came back as a second copy on a different account.
    verdict = evaluate_duplicate(
        context=pull.dedupe.context,
        receiving_account_id=acc["id"],
        csv_value=source_label,
        content_hash=content_hash,
        parsed_date=t["date"],
        amount=t["amount"],
        scope_id=pull.dedupe.context.scope_id_for(acc["id"], source_label),
        txn_payload=txn_payload,
        posted_date=t.get("posted_date"),
    )
    return _IncomingRow(merchant_name, source_label, evidence_json, content_hash, verdict,
                        held=pull.held_rows.get(t["external_transaction_id"]))


def _refuse_duplicate(conn, run: _SyncRun, pull: _ConnectionPull, t: dict, acc, row: _IncomingRow) -> None:
    """A row the duplicate ladder hard-rejects: recorded in a card's duplicate report, never inserted."""
    if row.held:
        # Refused by an earlier sync and refused again: one transaction, so one record, and nothing
        # new received. No card is resolved, for the reason `_settle_already_held` gives.
        record_sync_duplicate(
            conn, batch_id=row.held[0], txn=t, merchant_name=row.merchant_name,
            content_hash=row.content_hash, evidence_json=row.evidence_json, verdict=row.verdict,
            account_id=acc["id"], source_label=row.source_label, held=row.held,
        )
        run.reports_changed.add(row.held[0])
        run.skipped += 1
        _bump(pull.account_tally, t["external_account_id"], "skipped_already_held")
        return
    card_id = pull.cards.card_for(t["date"])
    # Recorded, not discarded: the payload lands in the card's duplicate report where the
    # existing "Import anyway" and Restore actions govern it, exactly as for a CSV.
    pull.held_rows[t["external_transaction_id"]] = record_sync_duplicate(
        conn, batch_id=card_id, txn=t, merchant_name=row.merchant_name,
        content_hash=row.content_hash, evidence_json=row.evidence_json, verdict=row.verdict,
        account_id=acc["id"], source_label=row.source_label,
    )
    run.deduped += 1
    run.cards_touched.add(card_id)
    run.reports_changed.add(card_id)
    run.card_dupes[card_id] = run.card_dupes.get(card_id, 0) + 1


def _insert_row(conn, run: _SyncRun, rules: _SyncRules, pull: _ConnectionPull, t: dict, acc,
                row: _IncomingRow) -> None:
    """Insert a row new to the ledger, categorized by the rules, and count it on its card."""
    card_id = pull.cards.card_for(t["date"])
    if row.held:
        # What it was refused for is gone, so it comes in and the record of its refusal goes. The
        # card's counts move with the rest of this sync's, when they are written.
        remove_held_row(conn, row.held)
        run.reports_changed.add(row.held[0])
        del pull.held_rows[t["external_transaction_id"]]
        run.card_dupes[row.held[0]] = run.card_dupes.get(row.held[0], 0) - 1

    result = rules.rule_pass.categorize(
        conn, t["merchant_name"], t["raw_name"], t["amount"], owner_id=acc["owner_id"], account_id=acc["id"],
        source_text=rules.rule_pass.source_text(row.evidence_json),
    )
    effects      = decide_rule_effects(result, NOTHING_PROTECTED)    # a new row: nothing set by hand
    cat_id       = effects.category_id
    rule_tag_ids = result.get("tag_ids", []) if isinstance(result, dict) else []
    name_effects = rule_scalar_effects(effects, fallback_name=row.merchant_name or t["raw_name"])
    display_name = name_effects["display_name"]
    display_name_source = "rule" if name_effects["renamed_by_rule"] else "import"
    verdict = row.verdict
    txn_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO txn
            (id, external_transaction_id, account_id, category_id, category_source,
             amount, merchant_name, display_name, raw_name, date, posted_date, is_pending,
             display_name_source, content_hash, import_evidence_json, import_batch_id,
             suspect_duplicate_of, suspect_duplicate_reason, needs_review)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        # A rule is the only thing that can categorize a synced row, so its provenance is `rule`
        # whenever a category was set — the same stamp the CSV import writes, which is what the
        # row's "Categorized by" line reads.
        (txn_id, t["external_transaction_id"], acc["id"], cat_id,
         "rule" if cat_id else None, t["amount"],
         row.merchant_name, display_name, t["raw_name"], t["date"], t.get("posted_date"),
         1 if t["is_pending"] else 0, display_name_source, row.content_hash, row.evidence_json, card_id,
         verdict.suspect_of if verdict.soft_flag else None,
         verdict.reason_key if verdict.soft_flag else None,
         0 if acc["owner_id"] in rules.unflagged_owner_ids else 1),
    )
    sync_rule_tags_for_transaction(conn, txn_id, rule_tag_ids)
    rules.rule_pass.credit(result, t["date"])
    run.added += 1
    _bump(pull.account_tally, t["external_account_id"], "added")
    run.touched_ids.append(txn_id)
    run.added_ids.add(txn_id)
    run.cards_touched.add(card_id)
    run.card_added[card_id] = run.card_added.get(card_id, 0) + 1
    run.card_added_ids.setdefault(card_id, []).append(txn_id)
    entry = run.card_accounts.setdefault(
        (card_id, row.source_label), {"account_id": acc["id"], "count": 0, "skipped": 0})
    entry["account_id"] = acc["id"]
    entry["count"] += 1
    entry.setdefault("dates", set()).add(t["date"])


def _insert_added(conn, run: _SyncRun, rules: _SyncRules, pull: _ConnectionPull, t: dict) -> bool:
    """Apply one `added` transaction, returning whether it was inserted. Each outcome is its own helper,
    tried in this order. Idempotent on provider id: a row we already have advances pending state instead
    of duplicating. A card is resolved (and created) only by an outcome the card reports, so a no-op sync
    leaves no empty card.

    The pull's `account_tally` is this connection's per-account bookkeeping (see `_bump`). It is what
    lets the card distinguish the one skip that means data was lost from the two that are routine."""
    acc = _account_for(conn, t["external_account_id"])
    if not acc:
        _skip_unmapped(conn, run, pull, t)
        return False
    # Refused before any lookup or write, so a $0 row from a rejecting provider never touches
    # ledger state. See the zero-amount invariant in this module's docstring for why the answer
    # differs by provider, and `services/source_capabilities.py` for the rule that decides it.
    if rejects_zero_amount(pull.adapter.zero_amount_rows) and t["amount"] == 0:
        _refuse_zero_amount(conn, run, pull, t)
        return False
    if _advance_pending(conn, run, pull, t) or _settle_already_held(conn, run, pull, t):
        return False
    if data_problems.is_kept_out(pull.kept_out, t):
        # A bad copy the user removed, sent again unchanged (`docs/data-model.md` → *Data problems*).
        run.skipped += 1
        _bump(pull.account_tally, t["external_account_id"], "skipped_bad_copy")
        return False
    row = _vet_incoming(pull, t, acc)
    if row.verdict.hard_reject:
        _refuse_duplicate(conn, run, pull, t, acc, row)
        return False
    _insert_row(conn, run, rules, pull, t, acc, row)
    return True


def _fetch_owed_history(conn, run: _SyncRun, rules: _SyncRules, pull: _ConnectionPull, *, app_config: dict,
                        credential: str, ledger_currency: str, request_budget: dict) -> None:
    """Fetch the history of accounts mapped after the change feed had passed it (`history_owed`).

    Asked for by date range, one account at a time, which leaves the cursor where it is. Reading the feed again
    from its start would need no second request shape, but would lose the removals and corrections made since the
    cursor, and bring back transactions of every account that the user had permanently deleted. Run once the
    feed is drained, so that whatever changes afterwards is still to come from it.

    A failure is a warning: the rows the sync brought stand, and the account stays owed for the next one."""
    connection_id = pull.connection["id"]
    if not (pull.adapter.has_cursor and pull.adapter.can_refetch):
        return
    today = date.today()
    # An account mapped while this sync was running is not among those it was set up for, and waits.
    for external_account_id in sorted(_accounts_owed_history(conn, connection_id) & set(pull.dedupe.label_by_external)):
        # Committed first, since nothing may be held open across a provider call.
        committed = _commit_point(conn, run, rules, pull)
        try:
            answer = pull.adapter.fetch_records(
                app_config, credential, external_account_id=external_account_id,
                start=today - timedelta(days=pull.adapter.max_history_days), end=today,
                request_budget=request_budget,
                budget_checkpoint=functools.partial(_checkpoint_budget, conn, connection_id, request_budget),
            )
            # The provider's record call does not judge currency, as its sync call does.
            foreign: dict[str, str] = {}
            for record in answer["records"]:
                t = record["row"]
                if currency_matches(ledger_currency, t.get("currency")):
                    _insert_added(conn, run, rules, pull, t)
                else:
                    foreign[external_account_id] = str(t.get("currency"))
            for w in _currency_warnings(
                conn, connection_id, foreign, ledger_currency,
                pull.connection_advisories, currency_scope=pull.adapter.currency_scope,
            ) if foreign else []:
                if w not in pull.connection_warnings:
                    pull.connection_warnings.append(w)
            if answer["complete"]:
                conn.execute("UPDATE connection_account SET history_owed = 0 "
                             "WHERE connection_id = ? AND external_account_id = ?",
                             (connection_id, external_account_id))
                _extend_coverage_start(conn, connection_id, external_account_id,
                                       _oldest_received(conn, connection_id, external_account_id))
                _advance_coverage_through(conn, connection_id, external_account_id, today.isoformat(),
                                          require_start=True)
        except Exception as e:
            _discard_since(conn, run, rules, pull, committed)
            log_warning(f"[sync] history not fetched for an account of connection {connection_id}: {e}")
            label = pull.dedupe.label_by_external[external_account_id]
            pull.connection_warnings.append(
                f"Earlier transactions for {label} were not fetched. The next sync will try again: {e}")


def _run_sync(days: int = 0, connection_id: str = None, provider: str = None,
              full_history: bool = False, request: Request = None):
    # `days` is the provider fetch depth (`days_requested`): <= 0 means "as far back as this provider
    # goes", a positive value bounds it (the user's shallower window). `connection_id` scopes the sync to
    # one connection so a just-connected bank's backfill doesn't re-pull the others; `provider` scopes it to
    # one data source, which matters once a metered provider is connected alongside an unmetered one —
    # syncing one card should not spend another provider's request budget.
    #
    # `full_history` distinguishes "fetch everything available" (the initial backfill, and Fetch more
    # history) from a routine top-up. They were previously told apart by `days <= 0`, which both send, so a
    # routine sync looked like a deep range pull: harmless for a cursor provider whose maintained window
    # really does span that range, but for a range-pull provider it is both a false coverage claim and a
    # re-fetch of the whole history on every sync.
    run = _SyncRun()
    synced_statuses: list = []               # each synced connection's final update_status
    more_to_poll: list[bool] = []            # per connection: is there more to deliver by polling now?
    paused: list[dict] = []                  # connections that stopped early and will resume on a later sync
    warned: list[dict] = []                  # connections that synced but reported a partial problem

    _SELECT_CONNECTIONS = (
        "SELECT id, provider, external_id, credential, credential_enc, institution, nickname, "
        "transactions_cursor, deferred_removals, paging_start_cursor, initial_sync_complete, "
        "provider_request_budget, "
        "realtime_balances FROM connection"
    )

    with get_db() as conn:
        if connection_id:
            connections = conn.execute(f"{_SELECT_CONNECTIONS} WHERE id = ?", (connection_id,)).fetchall()
        elif provider:
            connections = conn.execute(
                f"{_SELECT_CONNECTIONS} WHERE provider = ? AND {_HAS_CREDENTIAL}", (provider,)).fetchall()
        else:
            connections = conn.execute(f"{_SELECT_CONNECTIONS} WHERE {_HAS_CREDENTIAL}").fetchall()

        # Syncing decrypts each connection's credential under the workspace DEK, so the vault must be
        # unlocked. Fail the whole sync up front rather than silently skipping every connection in the loop.
        if connections and not crypto_service.is_unlocked(request.state.user["id"]):
            raise HTTPException(status_code=423, detail={
                "code": "vault_locked",
                "message": "Unlock the vault to sync.",
            })

        sync_rules = _load_sync_rules(conn)

        account_for = functools.partial(_account_for, conn)

        for connection in connections:
            initial = not connection["initial_sync_complete"]
            pull = _ConnectionPull(
                connection=connection,
                initial=initial,
                # A RANGE PULL is a call that asked for bounded history and drained it — the first
                # backfill, and equally "Fetch more history" on an already-complete connection. Declared by
                # the caller rather than inferred from `days`, which a routine top-up sends identically.
                is_range_pull=initial or full_history,
                started_at=_utcnow_iso(),
                cursor_before=connection["transactions_cursor"],
                cursor=connection["transactions_cursor"],
                added0=run.added, updated0=run.updated, removed0=run.removed, skipped0=run.skipped,
                card_added0=dict(run.card_added),
                touched0=len(run.touched_ids),
                cards=_SyncCards(conn, connection, initial),
            )
            # A metered adapter's spend record, handed down mutable and written back in the `finally` below
            # whatever happens to the pull. Unreadable JSON resets to empty rather than failing the sync —
            # the cost is one over-generous allowance, where refusing to sync at all would leave a
            # connection permanently stuck behind a corrupt diagnostic field.
            try:
                request_budget = json.loads(connection["provider_request_budget"] or "{}")
            except (TypeError, ValueError):
                request_budget = {}
            if not isinstance(request_budget, dict):
                request_budget = {}
            backfill_complete = True
            drained = False
            resume_later = False
            account_coverage: dict | None = None
            days_requested = ALL_HISTORY_DAYS
            # The previous connection's closing writes land here, so a failure in this one cannot take them
            # with it.
            committed = _commit_point(conn, run, sync_rules, pull)
            try:
                pull.adapter = get_adapter(connection["provider"])
                # Resolved per connection rather than hoisted out of the loop: a sync is a long operation
                # and re-reading is one indexed lookup, whereas a stale value would silently judge later
                # connections against the currency the ledger had when the run started.
                ledger_currency = get_ledger_currency(conn)
                days_requested = _resolve_fetch_depth(pull.adapter, days=days, is_range_pull=pull.is_range_pull)
                # A cursor provider's routine top-up asks for what changed since the cursor, so the log
                # leaves the depth out rather than state one nothing was fetched to.
                if pull.is_range_pull or not pull.adapter.has_cursor:
                    pull.logged_depth = days_requested
                pull.dedupe = build_connection_dedupe(conn, connection, pull.adapter)
                # Every provider account's label and mapping decision, including the ones `dedupe` drops.
                # Read alongside it because both are per-connection and both describe source accounts;
                # kept separate because they answer opposite questions — dedupe needs the accounts that
                # have a destination, reporting needs the ones that do not.
                pull.provider_accounts = provider_account_index(conn, connection["id"])
                pull.held_rows = held_rows_by_provider_id(conn, connection["id"])
                pull.counted_skips = _counted_skips(conn, connection["id"])
                pull.kept_out = data_problems.kept_out_rows(conn)
                # A provider with no app-level credential resolves to an empty config rather than a missing
                # one — "unconfigured" is its permanent normal state, not a setup step left undone.
                app_config = {} if not pull.adapter.requires_app_config else resolve_app_config(
                    request.state.user, connection["provider"]
                )
                if app_config is None:
                    message = "This data provider has no configured app credentials."
                    log_warning(
                        f"[sync] skipping connection {connection['id']}: provider "
                        f"{connection['provider']!r} has no configured app credentials"
                    )
                    _record_sync_failure(conn, connection["id"], message)
                    _record(conn, run, pull, error="no configured app credentials")
                    continue
                credential = crypto_service.decrypt_connection_credential(
                    request.state.user, connection["provider"], connection["external_id"],
                    connection["credential"], connection["credential_enc"],
                )
                # **A page at a time, applied and committed before the next fetch.**
                #
                # The provider call is the slow part of a sync — a walking provider can spend a minute in
                # one request and does many of them — and holding the write transaction across it is what
                # made the rest of the app unusable while a sync ran: SQLite serializes writers, so every
                # other request that writes waited out the busy timeout and then failed outright. Committing
                # per page collapses that hold from minutes to milliseconds.
                #
                # It also bounds what a failure can discard. A pull used to roll back entirely, so failing
                # on the last window of a walk threw away every row before it *and* the metered requests
                # spent to fetch them; now a failure costs one page, which `_fail_pull` discards whole.
                #
                # `removed` is the one thing that cannot be applied per page. Processing every `added`
                # before any `removed` is what converts a pending→posted pair in place rather than trashing
                # and re-adding it (see `_insert_added`), and that pair can straddle a page boundary — so
                # removals accumulate across the drain and are applied once it finishes. They are rare and
                # tiny next to `added`, so deferring them costs nothing that matters. The ones the provider
                # reported are stored with the cursor (`deferred_removals`), because it will not report them
                # again: a failure before the drain finishes leaves them for the next pull.
                reported_removed: list[str] = _deferred_removals(connection)
                page_removed: list = list(reported_removed)
                # Where the unfinished run of pages began: the stored start when an earlier sync left one
                # unfinished, otherwise the cursor this pull starts from. A run whose data changed under it
                # is fetched again from here (`ProviderFeedChanged`). The removals it already reported are
                # kept, since one stated is final; the run reports them again, so they are de-duplicated.
                stored_start = connection["paging_start_cursor"]
                paging_start = pull.cursor if stored_start is None else (stored_start or None)
                restarts = 0
                # Accounts whose rows are being discarded for being in another currency, remembered for the
                # whole drain. The adapter keeps them out of the coverage *it* reports, but it can only
                # speak for the page it just fetched — an account whose rows were dropped on page 1 appears
                # in page 3's coverage as an ordinary account that simply had no activity. Only the caller
                # spans the pages, so only the caller can keep the claim off it for the rest of the pull.
                unsupported_accounts: set[str] = set()
                pending_since = oldest_held_pending_date(conn, connection["id"])
                for _ in range(_MAX_PAGES_PER_CALL):
                    # Nothing may be held open across the fetch below. This is the commit the restructure
                    # exists for.
                    committed = _commit_point(conn, run, sync_rules, pull)
                    # Re-derived per page, from coverage this loop just committed, because that is what a
                    # walking adapter resumes from. Built once per connection it would freeze at the depths
                    # held before the first page, and every later page would re-fetch the same window
                    # forever. Only a range pull asks for history; a routine top-up passes none, which is
                    # what tells the adapter to fetch its recent window instead.
                    account_targets = _build_account_targets(
                        conn, connection, target_start=date.today() - timedelta(days=days_requested),
                        ledger_currency=ledger_currency,
                    ) if pull.is_range_pull else None
                    try:
                        page = pull.adapter.fetch_transactions_sync(
                            app_config, credential, cursor=pull.cursor, days_requested=days_requested,
                            account_targets=account_targets, ledger_currency=ledger_currency,
                            request_budget=request_budget,
                            # False on the first call, True on every page after it — see the contract. Some
                            # work belongs to a pull rather than a page and must not repeat per page.
                            continuing=pull.pages > 0,
                            budget_checkpoint=functools.partial(
                                _checkpoint_budget, conn, connection["id"], request_budget),
                            pending_since=pending_since,
                        )
                    except ProviderFeedChanged as e:
                        # Committed at once, so that a pull which then gives up leaves the next sync asking
                        # from the run's start too: asked again, the cursor that failed fails again.
                        pull.cursor = paging_start
                        conn.execute("UPDATE connection SET transactions_cursor = ? WHERE id = ?",
                                     (paging_start, connection["id"]))
                        committed = _commit_point(conn, run, sync_rules, pull)
                        restarts += 1
                        if restarts > _MAX_PAGING_RESTARTS:
                            raise
                        log_warning(f"[sync] connection {connection['id']}: fetching the run of pages again "
                                    f"from its start: {e}")
                        _add_advisory(pull.connection_advisories, "The provider's data changed while its "
                                      "pages were being fetched, so they were fetched again from the start")
                        continue
                    reported_removed.extend(page["removed"])
                    page_removed.extend(page["removed"])
                    # A provider that cannot report removals lists what it returned whole instead; a held
                    # pending row missing from such a listing is paired with its replacement here, before
                    # the page is applied, or removed with the rest after the drain.
                    page_removed.extend(settle_vanished_pending(
                        conn, connection["id"], page["added"], page.get("complete_listings"),
                        account_for=account_for,
                    ))
                    record_listed_accounts(conn, connection["id"], page.get("complete_listings"))
                    record_provider_balances(conn, page.get("balances"), account_for)
                    pull.cursor = page["next_cursor"]
                    pull.final_status = page["update_status"]
                    # Defaulted rather than required so an adapter written before this field still reads as
                    # "done when the status says so", which is what it meant.
                    backfill_complete = page.get("backfill_complete", True)
                    resume_later = page.get("resume_later", False)
                    # `None` and `{}` mean different things and must not be collapsed. `None` is "this
                    # provider does not report per-account coverage", so the claim is read from the rows
                    # received; `{}` is a provider that does report it saying this pull reached nothing
                    # new, which licenses recording nothing.
                    account_coverage = page.get("account_coverage")
                    # Merged rather than replaced, because coverage describes only the accounts the page in
                    # hand touched — a walk that spends its last page on one account would otherwise erase
                    # what the earlier pages recorded for its siblings.
                    for external_account_id, reported in (account_coverage or {}).items():
                        pull.account_reach[external_account_id] = {
                            "reached": reported.get("reached"),
                            "history_complete": bool(reported.get("complete")),
                        }
                    for w in page.get("warnings") or []:
                        if w not in pull.connection_warnings:
                            pull.connection_warnings.append(w)
                    # An adapter with nothing to say omits the key entirely, which is why this reads
                    # defensively rather than requiring the contract's default to have been copied.
                    for entry in page.get("advisories") or []:
                        if isinstance(entry, dict) and entry.get("message"):
                            _add_advisory(pull.connection_advisories, entry["message"],
                                          count=int(entry.get("count") or 1),
                                          context=entry.get("context"))
                    unsupported_accounts.update(page.get("unsupported_currency") or {})
                    for w in _currency_warnings(
                        conn, connection["id"], page.get("unsupported_currency") or {}, ledger_currency,
                        pull.connection_advisories, currency_scope=pull.adapter.currency_scope,
                    ):
                        if w not in pull.connection_warnings:
                            pull.connection_warnings.append(w)
                    for window in page.get("requested_windows") or []:
                        if isinstance(window, dict) and window.get("start") and window.get("end"):
                            pull.requested_windows.append({"start": window["start"], "end": window["end"]})
                    pull.pages += 1
                    pull.status_sequence.append(page["update_status"])

                    for t in page["added"]:
                        _insert_added(conn, run, sync_rules, pull, t)
                    for t in page["modified"]:
                        _apply_modified(conn, run, t, pull.account_tally)
                    # This page's rows and the claims that describe them land together, so what the ledger
                    # holds and what it says it holds can never disagree across a crash. Coverage is
                    # deliberately written per page rather than once at the end: it is the durable record of
                    # how far the walk has reached, which is both the resume point and the progress a client
                    # reads while the sync is still running.
                    conn.execute(
                        "UPDATE connection SET transactions_cursor = ?, paging_start_cursor = ?, "
                        "deferred_removals = ?, sync_progress = ? WHERE id = ?",
                        (pull.cursor,
                         # A page answering `has_more` False ends the run; '' records one that began with no
                         # cursor, which NULL cannot.
                         ("" if paging_start is None else paging_start) if page["has_more"] else None,
                         json.dumps(list(dict.fromkeys(reported_removed))) if reported_removed else None,
                         json.dumps({
                            "started_at": pull.started_at,
                            "added": run.added - pull.added0,
                            "requests": len(pull.requested_windows),
                            "pages": pull.pages,
                        }), connection["id"]),
                    )
                    _record_sync_coverage(
                        conn, connection,
                        synced_accounts=pull.dedupe.label_by_external,
                        account_coverage=(
                            {a: c for a, c in account_coverage.items() if a not in unsupported_accounts}
                            if account_coverage is not None else None
                        ),
                        covered_through=page.get("covered_through"),
                        drained=not page["has_more"],
                        history_received=pull.initial and backfill_complete and not page["has_more"],
                    )
                    if not page["has_more"]:
                        drained = True
                        break

                # A pull that stopped at the page cap has pages still to come, and one of them may hold the
                # posted row a removal's pending version belongs to. The provider's own removals stay
                # deferred on the connection; one read from a listing is found again by the next pull.
                if drained:
                    for ext_id in dict.fromkeys(page_removed):
                        _apply_removed(conn, run, ext_id)
                    conn.execute("UPDATE connection SET deferred_removals = NULL WHERE id = ?",
                                 (connection["id"],))
                # Account discovery talks to the provider, so the drain's last page has to be committed
                # before it — same rule as the fetch above.
                committed = _commit_point(conn, run, sync_rules, pull)
                run.discovered += _discover_new_provider_accounts(
                    conn, connection, pull.adapter, app_config, credential, pull.seen_unknown, pull.connection_advisories,
                )
                if backfill_complete and drained:
                    _fetch_owed_history(conn, run, sync_rules, pull, app_config=app_config, credential=credential,
                                        ledger_currency=ledger_currency, request_budget=request_budget)
                # Once per pull and after the drain, for a provider whose pages carry no balances. A
                # failure here leaves the pull's rows standing: balances are reported, not lost, so the
                # problem is a warning on a sync that otherwise succeeded. Committed first, since nothing may
                # be held open across a provider call.
                committed = _commit_point(conn, run, sync_rules, pull)
                try:
                    balances = pull.adapter.fetch_balances(
                        app_config, credential, ledger_currency=ledger_currency,
                        realtime=pull.adapter.offers_realtime_balances and bool(connection["realtime_balances"]),
                    )
                    record_provider_balances(conn, balances, account_for)
                except Exception as e:
                    # Some of the balances may have been written before the failure.
                    _discard_since(conn, run, sync_rules, pull, committed)
                    log_warning(f"[sync] balances not fetched for connection {connection['id']}: {e}")
                    message = f"Balances were not updated: {e}"
                    if message not in pull.connection_warnings:
                        pull.connection_warnings.append(message)
                # With this pull's listings recorded, two provider accounts sharing a local account can be
                # told apart; the next pull then routes the winner's rows and fetches its history.
                resolve_shared_account_claims(conn, connection["id"])
                conn.commit()
            except ProviderCredentialRejected as e:
                # The one failure a user can act on, and the one retrying cannot fix. Flagged separately so
                # the card can say "reconnect this" instead of counting it alongside network blips as
                # another "sync failed" — a distinction the generic handler below deliberately does not
                # draw, because for every *other* cause it would be a distinction without a difference.
                log_warning(f"[sync] connection {connection['id']} needs reconnecting: {e}")
                _fail_pull(conn, run, sync_rules, pull, committed, str(e), reauth_required=True,
                           detail=connection_log.error_detail(e))
                continue
            except crypto_service.MissingCredential:
                # Nothing is stored to authenticate with — the state a vault reset leaves behind, since it
                # clears the credentials and keeps the connection rows so a re-link lands back on them.
                # Reached only by a sync that names this connection; the wider scopes leave it out
                # (`_HAS_CREDENTIAL`). `reauth_required` is already set by whatever cleared it, and is set
                # again here so a row that arrived in this state by any other route says the same thing.
                message = ("This connection has no stored credential. Use + Connect on the provider's "
                           "card to connect it again.")
                log_warning(f"[sync] connection {connection['id']} has no stored credential")
                _fail_pull(conn, run, sync_rules, pull, committed, message, reauth_required=True)
                continue
            except crypto_service.VaultDecryptError:
                # The stored credential will not open under the DEK this unlock produces — a rotated or
                # rebuilt vault over ciphertext sealed to the old key. Classified with the rejection above
                # rather than left to the generic arm, because it is the same *user* situation: retrying
                # can never succeed and the only way forward is to re-link. Left to fall through it read as
                # "this connection has stopped working", which sends the user looking for an outage.
                #
                # The message is written here because the exception carries none: it is raised bare, having
                # no context at the point it is detected (see `crypto_service.decrypt_secret`).
                message = ("This connection's stored credential can no longer be read with the current "
                           "vault key. Reconnect to store a fresh credential.")
                log_warning(f"[sync] connection {connection['id']} credential is unreadable under the current DEK")
                _fail_pull(conn, run, sync_rules, pull, committed, message, reauth_required=True)
                continue
            except UnknownProviderError as e:
                log_warning(f"[sync] skipping connection {connection['id']}: {e}")
                _fail_pull(conn, run, sync_rules, pull, committed, f"Unknown data provider: {e}",
                           error=f"unknown provider: {e}")
                continue
            except NotImplementedError as e:
                log_warning(f"[sync] skipping connection {connection['id']}: {e}")
                _fail_pull(conn, run, sync_rules, pull, committed, str(e))
                continue
            except Exception as e:
                # Every failure is counted, whatever its cause: what the card needs to say is "this
                # connection has stopped working", and a user cannot act on the distinction between a
                # network blip and a revoked credential — only on how long it has been going on.
                log_warning(f"[sync] error fetching connection {connection['id']}: {e}")
                _fail_pull(conn, run, sync_rules, pull, committed, str(e), detail=connection_log.error_detail(e))
                continue
            finally:
                # What the pull spent at the provider, recorded whether it succeeded or raised — the one
                # piece of sync state that must survive a failure. Everything else written here is a claim
                # about data in the ledger and correctly disappears with a pull that inserted nothing; the
                # requests themselves were still made, and a provider that meters them is not going to
                # forget. Without this, a walk that fails after twenty requests starts the next attempt
                # believing it has spent nothing — and the connection a user retries most is exactly the one
                # that would overrun. `finally` rather than a line in each handler so a failure mode added
                # later cannot silently opt out.
                write_request_budget(conn, connection["id"], request_budget)

            # Flip the connection out of "initial" once its history has actually been fetched to the end —
            # subsequent syncs then accrete onto monthly cards instead of the one backfill card. This reads
            # `backfill_complete` and NOT the poll-stop signal: a pull can legitimately stop early while
            # more history remains (a metered provider pausing a multi-window walk), and flipping the flag
            # then would strand that history behind a short routine look-back with nothing left to go back
            # for it.
            #
            # Unlike the cursor and the coverage claims, this is a conclusion about the *whole* pull rather
            # than about a page, so it is the one piece of connection state still written here. A pull that
            # dies partway leaves it un-flipped, which is correct: its history is not finished.
            history_fetched = backfill_complete and drained
            became_complete = pull.initial and history_fetched
            conn.execute(
                "UPDATE connection SET initial_sync_complete = ? WHERE id = ?",
                (1 if (connection["initial_sync_complete"] or became_complete) else 0, connection["id"]),
            )
            # The pull itself succeeded, whatever it did or did not find — a paused walk included, since
            # pausing is the adapter doing the right thing rather than a failure.
            _record_sync_success(conn, connection["id"], pull.connection_warnings)
            if pull.connection_warnings:
                warned.append({
                    "connection_id": connection["id"],
                    "institution": connection_display_name(connection["institution"], connection["nickname"])
                                   or connection["provider"],
                    "warnings": pull.connection_warnings,
                })
            synced_statuses.append(pull.final_status)
            # More polling helps only where the backfill is unfinished, or pages are left past the cap, *and*
            # the adapter did not ask to be resumed later instead.
            more_to_poll.append(not history_fetched and not resume_later)
            if resume_later:
                paused.append({
                    "connection_id": connection["id"],
                    "institution": connection_display_name(connection["institution"], connection["nickname"])
                                   or connection["provider"],
                })
            _record(conn, run, pull, became_complete=became_complete)

        # Flush the card tallies (a card is reused across calls, so counts accumulate). Every card this pull
        # touched is covered, including one that only turned rows away: `card_skipped` and `card_added` need
        # not name the same cards, and a card that imported nothing is exactly the case a total of zero
        # would misreport.
        #
        # `row_count` is rows *received* — imported + skipped + deduped — which is what a file card's has
        # always meant and what the history's own reconcile (`refresh_batch_totals`) re-derives. Counting
        # only landed rows here made one column mean two things on one card, depending on whether the
        # history had been loaded since: "83 rows" beside chips and a duplicates pill that summed to 67.
        # `skipped_count` likewise: a sync once never wrote it, so a card reported 0 skipped however much it
        # had turned away.
        for card_id in {*run.card_added, *run.card_dupes, *run.card_skipped}:
            counts = run.card_skipped.get(card_id) or Counter()
            added_n, dupes_n, skipped_n = run.card_added.get(card_id, 0), run.card_dupes.get(card_id, 0), sum(counts.values())
            conn.execute(
                "UPDATE import_batch SET row_count = row_count + ?, deduped_count = deduped_count + ?, "
                "skipped_count = skipped_count + ? WHERE id = ?",
                (added_n + dupes_n + skipped_n, dupes_n, skipped_n, card_id),
            )
            # The headline summary, in the CSV card's own vocabulary.
            record_sync_card_totals(
                conn, batch_id=card_id,
                imported=run.card_added.get(card_id, 0), deduped=run.card_dupes.get(card_id, 0),
                account_skipped=counts.get("account_skipped", 0), rejected=counts.get("rejected", 0),
            )
        for card_id in run.reports_changed:
            pair_report(conn, card_id)
        refresh_batch_coverage(conn, {*run.card_added, *run.card_dupes, *run.card_skipped})
        for (card_id, csv_value), info in run.card_accounts.items():
            # `csv_value` is the provider account's LABEL (e.g. "CREDIT CARD ···6612"), not its opaque
            # provider id: it is the connection's "source value", it reads like a CSV card's account
            # column, and it is what a row's evidence records so the terminal-window matcher can identify
            # a synced row's source account.
            #
            # No coverage columns are written. A card holds whatever a delta happened to deliver, which
            # proves nothing about the dates it spans; the connection's coverage claim lives on
            # connection_account (see _record_sync_coverage). A skipped row has no coverage claim to make
            # for the further reason that it was never held — matching the CSV skip path, which writes the
            # three coverage columns NULL for the same reason.
            #
            # `row_count` counts rows *seen* for this source account, landed or dropped, which is what
            # makes the CSV card's `✕ Some Account 35` and a sync card's read the same. The two are
            # summed rather than kept apart because `was_skipped` already says which kind they are, and a
            # pair can only hold both across syncs — the case the two clauses below exist for:
            #
            #   account_id  COALESCE, so a later sync's skipped rows (account_id NULL) cannot erase the
            #               destination an earlier sync recorded.
            #   was_skipped MIN, so mapping an account the user had skipped clears the flag on the next
            #               sync that lands a row, and nothing can set it back. "Skipped" is a claim about
            #               the whole pair, and one row landing disproves it.
            conn.execute(
                """
                INSERT INTO import_batch_account (batch_id, csv_value, account_id, row_count, was_skipped)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(batch_id, csv_value)
                DO UPDATE SET row_count   = row_count + excluded.row_count,
                              account_id  = COALESCE(excluded.account_id, import_batch_account.account_id),
                              was_skipped = MIN(import_batch_account.was_skipped, excluded.was_skipped)
                """,
                (card_id, csv_value, info["account_id"], info["count"] + info["skipped"],
                 1 if info["skipped"] and not info["count"] else 0),
            )

        _owe_touched(conn, run, sync_rules)

        # Persist the sync diagnostics. Written unconditionally: a diagnostic that only records while a
        # flag is on cannot explain a failure that already happened — enabling the flag afterwards yields
        # an empty table and the user has to reproduce the problem to see anything, which is backwards for
        # the one case this log exists for. Best-effort: a logging failure must never fail the sync that
        # already did its work, so it is guarded and swallowed.
        if run.diagnostics:
            try:
                _write_sync_diagnostics(conn, run.diagnostics)
            except Exception as e:
                log_error(f"[sync] could not write sync diagnostics: {e}", exc_info=e)

    # The checks the committed rows are owed, recorded with them at each commit (`_owe_touched`): the
    # duplicate sweep of each card over the rows this call gave it, the garbled-copy check, and the
    # marketplace link, which goes ahead of PayPal and wallet pairing so that neither claims a charge an
    # order should have. Duplicate detection is needed here because a CSV or manual row fetched again by a
    # data source is a *cross-account* duplicate (the sync creates a new account record, distinct from the
    # CSV account until merged), which provider-id idempotence never sees.
    #
    # **After the sync transaction, in their own connections** — the same rule the recurring rescan below
    # follows, and for a stronger reason. This is analysis over the whole ledger, not part of writing the
    # rows; run inside the ingest transaction the sweep held the write lock for as long as it took to read,
    # which on one real backfill was 109 seconds — no other writer could proceed, the sync's own request could
    # not return, and the progress panel sat frozen behind it because the sync marker is only cleared once
    # the response is on its way.
    ingest_followups.settle(run.followups)

    # The open problems of each connection this call could pull are checked against the provider, while the
    # vault the sync opened is still open, after the sync transaction so no write lock is held across a request.
    for entry in run.diagnostics:
        if not entry["error"]:
            data_problems.check_after_sync(
                get_db, entry["connection_id"], record_fetcher(request.state.user, entry["connection_id"]))

    # Wallet pairing: either side of a pair can arrive by sync, and a pending row that just posted becomes
    # pairable, so rows advanced count as well as rows added (services/wallet_pairs.py).
    if run.cards_touched or run.touched_ids:
        pair_after_ingest(get_db())

    # New, advanced and removed rows change the recurring picture, so settle the rescan they are owed now
    # rather than waiting for a manual scan: scoped to the payees this sync touched, not the whole ledger.
    # The pairing above can owe one of its own, and with nothing owed this does nothing.
    settle_owed_rescans()
    if run.touched_ids or run.removed:
        refresh_planner_statistics(reason="synced")

    # `historical_complete` is the client's stop-polling signal: true once no connection has more to deliver
    # *right now*. A paused connection counts as nothing-more-right-now even though its history is
    # unfinished — polling a provider that just declined to serve us is the opposite of what it asked for.
    # `paused` is what tells the user that case apart from a genuine finish, and `initial_sync_complete`
    # (left unset per connection above) is what makes the outstanding history resume on a later sync.
    historical_complete = not any(more_to_poll)
    overall_status = min(synced_statuses, key=lambda s: _STATUS_ORDER.get(s, 2), default=None)
    return {
        "added": run.added, "updated": run.updated, "removed": run.removed, "skipped": run.skipped, "deduped": run.deduped,
        # This call's totals split per connection, from the same `entry` dicts the log and the connection
        # card are built from — so the three cannot disagree about one call. It exists because the client
        # drives a *sequence* of these calls and wants a per-connection total for the whole run: summing
        # responses is exact, where the alternative (differencing the `sync_progress` a slow poll happens
        # to observe) silently loses any call that begins and ends between two polls.
        "connections": [
            {
                "connection_id": e["connection_id"],
                "institution":   e.get("name") or e["provider"],
                "added":         e["added"],
                "updated":       e["updated"],
                "removed":       e["removed"],
                "skipped":       e["skipped"],
                "error":         e["error"],
                # The import cards this call added rows to, so whatever reports the run can link to them.
                "card_ids":      [c["id"] for c in (e.get("card_counts") or []) if c.get("id")],
            }
            for e in run.diagnostics
        ],
        # Provider accounts seen for the first time in this sync's data. Their transactions were skipped
        # (nothing to map them to yet), so this is what turns "N skipped" from an unexplained number into
        # the "N to map" nudge on the connection card.
        "discovered": run.discovered,
        "update_status": overall_status, "historical_complete": historical_complete,
        "paused": paused, "warned": warned,
    }


# The sync log is deliberately NOT behind `LUMA_DEVELOPER_OPTIONS`. That flag gates *destructive* dev
# reset tools and is env-only so it can't be casually flipped; this is a read-only record of what each
# sync did, and it is the only in-app answer to "why did this connection import nothing?" — which every
# user needs, and needs without an env var or a reproduction.


# The buckets a reader is owed, named rather than positional, summed from the per-account tally at read
# time. Naming them here is the point: they are unrelated events, and the two the user can act on read
# as opposite advice — a `skip` account is working as configured, an unmapped one is waiting on a decision.
# Folding those two together is what made a correctly-configured connection report a problem forever.
# `skipped_held_by_other_connection` is left out: it is a part of `skipped_already_held`, not another bucket.
_SKIP_BUCKETS = ("skipped_by_choice", "skipped_unknown_account", "skipped_already_held",
                 "skipped_zero_amount", "skipped_bad_copy", "skipped_not_held")


def _skipped_breakdown(account_counts: dict | None, row: dict) -> dict | None:
    """One row's `skipped` total split into its named buckets, or None when the row recorded no breakdown.

    Summed on read from `account_counts`, which is the only place the buckets are stored. Nothing derives a
    bucket by subtracting the others: that was how the zero-amount count used to be recovered, and it made
    every added bucket a silent corruption of the one computed last.

    Rows written before the split carry the legacy columns instead, and are reported under a single
    `skipped_no_account` key so a log that spans the change still reads truthfully rather than showing an
    old row's skips as zero. `None` (no breakdown recorded at all) stays distinct from all-zero.
    """
    if not isinstance(account_counts, dict):
        legacy = int(row.get("skipped_no_account") or 0) + int(row.get("skipped_already_held") or 0)
        return None if not legacy else {
            "skipped_no_account":   int(row.get("skipped_no_account") or 0),
            "skipped_already_held": int(row.get("skipped_already_held") or 0),
        }
    out = {b: 0 for b in _SKIP_BUCKETS}
    for counts in account_counts.values():
        if not isinstance(counts, dict):
            continue
        for bucket in _SKIP_BUCKETS:
            out[bucket] += int(counts.get(bucket) or 0)
        # A row from before the split has its no-destination count under the old key and no way to say
        # which kind it was. Reported as unknown rather than as the user's choice: the wording for an
        # unmapped account ("map it to import them") is the one that is merely unhelpful if wrong, while
        # calling a genuine gap a deliberate exclusion would hide it.
        out["skipped_unknown_account"] += int(counts.get("skipped_no_account") or 0)
    return out


# Which pill a log row files under: its connection, or — for a connect that failed before the provider
# issued one — the provider's connect attempts. One expression, used by the filter and by the counts, so the
# two can never disagree about which rows a pill stands for.
_LOG_SUBJECT_SQL = "COALESCE(connection_id, 'connect:' || COALESCE(provider, ''))"


def _as_list(value) -> list[str]:
    # A bare string is accepted beside the list because this is called directly as a function as well as
    # over HTTP, and iterating a string here would scope the query to its characters.
    raw = [value] if isinstance(value, str) else (value or [])
    return [v for v in raw if v]


@router.get("/diagnostics")
def sync_diagnostics(limit: int = 200,
                     subject: Annotated[list[str] | str | None, Query()] = None,
                     provider: Annotated[list[str] | str | None, Query()] = None):
    """The data-connection log, newest first. Mostly one row per connection per /sync call — the status
    sequence, cursor fingerprints, count deltas, any warnings/advisories the pull produced, and whether the
    call completed the initial backfill — plus one row per other operation on a connection (a connect,
    reconnect, account refresh, disconnect, or credential reissue/revoke; `event` says which).

    **Scoped by `subject` and `provider`, both repeatable, and a row matching either is shown.** A subject is
    what a filter pill stands for: a connection id, or `connect:<provider>` for connect attempts that never
    became a connection. `provider` selects every row of that provider, which is what a provider's card
    opens with — including its disconnected connections and failed connects, which it has no ids for.
    Filtered here rather than in the browser because rows are not small: a deep walk records every request
    it made.

    `counts` rides along, and is deliberately **not** filtered: it feeds the log's own filter pills, which
    have to keep saying how many rows each subject has while some of them are filtered out. Counting the
    filtered rows would collapse every unselected pill to zero the moment the first one was clicked. Each
    count is rows the log holds now, inside its retention window, not operations ever run.

    `limit` bounds the payload, not the log, and `total` says how many rows matched, so a reader shown
    fewer than that is told so rather than left to assume the list is complete."""
    limit = max(1, limit)
    subjects, providers = _as_list(subject), _as_list(provider)
    clauses, params = [], []
    if subjects:
        clauses.append(f"{_LOG_SUBJECT_SQL} IN ({','.join('?' * len(subjects))})")
        params.extend(subjects)
    if providers:
        clauses.append(f"provider IN ({','.join('?' * len(providers))})")
        params.extend(providers)
    where = f"WHERE {' OR '.join(clauses)}" if clauses else ""
    with get_db() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS n FROM connection_sync_log {where}", params).fetchone()["n"]
        rows = conn.execute(
            f"SELECT *, {_LOG_SUBJECT_SQL} AS subject FROM connection_sync_log {where} "
            "ORDER BY started_at DESC, id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        # Labels come from the log's own denormalized columns, which name the row as it was written without
        # a join; the bare `institution` beside MAX(started_at) is SQLite's guarantee of the newest row's
        # value, so a renamed institution labels its pill as it is now called. `disconnected` is the one
        # fact the log cannot hold about itself — a connection it names may since have been removed.
        count_rows = conn.execute(
            f"""
            SELECT   {_LOG_SUBJECT_SQL} AS subject, connection_id, provider, institution,
                     MAX(started_at) AS latest, COUNT(*) AS count,
                     (connection_id IS NOT NULL
                      AND connection_id NOT IN (SELECT id FROM connection)) AS disconnected
            FROM     connection_sync_log
            GROUP BY subject
            ORDER BY COUNT(*) DESC, institution, subject
            """
        ).fetchall()
        retention = connection_log.retention_days(conn)
        nicknamed = nicknamed_connections(conn)
        # What each provider account is called now, so a row's per-account figures name the account rather
        # than its opaque provider id. Only a connection that still exists can say; a removed one's ids stay
        # as recorded.
        provider_accounts = {
            connection_id: provider_account_index(conn, connection_id)
            for connection_id in {r["connection_id"] for r in rows if r["connection_id"]}
        }

    def _json_list(value):
        try:
            parsed = json.loads(value) if value else []
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []

    def _json_obj(value):
        try:
            parsed = json.loads(value) if value else None
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def _entry(r):
        d = dict(r)
        d["status_sequence"] = _json_list(r["status_sequence"])
        # Older rows predate these columns, so a missing key reads as "none recorded" rather than absent.
        d["warnings"] = _json_list(d.get("warnings"))
        d["advisories"] = _json_list(d.get("advisories"))
        d["card_counts"] = _json_list(d.get("card_counts"))
        # A row about a connection that now has a nickname is shown under it, cards included; the stored
        # columns keep the name it was written with (`services/connection_names.py`).
        named = nicknamed.get(r["connection_id"])
        if named:
            d["card_counts"] = [{**c, "card": card_title(c.get("card"), named)} if isinstance(c, dict) else c
                                for c in d["card_counts"]]
            d["institution"] = named["nickname"]
        d["requested_windows"] = _json_list(d.get("requested_windows"))
        # Vestigial: the allowance level older rows recorded. The log records what a sync spent; what is
        # left is the connection card's (`request_allowance` in the providers listing).
        d.pop("request_allowance", None)
        # Parsed here so the browser is never handed a JSON string to re-parse. A row predating the column
        # reads as `None`, which is a different fact from `{}`: "nothing was recorded" against "measured,
        # and the answer is none".
        d["account_counts"] = _json_obj(d.get("account_counts"))
        known = provider_accounts.get(r["connection_id"]) or {}
        d["account_labels"] = {
            external_id: known[external_id]["label"]
            for external_id in (d["account_counts"] or {}) if external_id in known
        }
        d["became_complete"] = bool(r["became_complete"])
        d["skipped_breakdown"] = _skipped_breakdown(d["account_counts"], d)
        # The same number the connection card warns on, from the same function, so a reader following the
        # card's deep-link into this log cannot meet a different verdict about the call they just clicked.
        d["already_held_unexplained"] = unexplained_already_held(accounts=d["account_counts"])
        d["detail"] = _json_obj(d.get("detail"))
        return d

    return {
        "entries": [_entry(r) for r in rows],
        "total": total,
        "retention_days": retention,
        "counts": [
            {
                "subject":       r["subject"],
                "connection_id": r["connection_id"],
                "provider":      r["provider"],
                "institution":   (nicknamed.get(r["connection_id"]) or {}).get("nickname")
                                 or r["institution"] or r["provider"],
                "disconnected":  bool(r["disconnected"]),
                "count":         r["count"],
            }
            for r in count_rows
        ],
    }


class LogRetentionRequest(BaseModel):
    days: int


@router.put("/diagnostics/retention")
def set_sync_log_retention(body: LogRetentionRequest):
    """How many days the log keeps. Applied on the spot, so a shortened window drops the older rows now
    rather than at the next write."""
    with get_db() as conn:
        try:
            days = connection_log.set_retention_days(conn, body.days)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    return {"retention_days": days}


@router.delete("/diagnostics")
def clear_sync_diagnostics():
    """Empty the connection-sync diagnostics log."""
    with get_db() as conn:
        conn.execute("DELETE FROM connection_sync_log")
    return {"ok": True}


@router.post("/recategorize")
def recategorize():
    with get_db() as conn:
        n = recategorize_all(conn)
        # Recategorization can move categories and rename payees (clean_name) across the whole ledger, both
        # of which reshape recurring grouping. It is also the one path that renames *existing* series
        # members — the case the scoped import/sync passes deliberately leave to a full rebuild (they skip
        # payee-key re-derivation). So it owes a FULL scan, not a scoped one: it re-detects and re-derives
        # keys.
        if n:
            owe_full_recurring_scan(conn)
    if n:
        settle_owed_rescans()
    return {"updated": n}


# The pending count on the rule-suggestions page's apply button.
@router.get("/recategorize-preview")
def recategorize_preview():
    with get_db() as conn:
        pending = preview_recategorize_count(conn)
    return {"pending": pending}
