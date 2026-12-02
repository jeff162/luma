# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pairing one report's coverage rejects with the existing transactions they may repeat, one to one.

A coverage reject is judged alone, on amount, date and wording, so several rows of one report can find the
same existing transaction. One source does not describe one transaction twice, so at most one of them is
right: an existing transaction is given to one row. Which rows are rejected is settled before this runs, and
only what the report names and what it asks to be reviewed follow from it.

A matched dict keeps every match its row could have under `possible`, beside the one it was given under
`candidates`, so the pairing can be worked out again when the report changes.
"""

from __future__ import annotations

from collections import deque
from typing import Iterable, NamedTuple, Optional

# How closely a candidate's text agrees with the row's, strongest first; unjudged or unrelated ranks behind.
# `amazon_code` is a coverage candidate's only.
TEXT_RELATION_RANK = {"amazon_code": -1, "exact": 0, "fuzzy": 1, "weak": 2}


class ReportRow(NamedTuple):
    number: int
    matched: dict
    # The transaction the row's detail was added to, which the pairing must not move it off.
    enriched_txn_id: Optional[str] = None
    reviewed: bool = False


def claim_strength(candidate: dict) -> tuple[bool, int, int]:
    """How strongly a candidate is its row's twin, lower being stronger: an ordinary find before one kept in
    reserve (`reserve`: further off than the row's nearest), then the text tier, then the date distance. The
    row's own Amazon code outranks distance."""
    rank = TEXT_RELATION_RANK.get(candidate.get("text_relation"), 3)
    return (bool(candidate.get("reserve")) and rank >= 0, rank, abs(candidate.get("day_offset") or 0))


def possible_matches(matched: dict) -> list[dict]:
    """Every same-account transaction a coverage reject may repeat. A match on another account is not among
    them: it explains a row as the other leg of a movement or the same payment seen from a second account, so
    one can rightly explain two rows."""
    listed = matched.get("possible") or matched.get("candidates") or []
    return [c for c in listed if isinstance(c, dict) and c.get("id") and not c.get("cross_account")]


def possible_match_ids(matched: dict) -> set[str]:
    """Every existing transaction a row names or could have named."""
    return {
        c["id"] for c in [matched, *(matched.get("candidates") or []), *(matched.get("possible") or [])]
        if isinstance(c, dict) and c.get("id")
    }


def _without_flags(candidate: dict) -> dict:
    return {key: value for key, value in candidate.items() if key != "tied"}


def pair_rows(rows: Iterable[ReportRow], released: Iterable[int] = ()) -> int:
    """Give each existing transaction to at most one row, editing each row's matched dict. Returns how many
    rows were left naming nothing, which may have a better explanation elsewhere in the ledger.

    - A match outside coverage (exact hash, terminal day, text) and an enriched row's are taken as they are.
    - The rest go strongest first, then rearranged among equals-or-weaker finds where that lets one more row
      be paired, so a row is left over only when there are too few transactions and not from the order taken.
    - A row left over names the transaction it competes for and the row that has it (`contested`), and asks
      for review: more rows than transactions can mean a real one was rejected. It names nothing where its
      claim is wordless and the other's is not, which is coincidence.
    - `tied` marks a match that could as well have gone another way, which enrichment must not act on.

    What a row already names wins a tie, so pairing a report again moves nothing that need not move. A reviewed
    row naming one transaction takes part, but what it says is left as the user reviewed it.

    `released` are the rows just taken off the report. A contested row whose rival is gone for any other
    reason (an import leaves its own restatements off the report) keeps its standing."""
    rows = [row for row in rows if isinstance(row.matched, dict)]
    numbers, released = {row.number for row in rows}, set(released)
    owner: dict[str, int] = {}          # existing transaction -> index of the row it is given to
    given: dict[int, str] = {}
    worded: dict[str, bool] = {}        # whether a fixed claim rests on more than date and amount
    pools: dict[int, dict[str, dict]] = {}

    for index, row in enumerate(rows):
        matched = row.matched
        if "covered" not in matched:
            if matched.get("id"):
                owner.setdefault(matched["id"], index)
                worded[matched["id"]] = True
            continue
        rival = (matched.get("contested") or {}).get("row")
        if rival is not None and rival not in numbers and rival not in released:
            continue
        pool = {c["id"]: _without_flags(c) for c in possible_matches(matched)}
        if row.enriched_txn_id in pool:
            owner[row.enriched_txn_id] = index
            given[index] = row.enriched_txn_id
            worded[row.enriched_txn_id] = True
        if pool:
            pools[index] = pool
    fixed = set(owner)

    named = {index: {c.get("id") for c in rows[index].matched.get("candidates") or []} for index in pools}
    edges = sorted(
        (claim_strength(candidate), txn_id not in named[index], index, txn_id)
        for index, pool in pools.items() if index not in given
        for txn_id, candidate in pool.items()
    )
    for strength, _moves, index, txn_id in edges:
        if not strength[0] and index not in given and txn_id not in owner:
            owner[txn_id], given[index] = index, txn_id
    for index in pools:
        if index not in given:
            _rearrange(index, pools, owner, given, fixed)
    for _strength, _moves, index, txn_id in edges:
        if index not in given and txn_id not in owner:
            owner[txn_id], given[index] = index, txn_id

    wanted: dict[str, list[int]] = {}
    for index, pool in pools.items():
        for txn_id in pool:
            wanted.setdefault(txn_id, []).append(index)

    emptied = 0
    for index, pool in pools.items():
        matched = rows[index].matched
        if rows[index].reviewed and len(matched.get("candidates") or []) == 1:
            continue
        matched.pop("contested", None)
        if index in given:
            txn_id = given[index]
            chosen = dict(pool[txn_id])
            strength = claim_strength(chosen)
            rivals = [claim_strength(c) for other, c in pool.items() if other != txn_id]
            rivals += [claim_strength(pools[other][txn_id]) for other in wanted[txn_id] if other != index]
            if txn_id not in fixed and any(rival <= strength for rival in rivals):
                chosen["tied"] = True
            candidates = [chosen]
        else:
            best = min(pool.values(), key=claim_strength)
            holder = owner[best["id"]]
            held_in_words = worded.get(best["id"]) or bool(
                pools.get(holder, {}).get(best["id"], {}).get("text_relation"))
            if held_in_words and not best.get("text_relation"):
                candidates = [c for c in matched.get("candidates") or [] if c.get("cross_account")]
                emptied += not candidates
            else:
                candidates = [best]
                matched["contested"] = {"row": rows[holder].number}
        matched["candidates"] = candidates
        matched["candidate_count"] = len(candidates)
        if len(pool) > 1 or index not in given:
            matched["possible"] = sorted(pool.values(), key=claim_strength)
        else:
            matched.pop("possible", None)
    return emptied


def _rearrange(start: int, pools: dict, owner: dict, given: dict, fixed: set) -> None:
    """Pair `start` by moving already-paired rows to other ordinary finds of their own, if any such chain
    ends at a transaction nobody has."""
    came_from: dict[str, int] = {}
    queue = deque([start])
    while queue:
        index = queue.popleft()
        for txn_id, candidate in pools[index].items():
            if txn_id in came_from or txn_id in fixed or candidate.get("reserve"):
                continue
            came_from[txn_id] = index
            if txn_id in owner:
                queue.append(owner[txn_id])
                continue
            while True:
                index = came_from[txn_id]
                previous = given.get(index)
                owner[txn_id], given[index] = index, txn_id
                if index == start:
                    return
                txn_id = previous
