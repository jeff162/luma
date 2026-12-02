# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The synced rows duplicate reports hold, found by the provider's id.

A row a sync rejects is in no ledger, so `txn.external_transaction_id` cannot say the provider has sent it
before. The record that can is the report entry itself, whose payload carries the id. **A transaction has
one record per connection**: a sync that receives it again updates that record, wherever it is filed.
"""

from __future__ import annotations

import json

from backend.json_utils import safe_json_dict
from backend.services.duplicate_detection import coverage_review_substate, matched_existing_txn_ids
from backend.services.duplicate_pairing import possible_match_ids
from backend.services.import_batch_totals import IMPORT_SUMMARY_KEY, refresh_batch_totals
from backend.services.import_enrichment import undo_duplicate_enrichment

PROVIDER_ID_SQL = (
    "CASE WHEN json_valid(d.txn_payload_json) "
    "THEN json_extract(d.txn_payload_json, '$.external_transaction_id') END"
)


def held_rows_by_provider_id(conn, connection_id: str) -> dict[str, tuple[str, int]]:
    """Where each row the connection's syncs have rejected is held, as provider id -> (card, row number)."""
    return {
        row["provider_id"]: (row["batch_id"], int(row["row_number"]))
        for row in conn.execute(
            f"""
            SELECT d.batch_id, d.row_number, {PROVIDER_ID_SQL} AS provider_id
            FROM   import_batch_duplicate d JOIN import_batch b ON b.id = d.batch_id
            WHERE  b.connection_id = ?
            """,
            (connection_id,),
        ).fetchall()
        if row["provider_id"]
    }


def update_held_row(conn, held: tuple[str, int], entry: dict) -> None:
    """Restate a held record from the row as it has just been received and judged. `reviewed_at` stays:
    the user answered about this transaction, and receiving it again asks nothing new."""
    stored = conn.execute(
        "SELECT values_json, matched_transaction_json, reason, enriched_txn_id, enriched_at "
        "FROM import_batch_duplicate WHERE batch_id = ? AND row_number = ?", held,
    ).fetchone()
    matched, reason = entry["matched_transaction"], entry["reason"]
    stored_matched = safe_json_dict(stored["matched_transaction_json"])
    # Opening a report can name a match the ladder does not look for
    # (`refresh_unexplained_coverage_candidates`). For an unchanged row, a verdict naming nothing must not
    # take that away, or the card's to-review count rises with each sync and falls when the report opens.
    if (coverage_review_substate(matched) == "no_match"
            and coverage_review_substate(stored_matched) != "no_match"
            and safe_json_dict(stored["values_json"]) == entry["values"]
            and _any_live(conn, matched_existing_txn_ids(stored_matched))):
        matched, reason = stored_matched, stored["reason"]
    if stored["enriched_at"] and stored["enriched_txn_id"] not in possible_match_ids(matched):
        undo_duplicate_enrichment(conn, *held)
    conn.execute(
        """
        UPDATE import_batch_duplicate
        SET    reason = ?, values_json = ?, matched_transaction_json = ?, txn_payload_json = ?,
               review_substate = ?
        WHERE  batch_id = ? AND row_number = ?
        """,
        (reason, json.dumps(entry["values"]), json.dumps(matched), json.dumps(entry["txn_payload"]),
         coverage_review_substate(matched), *held),
    )


def _any_live(conn, txn_ids) -> bool:
    ids = list(txn_ids)
    if not ids:
        return False
    return conn.execute(
        f"SELECT 1 FROM txn WHERE trashed_at IS NULL AND id IN ({','.join('?' * len(ids))}) LIMIT 1", ids,
    ).fetchone() is not None


def remove_held_row(conn, held: tuple[str, int]) -> None:
    """Delete a held record, reversing any detail it added to the row it matched. The caller settles the
    card's counts."""
    undo_duplicate_enrichment(conn, *held)
    conn.execute("DELETE FROM import_batch_duplicate WHERE batch_id = ? AND row_number = ?", held)


def uncount_held_rows(conn, batch_id: str, removed: int) -> None:
    """Take removed records off their card's counts."""
    batch = conn.execute(
        "SELECT deduped_count, config_snapshot FROM import_batch WHERE id = ?", (batch_id,),
    ).fetchone()
    conn.execute(
        "UPDATE import_batch SET deduped_count = MAX(0, deduped_count - ?) WHERE id = ?", (removed, batch_id),
    )
    # Not among the figures `refresh_batch_totals` re-derives.
    snapshot = safe_json_dict(batch["config_snapshot"])
    summary = snapshot.get(IMPORT_SUMMARY_KEY)
    if isinstance(summary, dict) and "duplicate_count" in summary:
        summary["duplicate_count"] = max(0, int(summary["duplicate_count"] or 0) - removed)
        conn.execute("UPDATE import_batch SET config_snapshot = ? WHERE id = ?", (json.dumps(snapshot), batch_id))
    refresh_batch_totals(conn, [batch_id], drop_emptied_sync_cards=True)


def remove_other_held_copies(conn, provider_ids) -> None:
    """Delete every record still held for transactions that have just entered the ledger."""
    ids = sorted({value for value in provider_ids if value})
    if not ids:
        return
    removed: dict[str, int] = {}
    for row in conn.execute(
        f"SELECT d.batch_id, d.row_number FROM import_batch_duplicate d "
        f"WHERE {PROVIDER_ID_SQL} IN (SELECT value FROM json_each(?))", (json.dumps(ids),),
    ).fetchall():
        remove_held_row(conn, (row["batch_id"], int(row["row_number"])))
        removed[row["batch_id"]] = removed.get(row["batch_id"], 0) + 1
    for batch_id, count in removed.items():
        uncount_held_rows(conn, batch_id, count)


def collapse_repeated_held_rows(conn) -> dict:
    """Reduce the records syncs wrote before they looked for an existing one to one per transaction and
    connection. The earliest card keeps it, holding the newest copy's details, a reviewed mark if any copy
    has one, and an enrichment record if any copy has one. A card left with nothing is removed, as one whose
    rows are deleted is. A card whose connection is gone is collapsed only within itself."""
    groups: dict[tuple, list] = {}
    for row in conn.execute(
        f"""
        SELECT d.*, {PROVIDER_ID_SQL} AS provider_id, COALESCE(b.connection_id, b.id) AS source
        FROM   import_batch_duplicate d JOIN import_batch b ON b.id = d.batch_id
        ORDER  BY b.imported_at, b.rowid, d.row_number
        """
    ).fetchall():
        if row["provider_id"]:
            groups.setdefault((row["source"], row["provider_id"]), []).append(row)

    removed: dict[str, int] = {}
    for rows in groups.values():
        if len(rows) < 2:
            continue
        keep, newest = rows[0], rows[-1]
        enriched = next((r for r in rows if r["enriched_at"]), None)
        for row in rows:
            # One record can undo one enrichment, so a second is reversed while its own record exists.
            if row["enriched_at"] and row is not enriched:
                undo_duplicate_enrichment(conn, row["batch_id"], row["row_number"])
        conn.execute(
            """
            UPDATE import_batch_duplicate
            SET    reason = ?, values_json = ?, matched_transaction_json = ?, txn_payload_json = ?,
                   review_substate = ?, reviewed_at = ?, enriched_txn_id = ?, enriched_delta_json = ?,
                   enriched_at = ?
            WHERE  batch_id = ? AND row_number = ?
            """,
            (newest["reason"], newest["values_json"], newest["matched_transaction_json"],
             newest["txn_payload_json"], newest["review_substate"],
             max((r["reviewed_at"] for r in rows if r["reviewed_at"]), default=None),
             *((enriched["enriched_txn_id"], enriched["enriched_delta_json"], enriched["enriched_at"])
               if enriched else (None, None, None)),
             keep["batch_id"], keep["row_number"]),
        )
        for row in rows[1:]:
            conn.execute("DELETE FROM import_batch_duplicate WHERE batch_id = ? AND row_number = ?",
                         (row["batch_id"], row["row_number"]))
            removed[row["batch_id"]] = removed.get(row["batch_id"], 0) + 1
    for batch_id, count in removed.items():
        uncount_held_rows(conn, batch_id, count)
    return {"cards": len(removed), "rows": sum(removed.values())}
