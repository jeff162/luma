# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
The data database's migrations: the registry `init_db` advances an existing database through, the schema
version they stamp, and the data-init steps a restore runs again.

`db/database.py` holds the schema a fresh database is created at; this module holds every step between an
older database and that shape. The notes above `CURRENT_VERSION` say what each registered migration does.
"""

import json
import uuid

from backend.app_logging import log_info
from backend.db.epochs import RULE_REACH_EPOCH_KEY, bump_epoch


# Fresh installs are created directly at `CURRENT_VERSION` from the full schema in `init_db` and
# stamped there without replaying migrations. Existing databases are advanced in place by
# `run_migrations`, which applies every registered migration newer than the DB's recorded version.
#
# A migration has two halves: a *schema* change (ALTER/CREATE) and, for some, a *data-init* step that
# derives new fields from existing data (e.g. v6 display_name_source, v13 account types + money-movement
# consolidation, v15 last_effect_date + is_managed). These data-init steps are registered in
# `POST_RESTORE_DATA_INIT` and run again by `run_post_restore_data_init` after a **backup restore**: a
# restore loads the backup's rows into the already-current schema, so the schema half is a no-op, but the
# data-init half of every migration *newer than the backup* would otherwise be skipped — leaving derived
# fields empty. So restore runs exactly those (gated on the backup's recorded `schema_version`), in order.
#
# The migration chain was *reset* at the Luma rebrand: the historical v1..v32 migrations were dropped
# (there is no in-place upgrade path off a pre-rebrand database — those come across via backup/restore)
# and the baseline is `1`. Post-rebrand migrations register from v2 upward: v2 adds
# `category_rule.match_source_text`, v3 adds `txn.needs_review`, v4 adds `txn.recurring_series_id`
# (the recurring_series table itself is created by init_db's CREATE TABLE IF NOT EXISTS script), v5 adds
# rule-backed recurring series (`category_rule.is_recurring` + `recurring_series.rule_id`; the
# `recurring_membership_override` table is created by the same CREATE TABLE IF NOT EXISTS script).
# v14 adds `category_rule.match_expr` (multi-clause AND/contains merchant matcher). v15 adds
# `category_rule.last_effect_date` (stale-rule signal) + `category_rule.deleted_at` (rules trash).
# v18 adds the provider-agnostic `connection` credential store; v19 adds `provider_config` (app creds).
# v20 makes the account→connection link provider-neutral (external_account_id / connection_id / provider,
# drop plaid_item_id) and drops the vestigial `plaid_item` table. v23 adds the `connection_sync_log`
# diagnostics table (provider-sync log; see routers/sync.py). v24 adds the per-connection
# account mapping (`connection_account`, the input duplicate detection was missing for synced rows) plus
# `connection.captured_fields`, `txn.authorized_date`, and `csv_import_profile.terminal_window_days`.
# v25 flips that last column's default from 1 to 7 and rewrites the rows v24 wrote at 1 — a source is
# now assumed to lag its bank unless it says otherwise, since the reverse assumption silently drops real
# transactions (see the migration's own note). v31 adds `connection_sync_log.warnings`/`.advisories`, so a
# sync that succeeded while importing nothing stops looking identical to one that had nothing to import.
# v32 splits that log's `skipped` into the half that means data was lost and the half that is routine, and
# adds the per-account breakdown the connection card reads. v33 adds `connection.sync_started_at`, so a
# running sync stays visible after the page that started it is navigated away from. v61 stores each
# rejected duplicate's advisory sub-state (`import_batch_duplicate.review_substate`) instead of re-deriving
# it per read, so a file card can count the rejections still wanting a look. v62 adds
# `import_batch_rejected_row`, which keeps the rows an import refused rather than only counting them
# — the uploaded file is unrecoverable, so a count was the whole record of what a file left behind.
# v77 aligns every leaf category's `category_type` with its group's, the property a group's total
# depends on to equal the sum of its slices — enforced on every category write but not by a restore,
# which inserts verbatim.
# v63 lets a data source name a folder the server imports from unattended (`csv_import_profile.watch_*`
# plus `import_watch_file`, the per-file `(size, mtime)` watermark that keeps a scan off the disk).
# v65 records what period each import card covers (`import_batch.covers_*`) and backfills it, so the
# history organizes by the transactions a file carried rather than by when it was imported.
# v66 adds the marker for a card whose stored detail has been cleared, and v67 renames it to
# `import_batch.detail_cleared_at` once that action stopped removing the card from the history and
# became maintenance over the detail alone. Nothing to backfill in either. v68 adds `import_batch.updated_count`,
# the rows an import corrected rather than added — a source revising an amount between two exports was
# previously counted as neither imported nor deduped, so the ledger changed and nothing said so. v69 adds
# `import_batch.ignored_count` for the rows a source restated from its own prior import, which stop being
# written to the duplicate report at all. v70 adds `txn.source_transaction_id`, the identifier a file source
# gives each row, matched only within the data source that issued it. v71 moves Plaid's stored transaction
# ids under the `plaid:` prefix, the namespace every other provider's ids already had. v72 removes from
# every duplicate report the rows v69 stopped writing — a source restating its own prior import — so an
# older report reads as one written today, and compacts the file once afterwards. v73 adds
# `recurring_signal_dismissal.one_off`, an Amount changed finding dismissed as "fine this time". v74 adds
# `owner.flag_new_for_review`, which moves arrival flagging from one ledger-wide setting to each owner. v75
# removes from every stored rule-suggestion review the transactions that no longer exist. v76 adds
# `amazon_pending_item.consumed_batch_id`, so undoing an orders import returns the parked items it attached.
# v78 adds `recurring_rescan_owed`, so a recurring rescan a write owes survives the scan failing. v79 adds
# `recurring_series.rule_fingerprint`, so a scoped scan can leave a rule-backed series alone until an edit
# or its rule changes what it holds. v80 records on each Amazon card the Amazon account it imported
# into, which the import history groups a vendor's cards by; older cards are backfilled from their rows,
# and a card with none (an items-only card holding parked detail) is left unattributed. v81 adds
# `rule_conflict`, the rule pairs a categorization pass caught deciding a transaction arbitrarily. v82 adds
# `backup_history`, the backups this system made. v83 adds `backup_history.deleted_at`, the history's trash.
# v84 drops `merchant_rename`, a pattern → clean-name table nothing ever wrote or read; a category rule's
# `clean_name` is the rename. v85 adds `category_rule.priority_level`, the user's own precedence term.
# v86 adds `csv_import_profile.decimal_separator`, how a source's files write a number.
# v87 adds `backup_history.database_check`, whether the databases passed their check as a backup was made.
# v88 gives every user their own copy of the shared saved tag reports and saved filters, which became
# per-user preferences. v89 adds `connection.provider_request_budget_at`, when the request budget was last
# written, which a restore compares. v91 adds rule alerts: `category_rule.alert` and `.alert_message`, and
# `rule_alert_hit`, the transactions an alert caught as they arrived. v92 adds `account.wallet_match_text`
# and carries the PayPal pairing's links, review layout and Tasks dismissal over to the wallet pairing.
# v93 adds `connection_account.nickname`, a display name for a provider account. v94 drops it again and
# adds `connection.nickname`, the name a connection is shown by. v95 adds
# `csv_import_profile.watch_restore_pending`, a watched folder a restore from another system switched off
# and nobody has yet said to use here or clear. v96 adds `connection_account.replaced_by` and
# `.last_listed_at`, the provider account that took over a local account and the last day a pull's listing
# returned it. v97 adds `account_balance`, the balances a source stated for an account, and
# `connection.realtime_balances`, whether a connection's syncs ask for a live balance. v98 adds
# `account.exclude_from_net_worth`. v99 adds `account_balance.import_batch_id`, the import that stated a
# balance read from a file's balance column. v100 adds `account.net_worth_from`, the first date net worth
# counts a group from. v101 renames those two `exclude_from_balance_totals` and `balance_totals_from`, and
# the Dashboard's saved `net_worth` view `balances`. v102 adds `account.closed_on`, the last day an account
# was open. v103 adds `owner.count_uncategorized_in_tasks`, whether an owner's uncategorized transactions
# count toward the Tasks reminder. v104 drops `txn.owner_id`, a copy of the
# owner a row's account group already decides. v105 adds `import_watch_file.reason_code`, why a watched
# file is waiting, which Tasks groups a source's files by. v106 removes the copies of a rejected synced row
# that repeated syncs filed in the duplicate reports. v107 pairs every stored duplicate report one-to-one,
# so an existing transaction is named by one row of a report rather than by each row that resembles it. v108
# stores the transaction id on a PayPal file's held rows that predate reading it, and confirms as duplicates
# the rows whose id a source's duplicate records already hold for a row of another origin. v111 adds
# `recurring_series.name_source`, whether a series' name follows its charges or is one the user typed. v113
# replaces `idx_txn_account` with `idx_txn_account_date`, which also finds each account's newest row. v114
# adds the date to `idx_txn_amount_round`, so a lookup by amount within a few days seeks the window. v115
# lists the garbled copies already among connections' rows, in the data-problem tables it arrives with.
# v116 adds `data_problem.ticket`. v117 adds `connection.deferred_removals`, the removals a provider reported
# that a sync has not yet applied. v118 adds `connection.paging_start_cursor`, where an unfinished run of pages
# began, which a provider whose data changed mid-run is read again from. v119 adds `ingest_followup_owed`, the
# checks an ingest owes the rows it brought, so one that fails is run again. v120 adds
# `category_rule.trashed_series_json`, a trashed recurring rule's series, kept for restore. v121 moves deleted
# categories that lost their group under Unassigned, and aligns leaf types with their groups' again. v122
# adds `import_batch_sync_skip`, the skipped rows a sync card already counts, and cuts Plaid coverage back to
# what each account received. v123 adds `connection_account.history_owed`, set on an account whose
# transactions were dropped before it was mapped. v124 releases the card charges an Amazon order held when it was
# trashed or deleted. v125 adds `txn.date_source`, whether the user set a transaction's date, gives the two
# categories the app files money movement into a key, and clears what still named a deleted category. v126 adds
# `txn.amount_change_json`, what a source revising an amount did to a split or a reimbursement's claims.

# Bumping this line is the activation step, so it is the *last* edit a migration gets. A dev server
# running under `--reload` applies the new version the moment this file is saved, against whichever
# database it is pointed at — including the developer's own. Land everything the migration reads or
# writes first, then come back here.
CURRENT_VERSION = 126

# Kept as a literal rather than imported from `services.duplicate_detection`, which imports `db.database`
# and so this module. It must stay equal to that module's DEFAULT_TERMINAL_WINDOW_DAYS, which owns the
# reasoning; the same value is also the DDL default for both `csv_import_profile` and `connection_account`.
DEFAULT_CSV_TERMINAL_WINDOW_DAYS = 7

MIGRATIONS = {}


def migration(version):
    def decorator(fn):
        MIGRATIONS[version] = fn
        return fn
    return decorator


@migration(2)
def _add_rule_match_source_text(conn):
    # Opt-in per-rule flag to also match the keyword against a row's captured import source text
    # (description + extra evidence fields). Existing rules default to 0 (name-only), preserving
    # behavior. Fresh installs get the column from the baseline CREATE TABLE in init_db.
    conn.execute("ALTER TABLE category_rule ADD COLUMN match_source_text INTEGER NOT NULL DEFAULT 0")


@migration(3)
def _add_txn_needs_review(conn):
    # Per-transaction "needs review" flag: freshly imported/synced rows start at 1 so the user can look
    # them over; existing rows default to 0 (out of the review pool). Fresh installs get the column from
    # the baseline CREATE TABLE; its partial index is (re)created in init_db just after migrations, where
    # the column is guaranteed to exist on both fresh and migrated databases.
    conn.execute("ALTER TABLE txn ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0")


@migration(4)
def _add_recurring_series(conn):
    # Recurring-series support. The recurring_series table itself is created by init_db's
    # `CREATE TABLE IF NOT EXISTS` script (which runs on both fresh and migrated databases before this
    # migration), so this migration only adds the txn membership column that an existing txn table lacks.
    # Default NULL so existing rows belong to no series until the next detector scan; its partial index
    # is (re)created in init_db just after migrations, where the column is guaranteed to exist.
    # ON DELETE SET NULL matches the fresh-install baseline CREATE TABLE, so a series can be deleted while
    # it still has linked rows on both paths. (Databases migrated before this action was added carry a
    # NO ACTION FK instead; delete_series unlinks members first so it works there regardless.)
    conn.execute("ALTER TABLE txn ADD COLUMN recurring_series_id TEXT REFERENCES recurring_series(id) ON DELETE SET NULL")


@migration(5)
def _add_rule_backed_recurring(conn):
    # Rule-backed recurring series: a rule flagged is_recurring owns a recurring_series whose membership
    # is the rule's matches (spanning payee-name variants the derived payee_key key can't). Both columns
    # are added here in one migration; fresh installs get them from the baseline CREATE TABLEs. The new
    # recurring_membership_override table (pin/exclude corrections) is created by init_db's CREATE TABLE
    # IF NOT EXISTS script on both paths, so it needs no ALTER here.
    # rule_id ON DELETE SET NULL matches the fresh baseline; delete_rule drops the linked series explicitly.
    conn.execute("ALTER TABLE category_rule ADD COLUMN is_recurring INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE recurring_series ADD COLUMN rule_id TEXT REFERENCES category_rule(id) ON DELETE SET NULL")


@migration(6)
def _add_txn_display_name_source(conn):
    # Give display_name the provenance category_source already carries, so a rename can be attributed
    # (manual / rule / import / enrichment) and a deliberate manual rename protected from later rules
    # and reconciliation. Fresh installs get the column from the baseline CREATE TABLE.
    conn.execute("ALTER TABLE txn ADD COLUMN display_name_source TEXT")
    _backfill_display_name_source(conn)


def _backfill_display_name_source(conn):
    # `txn` stores no per-row rule_id (rule linkage exists only for recurring series/tags), so a name's
    # provenance has to be re-derived. Per row, in order: (1) a *currently-matching* rule whose
    # clean_name equals the row's display_name → 'rule' (a rule owns the name; a later re-apply may
    # refresh it); (2) else display_name differs from both merchant_name and raw_name → 'manual' (a
    # deliberate rename, protected forever); (3) else → 'import'. This attributes the name to a rule
    # where one is responsible and otherwise protects deliberate renames — more precise than a bare
    # "differs from raw" guess. Rows with no display_name are left NULL (no name to attribute).
    #
    # Reuses the live categorizer so step (1) matches exactly what an actual rule apply would do (no
    # drift). Imported lazily to keep the db layer free of a service-layer import cycle; the pass is
    # one-time (only when advancing past v6) and mirrors recategorize_all's shape.
    from backend.services.account_groups import group_owner_sql
    from backend.services.categorizer import (
        categorize_transaction,
        load_categorization_rules,
        source_match_text_from_json,
    )

    rows = conn.execute(
        f"""SELECT t.id, t.merchant_name, t.display_name, t.raw_name, t.amount,
                  {group_owner_sql("t.account_id")} AS owner_id,
                  t.account_id, COALESCE(a.parent_account_id, t.account_id) AS effective_account_id,
                  t.import_evidence_json
           FROM   txn t
           JOIN   account a ON a.id = t.account_id"""
    ).fetchall()
    rules = load_categorization_rules(conn)
    needs_source_text = any(rule["match_source_text"] for rule in rules)

    def _norm(value):
        return (value or "").strip()

    for row in rows:
        display_name = row["display_name"]
        if not _norm(display_name):
            continue  # no name to attribute; leave source NULL
        source_text = source_match_text_from_json(row["import_evidence_json"]) if needs_source_text else None
        result = categorize_transaction(
            row["merchant_name"], row["raw_name"], row["amount"], conn,
            owner_id=row["owner_id"], account_id=row["account_id"],
            effective_account_id=row["effective_account_id"], rules=rules, source_text=source_text,
        )
        rule_clean = result.get("clean_name") if isinstance(result, dict) else None
        if _norm(rule_clean) and _norm(rule_clean) == _norm(display_name):
            source = "rule"
        elif _norm(display_name) != _norm(row["merchant_name"]) and _norm(display_name) != _norm(row["raw_name"]):
            source = "manual"
        else:
            source = "import"
        conn.execute("UPDATE txn SET display_name_source = ? WHERE id = ?", (source, row["id"]))


@migration(7)
def _add_import_batch_duplicate_enrichment(conn):
    # Enrich-on-duplicate: when an import row matches an existing transaction, its novel detail can be
    # folded into that row's import_evidence. These columns record the outcome on the duplicate report
    # so it can be surfaced and reversed: enriched_txn_id (the row that received detail),
    # enriched_delta_json (exactly what was added, for a clean undo), enriched_at. Fresh installs get
    # them from the baseline CREATE TABLE.
    conn.execute("ALTER TABLE import_batch_duplicate ADD COLUMN enriched_txn_id TEXT")
    conn.execute("ALTER TABLE import_batch_duplicate ADD COLUMN enriched_delta_json TEXT")
    conn.execute("ALTER TABLE import_batch_duplicate ADD COLUMN enriched_at TEXT")


@migration(8)
def _add_import_profile_enrich_from_source(conn):
    # Per-source auto-enrich opt-in: when set on a data source, importing from it folds each hard-rejected
    # duplicate's novel detail into the existing transaction it matched (silently, but reported and
    # reversible). Off by default. Fresh installs get the column from the baseline CREATE TABLE.
    conn.execute("ALTER TABLE csv_import_profile ADD COLUMN enrich_from_source INTEGER NOT NULL DEFAULT 0")


@migration(9)
def _add_import_batch_source_kind(conn):
    # Provenance class of an import batch, for history grouping: NULL = ordinary CSV import,
    # 'marketplace:<vendor>' marks a dedicated marketplace importer's batch (see the import_batch baseline
    # CREATE TABLE). Fresh installs get the column from that baseline; existing databases gain it here.
    conn.execute("ALTER TABLE import_batch ADD COLUMN source_kind TEXT")


@migration(10)
def _add_amazon_funding_map(conn):
    # Amazon funding-source → account map: keys a payment instrument (card last-4 + network) to the
    # system account it charges, so the Amazon importer can constrain its card-charge search. Fresh
    # installs get the table + its partial unique indexes from init_db's baseline CREATE TABLE; existing
    # databases gain them here (the same DDL, so both paths converge).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS amazon_funding_map (
            id                 TEXT PRIMARY KEY,
            last4              TEXT NOT NULL,
            network            TEXT,
            amazon_account_id  TEXT REFERENCES account(id) ON DELETE CASCADE,
            funding_account_id TEXT REFERENCES account(id) ON DELETE CASCADE,
            created_at         TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at         TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_amazon_funding_global
            ON amazon_funding_map(last4, COALESCE(network, ''))
            WHERE amazon_account_id IS NULL
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_amazon_funding_override
            ON amazon_funding_map(last4, COALESCE(network, ''), amazon_account_id)
            WHERE amazon_account_id IS NOT NULL
    """)


@migration(11)
def _add_import_profile_source_kind(conn):
    # Provenance class of a data source (import profile), mirroring import_batch.source_kind: NULL = an
    # ordinary user-created source, 'source:paypal' marks the auto-created system PayPal source that all
    # PayPal imports attach to (so PayPal imports group under one header and share one money-movement
    # review). Fresh installs get the column from the csv_import_profile baseline; existing databases here.
    conn.execute("ALTER TABLE csv_import_profile ADD COLUMN source_kind TEXT")


@migration(12)
def _add_import_batch_recon_cache(conn):
    # Cache for the Amazon reconciliation attention count (expensive to compute; read on every history load
    # and Tasks poll). recon_attention_count holds the last computed value; recon_epoch holds the global
    # recon epoch it was computed at, so a batch trailing the current epoch is recomputed lazily. Fresh
    # installs get both columns from the import_batch baseline CREATE TABLE; the epoch-bump triggers are
    # created for both paths after run_migrations (they reference tables that exist by then).
    conn.execute("ALTER TABLE import_batch ADD COLUMN recon_attention_count INTEGER")
    conn.execute("ALTER TABLE import_batch ADD COLUMN recon_epoch INTEGER")


@migration(13)
def _add_rule_account_type(conn):
    # Account *type* as a rule scope criterion ('paypal', 'amazon', …): a rule matches only rows whose
    # effective account is of this type, so one rule covers every account of the type. Fresh installs get
    # the column from the category_rule baseline CREATE TABLE. This migration also does the one-time data
    # move the criterion enables for its first consumer, the PayPal money-movement rules:
    #   1. mark accounts that already received PayPal imports as type='paypal' (only generic current types,
    #      so a deliberately-set type is never clobbered), and
    #   2. consolidate the existing per-account money-movement rules onto a single account_type='paypal'
    #      scope (dedup by keyword), the rule shape create_money_movement_rules now produces.
    conn.execute("ALTER TABLE category_rule ADD COLUMN account_type TEXT")
    _backfill_account_types_and_money_movement(conn)


def _backfill_account_types_and_money_movement(conn):
    # The *data* half of migration 13 (the ALTER lives in the migration). Also re-run after restoring a
    # backup older than v13, so pre-v13 data gets the same one-time transform. Idempotent-enough to run
    # once per DB: the type backfill only touches generic types, and the consolidation collapses per-account
    # money-movement rules to one per keyword (a no-op once already consolidated).
    # 1. Backfill PayPal account types from PayPal import provenance.
    conn.execute(
        """
        UPDATE account SET type = 'paypal'
        WHERE id IN (
            SELECT DISTINCT t.account_id FROM txn t
            JOIN import_batch b ON b.id = t.import_batch_id
            WHERE b.source_kind = 'source:paypal' AND t.account_id IS NOT NULL
        )
          AND (type IS NULL OR type IN ('depository', 'other', 'p2p'))
        """
    )

    # 2. Consolidate money-movement rules (match_source_text, pointing at the excluded "Money movement"
    #    leaf, account_id-scoped) onto account_type='paypal'. Resolve the leaf structurally (under the
    #    seeded Transfers group); a database with no money movement set up simply matches nothing.
    mm_leaf = conn.execute(
        """SELECT c.id FROM category c JOIN category p ON p.id = c.parent_id
           WHERE c.name = 'Money movement' AND p.name = 'Transfers' AND p.parent_id IS NULL"""
    ).fetchone()
    if mm_leaf:
        leaf_id = mm_leaf["id"]
        conn.execute(
            """UPDATE category_rule SET account_type = 'paypal', account_id = NULL
               WHERE match_source_text = 1 AND account_id IS NOT NULL AND category_id = ?""",
            (leaf_id,),
        )
        # Rows are now uniform except keyword — keep one rule per keyword (rule_tag cascades on delete).
        conn.execute(
            """DELETE FROM category_rule
               WHERE match_source_text = 1 AND account_type = 'paypal' AND category_id = ?
                 AND id NOT IN (
                    SELECT MIN(id) FROM category_rule
                    WHERE match_source_text = 1 AND account_type = 'paypal' AND category_id = ?
                    GROUP BY keyword
                 )""",
            (leaf_id, leaf_id),
        )


@migration(14)
def _add_rule_match_expr(conn):
    # Multi-clause merchant matching: an optional JSON expression that supersedes the single-substring
    # `keyword` when present. Shape `{"op":"and","clauses":[{"type":"contains","text":"…"}, …]}` — v1 fixes
    # op='and' and type='contains' (AND-only, contains-only). A rule with match_expr matches a row only
    # when *every* clause's text is a substring of the row's name text (or, for match_source_text rules, of
    # its source text). `keyword` stays populated as the sorted, space-joined clause texts so it remains the
    # LIKE-search target and its LENGTH keeps driving specificity ordering (≈ summed clause length, which
    # still ranks a subsuming rule above the one it subsumes). NULL = an ordinary single-keyword rule,
    # evaluated exactly as before. Fresh installs get the column from the category_rule baseline CREATE TABLE.
    conn.execute("ALTER TABLE category_rule ADD COLUMN match_expr TEXT")


@migration(15)
def _add_rule_last_effect_and_trash(conn):
    # Two columns supporting stale-rule cleanup:
    #   last_effect_date — the newest transaction *date* this rule has applied a live effect (category /
    #     rename / tag) to. A monotonic-forward "is this rule still doing anything" signal that drives the
    #     cleanup sweep and sort. Maintained incrementally at the apply sites going forward; seeded once
    #     here from the current owned state.
    #   deleted_at — soft-delete marker for the rules trash: a trashed rule is recoverable and is ignored by
    #     the categorizer and by matcher-identity, but its row (and rule_tag) survive for restore.
    #   is_managed — 1 = an app-managed rule (the auto-created PayPal money-movement Type rules), which the
    #     stale-rule cleanup pre-excludes so a sweep can't quietly remove infrastructure the app maintains.
    # Fresh installs get all three from the category_rule baseline CREATE TABLE.
    #
    # The ALTERs are guarded add-if-missing so this migration is *safe to re-run* — the migration runner only
    # stamps the version after this returns, so a mid-way failure re-runs cleanly on the next boot.
    existing = {r["name"] for r in conn.execute("PRAGMA table_info(category_rule)")}
    if "last_effect_date" not in existing:
        conn.execute("ALTER TABLE category_rule ADD COLUMN last_effect_date TEXT")
    if "deleted_at" not in existing:
        conn.execute("ALTER TABLE category_rule ADD COLUMN deleted_at TEXT")
    if "is_managed" not in existing:
        conn.execute("ALTER TABLE category_rule ADD COLUMN is_managed INTEGER NOT NULL DEFAULT 0")
    _seed_rule_cleanup_data(conn)


def _seed_rule_cleanup_data(conn):
    # The *data* half of migration 15 (the ALTERs live in the migration). Also re-run after restoring a
    # backup older than v15, so restored data gets the same managed-flagging + last_effect_date seed.
    # Flag existing money-movement rules as managed (match_source_text, account_type-scoped, pointing at the
    # seeded Transfers → Money movement leaf) so they're excluded from cleanup like newly-created ones.
    mm_leaf = conn.execute(
        """SELECT c.id FROM category c JOIN category p ON p.id = c.parent_id
           WHERE c.name = 'Money movement' AND p.name = 'Transfers' AND p.parent_id IS NULL"""
    ).fetchone()
    if mm_leaf:
        conn.execute(
            "UPDATE category_rule SET is_managed = 1 WHERE match_source_text = 1 AND account_type IS NOT NULL AND category_id = ?",
            (mm_leaf["id"],),
        )
    # The seed is *best-effort*: a hiccup deriving the initial dates must never leave the migration
    # half-applied. A skipped seed self-heals — forward stamping and the next Run categorization populate
    # last_effect_date. NULL dates just read as "never used" until then.
    try:
        _backfill_rule_last_effect_date(conn)
    except Exception as exc:  # noqa: BLE001 — best-effort seed; the columns are what must land
        log_info(
            f"[db] rule last_effect_date backfill skipped ({exc}); will populate on next categorization",
            keep_in_file=True,
        )


def _backfill_rule_last_effect_date(conn):
    # Seed last_effect_date once: for each transaction, attribute its date to the rule(s) currently supplying
    # a *live* effect on it — the winning category rule (row is category_source='rule' and matches), the
    # winning rename rule (display_name_source='rule'), and any rule contributing a live tag — keeping the max
    # date per rule. Reuses the live categorizer so attribution matches what an apply would do (no drift).
    # One-time (only when advancing past v15); O(txns × rules), acceptable as an upgrade step.
    from backend.services.account_groups import group_owner_sql
    from backend.services.categorizer import (
        categorize_transaction,
        effect_rule_ids,
        load_categorization_rules,
        load_rule_tags_by_id,
        source_match_text_from_json,
    )

    # Skip on a partial/legacy schema (the isolated per-migration unit tests hand-build minimal tables):
    # the derived seed needs the full modern columns. A skipped seed is safe — forward stamping and the
    # next Run categorization populate last_effect_date anyway.
    txn_cols = {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}
    rule_cols = {r["name"] for r in conn.execute("PRAGMA table_info(category_rule)")}
    account_cols = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    required_txn = {"date", "merchant_name", "display_name", "raw_name", "amount",
                    "account_id", "category_id", "category_source", "display_name_source", "import_evidence_json"}
    required_rule = {"amount_min", "amount_max", "debit_credit", "owner_id", "clean_name", "account_type", "match_expr"}
    if not (required_txn <= txn_cols and required_rule <= rule_cols and "owner_id" in account_cols):
        return

    rules = load_categorization_rules(conn)
    if not rules:
        return
    rules_by_id = {r["id"]: r for r in rules}
    rule_tags_by_id = load_rule_tags_by_id(conn)
    needs_source_text = any(r["match_source_text"] for r in rules)

    rows = conn.execute(
        f"""SELECT t.id, t.date, t.merchant_name, t.display_name, t.raw_name, t.amount,
                  {group_owner_sql("t.account_id")} AS owner_id,
                  t.account_id, t.category_id, t.category_source, t.display_name_source, t.import_evidence_json,
                  COALESCE(a.parent_account_id, t.account_id) AS effective_account_id,
                  COALESCE(p.type, a.type) AS effective_account_type
           FROM   txn t
           JOIN   account a ON a.id = t.account_id
           LEFT   JOIN account p ON p.id = a.parent_account_id"""
    ).fetchall()

    max_date: dict = {}

    def bump(rule_id, date):
        if date and (rule_id not in max_date or date > max_date[rule_id]):
            max_date[rule_id] = date

    for row in rows:
        date = row["date"]
        if not date:
            continue
        source_text = source_match_text_from_json(row["import_evidence_json"]) if needs_source_text else None
        result = categorize_transaction(
            row["merchant_name"], row["raw_name"], row["amount"], conn,
            owner_id=row["owner_id"], account_id=row["account_id"],
            effective_account_id=row["effective_account_id"], effective_account_type=row["effective_account_type"],
            rules=rules, rule_tags_by_id=rule_tags_by_id, source_text=source_text,
        )
        if not result:
            continue
        # Credit the rule(s) that *win* this row — the same "would this rule supply the effect" attribution
        # every live apply/import path uses (effect_rule_ids), so the seed agrees with incremental stamping.
        # Crucially this credits a row the rule wins even when import or an earlier manual set currently holds
        # the category/name (category_source != 'rule'): the rule is still what categorizes that merchant, so
        # it isn't stale. A row shadowed by a more-specific rule credits that winner, not this rule.
        for rid in effect_rule_ids(result, rules_by_id, rule_tags_by_id):
            bump(rid, date)

    for rid, date in max_date.items():
        conn.execute("UPDATE category_rule SET last_effect_date = ? WHERE id = ?", (date, rid))


@migration(16)
def _add_amazon_pending_item(conn):
    # Amazon items imported *before* their orders file: instead of discarding them, their per-item detail is
    # parked here keyed by order id, so a later import of the matching orders file auto-attaches it (no manual
    # re-import). One row per order id (upserted), holding the items as JSON. `parked_batch_id` ties the row
    # to the orphan import that created it, so undoing that import removes its parked items. Fresh installs get
    # the table from the baseline CREATE in init_db.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS amazon_pending_item (
            order_id         TEXT PRIMARY KEY,
            items_json       TEXT NOT NULL,
            source_file      TEXT,
            source_file_hash TEXT,
            parked_batch_id  TEXT,
            created_at       TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)


@migration(17)
def _add_amazon_charge_reviewed(conn):
    # Acknowledgments for the reconciliation report's reverse-scan ("Unaccounted charge") bucket: a charge the
    # user marked reviewed drops out of the batch's attention count while staying listed. One row per charge.
    # Fresh installs get the table from the baseline CREATE in init_db.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS amazon_charge_reviewed (
            txn_id      TEXT PRIMARY KEY REFERENCES txn(id) ON DELETE CASCADE,
            reviewed_at TEXT NOT NULL
        )
    """)


@migration(18)
def _add_connection_table(conn):
    # Provider-agnostic connections supersede plaid_item as the credential store. Fresh installs get the table from init_db's baseline
    # CREATE; existing databases get it here, then legacy plaid_item rows are folded into connection rows
    # (the data half, below). This runs before v20, which renames the account columns and finally drops the
    # plaid_item table — so the plaid_item_id references here operate on the still-legacy pre-v20 schema.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS connection (
            id             TEXT PRIMARY KEY,
            provider       TEXT NOT NULL,
            external_id    TEXT,
            credential     TEXT NOT NULL DEFAULT '',
            credential_enc TEXT,
            institution    TEXT,
            created_at     TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_connection_provider_external ON connection(provider, external_id)"
    )
    _backfill_connections_from_plaid_items(conn)


def _backfill_connections_from_plaid_items(conn):
    # Fold each legacy plaid_item row into a provider='plaid' connection, carrying the encrypted credential
    # verbatim. The vault AAD for provider='plaid' is keyed on external_id == item_id (see
    # crypto_service._connection_aad), so the ciphertext still decrypts unchanged — no re-keying, no unlock
    # needed here. Idempotent: an item already represented by a connection is skipped, so this is safe to
    # re-run. Guarded on both tables existing (the isolated per-migration unit tests hand-build minimal
    # schemas). institution is best-effort from an account already linked to the item.
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "plaid_item" not in tables or "connection" not in tables:
        return
    for item in conn.execute("SELECT item_id, access_token, access_token_enc FROM plaid_item").fetchall():
        already = conn.execute(
            "SELECT 1 FROM connection WHERE provider = 'plaid' AND external_id = ?",
            (item["item_id"],),
        ).fetchone()
        if already:
            continue
        inst = conn.execute(
            "SELECT institution FROM account WHERE plaid_item_id = ? AND institution IS NOT NULL LIMIT 1",
            (item["item_id"],),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO connection (id, provider, external_id, credential, credential_enc, institution)
            VALUES (?, 'plaid', ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                item["item_id"],
                item["access_token"],
                item["access_token_enc"],
                inst["institution"] if inst else None,
            ),
        )


@migration(19)
def _add_provider_config_table(conn):
    # App-level provider credentials move out of `.env` into the vaulted DB. Fresh installs get the table from init_db's baseline CREATE; existing databases get it here.
    # There is **no data migration** (decided 2026-08-01): the app credential is re-entered once via the
    # provider Configure card, and `.env` remains a bootstrap/override the resolver still falls back to.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS provider_config (
            provider   TEXT PRIMARY KEY,
            client_id  TEXT NOT NULL DEFAULT '',
            secret     TEXT NOT NULL DEFAULT '',
            secret_enc TEXT,
            env        TEXT NOT NULL DEFAULT 'sandbox',
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)


@migration(20)
def _account_connection_columns(conn):
    # Make the account→connection link provider-neutral. Rename
    # plaid_account_id → external_account_id (the per-account provider handle); replace the plaid_item_id
    # string — a Plaid item_id, or the 'csv_import'/'manual' sentinels — with an explicit connection_id FK
    # (→ connection.id, NULL when an account isn't backed by a live connection) plus a provider
    # discriminator; then drop the now-vestigial plaid_item table (connection has been the credential store
    # since v18). Uses in-place ALTERs (SQLite ≥ 3.35 for DROP COLUMN) rather than a table rebuild, so the
    # account.id that every other table's FK references is never dropped. Fresh installs get the final shape
    # from init_db's baseline CREATE and never reach here.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    if "external_account_id" in cols or "plaid_account_id" not in cols:
        return  # already migrated, or a minimal hand-built fixture without the legacy column
    conn.execute("ALTER TABLE account RENAME COLUMN plaid_account_id TO external_account_id")
    conn.execute(
        "ALTER TABLE account ADD COLUMN connection_id TEXT REFERENCES connection(id) ON DELETE SET NULL"
    )
    conn.execute("ALTER TABLE account ADD COLUMN provider TEXT")
    # Backfill from the legacy plaid_item_id: a real item_id joins to its connection (id + provider), while
    # the sentinels map to an origin-only provider with no connection (connection_id stays NULL).
    conn.execute("""
        UPDATE account
           SET connection_id = (SELECT c.id FROM connection c WHERE c.external_id = plaid_item_id),
               provider = COALESCE(
                   (SELECT c.provider FROM connection c WHERE c.external_id = plaid_item_id),
                   CASE plaid_item_id WHEN 'csv_import' THEN 'csv'
                                      WHEN 'manual'     THEN 'manual'
                                      ELSE 'plaid' END)
    """)
    conn.execute("ALTER TABLE account DROP COLUMN plaid_item_id")
    conn.execute("DROP TABLE IF EXISTS plaid_item")


@migration(21)
def _add_import_batch_connection_id(conn):
    # A data-source sync now records its rows on a per-(connection, calendar-month) import_batch card
    # (source_kind='connection_sync'), so synced rows carry an import_batch_id and gain a duplicate-review
    # home like any imported file (record-first, then detection). connection_id links
    # the period card back to the connection that produced it; it is the indexed key sync uses to resolve
    # "the current period's card for this connection". NULL for ordinary CSV/marketplace batches. Fresh
    # installs get the column + index from the import_batch baseline CREATE TABLE; existing databases here.
    conn.execute(
        "ALTER TABLE import_batch ADD COLUMN connection_id TEXT REFERENCES connection(id) ON DELETE SET NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_import_batch_connection ON import_batch(connection_id)"
    )


@migration(22)
def _add_connection_sync_cursor(conn):
    # Cursor-based incremental sync via the provider's /transactions/sync API (Plaid). `transactions_cursor`
    # persists the paging cursor per connection so routine syncs pull only deltas; `initial_sync_complete`
    # records whether the historical backfill has finished (HISTORICAL_UPDATE_COMPLETE), which decides
    # whether synced rows land on the connection's single "initial import" card or the monthly period cards.
    # Fresh installs get both columns from the connection baseline CREATE TABLE; existing databases here.
    # A database from before v18 has no `connection` table, so init_db's script creates it in today's
    # shape before this runs, columns included.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection)").fetchall()}
    if "transactions_cursor" not in cols:
        conn.execute("ALTER TABLE connection ADD COLUMN transactions_cursor TEXT")
    if "initial_sync_complete" not in cols:
        conn.execute("ALTER TABLE connection ADD COLUMN initial_sync_complete INTEGER NOT NULL DEFAULT 0")


@migration(23)
def _add_connection_sync_log(conn):
    # Developer-options diagnostic log of provider sync calls, so a sync that under-fetches (e.g. only the
    # ~30-day Initial Update lands, never the historical backfill) can be explained from the recorded
    # transactions_update_status sequence rather than guessed at. Purely additive; captured only when
    # developer options are enabled (see routers/sync.py). Fresh installs get the table from the connection
    # baseline CREATE in init_db; existing databases gain it here. The started_at index is created in
    # init_db just after migrations, where the table is guaranteed to exist on both paths.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS connection_sync_log (
            id              TEXT PRIMARY KEY,
            connection_id   TEXT REFERENCES connection(id) ON DELETE SET NULL,
            provider        TEXT,
            institution     TEXT,
            started_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            finished_at     TEXT,
            mode            TEXT,
            days_requested  INTEGER,
            cursor_before   TEXT,
            cursor_after    TEXT,
            pages           INTEGER NOT NULL DEFAULT 0,
            added           INTEGER NOT NULL DEFAULT 0,
            updated         INTEGER NOT NULL DEFAULT 0,
            removed         INTEGER NOT NULL DEFAULT 0,
            skipped         INTEGER NOT NULL DEFAULT 0,
            status_sequence TEXT,
            final_status    TEXT,
            became_complete INTEGER NOT NULL DEFAULT 0,
            error           TEXT
        )
    """)


@migration(24)
def _add_connection_account_mapping(conn):
    # Per-connection account mapping (the data-source analog of a CSV import's account step) plus the
    # fields a connection captures. `connection_account` itself is created by init_db's CREATE TABLE IF
    # NOT EXISTS script on both paths, so only the columns on *existing* tables are added here; its
    # account_id index is likewise in the baseline script, since the table is new and cannot predate it.
    #
    # The mapping is not merely UX: it is the missing input to duplicate detection. The ladder's
    # cross-account rules fire only when the receiving account already appears in the matching coverage or
    # was explicitly declared an alias, and a sync could satisfy neither — so a charge already imported
    # from a CSV came back from the provider as a second copy on a second account. See docs/data-model.md.
    # Already there when init_db's script created `connection` for a database from before v18 (see v22).
    if "captured_fields" not in {r["name"] for r in conn.execute("PRAGMA table_info(connection)").fetchall()}:
        conn.execute("ALTER TABLE connection ADD COLUMN captured_fields TEXT")
    # The transaction/authorization date, distinct from `date` (posted). Two sources routinely date the
    # same charge differently — one reports the transaction date, the other the posted date — so the
    # ladder tests both. NULL wherever the source publishes only one date, which is most CSVs.
    conn.execute("ALTER TABLE txn ADD COLUMN authorized_date TEXT")
    # How many trailing days of a source's covered range are SOFT (reconciled one-to-one rather than
    # blanket-rejected). See v25, which is what actually moves this off the original single-terminal-day
    # behavior — the two are split so a database that already ran v24 lands in the same place as one
    # migrating straight through.
    conn.execute("ALTER TABLE csv_import_profile ADD COLUMN terminal_window_days INTEGER NOT NULL DEFAULT 7")

    _backfill_connection_account_mapping(conn)


def _backfill_connection_account_mapping(conn):
    """Data half of v24 (also replayed after a restore from an older backup).

    Two fixes, both about existing connections looking like brand-new unmapped ones:

    1. Every account already linked to a connection gets a `connection_account` row recording what is
       already true — that this local account IS that provider account — as `mapping_mode='existing'`.
       Without it, a connection the user linked months ago would show every account as undecided and the
       ladder would treat none of them as an alias.
    2. Sync cards' `import_batch_account.csv_value` is rewritten from the provider's opaque external
       account id to the provider account label. Rows keyed on the opaque id are invisible to every
       source-scoped rule and read as noise in the import history.

    Coverage is deliberately NOT seeded here. It cannot be derived from schema alone — only from the
    ledger — and a connection with a hole in the middle of its history (a past disconnect or cursor reset)
    would claim a range it does not cover and hard-reject legitimate rows inside it. That derivation is a
    local, inspect-before-applying step, not a migration.
    """
    # Same guard, and same reason, as v20's: a minimal hand-built fixture may not carry the provider-link
    # columns v20 introduces, and there is nothing to backfill from without them. A real database always
    # has them by this point, so this never skips work that exists.
    account_cols = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    if not {"connection_id", "external_account_id"} <= account_cols:
        return

    linked = conn.execute(
        """
        SELECT a.id, a.connection_id, a.external_account_id, a.name, a.display_name,
               a.type, a.subtype, a.mask
        FROM   account a
        WHERE  a.connection_id IS NOT NULL AND a.external_account_id IS NOT NULL
        """
    ).fetchall()
    for row in linked:
        conn.execute(
            """
            INSERT OR IGNORE INTO connection_account
                (connection_id, external_account_id, account_id, mapping_mode, target_account_id,
                 provider_name, provider_type, provider_subtype, provider_mask)
            VALUES (?,?,?,'existing',?,?,?,?,?)
            """,
            (row["connection_id"], row["external_account_id"], row["id"], row["id"],
             row["name"], row["type"], row["subtype"], row["mask"]),
        )

    # `csv_value` is half of import_batch_account's primary key, so a rewrite can collide with a row that
    # already carries the label. Update only where no such row exists, and drop the loser otherwise —
    # its counts have already been folded in by whichever row got there first.
    for row in conn.execute(
        """
        SELECT iba.rowid AS rid, iba.batch_id, iba.csv_value, ca.provider_name, ca.provider_mask
        FROM   import_batch_account iba
        JOIN   import_batch b  ON b.id = iba.batch_id
        JOIN   connection_account ca
               ON ca.connection_id = b.connection_id AND ca.external_account_id = iba.csv_value
        WHERE  b.connection_id IS NOT NULL
        """
    ).fetchall():
        name = str(row["provider_name"] or "").strip()
        mask = str(row["provider_mask"] or "").strip()
        if name and mask:
            label = f"{name} ···{mask}"
        elif name:
            label = name
        elif mask:
            label = f"···{mask}"
        else:
            continue  # nothing better to call it than the id it already has
        clash = conn.execute(
            "SELECT 1 FROM import_batch_account WHERE batch_id = ? AND csv_value = ?",
            (row["batch_id"], label),
        ).fetchone()
        if clash:
            conn.execute("DELETE FROM import_batch_account WHERE rowid = ?", (row["rid"],))
        else:
            conn.execute(
                "UPDATE import_batch_account SET csv_value = ? WHERE rowid = ?", (label, row["rid"])
            )


@migration(25)
def _widen_default_csv_terminal_window(conn):
    # v24 added `csv_import_profile.terminal_window_days` defaulted to 1 — "only the export day is
    # incomplete" — on the premise that widening should be opt-in per source. That premise was
    # backwards. **Most sources lag the thing they describe**: an aggregator waits on the bank, and
    # even a bank's own export waits on its pending pipeline. Only a first-party export of records the
    # source itself created (a store, a payment service) has no lag. Defaulting to "no lag" therefore
    # made the unusual case the default, and its failure mode is the bad one — a real transaction the
    # earlier export had not caught yet gets blanket-rejected as "already covered" and leaves the
    # ledger, discoverable only by opening that file's duplicate report. The opposite error costs one
    # extra one-to-one reconciliation pass, which still catches true duplicates and names them.
    #
    # Rewriting stored 1s is sound *only here*, and only once: the setting had no writer of any kind
    # until the data-source editor gained the field, so at this point every 1 in the table is v24's
    # column default rather than anyone's decision. After this migration a 1 IS a decision, and nothing
    # touches it again.
    _widen_unset_csv_terminal_window(conn)


def _widen_unset_csv_terminal_window(conn):
    """Data half of v25 (also replayed after a restore from a pre-v25 backup, whose profile rows carry
    the old default)."""
    conn.execute(
        "UPDATE csv_import_profile SET terminal_window_days = ? WHERE terminal_window_days = 1",
        (DEFAULT_CSV_TERMINAL_WINDOW_DAYS,),
    )


@migration(26)
def _rename_txn_provider_transaction_id(conn):
    # The column has held *any* provider's transaction id since the connection seam (6a) — the key that
    # makes a sync idempotent — but kept the name it was given when Plaid was the only provider. A second
    # provider makes that actively misleading, so it follows plaid_account_id → external_account_id (v20).
    # An in-place RENAME COLUMN carries the inline UNIQUE constraint's implicit index with it; nothing else
    # references the column by name. Fresh installs get the final name from init_db's baseline CREATE and
    # never reach here.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}
    if "external_transaction_id" in cols or "plaid_transaction_id" not in cols:
        return  # already migrated, or a minimal hand-built fixture without the legacy column
    conn.execute("ALTER TABLE txn RENAME COLUMN plaid_transaction_id TO external_transaction_id")


@migration(27)
def _add_connection_sync_status(conn):
    # Sync health, so the Connections card can report it while collapsed — a failure a user must expand a
    # card to discover is one they will not discover. Four columns rather than one because they answer
    # different questions (see the baseline CREATE for what each means and why they are not collapsed).
    # Existing rows start with no history: NULL last_synced_at reads as "never synced here", which is the
    # honest answer — nothing recorded the time of syncs that happened before this column existed.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    # An empty set means the table isn't there at all — a minimal hand-built fixture in the isolated
    # per-migration tests, which build only the table under test.
    if not cols or "last_synced_at" in cols:
        return
    conn.execute("ALTER TABLE connection ADD COLUMN last_synced_at TEXT")
    conn.execute("ALTER TABLE connection ADD COLUMN last_sync_error TEXT")
    conn.execute("ALTER TABLE connection ADD COLUMN last_sync_error_at TEXT")
    # A DDL default does not apply retroactively on an existing DB, so the backfill is explicit — and every
    # insert site states the value rather than relying on the default.
    conn.execute("ALTER TABLE connection ADD COLUMN consecutive_sync_failures INTEGER NOT NULL DEFAULT 0")
    conn.execute("UPDATE connection SET consecutive_sync_failures = 0 WHERE consecutive_sync_failures IS NULL")
    conn.execute("ALTER TABLE connection ADD COLUMN last_sync_warnings TEXT")


@migration(28)
def _per_account_history_state(conn):
    # Backfill depth and completeness move from the connection's opaque resume token onto the account they
    # actually describe. See the baseline CREATE for what each column means and why `history_complete` is
    # not derivable from `coverage_start_date`.
    #
    # Existing rows take the defaults, and both are right: `history_complete = 0` says only "we have not
    # established that this account's history has ended", which is the honest position for an account whose
    # end was previously concluded at the connection level. The cost of that conservatism is one extra
    # window fetched per account on the next deep pull; the cost of guessing the other way would be
    # history that is never fetched again.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection_account)")}
    if not cols or "history_complete" in cols:
        return  # already migrated, or a minimal hand-built fixture without the table
    # A DDL default does not apply retroactively on an existing DB, so both are set explicitly here — and
    # every insert site states the value rather than relying on the default.
    conn.execute("ALTER TABLE connection_account ADD COLUMN history_complete INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE connection_account ADD COLUMN history_empty_streak INTEGER NOT NULL DEFAULT 0")
    conn.execute("UPDATE connection_account SET history_complete = 0, history_empty_streak = 0")


@migration(29)
def _connection_account_currency(conn):
    # The provider account's denomination, so an account the ledger cannot hold is visible at mapping time
    # rather than discovered as an account that syncs cleanly and stays empty. See the baseline CREATE.
    #
    # Existing rows take NULL, which reads as "not stated" and therefore as supported — the right default:
    # every connection predating this column was syncing without complaint, so treating them as unsupported
    # would stop working connections on no evidence. The next connect or "Refresh accounts" fills the value
    # in from the provider.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection_account)")}
    if not cols or "provider_currency" in cols:
        return  # already migrated, or a minimal hand-built fixture without the table
    conn.execute("ALTER TABLE connection_account ADD COLUMN provider_currency TEXT")


@migration(30)
def _connection_reauth_required(conn):
    # Whether the provider has stopped accepting this connection's credential — the one sync failure the
    # user can act on, kept apart from the failure count. See the baseline CREATE.
    #
    # A DDL default does not apply retroactively on an existing DB, so the value is set explicitly here, and
    # every insert site states it. 0 is right for existing rows in both directions: a connection that is
    # working is unaffected, and one that is genuinely revoked raises the flag on its very next sync.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    if not cols or "reauth_required" in cols:
        return  # already migrated, or a minimal hand-built fixture without the table
    conn.execute("ALTER TABLE connection ADD COLUMN reauth_required INTEGER NOT NULL DEFAULT 0")
    conn.execute("UPDATE connection SET reauth_required = 0")


@migration(31)
def _sync_log_messages(conn):
    # The sync log recorded a hard `error` and nothing else, so a pull that *succeeded* while quietly
    # importing nothing — a bank reporting a problem alongside its siblings' data, an account whose rows
    # had nowhere to land — left a row that looked clean. Both message lists land here as JSON: `warnings`
    # (user-actionable, mirroring the connection card) and `advisories` ([{message, count}], nobody's to
    # act on and recorded nowhere else). See the baseline CREATE for the full note.
    #
    # Nullable with no DDL default, since a default would not apply to existing rows anyway: NULL reads as
    # "this call recorded none", which is exactly right for rows written before the columns existed. Every
    # insert site states both values (`_write_sync_diagnostics`).
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log)")}
    if not cols:
        return  # a minimal hand-built fixture without the table
    if "warnings" not in cols:
        conn.execute("ALTER TABLE connection_sync_log ADD COLUMN warnings TEXT")
    if "advisories" not in cols:
        conn.execute("ALTER TABLE connection_sync_log ADD COLUMN advisories TEXT")


@migration(32)
def _sync_log_skip_breakdown(conn):
    # `skipped` was one number covering three unrelated events, only one of which means data was lost, so
    # it could not be surfaced anywhere without crying wolf on every routine sync (the incremental overlap
    # re-asks for days already held on purpose). Split into the alarming half, the routine half, and a
    # per-account breakdown — see the baseline CREATE. The total stays as it was.
    #
    # Counts default to 0 and the ALTER applies that to existing rows, which is the honest reading: rows
    # written before the split recorded no breakdown, and 0 is what "not recorded" looks like in a sum.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log)")}
    if not cols:
        return  # a minimal hand-built fixture without the table
    if "skipped_no_account" not in cols:
        conn.execute("ALTER TABLE connection_sync_log ADD COLUMN skipped_no_account INTEGER NOT NULL DEFAULT 0")
    if "skipped_already_held" not in cols:
        conn.execute("ALTER TABLE connection_sync_log ADD COLUMN skipped_already_held INTEGER NOT NULL DEFAULT 0")
    if "account_counts" not in cols:
        conn.execute("ALTER TABLE connection_sync_log ADD COLUMN account_counts TEXT")


@migration(33)
def _connection_sync_in_progress(conn):
    # Marks a sync that is currently running, so the in-progress state survives the page that started it —
    # the poll loop lives in component state, so navigating away re-enabled "Sync now" and invited a second
    # concurrent pull. NULL means idle, which is the right value for every existing row: nothing was running
    # when this migration applied. See the baseline CREATE for why it is written outside the pull's own
    # transaction, and `sync_marker_is_live` for why it expires.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    if not cols or "sync_started_at" in cols:
        return  # already migrated, or a minimal hand-built fixture without the table
    conn.execute("ALTER TABLE connection ADD COLUMN sync_started_at TEXT")


@migration(34)
def _sync_log_destination_and_windows(conn):
    # Two facts a sync log row could not previously state: which import cards the rows landed on, and which
    # date ranges were actually requested to get them. Both are diagnostics with no reader before this
    # migration, so existing rows stay NULL — "not recorded", which is what they are. See the baseline
    # CREATE for why each is worth storing.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log)")}
    if not cols:
        return  # a minimal hand-built fixture without the table
    if "card_counts" not in cols:
        conn.execute("ALTER TABLE connection_sync_log ADD COLUMN card_counts TEXT")
    if "requested_windows" not in cols:
        conn.execute("ALTER TABLE connection_sync_log ADD COLUMN requested_windows TEXT")


@migration(35)
def _connection_request_budget(conn):
    # What a connection has spent against a metered provider's published request limits, split out from
    # transactions_cursor because the two must persist under opposite rules — see the baseline CREATE.
    #
    # Existing rows stay NULL, which reads as "nothing recorded" and grants a full allowance on the next
    # sync. For the one provider this affects, that is not quite free: its allowance used to live inside the
    # resume token, so a connection could have spent today's already. The adapter reads those legacy fields
    # out of its own checkpoint on first use rather than having them copied here — the shape is the
    # adapter's private business, and this migration has no license to parse it.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    if not cols or "provider_request_budget" in cols:
        return  # already migrated, or a minimal hand-built fixture without the table
    conn.execute("ALTER TABLE connection ADD COLUMN provider_request_budget TEXT")


@migration(36)
def _connection_sync_progress(conn):
    # Live progress of a running sync, so a pull that takes minutes can be observed while it happens rather
    # than only reported once it ends — see the baseline CREATE. Existing rows stay NULL, which is exactly
    # right: nothing was running when this migration applied.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    if not cols or "sync_progress" in cols:
        return  # already migrated, or a minimal hand-built fixture without the table
    conn.execute("ALTER TABLE connection ADD COLUMN sync_progress TEXT")


@migration(37)
def _sync_log_request_allowance(conn):
    # The level of the metered allowance a pull left behind — see the baseline CREATE. Existing rows stay
    # NULL, which reads correctly: those syncs did not record their allowance, as distinct from having had
    # none. The UI has to keep the two apart, so the column carries no default.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log)")}
    if not cols or "request_allowance" in cols:
        return  # already migrated, or a minimal hand-built fixture without the table
    conn.execute("ALTER TABLE connection_sync_log ADD COLUMN request_allowance TEXT")


@migration(38)
def _connection_last_sync_summary(conn):
    # What the last sync did, stored on the connection instead of derived from the sync log on read — see
    # the baseline CREATE for why a user-facing summary cannot rest on a prunable, user-clearable
    # diagnostic. Existing rows are backfilled from each connection's newest surviving log row so no card
    # blanks out on upgrade; a connection whose rows have already aged out of the buffer stays NULL, which
    # reads as "no record yet" until its next sync.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    if not cols or "last_sync_outcome" in cols:
        return  # already migrated, or a minimal hand-built fixture without the table
    conn.execute("ALTER TABLE connection ADD COLUMN last_sync_outcome TEXT")
    conn.execute("ALTER TABLE connection ADD COLUMN last_sync_summary TEXT")
    if not {r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log)")}:
        return  # no log to backfill from
    for c in conn.execute("SELECT id FROM connection").fetchall():
        row = conn.execute(
            "SELECT * FROM connection_sync_log WHERE connection_id = ? "
            "ORDER BY started_at DESC, id DESC LIMIT 1",
            (c["id"],),
        ).fetchone()
        if row is None:
            continue
        keys = set(row.keys())
        try:
            accounts = json.loads(row["account_counts"] or "") if "account_counts" in keys else {}
        except (TypeError, ValueError):
            accounts = {}
        if not isinstance(accounts, dict):
            accounts = {}
        # Historic per-account counts use the pre-split key, and which kind of no-destination row they
        # were is not recoverable — the mapping that would answer it is today's, not the one in force when
        # the pull ran. Normalized to the unknown-account bucket so the card's chips keep their counts;
        # nothing alarms on the distinction, so the conservative label costs nothing here.
        for counts in accounts.values():
            if isinstance(counts, dict) and counts.get("skipped_no_account"):
                counts["skipped_unknown_account"] = (
                    int(counts.get("skipped_unknown_account") or 0)
                    + int(counts.pop("skipped_no_account") or 0)
                )
        already_held = int(row["skipped_already_held"] or 0) if "skipped_already_held" in keys else 0
        mode = row["mode"]
        if row["error"]:
            outcome = "failed"
        elif mode == "initial" and already_held > 0:
            outcome = "attention"
        elif mode == "initial" and not row["became_complete"]:
            outcome = "incomplete"
        else:
            outcome = "ok"
        conn.execute(
            "UPDATE connection SET last_sync_outcome = ?, last_sync_summary = ? WHERE id = ?",
            (outcome, json.dumps({
                "at": row["started_at"], "mode": mode, "added": row["added"] or 0,
                "updated": row["updated"] or 0, "removed": row["removed"] or 0, "accounts": accounts,
            }), c["id"]),
        )


@migration(39)
def _transaction_splits(conn):
    # Split allocations and the flag that marks a transaction as carrying them — see the baseline CREATE
    # for why the marker is a column rather than a derived EXISTS test. Existing rows take the DDL
    # default 0, which reads correctly: nothing was split before this table existed. The table is created
    # here as well as in the baseline script because an existing database never re-runs that script's
    # CREATE for a table it already has — but it has never seen txn_split at all.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}
    if not cols:
        return  # a minimal hand-built fixture without the table
    if "is_split" not in cols:
        conn.execute("ALTER TABLE txn ADD COLUMN is_split INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS txn_split (
            id          TEXT PRIMARY KEY,
            txn_id      TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
            category_id TEXT REFERENCES category(id) ON DELETE SET NULL,
            amount      REAL NOT NULL,
            sort_order  INTEGER NOT NULL DEFAULT 0
        )
        """
    )


@migration(40)
def _transaction_split_labels(conn):
    # What each allocation covers, in the user's own words — see the baseline CREATE. Existing rows stay
    # NULL, which reads correctly: a split made before this column existed recorded no label, as
    # distinct from having had an empty one. Descriptive only, so nothing has to be backfilled for a
    # report to stay right.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(txn_split)")}
    if not cols or "label" in cols:
        return  # already migrated, or a minimal hand-built fixture without the table
    conn.execute("ALTER TABLE txn_split ADD COLUMN label TEXT")


@migration(41)
def _split_parts_may_repeat_a_category(conn):
    # A split records the *items* a payment covered, and two items bought together may classify into
    # the same category — two records from one order are two purchases, not one. The unique index that
    # forbade that is dropped; lookups reach a split's parts through idx_txn_split_txn, which stays.
    # Nothing has to be rewritten: no stored row can violate the looser rule, and the reporting side
    # already counts distinct transactions rather than allocation rows.
    conn.execute("DROP INDEX IF EXISTS idx_txn_split_txn_category")


@migration(42)
def _add_document(conn):
    # Attached receipts and invoices — see the baseline CREATE for the column semantics and
    # services/documents.py for the store. Created here as well as in the baseline script because an
    # existing database never re-runs that script's CREATE for a table it already has, and it has never
    # seen `document` at all. Nothing is backfilled: no document can predate the table.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS document (
            id          TEXT PRIMARY KEY,
            txn_id      TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
            filename    TEXT NOT NULL,
            mime_type   TEXT NOT NULL,
            byte_size   INTEGER NOT NULL,
            sha256      TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            text        TEXT,
            text_source TEXT
        )
        """
    )


@migration(43)
def _add_restore_state(conn):
    # Tracks a restore across the gap between its ledger commit and its document files — see the
    # baseline CREATE for why it is in this database and in a table of its own. Created here as well
    # because an existing database has never seen it; nothing is backfilled, since a restore that
    # predates the table cannot have been interrupted in a way this could describe.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS restore_state (
            id             INTEGER PRIMARY KEY CHECK (id = 1),
            phase          TEXT NOT NULL,
            started_at     TEXT NOT NULL,
            artifact_path  TEXT,
            artifact_id    TEXT
        )
        """
    )


@migration(44)
def _add_recurring_signal_dismissal(conn):
    # The user's dismissals of recurring anomaly signals — see the baseline CREATE for why the signals
    # themselves are derived and this is the whole of their durable state. Created here as well because
    # an existing database has never seen the table; nothing is backfilled, since no signal could have
    # been dismissed before there were any to dismiss.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS recurring_signal_dismissal (
            signal_key   TEXT PRIMARY KEY,
            kind         TEXT NOT NULL,
            dismissed_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )


@migration(45)
def _add_rule_overlap_dismissal(conn):
    # The user's acknowledgements of rule-overlap findings — see the baseline CREATE for why the findings
    # themselves are derived and this is the whole of their durable state. Nothing is backfilled: no
    # finding could have been dismissed before there were any to dismiss.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rule_overlap_dismissal (
            finding_key  TEXT PRIMARY KEY,
            kind         TEXT NOT NULL,
            dismissed_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )


@migration(46)
def _add_recurring_series_amount_mode(conn):
    # Whether a series carries its amount as part of its identity — see the baseline CREATE. Every
    # existing row takes 'variable', which is the behavior they were detected under (amount was never a
    # matching gate before this), so nothing changes until a scan re-mints a group that amount splits.
    #
    # `PRAGMA table_info` on a table that does not exist returns no rows, which is indistinguishable
    # from a table lacking the column — so the table itself is checked first. `ALTER TABLE` has no
    # `IF NOT EXISTS` form, and this is its equivalent: the migration chain runs in full against the
    # hand-built partial schemas the older migration tests stand up, which carry only the tables their
    # own migration touches. On any real database the table is always present.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(recurring_series)").fetchall()}
    if not cols:
        return
    if "amount_mode" not in cols:
        conn.execute(
            "ALTER TABLE recurring_series ADD COLUMN amount_mode TEXT NOT NULL DEFAULT 'variable'"
        )
    # The pinned expectation band — see the baseline CREATE for why it is not the derived band. Left
    # NULL everywhere: nothing can have been pinned before there was a way to pin it.
    for column in ("expected_min", "expected_max"):
        if column not in cols:
            conn.execute(f"ALTER TABLE recurring_series ADD COLUMN {column} REAL")

    # Riding along: the vestigial partial unique index guarding `recurring_membership_override.state =
    # 'pinned'`, the withdrawn feature that forced a row *into* a series it does not match. Nothing
    # writes that state — the endpoint rejects it and `_load_overrides` filters on 'excluded' — so the
    # index is inert and dropping it changes no behavior, which is exactly why it was queued for the
    # next migration written for another reason rather than given a version bump of its own. The `state`
    # column stays: 'excluded' still uses it.
    conn.execute("DROP INDEX IF EXISTS idx_recurring_override_pin")


@migration(47)
def _add_suspect_pair_distinct(conn):
    # Per-pair "not the same charge" judgements — see the baseline CREATE for why Keep needed one and
    # what breaks without it. Created here as well because an existing database has never seen the table.
    # **Nothing is backfilled and nothing can be**: Keep clears the pointer naming the pair, so a past
    # judgement records only that the row was resolved, not what against. The consequence is deliberate
    # and was chosen over guessing — the first version-gated re-scan re-raises historical Keeps once, and
    # the user's answers are recorded properly from then on.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS suspect_pair_distinct (
            txn_id_low  TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
            txn_id_high TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
            asserted_at TEXT NOT NULL,
            PRIMARY KEY (txn_id_low, txn_id_high),
            CHECK (txn_id_low < txn_id_high)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_suspect_pair_distinct_high ON suspect_pair_distinct(txn_id_high)"
    )


@migration(48)
def _suspect_pair_distinct_remembers_the_flag(conn):
    # What the flag was before Keep cleared it, so an Undo restores that finding rather than whatever a
    # re-derivation would produce today — see the baseline CREATE. Nullable: rows written by v47 have no
    # record of it, and a judgement with no remembered flag simply cannot be undone, which is the honest
    # outcome rather than a guessed one.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(suspect_pair_distinct)").fetchall()}
    if not cols:
        return
    for column in ("flagged_txn_id", "reason"):
        if column not in cols:
            conn.execute(f"ALTER TABLE suspect_pair_distinct ADD COLUMN {column} TEXT")


@migration(49)
def _suppressed_series_remember_their_members(conn):
    # What a series held when it was suppressed — see the baseline CREATE for why re-deriving it does not
    # work. Nullable, and deliberately not backfilled: the links a v48 suppression dropped are gone, and
    # inventing a set by matching would recreate exactly the disagreement this removes. Those series keep
    # falling back to identity matching, and the drill-down reconciles its count to what that returns.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(recurring_series)").fetchall()}
    if cols and "suppressed_member_ids" not in cols:
        conn.execute("ALTER TABLE recurring_series ADD COLUMN suppressed_member_ids TEXT")


@migration(50)
def _series_can_span_two_accounts(conn):
    # The far account of a two-legged money movement — see the baseline CREATE. Additive and nullable, so
    # every existing series reads as what it is (a payee series) with no backfill. Transfer series appear
    # on the next scan, which re-derives auto series wholesale anyway; a confirmed payee series covering
    # rows a movement would now claim keeps them, because user curation always outranks a fresh reading.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(recurring_series)").fetchall()}
    if cols and "counterpart_account_id" not in cols:
        conn.execute("ALTER TABLE recurring_series ADD COLUMN counterpart_account_id TEXT")


@migration(51)
def _remember_transfer_pairing_answers(conn):
    # The user's answers to the one question the transfer review asks — see the baseline CREATE. Additive
    # and empty on an existing database: nothing has been asked yet, so there is nothing to backfill, and
    # an unanswered question behaves exactly as it did before this existed.
    conn.execute("""
        -- What the user answered when the pairing pass could not tell which of two transactions
        -- was the other half of a movement. `receiving_txn_id` names the counterpart; NULL is the
        -- dismissal ("this one has none, stop asking") — one column for both answers, because they
        -- answer the same question. Applied ahead of any inference (`services/transfer_pairs.py`):
        -- the pass never learns from a decision it made itself, only from one a person made.
        CREATE TABLE IF NOT EXISTS transfer_pair_decision (
            paying_txn_id    TEXT PRIMARY KEY REFERENCES txn(id) ON DELETE CASCADE,
            receiving_txn_id TEXT REFERENCES txn(id) ON DELETE CASCADE,
            created_at       TEXT NOT NULL DEFAULT (datetime('now'))
        );
    """)


@migration(52)
def _a_movement_no_longer_asks_permission(conn):
    # `transfer_movement_declined` recorded "keep the series I already have" for a movement whose rows a
    # confirmed payee series held. Movements now claim those rows outright — one payment recorded twice is
    # one thing, and a payee series over it is the same payment read off two descriptions that drift — so
    # there is no offer left to decline and nothing the table can mean. It exists only on databases that
    # ran an unreleased v51, hence IF EXISTS.
    conn.execute("DROP TABLE IF EXISTS transfer_movement_declined")


@migration(53)
def _transfers_group_gets_a_durable_identity(conn):
    # `Transfers` was found by name, so renaming it left the Amazon importer and wallet funding-leg
    # suppression unable to see it: the next import built a *second* "Transfers" group and filed new
    # money-movement leaves there, while the renamed group kept the old ones. Both stayed excluded, so
    # totals never looked wrong — the leaves and their history just quietly split in two. The key is the
    # fix (see `services/excluded_categories.py`), and it also makes the group undeletable, matching
    # `Reimbursable`.
    #
    # Stamped by name because that is what the group is still identified by on an existing database, and
    # only where nothing is keyed yet, so a tree that somehow already carries one is left alone. A user
    # who renamed the group before this ran has no row to match: they keep whatever groups they have, and
    # the first write after this creates a keyed `Transfers` for the app to use from then on — the same
    # outcome as before this migration, minus the further splitting.
    _key_the_transfers_group(conn)


def _key_the_transfers_group(conn):
    # The data half of v53. Also a restore step, so the group of an older backup is found by its key at once
    # rather than from the next start, which a rename in between would defeat.
    # Guarded on the table and the column existing: the isolated per-migration unit tests hand-build
    # minimal schemas and then run the whole chain, so a migration that assumes the full schema fails
    # there rather than in anything a real database would hit.
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "category" not in tables:
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(category)")}
    if "system_key" not in columns:
        return
    conn.execute(
        """UPDATE category SET system_key = 'transfers'
           WHERE name = 'Transfers' AND parent_id IS NULL AND system_key IS NULL
             AND NOT EXISTS (SELECT 1 FROM category WHERE system_key = 'transfers')"""
    )


def _unlock_trusted_import_categories(conn):
    """A file's categories rank below the rules, so a trusted-import row is no longer locked against them.

    At import a rule already beat the file's label, but once a row had taken its label it carried
    `category_overridden = 1` — the manual lock — and Run categorization left it alone for good. The outcome
    therefore depended on whether a rule or the file arrived first. Writers now store `import` unlocked;
    this clears the bit on the rows written before that. Keyed on the source, so a manual edit or a split
    keeps its lock, and it is safe to run once on any data that predates it — a restore of an older backup
    brings the old bit back with it, which is why this is also a data-init step."""
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "txn" not in tables:
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}
    if not {"category_source", "category_overridden"} <= columns:
        return
    conn.execute(
        "UPDATE txn SET category_overridden = 0 WHERE category_source = 'import' AND category_overridden <> 0"
    )


@migration(54)
def _trusted_imports_yield_to_rules(conn):
    # Guarded inside the step, like v53: the isolated per-migration tests hand-build minimal schemas.
    _unlock_trusted_import_categories(conn)


def _backfill_import_batch_provider(conn):
    """Copy each sync card's provider from its connection onto the card.

    A card used to name its provider only through `connection_id`, and removing a connection nulls that
    link, so every row the connection had synced lost its "Connection" line. Cards whose connection is
    still present are filled here; a card whose connection is already gone has nothing left to copy from
    and stays NULL. Also a data-init step, since a restored older backup carries cards without the column."""
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not {"import_batch", "connection"} <= tables:
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    if not {"connection_id", "provider"} <= columns:
        return
    conn.execute(
        """UPDATE import_batch
              SET provider = (SELECT c.provider FROM connection c WHERE c.id = import_batch.connection_id)
            WHERE provider IS NULL AND connection_id IS NOT NULL"""
    )


@migration(55)
def _add_import_batch_provider(conn):
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "import_batch" not in tables:
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    if "provider" not in columns:
        conn.execute("ALTER TABLE import_batch ADD COLUMN provider TEXT")
    _backfill_import_batch_provider(conn)


# The v56 shape of `connection_sync_log`, which the baseline CREATE carries with a comment per column. Written
# out rather than read back from `sqlite_master`, because an upgraded database's stored CREATE is the v23
# one with every later ALTER appended, and rewriting SQL text is the fragile way to change a constraint.
_CONNECTION_SYNC_LOG_V56 = """
    CREATE TABLE connection_sync_log_v56 (
        id                   TEXT PRIMARY KEY,
        connection_id        TEXT NOT NULL REFERENCES connection(id) ON DELETE CASCADE,
        provider             TEXT,
        institution          TEXT,
        started_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        finished_at          TEXT,
        mode                 TEXT,
        days_requested       INTEGER,
        cursor_before        TEXT,
        cursor_after         TEXT,
        pages                INTEGER NOT NULL DEFAULT 0,
        added                INTEGER NOT NULL DEFAULT 0,
        updated              INTEGER NOT NULL DEFAULT 0,
        removed              INTEGER NOT NULL DEFAULT 0,
        skipped              INTEGER NOT NULL DEFAULT 0,
        status_sequence      TEXT,
        final_status         TEXT,
        became_complete      INTEGER NOT NULL DEFAULT 0,
        error                TEXT,
        warnings             TEXT,
        advisories           TEXT,
        skipped_no_account   INTEGER NOT NULL DEFAULT 0,
        skipped_already_held INTEGER NOT NULL DEFAULT 0,
        account_counts       TEXT,
        card_counts          TEXT,
        requested_windows    TEXT,
        request_allowance    TEXT
    )
"""


@migration(56)
def _sync_log_rows_go_with_their_connection(conn):
    # A disconnect deletes the connection, and until now its log rows stayed behind with `connection_id`
    # nulled. Every disconnected connection's rows therefore shared one id-less group: the log offered it
    # as a single filter pill labelled with whichever institution SQLite picked, and the pill could not
    # filter, because an empty id reads as "no filter". Nothing reads the log of a connection that is gone,
    # so the rows now go with it. SQLite cannot change a foreign key in place, hence the rebuild; rows that
    # already lost their connection are left behind by it, which is the cleanup the old rule never did.
    # Guarded like v53: the isolated per-migration tests hand-build minimal schemas and run the whole chain.
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not {"connection_sync_log", "connection"} <= tables:
        return
    foreign_keys = conn.execute("PRAGMA foreign_key_list(connection_sync_log)").fetchall()
    if any(fk["from"] == "connection_id" and fk["on_delete"] == "CASCADE" for fk in foreign_keys):
        return  # already rebuilt
    if "event" in {r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log)")}:
        return  # already in v60's shape, which dropped this constraint again on purpose
    conn.execute("DROP TABLE IF EXISTS connection_sync_log_v56")
    conn.execute(_CONNECTION_SYNC_LOG_V56)
    # Only the columns both shapes have: a hand-built fixture carries a subset, and every column it lacks
    # has a default in the new shape.
    current = {r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log_v56)")}
    shared = ", ".join(r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log)")
                       if r["name"] in current)
    conn.execute(
        f"INSERT INTO connection_sync_log_v56 ({shared}) SELECT {shared} FROM connection_sync_log "
        "WHERE connection_id IN (SELECT id FROM connection)"
    )
    conn.execute("DROP TABLE connection_sync_log")
    conn.execute("ALTER TABLE connection_sync_log_v56 RENAME TO connection_sync_log")
    # Dropped with the old table; the baseline script that creates it has already run by now.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_connection_sync_log_started ON connection_sync_log(started_at)")


# The pre-v57 shape of a stored rule-suggestion review entry. An entry's partition — whether the entry owns
# its rows rather than regenerating them from the import pool — was carried as two booleans plus a
# back-reference, and the card a split remainder belonged beside had to be parsed back out of its id. These
# names are frozen copies rather than imports from the router, which is free to rename its own constants.
_LEGACY_RULE_SUGGESTION_REVIEW_KEY = "rule_suggestion_review"
_LEGACY_RULE_SUGGESTION_FOLLOWUP_ID_MARKER = ":followup:"
_LEGACY_RULE_SUGGESTION_PARTITION_KEYS = ("synthetic", "pending_override", "derived_from_suggestion_id")


def _legacy_rule_suggestion_partition(entry_id: str, entry: dict) -> dict | None:
    if entry.get("synthetic"):
        # The id of a remainder is `<the id its rows regenerate as>:followup:<origin>`, and the prefix is the
        # card it renders beside — which is what the old grouping parsed out of it on every read.
        origin_id = entry.get("derived_from_suggestion_id") or entry_id
        root_id, marker, _ = entry_id.partition(_LEGACY_RULE_SUGGESTION_FOLLOWUP_ID_MARKER)
        return {"kind": "remainder", "origin_id": origin_id, "split_root_id": root_id if marker else origin_id}
    if entry.get("pending_override"):
        return {"kind": "refined"}
    return None


def _rewrite_rule_suggestion_partitions(review_state) -> bool:
    if not isinstance(review_state, dict):
        return False
    entry_groups = [review_state.get("suggestions")]
    entry_groups.extend(
        trash_set.get("suggestions")
        for trash_set in (review_state.get("trash_sets") or [])
        if isinstance(trash_set, dict)
    )
    changed = False
    for suggestions in entry_groups:
        if not isinstance(suggestions, dict):
            continue
        for entry_id, entry in suggestions.items():
            if not isinstance(entry, dict) or not any(key in entry for key in _LEGACY_RULE_SUGGESTION_PARTITION_KEYS):
                continue
            partition = _legacy_rule_suggestion_partition(str(entry_id), entry)
            for key in _LEGACY_RULE_SUGGESTION_PARTITION_KEYS:
                entry.pop(key, None)
            entry["partition"] = partition
            changed = True
    return changed


@migration(57)
def _rule_suggestion_review_partitions_become_records(conn):
    """Convert every stored rule-suggestion review to explicit partition records.

    The review state lives in three containers — a batch's `config_snapshot`, a data source's `column_map`,
    and the system workflow state — and each can also hold entries inside a trash set, so all of them are
    walked. Deliberately **not** registered in `POST_RESTORE_DATA_INIT`: restoring a backup older than this
    leaves its flagged entries unrecognized, which costs the pending refinements and split remainders in that
    backup (their rows return to ordinary generation) and nothing else, and the alternative was carrying the
    old shape's reader forever for a case a fresh backup settles.
    """
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    containers = [
        ("import_batch", "id", "config_snapshot", "SELECT id, config_snapshot AS payload FROM import_batch"),
        ("csv_import_profile", "id", "column_map", "SELECT id, column_map AS payload FROM csv_import_profile"),
        ("import_workflow_state", "key", "payload_json",
         "SELECT key AS id, payload_json AS payload FROM import_workflow_state WHERE key = 'system_rule_suggestion_review'"),
    ]
    for table, key_column, payload_column, query in containers:
        # Guarded on the columns, not just the table: the isolated per-migration tests hand-build minimal
        # schemas holding only what the migration under test reads, and run the whole chain over them.
        if table not in tables:
            continue
        columns = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not {key_column, payload_column} <= columns:
            continue
        for row in conn.execute(query).fetchall():
            try:
                container = json.loads(row["payload"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(container, dict):
                continue
            if _rewrite_rule_suggestion_partitions(container.get(_LEGACY_RULE_SUGGESTION_REVIEW_KEY)):
                conn.execute(
                    f"UPDATE {table} SET {payload_column} = ? WHERE {key_column} = ?",
                    (json.dumps(container), row["id"]),
                )


@migration(58)
def _documents_may_wait_for_their_transaction(conn):
    # A document with no transaction is a *stored* one — an invoice kept before its charge arrives. SQLite
    # cannot drop NOT NULL in place, hence the rebuild. Rowids are carried across because `document_fts`
    # addresses documents by rowid; the index is dropped anyway and rebuilt by init_db's deferred block
    # (with its triggers, which went with the old table), so it can never describe the old table's rows.
    # Guarded like v56: the isolated per-migration tests hand-build minimal schemas and run the whole chain.
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "document" not in tables:
        return
    columns = conn.execute("PRAGMA table_info(document)").fetchall()
    if not any(c["name"] == "txn_id" and c["notnull"] for c in columns):
        return  # already rebuilt, or a fresh database created in this shape
    conn.execute("DROP TABLE IF EXISTS document_v58")
    conn.execute(
        """
        CREATE TABLE document_v58 (
            id          TEXT PRIMARY KEY,
            txn_id      TEXT REFERENCES txn(id) ON DELETE CASCADE,
            filename    TEXT NOT NULL,
            mime_type   TEXT NOT NULL,
            byte_size   INTEGER NOT NULL,
            sha256      TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            text        TEXT,
            text_source TEXT
        )
        """
    )
    names = ", ".join(c["name"] for c in columns)
    conn.execute(f"INSERT INTO document_v58 (rowid, {names}) SELECT rowid, {names} FROM document")
    conn.execute("DROP TABLE document")
    conn.execute("DROP TABLE IF EXISTS document_fts")
    conn.execute("ALTER TABLE document_v58 RENAME TO document")


# What a zero posting timestamp converted to before adapters read it as "not posted yet". Never a posted date.
_UNPOSTED_EPOCH_DATE = "1970-01-01"


def _restamped_hash(row: dict, old_date: str, new_date: str):
    """The row's `content_hash` moved to `new_date`, or unchanged when it was not derived from `old_date` by
    the sync formula — a hash of unknown derivation is left alone rather than replaced by a guess."""
    # Lazy: core imports this module.
    from backend.routers.import_export.core import make_hash

    description = row.get("raw_name") or row.get("merchant_name") or ""
    amount = row.get("amount")
    if amount is None or row.get("content_hash") != make_hash(old_date, amount, description):
        return row.get("content_hash")
    return make_hash(new_date, amount, description)


def redate_txn_row_to_transaction_date(row: dict) -> dict:
    """Data half of v59 for one `txn` row, shared with the restore of a backup taken before it.

    Before v59 `date` was the posted date and `authorized_date` the transaction date; since, `date` is the
    transaction date wherever the source gave one and `posted_date` the posted date. A row still carrying
    `authorized_date` is in the old shape, which is the whole test — no version is needed. Only a row a
    provider delivered can name a posted date: a CSV publishes one undifferentiated date, and a pending row
    and a row dated at the epoch have not posted.
    """
    if "authorized_date" not in row:
        return row
    transacted = row.pop("authorized_date")
    old_date = row.get("date")
    from_provider = bool(transacted or row.get("external_transaction_id"))
    posted = (old_date if from_provider and old_date and old_date != _UNPOSTED_EPOCH_DATE
              and not row.get("is_pending") else None)
    row["posted_date"] = posted
    if transacted and transacted != old_date:
        row["content_hash"] = _restamped_hash(row, old_date, transacted)
        row["date"] = transacted
    return row


def redate_held_sync_duplicate(values: dict | None, payload: dict | None) -> tuple[dict | None, dict | None]:
    """The same change for a synced row held in a card's duplicate report, whose `txn_payload` is what
    "Import anyway" inserts and whose `values` is what the report shows. Returns them rewritten."""
    if not isinstance(payload, dict) or "authorized_date" not in payload:
        return values, payload
    transacted = payload.pop("authorized_date")
    old_date = payload.get("date")
    posted = old_date if old_date and old_date != _UNPOSTED_EPOCH_DATE else None
    payload["posted_date"] = posted
    if transacted and transacted != old_date:
        payload["content_hash"] = _restamped_hash(payload, old_date, transacted)
        payload["date"] = transacted
    if isinstance(values, dict):
        values.pop("Transaction date", None)
        values["Date"] = payload.get("date")
        if posted:
            values["Posted date"] = posted
    return values, payload


@migration(59)
def _date_synced_rows_by_transaction(conn):
    # A charge belongs to the day it was made, not the day the bank processed it: that is the day it is
    # looked for on a statement, remembered by, and whose month it counts in. The posted date is kept
    # beside it, and duplicate detection goes on testing both. Guarded like v56 for the isolated
    # per-migration tests' minimal schemas.
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "txn" not in tables:
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}
    if "authorized_date" not in columns:
        return  # already renamed, or a fresh database created in this shape
    conn.execute("ALTER TABLE txn RENAME COLUMN authorized_date TO posted_date")
    if not {"date", "is_pending", "external_transaction_id", "amount", "raw_name", "merchant_name",
            "content_hash"} <= columns:
        return
    rows = conn.execute(
        """
        SELECT id, date, posted_date AS authorized_date, is_pending, external_transaction_id, amount,
               raw_name, merchant_name, content_hash
        FROM   txn
        WHERE  external_transaction_id IS NOT NULL OR posted_date IS NOT NULL
        """
    ).fetchall()
    for r in rows:
        row = redate_txn_row_to_transaction_date(dict(r))
        conn.execute(
            "UPDATE txn SET date = ?, posted_date = ?, content_hash = ? WHERE id = ?",
            (row["date"], row["posted_date"], row["content_hash"], row["id"]),
        )

    if "import_batch_duplicate" not in tables:
        return
    held = conn.execute(
        """
        SELECT batch_id, row_number, values_json, txn_payload_json
        FROM   import_batch_duplicate
        WHERE  instr(txn_payload_json, '"authorized_date"') > 0
        """
    ).fetchall()
    for r in held:
        try:
            values = json.loads(r["values_json"]) if r["values_json"] else None
            payload = json.loads(r["txn_payload_json"])
        except (TypeError, ValueError):
            continue
        values, payload = redate_held_sync_duplicate(values, payload)
        conn.execute(
            "UPDATE import_batch_duplicate SET values_json = ?, txn_payload_json = ? "
            "WHERE batch_id = ? AND row_number = ?",
            (json.dumps(values) if values is not None else r["values_json"], json.dumps(payload),
             r["batch_id"], r["row_number"]),
        )


# The v60 shape of `connection_sync_log`, written out for the reason `_CONNECTION_SYNC_LOG_V56` is.
_CONNECTION_SYNC_LOG_V60 = """
    CREATE TABLE connection_sync_log_v60 (
        id                   TEXT PRIMARY KEY,
        connection_id        TEXT,
        provider             TEXT,
        institution          TEXT,
        event                TEXT NOT NULL DEFAULT 'sync',
        detail               TEXT,
        started_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        finished_at          TEXT,
        mode                 TEXT,
        days_requested       INTEGER,
        cursor_before        TEXT,
        cursor_after         TEXT,
        pages                INTEGER NOT NULL DEFAULT 0,
        added                INTEGER NOT NULL DEFAULT 0,
        updated              INTEGER NOT NULL DEFAULT 0,
        removed              INTEGER NOT NULL DEFAULT 0,
        skipped              INTEGER NOT NULL DEFAULT 0,
        status_sequence      TEXT,
        final_status         TEXT,
        became_complete      INTEGER NOT NULL DEFAULT 0,
        error                TEXT,
        warnings             TEXT,
        advisories           TEXT,
        skipped_no_account   INTEGER NOT NULL DEFAULT 0,
        skipped_already_held INTEGER NOT NULL DEFAULT 0,
        account_counts       TEXT,
        card_counts          TEXT,
        requested_windows    TEXT,
        request_allowance    TEXT
    )
"""


@migration(60)
def _sync_log_records_every_connection_event(conn):
    # The log now records every data-connection operation rather than only syncs (see
    # services/connection_log.py), and two of them cannot live under the constraint v56 added: a connect that
    # fails has no connection to reference, and a disconnect keeps its own row after the connection it
    # describes is deleted. So `connection_id` becomes nullable without a foreign key, and `event`/`detail`
    # say what a row records. SQLite cannot drop a constraint in place, hence the rebuild; every existing row
    # is a sync, which is the new column's default. Guarded like v56 for the isolated per-migration tests.
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "connection_sync_log" not in tables:
        return
    if "event" in {r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log)")}:
        return  # already rebuilt, or a fresh database created in this shape
    conn.execute("DROP TABLE IF EXISTS connection_sync_log_v60")
    conn.execute(_CONNECTION_SYNC_LOG_V60)
    current = {r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log_v60)")}
    shared = ", ".join(r["name"] for r in conn.execute("PRAGMA table_info(connection_sync_log)")
                       if r["name"] in current)
    conn.execute(f"INSERT INTO connection_sync_log_v60 ({shared}) SELECT {shared} FROM connection_sync_log")
    conn.execute("DROP TABLE connection_sync_log")
    conn.execute("ALTER TABLE connection_sync_log_v60 RENAME TO connection_sync_log")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_connection_sync_log_started ON connection_sync_log(started_at)")


@migration(61)
def _duplicate_rows_carry_their_review_substate(conn):
    # A coverage rejection's advisory sub-state was re-derived every time the duplicate report was read,
    # which left a file card unable to say how many of its rejections still wanted a look without parsing
    # every stored candidate list — tens of thousands of them on a real ledger. It is classified once at
    # import now and stored here, so the card can count it with an indexed query.
    #
    # Backfilled rather than left NULL, because the count needs NULL to mean *settled*: an unclassified
    # row would read as one asking for nothing. The re-derivation is exact — the same pure function the
    # writer uses, over the same stored shape it was written from.
    #
    # Guarded like v56: the isolated per-migration tests hand-build minimal schemas and run the chain.
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "import_batch_duplicate" not in tables:
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch_duplicate)")}
    if "review_substate" not in columns:
        conn.execute("ALTER TABLE import_batch_duplicate ADD COLUMN review_substate TEXT")
    _classify_stored_duplicates(conn)


def _classify_stored_duplicates(conn):
    """Fill `review_substate` on every stored duplicate row. Also a restore step: a backup older than v61 has
    no value for it, and NULL would present every one of its rows as settled, and v72's step deletes some of those."""
    if "import_batch_duplicate" not in _table_names(conn):
        return
    # Imported here rather than at module scope: `services.duplicate_detection` imports this module.
    from backend.services.duplicate_detection import coverage_review_substate
    updates = []
    for row in conn.execute(
        "SELECT batch_id, row_number, matched_transaction_json FROM import_batch_duplicate"
    ).fetchall():
        try:
            matched = json.loads(row["matched_transaction_json"]) if row["matched_transaction_json"] else {}
        except (TypeError, ValueError):
            matched = {}
        substate = coverage_review_substate(matched)
        if substate:
            updates.append((substate, row["batch_id"], row["row_number"]))
    if updates:
        conn.executemany(
            "UPDATE import_batch_duplicate SET review_substate = ? WHERE batch_id = ? AND row_number = ?",
            updates,
        )


@migration(62)
def _rows_an_import_refused(conn):
    # See the baseline CREATE for what the table holds and why it is capped. Created here as well
    # because an existing database never re-runs that script for a table it already has — and it has
    # never seen this one. Nothing is backfilled: the rows are gone, and a batch that predates the
    # table falls back to the up-to-twenty its snapshot recorded, which is why there is no data-init
    # half registered for this version.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS import_batch_rejected_row (
            batch_id    TEXT NOT NULL REFERENCES import_batch(id) ON DELETE CASCADE,
            row_number  INTEGER NOT NULL,
            kind        TEXT NOT NULL,
            reason      TEXT NOT NULL,
            values_json TEXT,
            row_date    TEXT,
            description TEXT,
            amount      REAL,
            PRIMARY KEY (batch_id, row_number)
        )
        """
    )


@migration(63)
def _add_watched_import_folders(conn):
    # A data source may name a directory the server reads unattended (routers/import_export/watch.py).
    # Fresh installs get the columns and the table from the baseline script; an existing database has
    # never seen either. Nothing is backfilled and nothing is enabled: a folder is opt-in per source,
    # which is also what makes this migration safe on the installs already in the wild.
    #
    # Guarded on the table existing: the per-migration unit tests hand-build a minimal schema and then run
    # the whole chain, so a migration that assumes the full schema fails there rather than anywhere a real
    # database reaches.
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "csv_import_profile" not in tables:
        return
    conn.execute("ALTER TABLE csv_import_profile ADD COLUMN watch_dir TEXT")
    conn.execute("ALTER TABLE csv_import_profile ADD COLUMN watch_enabled INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE csv_import_profile ADD COLUMN watch_purge_mode TEXT NOT NULL DEFAULT 'never'")
    conn.execute("ALTER TABLE csv_import_profile ADD COLUMN watch_purge_days INTEGER NOT NULL DEFAULT 30")

    conn.execute("ALTER TABLE csv_import_profile ADD COLUMN watch_notice TEXT")
    conn.execute("ALTER TABLE csv_import_profile ADD COLUMN watch_last_scan_at TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS import_watch_file (
            id           TEXT PRIMARY KEY,
            profile_id   TEXT NOT NULL REFERENCES csv_import_profile(id) ON DELETE CASCADE,
            filename     TEXT NOT NULL,
            size         INTEGER NOT NULL,
            mtime        REAL NOT NULL,
            state        TEXT NOT NULL,
            reason       TEXT,
            content_hash TEXT,
            batch_id     TEXT,
            resolved_at  TEXT
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_import_watch_file_name ON import_watch_file(profile_id, filename)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_import_watch_file_state ON import_watch_file(state)")


@migration(64)
def _release_accounts_left_in_the_retired_account_trash(conn):
    # Guarded on the column, for the same reason v63 guards on its table: the per-migration unit tests
    # hand-build a minimal schema and run the whole chain over it.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    if "trashed_at" not in columns:
        return
    _restore_trashed_accounts(conn)


def _restore_trashed_accounts(conn):
    """Make any account hidden in the account trash visible again, now that the trash is gone.

    The account trash was retired once removing an account moved behind the row's overflow menu: it
    could only ever *defer* the move of a child's transactions to its parent, never undo one, and
    deferring left the removal dialog promising a reassignment the ledger went on contradicting (see
    `routers/accounts.py`). With its Settings view and its endpoints gone, a
    row still carrying `trashed_at` would be unreachable forever while its transactions stayed live —
    so the rows come back rather than being cleaned up, and the user removes them deliberately or not
    at all.

    A trashed account is always a merged child (nothing else could be trashed), so clearing the flag
    restores exactly the state it had before: a child under its parent, already carrying the parent's
    display name. The column itself stays — every backup carries it and the read paths still honour it
    — which is also why this is registered for post-restore replay: restoring a backup taken before
    the retirement brings trashed rows back with it.
    """
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    if "trashed_at" not in columns:
        return
    conn.execute("UPDATE account SET trashed_at = NULL WHERE trashed_at IS NOT NULL")


def _table_names(conn) -> set[str]:
    return {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


@migration(65)
def _add_import_batch_coverage(conn):
    # Guarded for the same reason v63/v64 guard: the per-migration unit tests hand-build a minimal
    # schema and run the whole chain over it, so neither the table nor the rows this reads are a given.
    if "import_batch" not in _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    if "covers_start" not in columns:
        conn.execute("ALTER TABLE import_batch ADD COLUMN covers_start TEXT")
        conn.execute("ALTER TABLE import_batch ADD COLUMN covers_end TEXT")
        conn.execute("ALTER TABLE import_batch ADD COLUMN covers_source TEXT")
    _backfill_import_batch_coverage(conn)


def _backfill_import_batch_coverage(conn):
    """Derive what every existing card covers, so the history has something to order and group by.

    The reasoning for the field itself is in `services/import_batch_totals.refresh_batch_coverage`.
    Backfilling reads the rows a card still holds, which for a card that has had transactions deleted
    since is narrower than what the file actually contained — unavoidable, since the file is gone, and
    the duplicate report (never deleted) usually carries the span anyway.

    Registered for post-restore replay: restoring a backup taken before this version brings cards across
    with the columns empty, and a history with no coverage falls back to import time for every card.
    """
    if not {"import_batch", "txn", "import_batch_duplicate"} <= _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    if not {"covers_start", "config_snapshot"} <= columns:
        return
    from backend.services.import_batch_totals import refresh_batch_coverage

    refresh_batch_coverage(conn, [row["id"] for row in conn.execute("SELECT id FROM import_batch")])


@migration(66)
def _add_import_batch_history_purge(conn):
    # Guarded like v65: the per-migration unit tests hand-build a minimal schema and run the chain.
    if "import_batch" not in _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    if "history_purged_at" not in columns:
        conn.execute("ALTER TABLE import_batch ADD COLUMN history_purged_at TEXT")


@migration(67)
def _rename_history_purge_marker(conn):
    """v66's marker hid the card from the history; the action it marks now only clears the card's detail
    records and leaves the card in place, so the old name describes something that no longer happens."""
    if "import_batch" not in _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    if "detail_cleared_at" in columns:
        return
    if "history_purged_at" in columns:
        conn.execute("ALTER TABLE import_batch RENAME COLUMN history_purged_at TO detail_cleared_at")
    else:
        conn.execute("ALTER TABLE import_batch ADD COLUMN detail_cleared_at TEXT")


@migration(68)
def _add_import_batch_updated_count(conn):
    """A row that corrected a transaction already held is neither imported nor deduped, and before this
    it was counted as neither — the ledger changed and nothing said so. Guarded like v65/v66: the
    per-migration unit tests hand-build a minimal schema and run the chain."""
    if "import_batch" not in _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    if "updated_count" not in columns:
        conn.execute("ALTER TABLE import_batch ADD COLUMN updated_count INTEGER NOT NULL DEFAULT 0")


@migration(69)
def _add_import_batch_ignored_count(conn):
    """Rows a source restated from its own prior import stop being stored as duplicate-report rows, so
    they need a count of their own: `deduped_count` has to go on meaning "rows the report can show".
    Nothing to backfill — reports written before this are still complete, and are the clearing screen's
    to remove. Guarded like v65-v68."""
    if "import_batch" not in _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    if "ignored_count" not in columns:
        conn.execute("ALTER TABLE import_batch ADD COLUMN ignored_count INTEGER NOT NULL DEFAULT 0")


@migration(70)
def _add_txn_source_transaction_id(conn):
    """The identifier a file source gives each row, where its export carries one (see
    services/source_transaction_ids.py). Nothing to backfill: rows already held receive theirs the next
    time an import of the same source matches them. Guarded like v65-v69."""
    if "txn" not in _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}
    if "source_transaction_id" not in columns:
        conn.execute("ALTER TABLE txn ADD COLUMN source_transaction_id TEXT")


# Kept as a literal rather than imported from `services.providers.plaid`, which this module must not depend
# on. It must stay equal to that module's PLAID_TRANSACTION_ID_PREFIX.
_PLAID_TRANSACTION_ID_PREFIX = "plaid:"


def _namespace_plaid_transaction_ids(conn):
    """Move Plaid's stored transaction ids under the `plaid:` prefix its adapter now writes.

    `txn.external_transaction_id` is unique ledger-wide and every sync looks it up unscoped, so each
    provider's ids live under a prefix Luma assigns; Plaid's were the one set stored bare, unique only
    because nothing else happened to look like them. Every bare id is taken to be Plaid's — the only other
    provider has namespaced its ids from its first release but for one early build — except on a sync card
    known to be that other provider's, which is what keeps that build's rows from being relabelled.

    The duplicate report's stored payloads are rewritten the same way, so a held copy of a synced row
    names its transaction in the namespace a later sync will look it up under.

    Registered for post-restore replay: a backup taken before this version carries bare Plaid ids, and
    restored as they are, every one would read as new to the next sync and be added a second time."""
    # Guarded like v65-v70: the per-migration unit tests hand-build a minimal schema and run the chain.
    tables = _table_names(conn)
    if "txn" not in tables or "external_transaction_id" not in {
        r["name"] for r in conn.execute("PRAGMA table_info(txn)")
    }:
        return
    prefix = _PLAID_TRANSACTION_ID_PREFIX
    batch_columns = (
        {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")} if "import_batch" in tables else set()
    )
    other_provider = (
        "EXISTS (SELECT 1 FROM import_batch b WHERE b.id = txn.import_batch_id AND b.provider = 'simplefin')"
        if "provider" in batch_columns else "0"
    )
    conn.execute(
        f"""UPDATE txn SET external_transaction_id = ? || external_transaction_id
             WHERE external_transaction_id IS NOT NULL
               AND external_transaction_id NOT LIKE 'plaid:%'
               AND external_transaction_id NOT LIKE 'simplefin:%'
               AND NOT {other_provider}""",
        (prefix,),
    )
    if "import_batch_duplicate" not in tables or "txn_payload_json" not in {
        r["name"] for r in conn.execute("PRAGMA table_info(import_batch_duplicate)")
    }:
        return
    duplicate_other_provider = (
        "EXISTS (SELECT 1 FROM import_batch b WHERE b.id = import_batch_duplicate.batch_id"
        " AND b.provider = 'simplefin')"
        if "provider" in batch_columns else "0"
    )
    conn.execute(
        f"""UPDATE import_batch_duplicate
               SET txn_payload_json = json_set(
                     txn_payload_json, '$.external_transaction_id',
                     ? || json_extract(txn_payload_json, '$.external_transaction_id'))
             WHERE json_valid(txn_payload_json)
               AND json_extract(txn_payload_json, '$.external_transaction_id') IS NOT NULL
               AND json_extract(txn_payload_json, '$.external_transaction_id') NOT LIKE 'plaid:%'
               AND json_extract(txn_payload_json, '$.external_transaction_id') NOT LIKE 'simplefin:%'
               AND NOT {duplicate_other_provider}""",
        (prefix,),
    )


@migration(71)
def _add_plaid_transaction_id_namespace(conn):
    _namespace_plaid_transaction_ids(conn)


def _remove_stored_source_restatements(conn):
    """Take out of every duplicate report the rows an import no longer writes: a source's settled
    restatement of its own prior import (`services/import_detail_storage.remove_batch_restatements`).

    Done here rather than offered on the maintenance screen because there is nothing in such a row to
    keep — the transaction it duplicates is in the ledger and is the record — so asking would only be a
    chance to keep a second copy of it. On a real ledger it was 27,299 of 30,745 report rows. What the
    screen is left offering is the part that does hold something: rows still flagged for review, the
    record an enrichment is undone from, and other sources' claims on the same account.

    Registered for post-restore replay, since a backup taken before this version carries the rows back.
    Runs after v65's coverage backfill in that replay, which reads the report for a card's span."""
    # Guarded like v65-v71: the per-migration unit tests hand-build a minimal schema and run the chain.
    tables = _table_names(conn)
    if not {"import_batch", "import_batch_duplicate"} <= tables:
        return
    batch_columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    duplicate_columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch_duplicate)")}
    if not ({"config_snapshot", "deduped_count", "ignored_count"} <= batch_columns
            and {"review_substate", "enriched_at", "values_json", "matched_transaction_json"} <= duplicate_columns):
        return
    # Imported here rather than at module scope: the service reaches this module through
    # `services.duplicate_detection`.
    from backend.services.import_detail_storage import remove_batch_restatements

    batch_ids = [row["id"] for row in conn.execute(
        "SELECT DISTINCT batch_id AS id FROM import_batch_duplicate"
    )]
    done = remove_batch_restatements(conn, batch_ids)
    if done["rows"]:
        log_info(
            f"[db] removed {done['rows']} restated rows from {done['cards']} duplicate reports", keep_in_file=True,
        )


@migration(72)
def _drop_stored_source_restatements(conn):
    _remove_stored_source_restatements(conn)


@migration(73)
def _add_signal_dismissal_one_off(conn):
    """`recurring_signal_dismissal.one_off` — an Amount changed finding dismissed as "fine this time"
    (see services/recurring_signals._load_one_off_charges). Every existing dismissal was an ordinary
    one, which the 0 default states. Guarded like v65-v72."""
    if "recurring_signal_dismissal" not in _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(recurring_signal_dismissal)")}
    if "one_off" not in columns:
        conn.execute("ALTER TABLE recurring_signal_dismissal ADD COLUMN one_off INTEGER NOT NULL DEFAULT 0")


@migration(74)
def _add_owner_review_flagging(conn):
    """`owner.flag_new_for_review` — whether an owner's transactions arrive flagged for review
    (services/review_flagging.py). Every owner starts flagging, which the 1 default states. The
    ledger-wide switch this replaces is dropped without being carried over: a ledger that had it off
    sets its owners by hand. Guarded like v65-v73."""
    tables = _table_names(conn)
    if "owner" in tables:
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(owner)")}
        if "flag_new_for_review" not in columns:
            conn.execute("ALTER TABLE owner ADD COLUMN flag_new_for_review INTEGER NOT NULL DEFAULT 1")
    if "ui_preference" in tables:
        conn.execute(
            "DELETE FROM ui_preference WHERE scope_id = '__ledger__' AND pref_key = 'transactions.flag_new_for_review'"
        )


def _release_missing_rule_suggestion_rows(conn):
    """Take from every stored rule-suggestion review the ids of transactions that no longer exist, removing
    the entries left with none. Deletions now do this as they happen
    (`services/rule_suggestion_review.py`); reviews written before that still name rows an undone import, an
    emptied trash or a removed account took away. Replayed after a restore, since an older backup carries
    the same entries. Guarded like v65-v74."""
    tables = _table_names(conn)
    if not {"txn", "import_batch", "csv_import_profile", "import_workflow_state"} <= tables:
        return
    # Imported here rather than at module scope, like v72's service.
    from backend.services.rule_suggestion_review import release_missing_rule_suggestion_rows

    changed = release_missing_rule_suggestion_rows(conn)
    if changed:
        log_info(f"[db] removed deleted transactions from {changed} rule-suggestion reviews", keep_in_file=True)


def _normalize_leaf_category_type(conn):
    """Give every leaf category its group's `category_type`.

    **A leaf's type is its group's**, which is what keeps a group's total equal to the sum of its own
    slices: selection and signing read `COALESCE(leaf, parent)` at the category level and
    `COALESCE(parent, leaf)` at the group level, so a leaf carrying the other side's type is selected by
    one rule and signed by the other. Nothing on a single screen looks wrong when that happens, which is
    why it is worth asserting rather than trusting.

    Every category write path already enforces it (`routers/categories.py` — a create takes the parent's
    type, a move rewrites it, a group retype carries its children). A **restore** does not: it inserts the
    payload verbatim, so a backup predating those rules, or one edited by hand, brings a mismatched leaf
    back. Registered in `POST_RESTORE_DATA_INIT` for exactly that, and run as a migration too so a
    database that has already drifted is repaired rather than waiting for a restore that may never come.

    Inactive leaves included, for the same reason a group retype carries them: a recovered category comes
    back on the side its group is on. A leaf whose `parent_id` is NULL is not a leaf and is left alone.
    """
    if "category" not in _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(category)")}
    if not {"parent_id", "category_type"} <= columns:
        return
    changed = conn.execute(
        """
        UPDATE category
        SET    category_type = (
                   SELECT p.category_type FROM category p WHERE p.id = category.parent_id
               )
        WHERE  parent_id IS NOT NULL
          AND  category_type IS NOT (
                   SELECT p.category_type FROM category p WHERE p.id = category.parent_id
               )
        """
    ).rowcount
    if changed:
        log_info(f"[db] aligned {changed} categories with their group's type", keep_in_file=True)


@migration(75)
def _drop_deleted_rule_suggestion_rows(conn):
    _release_missing_rule_suggestion_rows(conn)


@migration(76)
def _add_amazon_pending_item_consumed_batch(conn):
    """`amazon_pending_item.consumed_batch_id` — the orders import that attached a parked item, so undoing
    that import returns the item to waiting instead of losing it. Nothing to backfill: an item attached
    before this column was deleted on attachment and cannot be recovered here. Guarded like v65-v74."""
    if "amazon_pending_item" not in _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(amazon_pending_item)")}
    if "consumed_batch_id" not in columns:
        conn.execute("ALTER TABLE amazon_pending_item ADD COLUMN consumed_batch_id TEXT")


@migration(77)
def _align_leaf_category_type(conn):
    _normalize_leaf_category_type(conn)


@migration(78)
def _record_owed_recurring_rescans(conn):
    # See the baseline CREATE. Empty on an existing database: nothing is owed until a write records it.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS recurring_rescan_owed (
            payee_key  TEXT PRIMARY KEY,
            generation INTEGER NOT NULL,
            owed_at    TEXT NOT NULL
        )
    """)


@migration(79)
def _add_recurring_series_rule_fingerprint(conn):
    # See the baseline CREATE. Nothing to backfill: NULL differs from every rule, so the next scan that
    # reaches a rule-backed series reconciles it and records the value.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(recurring_series)").fetchall()}
    if cols and "rule_fingerprint" not in cols:
        conn.execute("ALTER TABLE recurring_series ADD COLUMN rule_fingerprint TEXT")


def _backfill_amazon_batch_account(conn):
    # The Amazon account a card imported into is now recorded on the card (`config_snapshot
    # .amazon_account_id`), because the import history groups a vendor's cards by account and a card
    # need not have rows to derive one from. Older cards are backfilled from the rows they created:
    # every order in a drop lands in the one chosen account, so a card's transactions name it exactly.
    # A card with no rows — an items-only card holding parked detail, every row discarded — has nothing
    # to read, and is left unattributed rather than guessed at.
    #
    # Guarded on the tables and the columns, not just the tables: the isolated per-migration tests
    # hand-build minimal schemas holding only what the migration under test reads, and run the whole
    # chain over them.
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not {"import_batch", "txn"} <= tables:
        return
    batch_columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    txn_columns = {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}
    if not {"config_snapshot", "source_kind"} <= batch_columns or not {"account_id", "import_batch_id"} <= txn_columns:
        return
    rows = conn.execute(
        """
        SELECT b.id, b.config_snapshot,
               (SELECT t.account_id FROM txn t
                WHERE  t.import_batch_id = b.id AND t.account_id IS NOT NULL
                LIMIT  1) AS account_id
        FROM   import_batch b
        WHERE  b.source_kind = 'marketplace:amazon'
        """
    ).fetchall()
    for row in rows:
        if not row["account_id"]:
            continue
        try:
            snapshot = json.loads(row["config_snapshot"]) if row["config_snapshot"] else {}
        except (TypeError, ValueError):
            snapshot = {}
        if not isinstance(snapshot, dict) or snapshot.get("amazon_account_id"):
            continue
        snapshot["amazon_account_id"] = row["account_id"]
        conn.execute(
            "UPDATE import_batch SET config_snapshot = ? WHERE id = ?",
            (json.dumps(snapshot), row["id"]),
        )


@migration(80)
def _record_amazon_batch_account(conn):
    _backfill_amazon_batch_account(conn)


@migration(81)
def _add_rule_conflict(conn):
    # See the baseline CREATE. Empty on an existing database: a pair is recorded by the next pass that
    # applies the rules to a transaction showing it.
    #
    # Skipped when either table it references is absent, which happens only on the partial schemas the
    # older migration tests build (see v46): there, a foreign key to a missing table makes every delete
    # from `txn` fail. On any real database both are always present.
    tables = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('txn', 'category_rule')")}
    if len(tables) < 2:
        return
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rule_conflict (
            rule_id_low  TEXT NOT NULL REFERENCES category_rule(id) ON DELETE CASCADE,
            rule_id_high TEXT NOT NULL REFERENCES category_rule(id) ON DELETE CASCADE,
            txn_id       TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
            PRIMARY KEY (rule_id_low, rule_id_high)
        )
    """)


@migration(82)
def _add_backup_history(conn):
    # See the baseline CREATE. Empty on an existing database: no backup made before it was recorded.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS backup_history (
            id                   TEXT PRIMARY KEY,
            made_at              TEXT NOT NULL,
            made_by              TEXT,
            filename             TEXT,
            encrypted            INTEGER,
            key_labels           TEXT,
            credentials_included INTEGER,
            credentials_left_out TEXT,
            total_bytes          INTEGER,
            ledger_bytes         INTEGER,
            accounts_bytes       INTEGER,
            documents_bytes      INTEGER,
            document_count       INTEGER,
            restored_at          TEXT
        )
    """)


@migration(83)
def _add_backup_history_trash(conn):
    # See the baseline CREATE. NULL, the history as it was, on every existing row.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(backup_history)")}
    if "deleted_at" not in columns:
        conn.execute("ALTER TABLE backup_history ADD COLUMN deleted_at TEXT")


@migration(84)
def _drop_merchant_rename(conn):
    # Pattern → clean-name renames were never wired up: nothing could write a row or read one, so the table
    # is empty everywhere, and a category rule's `clean_name` is what renames a merchant. Its index goes
    # with it.
    conn.execute("DROP TABLE IF EXISTS merchant_rename")


@migration(85)
def _add_rule_priority_level(conn):
    # See the baseline CREATE. Every existing rule is normal priority, which is the order it already had.
    # An empty column set is the partial schema of an older migration test (see v81), with no rule table.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(category_rule)")}
    if columns and "priority_level" not in columns:
        conn.execute("ALTER TABLE category_rule ADD COLUMN priority_level INTEGER NOT NULL DEFAULT 0")


@migration(86)
def _add_profile_decimal_separator(conn):
    # See the baseline CREATE. Every existing source was read point-decimal, so that is what each states.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(csv_import_profile)")}
    if columns and "decimal_separator" not in columns:
        conn.execute("ALTER TABLE csv_import_profile ADD COLUMN decimal_separator TEXT NOT NULL DEFAULT 'point'")


@migration(87)
def _add_backup_history_database_check(conn):
    # See the baseline CREATE. NULL on every existing row: no backup made before it was checked.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(backup_history)")}
    if columns and "database_check" not in columns:
        conn.execute("ALTER TABLE backup_history ADD COLUMN database_check TEXT "
                     "CHECK (database_check IN ('passed', 'failed'))")


# The saved dashboard tag reports, and briefly the saved filters, were once one list shared by every user,
# kept in `import_workflow_state`. Each is now a per-user preference: (state key, list field, preference key).
_SHARED_VIEW_LISTS = (
    ("system_dashboard_tag_reports", "reports", "ui.dashboard.tagReports"),
    ("system_saved_filters", "filters", "ui.filterBar.savedFilters"),
)


def _copy_shared_views_to_users(conn):
    """Give every user of this ledger their own copy of each shared list, then drop the shared one.

    The users are the preference scopes already present, the reserved ledger scope aside: the data database
    does not hold the user list, and anyone who has opened the app has written preferences. A user who
    already has the per-user list keeps it. Registered in `POST_RESTORE_DATA_INIT`, so a restored backup
    older than this has its shared lists handed out to the users it carries."""
    from backend.services.preferences import SHARED_SCOPE_ID

    tables = _table_names(conn)
    if "import_workflow_state" not in tables or "ui_preference" not in tables:
        return
    scopes = [row["scope_id"] for row in conn.execute(
        "SELECT DISTINCT scope_id FROM ui_preference WHERE scope_id != ?", (SHARED_SCOPE_ID,),
    )]
    for state_key, field, pref_key in _SHARED_VIEW_LISTS:
        row = conn.execute("SELECT payload_json FROM import_workflow_state WHERE key = ?", (state_key,)).fetchone()
        if row is None:
            continue
        try:
            items = json.loads(row["payload_json"]).get(field)
        except (TypeError, ValueError, AttributeError):
            items = None
        if isinstance(items, list) and items:
            value = json.dumps(items)
            conn.executemany(
                """
                INSERT INTO ui_preference (scope_id, pref_key, pref_value, updated_at)
                VALUES (?, ?, ?, datetime('now'))
                ON CONFLICT(scope_id, pref_key) DO NOTHING
                """,
                [(scope, pref_key, value) for scope in scopes],
            )
        conn.execute("DELETE FROM import_workflow_state WHERE key = ?", (state_key,))


@migration(88)
def _move_shared_views_to_users(conn):
    _copy_shared_views_to_users(conn)


@migration(89)
def _add_connection_request_budget_at(conn):
    # See the baseline CREATE. NULL on every existing row: the next sync of each connection stamps it.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    if columns and "provider_request_budget_at" not in columns:
        conn.execute("ALTER TABLE connection ADD COLUMN provider_request_budget_at TEXT")


def _backfill_amazon_charge_text(conn):
    """Copy each linked charge's text onto its Amazon order (`services/amazon_order_charges.py`), so a
    `match_source_text` rule written for the charge reaches orders linked before the copy existed. Changes
    no category: the user runs the rules when they choose. Registered in `POST_RESTORE_DATA_INIT`, so a
    restored backup older than this gets the same text. A missing link table is the partial schema of an
    older migration test."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'txn_link'").fetchone():
        return
    from backend.services.amazon_order_charges import backfill_charge_text
    backfill_charge_text(conn)


@migration(90)
def _copy_amazon_charge_text(conn):
    _backfill_amazon_charge_text(conn)


@migration(91)
def _add_rule_alerts(conn):
    # See the baseline CREATE. Every existing rule raises no alert, and no transaction has been caught by
    # one. Skipped on the partial schemas of the older migration tests, as v81 is.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(category_rule)")}
    if not columns or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'txn'").fetchone():
        return
    for name, ddl in (("alert", "INTEGER NOT NULL DEFAULT 0"), ("alert_message", "TEXT")):
        if name not in columns:
            conn.execute(f"ALTER TABLE category_rule ADD COLUMN {name} {ddl}")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rule_alert_hit (
            rule_id TEXT NOT NULL REFERENCES category_rule(id) ON DELETE CASCADE,
            txn_id  TEXT NOT NULL REFERENCES txn(id) ON DELETE CASCADE,
            PRIMARY KEY (rule_id, txn_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rule_alert_hit_txn ON rule_alert_hit(txn_id)")


# The wallet pairing's stored names before it covered every wallet: (old, new) link kinds, and the per-user
# preference keys its review saved under.
_WALLET_PAIR_KIND_RENAMES = (
    ("paypal_funding", "wallet_pair"),
    ("paypal_funding_declined", "wallet_pair_declined"),
    ("paypal_funding_reviewed", "wallet_pair_reviewed"),
)
_WALLET_PAIR_PREF_RENAMES = (
    ("ui.import.paypalFunding.columns", "ui.import.walletPairs.columns"),
    ("ui.paypalFunding.panel", "ui.walletPairs.panel"),
    ("ui.paypalFunding.sort", "ui.walletPairs.sort"),
)


def _adopt_wallet_pairs(conn):
    """Carry the PayPal pairing's data over to the wallet pairing (`services/wallet_pairs.py`): give every
    wallet account its match text, rename the pairing's link kinds and its PayPal member role, move its
    review's saved layout and its Tasks entry's dismissal to the new keys, and drop its cached counts.
    Registered in `POST_RESTORE_DATA_INIT`, so a restored backup older than this comes across the same way.
    Each step is skipped on the partial schemas of the older migration tests."""
    from backend.services.wallet_accounts import fill_wallet_match_text

    tables = _table_names(conn)
    account_columns = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    if {"name", "institution", "type", "wallet_match_text"} <= account_columns:
        fill_wallet_match_text(conn)
    if "txn_link" in tables and "txn_link_member" in tables:
        for old, new in _WALLET_PAIR_KIND_RENAMES:
            conn.execute(
                "UPDATE txn_link_member SET role = 'wallet' WHERE role = 'paypal' "
                "AND link_id IN (SELECT id FROM txn_link WHERE kind = ?)", (old,))
            conn.execute("UPDATE txn_link SET kind = ? WHERE kind = ?", (new, old))
    if "ui_preference" in tables:
        for old, new in _WALLET_PAIR_PREF_RENAMES:
            conn.execute(
                """UPDATE ui_preference SET pref_key = ? WHERE pref_key = ? AND NOT EXISTS (
                       SELECT 1 FROM ui_preference p WHERE p.scope_id = ui_preference.scope_id AND p.pref_key = ?)""",
                (new, old, new))
            conn.execute("DELETE FROM ui_preference WHERE pref_key = ?", (old,))
        for row in conn.execute(
                "SELECT scope_id, pref_key, pref_value FROM ui_preference WHERE pref_key IN (?, ?)",
                ("ui.tasks.dismissed", "ui.tasks.muted")).fetchall():
            try:
                value = json.loads(row["pref_value"])
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict) and "paypal_funding" in value:
                value.setdefault("wallet_pairs", value.pop("paypal_funding"))
            elif isinstance(value, list) and "paypal_funding" in value:
                value = sorted({("wallet_pairs" if k == "paypal_funding" else k) for k in value})
            else:
                continue
            conn.execute("UPDATE ui_preference SET pref_value = ? WHERE scope_id = ? AND pref_key = ?",
                         (json.dumps(value), row["scope_id"], row["pref_key"]))
    if "db_meta" in tables:
        conn.execute("DELETE FROM db_meta WHERE key IN ('paypal_funding_attention', 'paypal_funding_cards')")


@migration(92)
def _add_wallet_match_text(conn):
    # See the baseline CREATE, then `_adopt_wallet_pairs`. NULL on every existing account until the data
    # step fills the wallets; nothing else reads the column.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    if columns and "wallet_match_text" not in columns:
        conn.execute("ALTER TABLE account ADD COLUMN wallet_match_text TEXT")
    _adopt_wallet_pairs(conn)


@migration(93)
def _add_connection_account_nickname(conn):
    # Dropped again by v94, which names the connection instead.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(connection_account)")}
    if columns and "nickname" not in columns:
        conn.execute("ALTER TABLE connection_account ADD COLUMN nickname TEXT")


@migration(94)
def _move_nickname_to_connection(conn):
    # The display name belongs to the connection, which the user tells apart, rather than to each provider
    # account, which is shown by the local account it maps to. Account nicknames are discarded with their
    # column: they were display only, so nothing that matches or names stored records read them. NULL on
    # every connection: none has a nickname yet. See the baseline CREATE.
    account_columns = {r["name"] for r in conn.execute("PRAGMA table_info(connection_account)")}
    if "nickname" in account_columns:
        conn.execute("ALTER TABLE connection_account DROP COLUMN nickname")
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    if columns and "nickname" not in columns:
        conn.execute("ALTER TABLE connection ADD COLUMN nickname TEXT")


# The notice a restore from another system wrote before `watch_restore_pending` existed. Kept as a literal
# here rather than imported: it names what older databases and backups hold, which a later wording change
# to the live notice must not move.
_LEGACY_RESTORED_WATCH_NOTICE = "Watching was switched off when this data was restored from another system."


def _mark_restored_watch_folders(conn):
    """Mark the folders a restore from another system had already switched off, so they get the same
    decision a restore made from now on asks for. Before the column, the notice text was the only record,
    and only that restore wrote it on a source left switched off. Registered in `POST_RESTORE_DATA_INIT`,
    so a restored backup older than this comes across the same way."""
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(csv_import_profile)")}
    if not {"watch_notice", "watch_restore_pending"} <= columns:
        return
    conn.execute(
        """
        UPDATE csv_import_profile SET watch_restore_pending = 1
        WHERE  watch_enabled = 0 AND watch_notice = ? AND watch_dir IS NOT NULL AND TRIM(watch_dir) != ''
        """,
        (_LEGACY_RESTORED_WATCH_NOTICE,),
    )


@migration(95)
def _add_watch_restore_pending(conn):
    # See the baseline CREATE. 0 on every source except the ones a restore had already switched off,
    # which the data step marks.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(csv_import_profile)")}
    if columns and "watch_restore_pending" not in columns:
        conn.execute(
            "ALTER TABLE csv_import_profile ADD COLUMN watch_restore_pending INTEGER NOT NULL DEFAULT 0")
    _mark_restored_watch_folders(conn)


@migration(96)
def _add_connection_account_replacement(conn):
    # See the baseline CREATE. NULL on every row: nothing is replaced yet, and no pull has recorded a
    # listing. Provider accounts already sharing a local account are settled by the first pull that lists
    # them, since nothing stored says which of them the provider still reports.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(connection_account)")}
    for name in ("replaced_by", "last_listed_at"):
        if columns and name not in columns:
            conn.execute(f"ALTER TABLE connection_account ADD COLUMN {name} TEXT")


@migration(97)
def _add_account_balance(conn):
    # See the baseline CREATEs. Empty: no balance was recorded before the table. Every connection starts on
    # the provider's cached balance.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    if columns and "realtime_balances" not in columns:
        conn.execute("ALTER TABLE connection ADD COLUMN realtime_balances INTEGER NOT NULL DEFAULT 0")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'account'").fetchone():
        return
    conn.execute("""
        CREATE TABLE IF NOT EXISTS account_balance (
            account_id  TEXT NOT NULL REFERENCES account(id) ON DELETE CASCADE,
            as_of_date  TEXT NOT NULL,
            source      TEXT NOT NULL,
            balance     REAL NOT NULL,
            available   REAL,
            recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (account_id, as_of_date, source)
        )
    """)


@migration(98)
def _add_exclude_from_net_worth(conn):
    # See the baseline CREATE. Every account starts in net worth; `other` accounts are kept out by type.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    if columns and "exclude_from_net_worth" not in columns:
        conn.execute("ALTER TABLE account ADD COLUMN exclude_from_net_worth INTEGER NOT NULL DEFAULT 0")


@migration(99)
def _add_account_balance_import_batch(conn):
    # See the baseline CREATE. Every stored balance predates imported ones, so all stay NULL.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(account_balance)")}
    if columns and "import_batch_id" not in columns:
        conn.execute(
            "ALTER TABLE account_balance ADD COLUMN import_batch_id TEXT "
            "REFERENCES import_batch(id) ON DELETE CASCADE"
        )


@migration(100)
def _add_net_worth_from(conn):
    # See the baseline CREATE. No account has had a start date set, so all stay NULL.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    if columns and "net_worth_from" not in columns:
        conn.execute("ALTER TABLE account ADD COLUMN net_worth_from TEXT")


# The Dashboard view preference's old value for the Balances view, and its new one.
_BALANCES_VIEW_PREF = ("ui.dashboard.view", "net_worth", "balances")


def _rename_balances_view_preference(conn):
    """A saved Dashboard view of `net_worth` names the Balances view, which the Dashboard no longer knows by
    that value. Registered in `POST_RESTORE_DATA_INIT`, so a restored backup older than this comes across
    the same way."""
    if "ui_preference" not in _table_names(conn):
        return
    key, old, new = _BALANCES_VIEW_PREF
    conn.execute("UPDATE ui_preference SET pref_value = ? WHERE pref_key = ? AND pref_value = ?",
                 (json.dumps(new), key, json.dumps(old)))


@migration(101)
def _rename_balance_total_settings(conn):
    """Net worth became the Balances view, since a total of the accounts the ledger holds is not necessarily
    the net worth. The two account settings and the saved view follow the name. A backup
    older than this carries the old column names, which the restore translates (`_balance_totals_columns`
    in `routers/import_export/backup.py`)."""
    if "account" in _table_names(conn):
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
        renames = (("exclude_from_net_worth", "exclude_from_balance_totals",
                    "INTEGER NOT NULL DEFAULT 0"),
                   ("net_worth_from", "balance_totals_from", "TEXT"))
        for old, new, ddl in renames:
            if new in columns:
                continue
            if old in columns:
                conn.execute(f"ALTER TABLE account RENAME COLUMN {old} TO {new}")
            else:
                conn.execute(f"ALTER TABLE account ADD COLUMN {new} {ddl}")
    _rename_balances_view_preference(conn)


@migration(102)
def _add_account_closed_on(conn):
    # See the baseline CREATE. Every account is open until someone closes it, so all stay NULL.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    if columns and "closed_on" not in columns:
        conn.execute("ALTER TABLE account ADD COLUMN closed_on TEXT")


@migration(103)
def _add_owner_uncategorized_task_counting(conn):
    # See the baseline CREATE. Every owner's uncategorized rows counted before, which the 1 default states.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(owner)")}
    if columns and "count_uncategorized_in_tasks" not in columns:
        conn.execute("ALTER TABLE owner ADD COLUMN count_uncategorized_in_tasks INTEGER NOT NULL DEFAULT 1")


@migration(104)
def _drop_txn_owner(conn):
    """A transaction's owner is its account group's, read through the account
    (`account_groups.group_owner_sql`), so the copy `txn.owner_id` kept could only disagree with it. Rows
    whose copy had drifted take their group's owner, which is the owner every other row of the group
    already has. A trigger naming the column would stop the drop; the epoch triggers are created again at
    each start, and the epochs move because cached answers were worked out from the copy."""
    if "txn" not in _table_names(conn):
        return
    if "owner_id" not in {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}:
        return
    for trigger in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'txn' AND sql LIKE '%owner_id%'"
    ).fetchall():
        conn.execute(f"DROP TRIGGER {trigger['name']}")
    conn.execute("DROP INDEX IF EXISTS idx_txn_owner")
    conn.execute("ALTER TABLE txn DROP COLUMN owner_id")
    if "db_meta" in _table_names(conn):
        for key in ("ledger_epoch", RULE_REACH_EPOCH_KEY):
            bump_epoch(conn, key)


@migration(105)
def _add_watch_file_reason_code(conn):
    """See the baseline CREATE. Rows already waiting take the code their state and sentence imply; a parked
    row stays NULL because every scan re-reads it and records its code then."""
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_watch_file)")}
    if not columns or "reason_code" in columns:
        return
    conn.execute("ALTER TABLE import_watch_file ADD COLUMN reason_code TEXT")
    conn.execute("UPDATE import_watch_file SET reason_code = 'not_deleted' WHERE state = 'purge_failed'")
    conn.execute(
        "UPDATE import_watch_file SET reason_code = CASE WHEN reason LIKE 'This file could not be read%' "
        "THEN 'unreadable' ELSE 'import_failed' END WHERE state = 'error'"
    )


def _collapse_repeated_held_rows(conn):
    """Reduce the copies of a rejected transaction that repeated syncs filed to one record
    (`services/held_sync_rows.collapse_repeated_held_rows`). Replayed after a restore, since an older backup
    carries the copies back. Guarded like v72."""
    tables = _table_names(conn)
    if not {"import_batch", "import_batch_duplicate", "import_batch_account", "txn"} <= tables:
        return
    batch_columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    duplicate_columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch_duplicate)")}
    if not ({"connection_id", "imported_at", "config_snapshot", "row_count", "skipped_count", "deduped_count",
             "ignored_count", "updated_count", "source_kind"} <= batch_columns
            and {"txn_payload_json", "values_json", "matched_transaction_json", "reviewed_at", "review_substate",
                 "enriched_txn_id", "enriched_delta_json", "enriched_at"} <= duplicate_columns):
        return
    # Imported here rather than at module scope, like v72's service.
    from backend.services.held_sync_rows import collapse_repeated_held_rows

    done = collapse_repeated_held_rows(conn)
    if done["rows"]:
        log_info(f"[db] removed {done['rows']} repeated rows from {done['cards']} duplicate reports",
                 keep_in_file=True)


@migration(106)
def _drop_repeated_held_rows(conn):
    _collapse_repeated_held_rows(conn)


def _pair_stored_duplicate_reports(conn):
    """Give each existing transaction to one row of a duplicate report, finding every row's matches again by
    both its dates first (`services/duplicate_report_pairing.rematch_all_reports`). Replayed after a restore,
    since an older backup carries reports stored before pairing. Guarded like v72."""
    tables = _table_names(conn)
    if not {"import_batch", "import_batch_duplicate", "import_batch_account", "txn"} <= tables:
        return
    duplicate_columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch_duplicate)")}
    if not {"txn_payload_json", "matched_transaction_json", "reviewed_at", "review_substate",
            "enriched_txn_id", "enriched_at"} <= duplicate_columns:
        return
    # Imported here rather than at module scope, like v72's service.
    from backend.services.duplicate_report_pairing import rematch_all_reports

    changed = rematch_all_reports(conn)
    if changed:
        log_info(f"[db] paired {changed} duplicate-report rows again", keep_in_file=True)


@migration(107)
def _pair_duplicate_reports(conn):
    _pair_stored_duplicate_reports(conn)


def _confirm_copies_by_source_id(conn):
    """Give a PayPal file's held rows the transaction id the importer reads from every PayPal file today, then
    confirm as duplicates the rows whose id a source's duplicate records already hold for a row of another
    origin (`services/source_transaction_ids.confirm_restated_copies`). Replayed after a restore, since an
    older backup carries both. Guarded like v72."""
    tables = _table_names(conn)
    if not {"import_batch", "import_batch_duplicate", "txn", "txn_link_member", "txn_split", "txn_tag"} <= tables:
        return
    batch_columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch)")}
    duplicate_columns = {r["name"] for r in conn.execute("PRAGMA table_info(import_batch_duplicate)")}
    txn_columns = {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}
    if not ({"profile_id", "source_kind"} <= batch_columns
            and {"txn_payload_json", "matched_transaction_json", "reviewed_at"} <= duplicate_columns
            and {"source_transaction_id", "suspect_duplicate_of", "dedupe_resolved_by"} <= txn_columns):
        return
    # 'source:paypal' is `PAYPAL_SOURCE_KIND` (routers/import_export/core.py), which maps the `Transaction ID`
    # column whatever the file's mapping says; files imported before that carry the id only as evidence.
    backfilled = 0
    for r in conn.execute(
        """SELECT d.batch_id, d.row_number, d.txn_payload_json
           FROM   import_batch_duplicate d JOIN import_batch b ON b.id = d.batch_id
           WHERE  b.source_kind = 'source:paypal' AND d.txn_payload_json LIKE '%"Transaction ID"%'"""
    ).fetchall():
        try:
            payload = json.loads(r["txn_payload_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("source_transaction_id"):
            continue
        evidence = payload.get("import_evidence")
        fields = evidence.get("extra_text_fields") if isinstance(evidence, dict) else None
        source_id = next((str(f.get("value") or "").strip() for f in fields or []
                          if isinstance(f, dict) and str(f.get("header") or "").strip() == "Transaction ID"), "")
        if not source_id:
            continue
        payload["source_transaction_id"] = source_id
        conn.execute(
            "UPDATE import_batch_duplicate SET txn_payload_json = ? WHERE batch_id = ? AND row_number = ?",
            (json.dumps(payload), r["batch_id"], r["row_number"]),
        )
        backfilled += 1
    # Imported here rather than at module scope, like v72's service.
    from backend.services.source_transaction_ids import confirm_restated_copies

    confirmed = confirm_restated_copies(conn)
    if backfilled or confirmed:
        log_info(f"[db] gave {backfilled} held PayPal rows their transaction id; confirmed {confirmed} copies "
                 "by transaction id", keep_in_file=True)


@migration(108)
def _confirm_restated_copies(conn):
    _confirm_copies_by_source_id(conn)


@migration(109)
def _add_account_skip_balance_reconcile(conn):
    # See the baseline CREATE. Every account was reconciled before this existed, so all start at 0.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(account)")}
    if columns and "skip_balance_reconcile" not in columns:
        conn.execute("ALTER TABLE account ADD COLUMN skip_balance_reconcile INTEGER NOT NULL DEFAULT 0")


@migration(110)
def _drop_cached_reconcile_findings(conn):
    # Each balance discrepancy gained the stated balances either side of it and the dates of the rows that
    # can explain it (`services/balance_reconciliation.py`). The findings cached before carry neither and the
    # epoch they are stamped with does not move on an upgrade, so they are dropped to be worked out afresh.
    conn.execute("DELETE FROM db_meta WHERE key = 'balance_reconcile_discrepancies'")


@migration(111)
def _add_series_name_source(conn):
    # See the baseline CREATE. The default makes every series follow its charges, so the data step then
    # keeps as the user's any name its charges would not produce.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(recurring_series)")}
    if columns and "name_source" not in columns:
        conn.execute("ALTER TABLE recurring_series ADD COLUMN name_source TEXT NOT NULL DEFAULT 'detected'")
    _classify_series_names(conn)


def _classify_series_names(conn):
    """Mark which payee series' names were chosen by the user, for `recurring_series.name_source`. Nothing
    recorded a rename before, so a series counts as named by the detector only where its name is what its
    charges would produce today; any other name may be one the user typed and is kept. Registered in
    `POST_RESTORE_DATA_INIT`, so a restored backup older than this comes across the same way. Skipped on the
    partial schemas of the older migration tests."""
    from datetime import date as _date

    from backend.services.recurring_detection import resolve_txn_name, series_display_name

    series_columns = {r["name"] for r in conn.execute("PRAGMA table_info(recurring_series)")}
    txn_columns = {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}
    if not {"name_source", "counterpart_account_id", "source"} <= series_columns or not {
            "recurring_series_id", "category_source", "trashed_at"} <= txn_columns:
        return
    for series in conn.execute(
        "SELECT id, display_name, period_days FROM recurring_series "
        "WHERE counterpart_account_id IS NULL AND source IN ('auto', 'manual')"
    ).fetchall():
        occ = []
        for m in conn.execute(
            "SELECT merchant_name, display_name, raw_name, category_source, date FROM txn "
            "WHERE recurring_series_id = ? AND trashed_at IS NULL", (series["id"],)
        ).fetchall():
            try:
                when = _date.fromisoformat(str(m["date"])[:10])
            except ValueError:
                continue
            occ.append({"display": resolve_txn_name(m["merchant_name"], m["display_name"], m["raw_name"]),
                        "category_source": m["category_source"], "date": when})
        detected = bool(occ) and series_display_name(occ, series["period_days"]) == series["display_name"]
        conn.execute("UPDATE recurring_series SET name_source = ? WHERE id = ?",
                     ("detected" if detected else "user", series["id"]))


@migration(112)
def _drop_split_wallet_count_caches(conn):
    # The wallet counts for Tasks and for the import cards came to be worked out from one analysis and
    # cached under one key (`wallet_pairs.COUNTS_KEY`), so the two keys they were cached under before are
    # no longer read.
    conn.execute("DELETE FROM db_meta WHERE key IN ('wallet_pair_attention', 'wallet_pair_cards')")


@migration(113)
def _replace_txn_account_index(conn):
    # `idx_txn_account_date` (created by the baseline schema) serves every lookup by account the
    # single-column index did, and also each account's newest row, so the old index is only a second copy
    # to keep up on every write.
    conn.execute("DROP INDEX IF EXISTS idx_txn_account")


@migration(114)
def _add_date_to_txn_amount_index(conn):
    # `idx_txn_amount_round` gains the date as its second column, so a lookup by amount within a few days
    # seeks the window rather than reading every row of that amount in the ledger's history. `init_db`
    # creates it in the new form after the migrations, once this has removed the amount-only one.
    conn.execute("DROP INDEX IF EXISTS idx_txn_amount_round")


@migration(115)
def _list_held_garbled_copies(conn):
    # The data-problem tables come from the CREATE script; this looks once at the rows connections have
    # already brought in, which no later sync will check.
    _list_garbled_copies(conn)


def _list_garbled_copies(conn):
    """List the garbled copies among connections' rows (`services/data_problems.py`). Also a restore step, so
    a backup older than the feature comes across the same way. Skipped on the partial schemas of the older
    migration tests."""
    from backend.services.data_problems import list_garbled

    for table, needed in (("txn", {"posted_date", "external_transaction_id", "import_batch_id", "trashed_at"}),
                          ("import_batch", {"connection_id", "profile_id"}),
                          ("account", {"external_account_id"}),
                          ("connection", {"nickname", "provider"}),
                          ("data_problem_mark", {"mark_key"})):
        if not needed <= {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            return
    list_garbled(conn)


@migration(116)
def _add_data_problem_ticket(conn):
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(data_problem)")}
    if columns and "ticket" not in columns:
        conn.execute("ALTER TABLE data_problem ADD COLUMN ticket TEXT")


@migration(117)
def _add_connection_deferred_removals(conn):
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    if columns and "deferred_removals" not in columns:
        conn.execute("ALTER TABLE connection ADD COLUMN deferred_removals TEXT")


@migration(118)
def _add_connection_paging_start_cursor(conn):
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(connection)")}
    if columns and "paging_start_cursor" not in columns:
        conn.execute("ALTER TABLE connection ADD COLUMN paging_start_cursor TEXT")


@migration(119)
def _add_ingest_followup_owed(conn):
    # Nothing is owed for rows already in the ledger: their checks ran, or failed, when they arrived.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ingest_followup_owed (
            id         INTEGER PRIMARY KEY,
            check_name TEXT NOT NULL,
            batch_id   TEXT REFERENCES import_batch(id) ON DELETE CASCADE,
            txn_ids    TEXT,
            options    TEXT,
            owed_at    TEXT NOT NULL
        )
    """)


@migration(120)
def _add_rule_trashed_series(conn):
    # Nothing to backfill: the series of a rule already in the trash is gone, and restore starts a new one.
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(category_rule)")}
    if columns and "trashed_series_json" not in columns:
        conn.execute("ALTER TABLE category_rule ADD COLUMN trashed_series_json TEXT")


@migration(121)
def _repair_category_tree_data(conn):
    _repair_category_tree(conn)


def _repair_category_tree(conn):
    """Repair what two category bugs left behind. Also a restore step, so a backup older than the fixes comes
    across the same way.

    Deleting a group left its deleted categories with no parent, which import reads as a group, so the label
    came back as a second category. Each goes under Unassigned, or is removed when another category already
    has its name, because recovering it would make two of one name. Every start also reset the starter
    groups' types without their leaves, which `_normalize_leaf_category_type` puts right."""
    if not {"category", "txn", "txn_split"} <= _table_names(conn):
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(category)")}
    if not {"parent_id", "category_type", "system_key", "is_active"} <= columns:
        return

    def key(name):
        return " ".join(str(name or "").split()).casefold()

    unassigned = conn.execute(
        "SELECT id FROM category WHERE system_key = 'unassigned' AND parent_id IS NULL").fetchone()
    if unassigned:
        names = {key(r["name"]) for r in conn.execute("SELECT name FROM category WHERE parent_id IS NOT NULL")}
        for orphan in conn.execute(
            """SELECT id, name,
                      EXISTS (SELECT 1 FROM txn t WHERE t.category_id = category.id)
                      OR EXISTS (SELECT 1 FROM txn_split s WHERE s.category_id = category.id) AS in_use
               FROM category WHERE parent_id IS NULL AND is_active = 0 AND system_key IS NULL ORDER BY rowid"""
        ).fetchall():
            if key(orphan["name"]) in names and not orphan["in_use"]:
                conn.execute("DELETE FROM category WHERE id = ?", (orphan["id"],))
                continue
            conn.execute("UPDATE category SET parent_id = ? WHERE id = ?", (unassigned["id"], orphan["id"]))
            names.add(key(orphan["name"]))
    _normalize_leaf_category_type(conn)


def _claim_only_received_history(conn):
    """Cut a Plaid account's coverage back to the oldest transaction received for it. It recorded the depth
    asked for, which a bank may not have supplied, and a file's rows from the unsupplied part were refused as
    duplicates. An account that received nothing, or whose first import is unfinished, claims nothing: a later
    sync makes the second one's claim."""
    needed = {
        "connection": {"provider", "initial_sync_complete"},
        "connection_account": {"account_id", "coverage_start_date", "coverage_through_date"},
        "import_batch": {"connection_id"},
        "import_batch_duplicate": {"txn_payload_json"},
        "txn": {"account_id", "date", "import_batch_id"},
    }
    for table, columns in needed.items():
        if not columns <= {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            return
    for row in conn.execute(
        """
        SELECT ca.rowid AS id, ca.coverage_start_date AS claimed, c.initial_sync_complete AS complete,
               (SELECT MIN(received.date) FROM (
                    SELECT t.date FROM txn t JOIN import_batch b ON b.id = t.import_batch_id
                    WHERE  b.connection_id = c.id AND t.account_id = ca.account_id
                    UNION ALL
                    SELECT json_extract(d.txn_payload_json, '$.date')
                    FROM   import_batch_duplicate d JOIN import_batch b ON b.id = d.batch_id
                    WHERE  b.connection_id = c.id AND json_valid(d.txn_payload_json)
                      AND  json_extract(d.txn_payload_json, '$.account_id') = ca.account_id
               ) received) AS oldest
        FROM   connection_account ca JOIN connection c ON c.id = ca.connection_id
        WHERE  c.provider = 'plaid' AND ca.coverage_start_date IS NOT NULL
        """
    ).fetchall():
        if not row["complete"] or not row["oldest"]:
            conn.execute("UPDATE connection_account SET coverage_start_date = NULL, coverage_through_date = NULL "
                         "WHERE rowid = ?", (row["id"],))
        elif row["oldest"] > row["claimed"]:
            conn.execute("UPDATE connection_account SET coverage_start_date = ? WHERE rowid = ?",
                         (row["oldest"], row["id"]))


@migration(122)
def _add_sync_skips_and_cut_back_plaid_coverage(conn):
    # Nothing to backfill in the table: the cards kept counts and not ids, so a row skipped before this is
    # counted once more if a sync receives it again, and never after that.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS import_batch_sync_skip (
            batch_id                TEXT NOT NULL REFERENCES import_batch(id) ON DELETE CASCADE,
            external_transaction_id TEXT NOT NULL,
            PRIMARY KEY (batch_id, external_transaction_id)
        )
    """)
    _claim_only_received_history(conn)


def _owe_late_accounts_their_history(conn):
    """Mark the mapped Plaid accounts that hold nothing from a finished first import: one mapped after it had its
    transactions dropped. One that has nothing to send costs a single request. An account that has since received
    newer rows cannot be told from a complete one, so it is left."""
    needed = {
        "connection": {"provider", "initial_sync_complete", "transactions_cursor"},
        "connection_account": {"account_id", "mapping_mode", "coverage_start_date", "history_owed"},
    }
    for table, columns in needed.items():
        if not columns <= {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            return
    conn.execute(
        """
        UPDATE connection_account SET history_owed = 1
        WHERE  account_id IS NOT NULL AND mapping_mode IN ('new', 'existing', 'group')
          AND  coverage_start_date IS NULL
          AND  connection_id IN (SELECT id FROM connection WHERE provider = 'plaid' AND initial_sync_complete = 1
                                                             AND transactions_cursor IS NOT NULL)
        """
    )


@migration(123)
def _add_connection_account_history_owed(conn):
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(connection_account)")}
    if columns and "history_owed" not in columns:
        conn.execute("ALTER TABLE connection_account ADD COLUMN history_owed INTEGER NOT NULL DEFAULT 0")
    _owe_late_accounts_their_history(conn)


@migration(124)
def _release_orderless_amazon_links(conn):
    _release_amazon_links_without_orders(conn)


def _release_amazon_links_without_orders(conn):
    """Release what an Amazon order held when it went to the Trash or was deleted: its card charge stayed out of
    the totals with nothing left to count the money, and its id stayed imported, so the order could not be
    brought back. Also a restore step, so a backup older than the fix comes across the same way. A missing
    table is the partial schema of an older migration test."""
    if not {"txn_link", "txn_link_member", "txn", "amazon_pending_item"} <= _table_names(conn):
        return
    from backend.routers.import_export.amazon import release_links_without_orders
    release_links_without_orders(conn)


@migration(125)
def _add_date_source_and_key_the_holding_categories(conn):
    if "txn" in _table_names(conn):
        if "date_source" not in {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}:
            conn.execute("ALTER TABLE txn ADD COLUMN date_source TEXT")
    _key_holding_categories_and_clear_deleted_ones(conn)


@migration(126)
def _add_txn_amount_change(conn):
    if "txn" in _table_names(conn):
        if "amount_change_json" not in {r["name"] for r in conn.execute("PRAGMA table_info(txn)")}:
            conn.execute("ALTER TABLE txn ADD COLUMN amount_change_json TEXT")


# The links whose held rows show which category is which of the app's two, for one renamed before it had a key.
_HOLDING_CATEGORY_LINKS = {
    "money_movement": ("Money movement", ("wallet_pair", "wallet_funding")),
    "amazon_purchase": ("Amazon purchase", ("amazon_order",)),
}


def _key_holding_categories_and_clear_deleted_ones(conn):
    """Key the two categories the app files money movement into, found by name or, where one was renamed, by the
    rows links hold in it. Then clear what still names a deleted category: a transaction or a split part, which
    reports under a name the Categories page does not show, and the category a link keeps for a row. A deleted
    category that still keeps linked rows out of the totals comes back instead, since clearing them would count
    the money twice. Also a restore step, so a backup older than this comes across the same way. A missing table is
    the partial schema of an older migration test."""
    if not {"category", "txn", "txn_split", "txn_link", "txn_link_member", "import_workflow_state"} <= _table_names(conn):
        return
    if not {"system_key", "is_active", "parent_id", "exclude_from_totals"} <= {
            r["name"] for r in conn.execute("PRAGMA table_info(category)")}:
        return
    from backend.db.database import get_tenant_workflow_state
    from backend.routers.categories import _rewrite_branch_categorizations

    chosen = get_tenant_workflow_state(conn, "amazon_funding_category").get("category_id")
    for key, (name, kinds) in _HOLDING_CATEGORY_LINKS.items():
        if conn.execute("SELECT 1 FROM category WHERE system_key = ?", (key,)).fetchone():
            continue
        found = conn.execute(
            """SELECT c.id FROM category c JOIN category p ON p.id = c.parent_id
               WHERE  c.name = ? AND p.system_key = 'transfers' AND c.system_key IS NULL""", (name,)).fetchone()
        found = found or conn.execute(
            f"""SELECT c.id
                FROM   txn_link l
                JOIN   txn_link_member m ON m.link_id = l.id
                JOIN   txn t ON t.id = m.txn_id AND t.category_source = 'enrichment'
                JOIN   category c ON c.id = t.category_id AND c.system_key IS NULL
                JOIN   category p ON p.id = c.parent_id AND p.exclude_from_totals <> 0
                WHERE  l.kind IN ({",".join("?" * len(kinds))}) AND c.id IS NOT ?
                GROUP  BY c.id ORDER BY COUNT(*) DESC, c.id LIMIT 1""", (*kinds, chosen)).fetchone()
        if found:
            conn.execute("UPDATE category SET system_key = ? WHERE id = ?", (key, found["id"]))

    conn.execute(
        """UPDATE category SET is_active = 1
           WHERE  is_active = 0
             AND  (SELECT p.exclude_from_totals FROM category p WHERE p.id = category.parent_id) <> 0
             AND  EXISTS (SELECT 1 FROM txn t WHERE t.category_id = category.id
                                                AND t.category_source = 'enrichment' AND t.is_split = 0)""")
    deleted = [r["id"] for r in conn.execute("SELECT id FROM category WHERE is_active = 0 AND parent_id IS NOT NULL")]
    if deleted:
        _rewrite_branch_categorizations(conn, deleted, None)


def get_db_version(conn) -> int:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS db_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    row = conn.execute("SELECT value FROM db_meta WHERE key = 'version'").fetchone()
    return int(row["value"]) if row else 0


def set_db_version(conn, version: int):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS db_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.execute(
        "INSERT OR REPLACE INTO db_meta (key, value) VALUES ('version', ?)",
        (str(version),)
    )


# The *data-initialization* half of each migration that transforms data (as opposed to migrations that only
# add columns/tables with sensible defaults), keyed by migration version. A migration runs its own entry
# after its schema change; a restore runs the entries newer than the backup (see run_post_restore_data_init).
# Order matters — later steps may depend on earlier ones' output (e.g. v15's date seed reads the rename
# provenance v6 sets) — so callers iterate in ascending version order.
POST_RESTORE_DATA_INIT = {
    6:  _backfill_display_name_source,
    13: _backfill_account_types_and_money_movement,
    15: _seed_rule_cleanup_data,
    24: _backfill_connection_account_mapping,
    25: _widen_unset_csv_terminal_window,
    53: _key_the_transfers_group,
    54: _unlock_trusted_import_categories,
    55: _backfill_import_batch_provider,
    61: _classify_stored_duplicates,
    64: _restore_trashed_accounts,
    65: _backfill_import_batch_coverage,
    71: _namespace_plaid_transaction_ids,
    72: _remove_stored_source_restatements,
    75: _release_missing_rule_suggestion_rows,
    77: _normalize_leaf_category_type,
    80: _backfill_amazon_batch_account,
    88: _copy_shared_views_to_users,
    90: _backfill_amazon_charge_text,
    92: _adopt_wallet_pairs,
    95: _mark_restored_watch_folders,
    101: _rename_balances_view_preference,
    106: _collapse_repeated_held_rows,
    107: _pair_stored_duplicate_reports,
    108: _confirm_copies_by_source_id,
    111: _classify_series_names,
    115: _list_garbled_copies,
    121: _repair_category_tree,
    122: _claim_only_received_history,
    123: _owe_late_accounts_their_history,
    124: _release_amazon_links_without_orders,
    125: _key_holding_categories_and_clear_deleted_ones,
}

# Every other migration that changes rows, with why a restored older backup does not need the change made to
# it. A migration in neither fails `test_restore_data_steps.py`.
_CONNECTIONS_CAME_LATER = "Backups did not hold connections until after this version, so an older one has none to change."
_REBUILD_ONLY = "Only copies rows into a rebuilt table; a restore inserts them into the current one directly."
_NOT_BACKED_UP = "Changes only data that a backup does not hold."
RESTORE_NEEDS_NO_DATA_INIT = {
    18: _CONNECTIONS_CAME_LATER,
    20: "The restore translates an older account's link itself (`_reconcile_restored_account_links`).",
    27: _CONNECTIONS_CAME_LATER,
    28: "States the columns' defaults, which rows restored without them take.",
    30: _CONNECTIONS_CAME_LATER,
    38: _CONNECTIONS_CAME_LATER,
    56: _REBUILD_ONLY,
    57: "Costs an older backup its pending refinements and nothing else; the migration says why that is accepted.",
    58: _REBUILD_ONLY,
    59: "The restore re-dates each row as it is inserted (`_transaction_transform`, `_redate_held_duplicate`), "
        "because the column it reads no longer exists afterwards.",
    60: _REBUILD_ONLY,
    74: "Removes a retired setting that nothing reads.",
    104: "Moves epochs, which the restore's own writes move.",
    105: _NOT_BACKED_UP,
    110: _NOT_BACKED_UP,
    112: _NOT_BACKED_UP,
}


def run_post_restore_data_init(conn, backup_schema_version) -> None:
    """After a backup is restored into the current schema, run the data-init half of every migration newer
    than the backup, in ascending order — so derived fields the backup predates (rename provenance,
    account types + money-movement consolidation, last_effect_date + is_managed) get computed against the
    restored data. The schema DDL is skipped: the target is already at CURRENT_VERSION, so those ALTERs
    would be no-ops; only the data transforms are missing.

    A backup with no/unknown `schema_version` — including pre-rebrand backups, per the design decision to
    treat those as Luma v1 — runs *all* registered (post-rebrand) steps. A backup newer than us runs none
    (empty range). Each step is written to be safe to run once on data that predates it, which is exactly
    when it runs here."""
    effective = backup_schema_version if isinstance(backup_schema_version, int) and backup_schema_version >= 1 else 1
    for version in sorted(POST_RESTORE_DATA_INIT):
        if version > effective:
            POST_RESTORE_DATA_INIT[version](conn)


def run_migrations(conn):
    # Advance an existing database to `CURRENT_VERSION` by applying each registered migration newer than
    # its recorded version, in order, stamping the version as it goes. Fresh installs never reach here —
    # they are created at the current schema and stamped directly (see init_db). The chain was reset at
    # the Luma rebrand (baseline 1); post-rebrand migrations register from v2 upward.
    #
    # The caller holds one transaction around the whole run (see init_db), which is what undoes a failed
    # upgrade. So a migration never commits, and never calls `executescript`, which commits first.
    current = get_db_version(conn)
    if current >= CURRENT_VERSION:
        log_info(f"[db] database is at version {current}")
        return
    for version in sorted(MIGRATIONS):
        if version > current:
            log_info(f"[db] applying migration v{version}...", keep_in_file=True)
            MIGRATIONS[version](conn)
            set_db_version(conn, version)
    log_info(f"[db] database is now at version {CURRENT_VERSION}", keep_in_file=True)
