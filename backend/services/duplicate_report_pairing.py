# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Running the one-to-one pairing (`duplicate_pairing`) over a stored duplicate report."""

from __future__ import annotations

import json
from typing import Iterable

from backend.json_utils import safe_json_dict
from backend.services.duplicate_detection import (
    coverage_review_substate, find_stored_row_matches, refresh_unexplained_coverage_candidates,
)
from backend.services.duplicate_pairing import ReportRow, pair_rows, possible_matches


def _load(conn, batch_id: str) -> list:
    return conn.execute(
        "SELECT row_number, matched_transaction_json, txn_payload_json, enriched_txn_id, enriched_at, reviewed_at "
        "FROM import_batch_duplicate WHERE batch_id = ? ORDER BY row_number", (batch_id,),
    ).fetchall()


def _drop_missing(conn, matches) -> None:
    """Take out possibilities that have left the database since, which nothing should be given."""
    matches = [m for m in matches if m.get("possible")]
    ids = {c["id"] for m in matches for c in m["possible"]}
    present = {r["id"] for r in conn.execute(
        "SELECT id FROM txn WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(sorted(ids)),)).fetchall()}
    for matched in matches:
        matched["possible"] = [c for c in matched["possible"] if c["id"] in present]


def _pair_and_store(conn, batch_id: str, stored: list, matched_by_row: dict[int, dict],
                    released: Iterable[int] = ()) -> int:
    _drop_missing(conn, matched_by_row.values())
    emptied = pair_rows([
        ReportRow(r["row_number"], matched_by_row[r["row_number"]],
                  r["enriched_txn_id"] if r["enriched_at"] else None, bool(r["reviewed_at"])) for r in stored
    ], released)
    changed = 0
    for row in stored:
        matched = matched_by_row[row["row_number"]]
        if matched != safe_json_dict(row["matched_transaction_json"]):
            conn.execute(
                "UPDATE import_batch_duplicate SET matched_transaction_json = ?, review_substate = ? "
                "WHERE batch_id = ? AND row_number = ?",
                (json.dumps(matched), coverage_review_substate(matched), batch_id, row["row_number"]),
            )
            changed += 1
    if emptied:
        refresh_unexplained_coverage_candidates(conn, batch_id)
    return changed


def pair_report(conn, batch_id: str, released: Iterable[int] = ()) -> int:
    """Pair a whole report again after its rows changed. `released` are rows just taken off it. Returns how
    many rows changed."""
    stored = _load(conn, batch_id)
    return _pair_and_store(
        conn, batch_id, stored,
        {r["row_number"]: safe_json_dict(r["matched_transaction_json"]) for r in stored}, released,
    )


def rematch_report(conn, batch_id: str) -> int:
    """Pair a report stored before pairing existed, looking for its rows' matches again first: the stored
    ones were found by one date and stopped at the nearest. A match already named is kept as a possibility
    whether or not it is found again, behind the live ones if it has been trashed. A reviewed row keeps to the
    matches it was reviewed with. Returns how many rows changed."""
    stored = _load(conn, batch_id)
    matched_by_row = {r["row_number"]: safe_json_dict(r["matched_transaction_json"]) for r in stored}
    covered = [(r["row_number"], safe_json_dict(r["txn_payload_json"])) for r in stored
               if not r["reviewed_at"] and possible_matches(matched_by_row[r["row_number"]]) and "covered" in matched_by_row[r["row_number"]]]
    for row_number, found in find_stored_row_matches(conn, batch_id, covered).items():
        matched = matched_by_row[row_number]
        known = {c["id"] for c in found}
        older = [c for c in possible_matches(matched) if c["id"] not in known]
        live = {r["id"] for r in conn.execute(
            "SELECT id FROM txn WHERE trashed_at IS NULL AND id IN (SELECT value FROM json_each(?))",
            (json.dumps([c["id"] for c in older]),)).fetchall()}
        matched["possible"] = found + [c if c["id"] in live else {**c, "reserve": True} for c in older]
    return _pair_and_store(conn, batch_id, stored, matched_by_row)


def rematch_all_reports(conn) -> int:
    return sum(rematch_report(conn, row["batch_id"]) for row in conn.execute(
        "SELECT DISTINCT batch_id FROM import_batch_duplicate ORDER BY batch_id").fetchall())
