# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Which transactions name a wallet, stored and indexed so that wallet pairing and its review find them
without reading the ledger.

A bank or card row is a wallet's other side when its text names the wallet (`wallet_accounts.names_wallet`).
Finding those rows was a text search over every transaction, which no index can serve; it grew with the
ledger, and ran after every import and sync and again on the next Tasks read. Here the answer is kept per
row:

- **`wallet_mention_term (term, needle)`**: the terms the table covers. A term is a wallet's match text as
  it applies to the wallet's rows, lowercased; its needles are that text and the other forms it is looked
  for as (`descriptor_forms`). `_needles_sql` derives what they should be from the wallet accounts.
- **`txn_wallet_mention (txn_id, term)`**: each transaction whose text contains one of a term's needles,
  indexed both ways.

**Keyed by term, not by account.** Two wallets with one text share their rows, and a merge that puts a
wallet under another changes nothing here unless it changes which texts are in use.

**A superset.** A needle is found anywhere in the text, while `names_wallet` takes a form only where a
word starts, so a reader confirms each row with `names_wallet`. Trashed rows and rows on wallet accounts
are kept too; a reader leaves them out.

**Kept by triggers**, for the reason the epochs are (`db/epochs.py`): the text columns are written from
many places, and one missed site would leave a row unfindable with nothing to notice it.

- A transaction inserted, deleted, or with any of the four text columns changed: that row's mentions.
- A wallet's terms changed (an account created, deleted, retyped, given new match text, merged or
  detached): a term no longer in use loses its rows, and a needle new to the table is looked for in every
  transaction. That pass runs only when the set of needles changes, which a user does rarely.

Their inserts skip the rows already there in their own SQL rather than by `INSERT OR IGNORE`: SQLite runs
a trigger fired by a foreign key's action under that action's ABORT, which overrides a conflict clause in
the trigger body, and deleting a group root fires the account trigger through `parent_account_id`'s
`ON DELETE SET NULL` (as a restore's wipe of every account does).

The triggers are dropped before the migrations and recreated after them at every start, so a migration
never runs against them and a change to the forms in code takes effect; the start then settles the table
against the wallets, which is how an existing database is filled the first time.
A needle the code drops leaves its rows behind until the term goes; they only widen the superset.

**Not backed up**: it is derived, and a restore's inserts rebuild it as the rows come back, as the document
text index is rebuilt."""

from __future__ import annotations

import sqlite3

from backend.services.wallet_accounts import (
    all_descriptor_forms, haystack_sql, match_text_sql, wallet_account_clause,
)

_TRIGGERS = ("txn_insert", "txn_update", "txn_delete", "account_insert", "account_update", "account_delete")


def _quoted(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _needles_sql() -> str:
    """What `wallet_mention_term` should hold: each wallet's term, and each form it is looked for as."""
    terms = f"""SELECT DISTINCT LOWER(TRIM(COALESCE({match_text_sql('a', 'pa')}, ''))) AS term
                FROM   account a LEFT JOIN account pa ON pa.id = a.parent_account_id
                WHERE  {wallet_account_clause('a', 'pa')}"""
    forms = "".join(
        f" UNION SELECT term, {_quoted(form)} FROM ({terms}) WHERE term = {_quoted(key)}"
        for key, key_forms in sorted(all_descriptor_forms().items()) for form in key_forms
    )
    return f"SELECT term, term AS needle FROM ({terms}) WHERE term <> ''{forms}"


def _settle_statements() -> tuple[str, ...]:
    """Settle the table against the wallets: drop the terms no longer in use, look for each new needle in
    every transaction, then record the needles covered. Run by the account triggers and at every start."""
    needles = _needles_sql()
    return (
        f"DELETE FROM txn_wallet_mention WHERE term NOT IN (SELECT term FROM ({needles}))",
        f"""INSERT INTO txn_wallet_mention (txn_id, term)
            SELECT DISTINCT t.id, n.term
            FROM   ({needles} EXCEPT SELECT term, needle FROM wallet_mention_term) n
            CROSS  JOIN txn t
            WHERE  instr({haystack_sql("t")}, n.needle) > 0
              AND  NOT EXISTS (SELECT 1 FROM txn_wallet_mention m WHERE m.txn_id = t.id AND m.term = n.term)""",
        f"DELETE FROM wallet_mention_term WHERE (term, needle) NOT IN ({needles})",
        f"""INSERT INTO wallet_mention_term (term, needle)
            {needles} EXCEPT SELECT term, needle FROM wallet_mention_term""",
    )


def _row_mentions_sql(row: str) -> str:
    return f"""INSERT INTO txn_wallet_mention (txn_id, term)
               SELECT DISTINCT {row}.id, w.term FROM wallet_mention_term w
               WHERE  instr({haystack_sql(row)}, w.needle) > 0
                 AND  NOT EXISTS (SELECT 1 FROM txn_wallet_mention m
                                  WHERE m.txn_id = {row}.id AND m.term = w.term);"""


def remove_wallet_mention_triggers(conn: sqlite3.Connection) -> None:
    """Drop the triggers. Runs before the migrations: the account triggers read `txn`'s columns, and a
    migration that rebuilds or renames a table has SQLite check every trigger against the new shape.
    `install_wallet_mentions` recreates them after."""
    for name in _TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS trg_wallet_mention_{name}")


def install_wallet_mentions(conn: sqlite3.Connection) -> None:
    """Create the tables and the triggers, and settle the table against the wallets. Runs at every start,
    after the migrations."""
    remove_wallet_mention_triggers(conn)
    for statement in (
        """CREATE TABLE IF NOT EXISTS wallet_mention_term (
               term   TEXT NOT NULL,
               needle TEXT NOT NULL,
               PRIMARY KEY (term, needle)
           ) WITHOUT ROWID""",
        """CREATE TABLE IF NOT EXISTS txn_wallet_mention (
               txn_id TEXT NOT NULL,
               term   TEXT NOT NULL,
               PRIMARY KEY (txn_id, term)
           ) WITHOUT ROWID""",
        "CREATE INDEX IF NOT EXISTS idx_txn_wallet_mention_term ON txn_wallet_mention(term, txn_id)",
    ):
        conn.execute(statement)
    conn.execute(f"""
        CREATE TRIGGER trg_wallet_mention_txn_insert AFTER INSERT ON txn BEGIN
            {_row_mentions_sql('NEW')}
        END""")
    conn.execute(f"""
        CREATE TRIGGER trg_wallet_mention_txn_update
        AFTER UPDATE OF raw_name, merchant_name, display_name, import_evidence_json ON txn
        WHEN OLD.raw_name IS NOT NEW.raw_name OR OLD.merchant_name IS NOT NEW.merchant_name
          OR OLD.display_name IS NOT NEW.display_name OR OLD.import_evidence_json IS NOT NEW.import_evidence_json
        BEGIN
            DELETE FROM txn_wallet_mention WHERE txn_id = NEW.id;
            {_row_mentions_sql('NEW')}
        END""")
    conn.execute("""
        CREATE TRIGGER trg_wallet_mention_txn_delete AFTER DELETE ON txn BEGIN
            DELETE FROM txn_wallet_mention WHERE txn_id = OLD.id;
        END""")
    settle = _settle_statements()
    for name, event in (("insert", "INSERT"), ("delete", "DELETE"),
                        ("update", "UPDATE OF type, wallet_match_text, parent_account_id")):
        conn.execute(f"""
            CREATE TRIGGER trg_wallet_mention_account_{name} AFTER {event} ON account BEGIN
                {"; ".join(settle)};
            END""")
    for statement in settle:
        conn.execute(statement)
