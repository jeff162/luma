# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Shared categorization contract for sync, imports, previews, and retroactive rule apply.

The important invariant is that every caller sees the same winner for the same
transaction text, owner, account, and amount window.
"""

import json
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from typing import NamedTuple, Optional

from backend.services.account_groups import effective_account_id_sql, joined_group_owner_sql
from backend.services.transaction_tags import (
    load_rule_tag_sync_rows,
    sync_rule_tags_for_transaction,
    would_sync_rule_tags_change,
)

# The category sources a feature owns — set by that feature, put back by it, and never taken by an
# automatic pass: `enrichment` (a leg or charge moved into an excluded category by a link that can restore
# it), `split` (the allocations are the categorization) and `refund` (a refund following the payment it
# returns — services/refund_links.py). See docs/data-model.md → How an existing transaction's category
# can change.
FEATURE_OWNED_CATEGORY_SOURCES = ("enrichment", "split", "refund")


def rule_scope_account_sql(alias: str = "") -> str:
    """The `account_id` projection every SELECT that loads a rule **for matching** must use.

    `category_rule.account_id` is a *scope*: "apply this rule to rows on that account". The rows it is
    compared against always resolve to their group root, so the rule's own id has to as well — merging
    the scoped account into another otherwise turns the rule off silently, since nothing resolves to a
    merged child any more. Projected under the plain name `account_id` so `rule_matches_row` and the
    inline matchers keep reading one key and cannot end up comparing the raw column by accident.

    Not for a SELECT that *displays* or *edits* a rule: those want the account the user actually picked
    (`docs/data-model.md` → Accounts, and `services/account_groups.py` for the general invariant).
    """
    column = f"{alias}.account_id" if alias else "account_id"
    return f"{effective_account_id_sql(column)} AS account_id"


def extract_source_match_text(evidence) -> str:
    """The descriptive free text an import captured for a row, concatenated and lowercased into one
    haystack for `match_source_text` rules: the normalized description slot plus the source-specific
    `extra_text_fields` (e.g. an "Original Statement" column). The account label is deliberately
    excluded — it identifies the account, not the statement text — matching what the merchant origin
    surfaces show as `text`-scope. See docs/data-model.md → *The matcher*.
    """
    if not isinstance(evidence, dict):
        return ""
    parts = []
    description = evidence.get("description")
    if isinstance(description, dict) and description.get("value"):
        parts.append(str(description["value"]))
    for field in (evidence.get("extra_text_fields") or []):
        if isinstance(field, dict) and field.get("value"):
            parts.append(str(field["value"]))
    return " ".join(parts).lower()


def source_match_text_from_json(evidence_json) -> str:
    """`extract_source_match_text` over a stored `import_evidence_json` string; '' when absent/invalid."""
    if not evidence_json:
        return ""
    try:
        return extract_source_match_text(json.loads(evidence_json))
    except (ValueError, TypeError):
        return ""


def _amount_matches(amount: float, amount_min, amount_max) -> bool:
    if amount_min is not None and amount < amount_min:
        return False
    if amount_max is not None and amount > amount_max:
        return False
    return True


def _amount_side_matches(amount: float, debit_credit: str | None) -> bool:
    direction = str(debit_credit or "both").strip().lower()
    if direction == "debit":
        return amount > 0
    if direction == "credit":
        return amount < 0
    return True


def _dict_get(mapping, key):
    """Read `key` from a dict or `sqlite3.Row`, returning None when the key/column is absent (a plain dict
    raises KeyError, a Row raises IndexError). Lets the matcher tolerate a caller whose SELECT predates a
    newly-added scope column instead of crashing."""
    try:
        return mapping[key]
    except (KeyError, IndexError):
        return None


def _amount_rule_matches(amount: float, amount_min, amount_max, debit_credit: str | None) -> bool:
    if not _amount_side_matches(amount, debit_credit):
        return False
    return _amount_matches(abs(amount), amount_min, amount_max)


# Merchant matching (see category_rule.match_expr). A matcher is a set of **alternatives**, at least one of
# which must appear, then **filters**, every one of which must also appear — `(alt1 or alt2) and f1 and f2`
# — all of them `contains` tests against the row's name text (or, for match_source_text rules, its source
# text). Either list may be empty, never both. Every alternative shares the same filters on purpose: "alt1
# must also contain X but alt2 need not" is two different conditions and belongs in two rules.
# MAX_MATCH_CLAUSES caps each list.
MAX_MATCH_CLAUSES = 3


class MerchantMatcher(NamedTuple):
    """A rule's merchant matcher in canonical form: both lists trimmed, lowercased, de-duplicated and
    sorted. `alternatives` is empty or holds two or more texts, because one alternative is just a filter."""
    alternatives: tuple[str, ...]
    filters: tuple[str, ...]


def normalize_match_clauses(clauses) -> list[str]:
    """Canonicalize one list of raw matcher texts: trim, lowercase, drop blanks, de-duplicate, and sort.
    Both lists are order-independent, so the sorted list is the canonical form used for both storage and
    matcher identity.

    More than MAX_MATCH_CLAUSES texts is a ValueError rather than a truncation: dropping a filter would
    store a rule broader than the one written, and dropping an alternative a narrower one."""
    seen: set[str] = set()
    out: list[str] = []
    for clause in (clauses or []):
        text = str(clause).strip().lower()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    if len(out) > MAX_MATCH_CLAUSES:
        raise ValueError(f"A rule takes at most {MAX_MATCH_CLAUSES} texts in each list.")
    out.sort()
    return out


def build_match_expr(clauses, alternatives=None) -> tuple[Optional[str], str]:
    """From raw filter texts (`clauses`) and raw alternatives, produce
    ``(match_expr_json_or_None, derived_keyword)``:

    - no text at all        -> ``(None, "")`` — caller falls back to its own keyword field
    - one filter            -> ``(None, "<text>")`` — an ordinary single-substring rule (no expr stored)
    - 2..N filters          -> ``('{"op":"and","clauses":[…]}', "<filters joined by space>")``
    - 2..N alternatives     -> ``('{"op":"any_and","any":[…],"all":[…]}', "<alternatives, then filters>")``

    A single alternative folds into the filters, so the two spellings of one matcher store one form and
    matcher identity cannot fork a duplicate.

    The alternatives shape deliberately carries no `clauses` key. A build that predates alternatives reads
    only `clauses`; finding none, it falls back to the plain `keyword`, which here is every text joined and
    so matches essentially nothing. The rule goes quiet on an older build instead of firing on the filters
    alone, which would be far broader than the rule was written to be.

    The derived keyword holds every text so it stays the LIKE-search target. Precedence does not read its
    length for an alternatives rule (`rule_specificity_order_sql`)."""
    alts = normalize_match_clauses(alternatives)
    filters = normalize_match_clauses(clauses)
    if len(alts) == 1:
        filters = sorted(set(filters) | set(alts))
        alts = []
    if alts:
        expr = {
            "op": "any_and",
            "any": [{"type": "contains", "text": text} for text in alts],
            "all": [{"type": "contains", "text": text} for text in filters],
        }
        return json.dumps(expr, separators=(",", ":")), " ".join(alts + filters)
    if len(filters) <= 1:
        return None, (filters[0] if filters else "")
    expr = {"op": "and", "clauses": [{"type": "contains", "text": text} for text in filters]}
    return json.dumps(expr, separators=(",", ":")), " ".join(filters)


def _expr_texts(data: dict, key: str) -> list[str]:
    raw = data.get(key)
    if not isinstance(raw, list):
        return []
    return [
        str(clause.get("text", "")).strip().lower()
        for clause in raw
        if isinstance(clause, dict) and str(clause.get("text", "")).strip()
    ]


# A pass tests every rule against every row, so a rule's matcher is parsed once rather than per row. Keyed
# on the stored values themselves, so an edited rule is simply a new key.
@lru_cache(maxsize=4096)
def merchant_matcher(keyword, match_expr) -> MerchantMatcher:
    """A rule's stored `(keyword, match_expr)` as a `MerchantMatcher`. A plain keyword rule — no expr, or
    one that is blank, unparseable or empty — is a single filter."""
    data = None
    if match_expr:
        try:
            data = json.loads(match_expr)
        except (ValueError, TypeError):
            data = None
    if isinstance(data, dict):
        alternatives = _expr_texts(data, "any")
        filters = _expr_texts(data, "all") if alternatives else _expr_texts(data, "clauses")
        if alternatives or filters:
            return MerchantMatcher(tuple(alternatives), tuple(filters))
    keyword_text = str(keyword or "").lower()
    return MerchantMatcher((), (keyword_text,))


def merchant_matcher_matches(rule, text: str, source_text_lc: str, match_source_text) -> bool:
    """Does the rule's merchant matcher fire on ``text`` (already lowercased, the joined name fields)?
    At least one alternative, when the rule has any, and every filter must be satisfied. A text is
    satisfied when it is a substring of ``text`` — or, when the rule matches source text, of
    ``source_text_lc``. This is the one predicate every match site shares.

    Plain loops rather than a helper closure and generators, because this runs once per rule per row —
    millions of times in a checkup scan — and those cost twice as much here."""
    alternatives, filters = merchant_matcher(rule["keyword"], _dict_get(rule, "match_expr"))
    source = source_text_lc if match_source_text else ""
    if alternatives:
        for needle in alternatives:
            if (text and needle in text) or (source and needle in source):
                break
        else:
            return False
    for needle in filters:
        if not ((text and needle in text) or (source and needle in source)):
            return False
    return True


def normalize_clean_name(value: Optional[str]) -> str:
    """A rule's rename reduced to what it actually *means*, so two spellings of one rename compare equal.
    Shared because two callers answer the same question and must not drift: the create/edit path deciding
    whether a proposed rename conflicts with an existing rule's (`routers/rules`), and the checkup deciding
    whether two rules' effects agree (`services/rule_overlaps`)."""
    return " ".join((value or "").strip().split()).lower()


def name_match_text(merchant_name, raw_name) -> str:
    """The lowercased name text a merchant matcher is tested against. Every match site builds it here, so
    "which names a rule reads" has one definition.

    It is the names as they arrived, never `display_name`. That field holds what a rule's rename or the
    user last wrote, so matching it would let one rule match another rule's output: a row's matchable
    text would change after a rule ran, a second categorization pass would not see what the first saw,
    and a rename meant for one rule could hand the row to an unrelated rule with a longer keyword. A
    payee arriving under several descriptors is one rule with alternatives (`build_match_expr`)."""
    return " ".join(filter(None, [merchant_name, raw_name])).lower()


def row_match_texts(row, *, want_source_text: bool) -> tuple[str, str]:
    """The two lowercased haystacks a merchant matcher is tested against: the joined name fields, and the
    import source text (empty unless asked for, since pulling it parses JSON).

    Split out so a pass testing *many* rules against one row derives these once instead of once per rule —
    the whole cost of the rule-overlap co-match scan, which is rules x rows."""
    text = name_match_text(row["merchant_name"], row["raw_name"])
    source_text_lc = ""
    if want_source_text:
        try:
            source_text_lc = source_match_text_from_json(row["import_evidence_json"])
        except (KeyError, IndexError):
            source_text_lc = ""
    return text, source_text_lc


def rule_matches_row_prepared(rule, row, text: str, source_text_lc: str) -> bool:
    """`rule_matches_row` with the row's haystacks already derived (see `row_match_texts`). This is where
    the predicate actually lives; the one-shot form below is a wrapper, so there is still exactly one
    definition of "which rows a rule owns"."""
    if rule["owner_id"] is not None and rule["owner_id"] != row["owner_id"]:
        return False
    if rule["account_id"] is not None and rule["account_id"] != row["effective_account_id"]:
        return False
    # account_type is read defensively on both sides: a rule dict from a SELECT that predates this column,
    # or a row SELECT that omits the effective type, resolves to None rather than raising. A rule with a
    # type scope simply won't match a row that couldn't supply its type (a safe miss, not a crash).
    rule_account_type = _dict_get(rule, "account_type")
    if rule_account_type is not None and rule_account_type != _dict_get(row, "effective_account_type"):
        return False
    if not merchant_matcher_matches(rule, text, source_text_lc, rule["match_source_text"]):
        return False
    return _amount_rule_matches(row["amount"], rule["amount_min"], rule["amount_max"], rule["debit_credit"])


def rule_matches_row(rule, row) -> bool:
    """Does `rule` match transaction `row`? The one shared predicate behind rule apply
    (rules._apply_rule_to_existing) and rule-backed recurring-series membership
    (recurring_detection.reconcile_series), so "which rows a rule owns" has a single definition.

    Both args are dict-like. `rule` provides keyword/owner_id/account_id/account_type/amount_min/amount_max/
    debit_credit/match_source_text; `row` provides merchant_name/raw_name/amount/owner_id/
    effective_account_id/effective_account_type and (for match_source_text rules) import_evidence_json. A
    row whose SELECT omits import_evidence_json simply can't match on source text, which is safe.
    """
    text, source_text_lc = row_match_texts(row, want_source_text=bool(rule["match_source_text"]))
    return rule_matches_row_prepared(rule, row, text, source_text_lc)


def _resolve_effective_account(
    conn: sqlite3.Connection,
    account_id: str | None,
    effective_account_id: str | None = None,
    effective_account_type: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve `(effective_account_id, effective_account_type)` for the account-scope rule clauses in one
    query when a caller didn't already have them. The effective account is the linked-group root
    (`COALESCE(parent, self)`) and its *type* is that root's type — so a merged child inherits the parent's
    type for matching, mirroring how `effective_account_id` already resolves. Batch callers pass both in
    (from their SELECT) so no per-row query runs; single-row/import callers let this resolve them."""
    if effective_account_id and effective_account_type is not None:
        return effective_account_id, effective_account_type
    if not account_id:
        return effective_account_id, effective_account_type
    row = conn.execute(
        """SELECT COALESCE(a.parent_account_id, a.id) AS eff_id,
                  COALESCE(p.type, a.type)            AS eff_type
           FROM   account a LEFT JOIN account p ON p.id = a.parent_account_id
           WHERE  a.id = ?""",
        (account_id,),
    ).fetchone()
    if not row:
        return effective_account_id or account_id, effective_account_type
    return effective_account_id or row["eff_id"], (
        effective_account_type if effective_account_type is not None else row["eff_type"]
    )


# Larger than any amount bound a real rule will carry, standing in for an open end so that an unbounded
# range compares as the widest possible one — "+infinity, expressible in SQL".
_AMOUNT_SPAN_OPEN_END = 1000000000000.0

# `category_rule.priority_level`, the user's own precedence term. Stored as an integer, higher winning, so
# another level is a new value here rather than a schema change; the API accepts only these.
RULE_PRIORITY_NORMAL = 0
RULE_PRIORITY_LOW = -1
RULE_PRIORITY_LEVELS = (RULE_PRIORITY_LOW, RULE_PRIORITY_NORMAL)


def _matcher_length_sql(p: str) -> str:
    """The matcher-text term of `rule_specificity_order_sql`, read from the stored matcher rather than kept
    in a column of its own, so no write path can leave it stale. The CASE arms run in order, which keeps a
    malformed expr from reaching the JSON functions."""
    return f"""(CASE
                 WHEN json_valid(COALESCE({p}match_expr, '')) = 0 THEN LENGTH({p}keyword)
                 WHEN json_type({p}match_expr, '$.any') IS NULL THEN LENGTH({p}keyword)
                 ELSE (SELECT MIN(LENGTH(json_extract(value, '$.text'))) FROM json_each({p}match_expr, '$.any'))
                    + (SELECT COALESCE(SUM(LENGTH(json_extract(value, '$.text')) + 1), 0)
                       FROM json_each({p}match_expr, '$.all'))
               END)"""


def rule_specificity_order_sql(prefix: str = "cr.", *, most_specific_first: bool = True) -> str:
    """The rule precedence contract, as ORDER BY terms — defined once because everything that ranks rules has
    to agree with the engine, or the app tells the user one thing and does another: a preview of what a rule
    would do, the rules list, a rule-backed series' claim on a row, the rule checkup.

    **The user's priority comes first** (`priority_level`, higher wins). Every term after it is inferred
    from the rules, and inference has a blind spot: two matchers that do not nest, such as a generic
    "electronic payment" and a payee's "northgate" in one merchant name, are settled on text length, which
    says nothing about either rule. Priority is the user's answer there. It outranks everything, so a
    low-priority rule loses to every normal one, including one it is nested inside; the rule checkup
    reports that case (`rule_overlaps`).

    Then most specific first: owner scope, then account scope, then account *type* scope, then the longer
    matcher text — a longer substring matches a strict subset of the rows a shorter one does. For an AND
    matcher that text is the stored `keyword` (every filter, space-joined), since more and longer filters
    narrow the rule. Alternatives invert that: adding one makes the rule match *more* rows while
    lengthening the joined text. A rule is as broad as its broadest alternative, so its text length is
    the shortest alternative plus every filter, counted with the same separators the joined keyword
    carries. That makes an alternatives rule rank exactly as the AND rule of its shortest alternative
    would.

    **Then the narrower amount range**, which is the same idea on the amount axis: `>= 3000` matches a
    strict subset of `>= 300`, so it must win. The measure is the range's *span*, not how many bounds a
    rule sets, because both of those rules set one bound. Span never contradicts containment: whenever
    one range contains another, the contained one has the smaller span. An open upper end takes a sentinel rather than
    being treated as unbounded, so `[3000, inf)` still scores narrower than `[300, inf)`; an open lower
    end takes 0, which is exact rather than approximate, since bounds are compared against |amount|.

    Ranges that merely *overlap* — `[300, 4000]` against `[3000, inf)` — have no principled winner, and
    span picks one only by arithmetic accident. Ordering cannot answer it, so the Rules page's overlap
    check reports such a pair (`services/rule_overlaps.py`).

    Then a rule limited to debits or to credits before one that takes both, since it matches fewer rows.

    The final term is the rule id, so a genuine tie resolves the same way every time rather than by
    query plan — without it the same ledger can categorize differently after a VACUUM.
    """
    d, a = ("DESC", "ASC") if most_specific_first else ("ASC", "DESC")
    p = prefix
    return f"""
               {p}priority_level {d},
               CASE WHEN {p}owner_id     IS NOT NULL THEN 1 ELSE 0 END {d},
               CASE WHEN {p}account_id   IS NOT NULL THEN 1 ELSE 0 END {d},
               CASE WHEN {p}account_type IS NOT NULL THEN 1 ELSE 0 END {d},
               {_matcher_length_sql(p)} {d},
               (COALESCE({p}amount_max, {_AMOUNT_SPAN_OPEN_END}) - COALESCE({p}amount_min, 0)) {a},
               CASE WHEN COALESCE({p}debit_credit, 'both') <> 'both' THEN 1 ELSE 0 END {d},
               {p}id {a}"""


def load_categorization_rules(conn: sqlite3.Connection) -> list:
    """Load the ordered rule set ONCE so a per-transaction matcher can reuse it across a whole pass.

    The ORDER BY *is* the precedence contract (`rule_specificity_order_sql`), so any
    caller that preloads rules must use exactly this query. Hoisting this out of the per-row loop is the
    whole performance fix: re-querying it per row is cheap in isolation but, multiplied by thousands of
    rows and several concurrent requests, collapses SQLite/GIL/IO super-linearly (≈60s for 4 concurrent
    whole-ledger passes vs ≈1s when the rules are loaded once).
    """
    return conn.execute(
        f"""SELECT cr.id, cr.category_id, cr.keyword, cr.match_expr, cr.amount_min, cr.amount_max,
                  cr.debit_credit, cr.owner_id, {rule_scope_account_sql("cr")}, cr.account_type,
                  cr.clean_name, cr.match_source_text, cr.alert
           FROM   category_rule cr
           LEFT   JOIN category c ON c.id = cr.category_id
           -- Deactivating a category prunes its rules, but stay defensive: a rule must never
           -- categorize into an inactive category. Tag-only rules (category_id NULL) still apply.
           -- A trashed rule (deleted_at set) is excluded so it stops categorizing while recoverable.
           WHERE  (cr.category_id IS NULL OR c.is_active = 1) AND cr.deleted_at IS NULL
           ORDER  BY {rule_specificity_order_sql()}"""
    ).fetchall()


def load_rule_tags_by_id(conn: sqlite3.Connection) -> dict:
    """Map rule_id -> [tag_id], preloaded once so batch callers don't re-query rule_tag per matched row."""
    mapping: dict = {}
    for row in conn.execute("SELECT rule_id, tag_id FROM rule_tag").fetchall():
        mapping.setdefault(row["rule_id"], []).append(row["tag_id"])
    return mapping


def _rule_admits(rule, text: str, source_text_lc: str, owner_id, effective_account_id, effective_account_type) -> bool:
    """Whether `rule`'s scope and merchant matcher admit a row: everything `categorize_transaction` tests
    but the amount."""
    if rule["owner_id"] is not None and rule["owner_id"] != owner_id:
        return False
    if rule["account_id"] is not None and rule["account_id"] != effective_account_id:
        return False
    if rule["account_type"] is not None and rule["account_type"] != effective_account_type:
        return False
    return merchant_matcher_matches(rule, text, source_text_lc, rule["match_source_text"])


class PreparedRules:
    """The ordered rule set for one pass over many rows, remembering which rules admit each row it has seen.

    Testing every rule against every row is the whole cost of a pass over many rows: a recategorize, an
    import or a sync (a few hundred rules over tens of thousands of rows is millions of matcher calls). Rows repeat: whether a rule admits a row depends only on the
    row's name text, owner and effective account, and on its source text for a rule that reads it, and a
    real ledger has far fewer such combinations than rows. So the answer is kept per combination, split so
    that the few source-text rules, whose key is nearly unique per row, do not stop the name-only rules
    from sharing theirs. The amount is tested per row, since it is too varied to key on. The verdicts are
    exactly the unprepared loop's (`_rule_admits` is the one test both use), and the result keeps
    precedence order.

    Made per pass and dropped with it: the memo grows with the distinct rows seen, and it holds no answer
    across a change to the rules."""

    def __init__(self, rules: list):
        self.rules = rules
        self._name_rules = [(i, rule) for i, rule in enumerate(rules) if not rule["match_source_text"]]
        self._source_rules = [(i, rule) for i, rule in enumerate(rules) if rule["match_source_text"]]
        self._by_names: dict[tuple, list] = {}
        self._by_source: dict[tuple, list] = {}

    def candidates(self, text: str, source_text_lc: str, owner_id, effective_account_id, effective_account_type) -> list:
        """The rules, in precedence order, whose scope and merchant matcher admit the row."""
        key = (text, owner_id, effective_account_id, effective_account_type)
        named = self._by_names.get(key)
        if named is None:
            named = self._by_names[key] = [
                (i, rule) for i, rule in self._name_rules
                if _rule_admits(rule, text, "", owner_id, effective_account_id, effective_account_type)
            ]
        sourced = None
        if self._source_rules:
            source_key = (*key, source_text_lc)
            sourced = self._by_source.get(source_key)
            if sourced is None:
                sourced = self._by_source[source_key] = [
                    (i, rule) for i, rule in self._source_rules
                    if _rule_admits(rule, text, source_text_lc, owner_id, effective_account_id, effective_account_type)
                ]
        if sourced:
            return [rule for _, rule in sorted(named + sourced, key=lambda entry: entry[0])]
        return [rule for _, rule in named]


def categorize_transaction(
    merchant_name: str | None,
    raw_name: str | None,
    amount: float,
    conn: sqlite3.Connection,
    owner_id: str | None = None,
    account_id: str | None = None,
    effective_account_id: str | None = None,
    effective_account_type: str | None = None,
    rules: list | PreparedRules | None = None,
    rule_tags_by_id: dict | None = None,
    source_text: str | None = None,
) -> dict | None:
    text = name_match_text(merchant_name, raw_name)
    # `source_text` is the captured import free text (description + extra fields), consulted only for a
    # rule with `match_source_text` set — so a row whose visible merchant says nothing can still match
    # on its "Original Statement"-style detail. Callers pass it from the import row / stored evidence;
    # the Plaid sync path has none and passes None. See extract_source_match_text.
    source_text_lc = (source_text or "").lower()
    if not text and not source_text_lc:
        return None
    resolved_effective_account_id, resolved_effective_account_type = _resolve_effective_account(
        conn, account_id, effective_account_id, effective_account_type
    )

    # Callers that categorize many rows in a loop (recategorize, its preview count, import, sync) pass
    # `rules` / `rule_tags_by_id` in so they are loaded once, as `PreparedRules`; a lone single-row caller
    # can omit them and we load on demand. Either way the matching/ordering below is identical — see
    # load_categorization_rules.
    if rules is None:
        rules = load_categorization_rules(conn)
    if isinstance(rules, PreparedRules):
        candidates = rules.candidates(
            text, source_text_lc, owner_id, resolved_effective_account_id, resolved_effective_account_type,
        )
    else:
        candidates = [
            rule for rule in rules
            if _rule_admits(rule, text, source_text_lc, owner_id,
                            resolved_effective_account_id, resolved_effective_account_type)
        ]

    matched_rules = []
    matched_rule_ids = []
    winning_category_id = None
    winning_clean_name = None

    for rule in candidates:
        if not _amount_rule_matches(amount, rule["amount_min"], rule["amount_max"], rule["debit_credit"]):
            continue
        matched_rules.append(rule)
        matched_rule_ids.append(rule["id"])
        if winning_category_id is None and rule["category_id"] is not None:
            winning_category_id = rule["category_id"]
        if winning_clean_name is None and rule["clean_name"]:
            winning_clean_name = rule["clean_name"]

    if not matched_rule_ids:
        return None

    if rule_tags_by_id is not None:
        tag_ids = []
        seen = set()
        for rule_id in matched_rule_ids:
            for tag_id in rule_tags_by_id.get(rule_id, ()):
                if tag_id not in seen:
                    seen.add(tag_id)
                    tag_ids.append(tag_id)
    else:
        placeholders = ",".join("?" for _ in matched_rule_ids)
        tag_rows = conn.execute(
            f"SELECT DISTINCT tag_id FROM rule_tag WHERE rule_id IN ({placeholders})",
            matched_rule_ids,
        ).fetchall()
        tag_ids = [row["tag_id"] for row in tag_rows]
    # `category_id` and `clean_name` are what the rules say, before any hand edit on the row is weighed:
    # attribution (`effect_rule_ids`) and conflict recording read them as such. What a pass may write is
    # `decide_rule_effects`'s answer.
    return {
        "category_id": winning_category_id,
        "clean_name": winning_clean_name,
        "tag_ids": tag_ids,
        "matched_rule_ids": matched_rule_ids,
        "matched_rules": matched_rules,
    }


# --- Rules and hand edits ----------------------------------------------------------------------------
#
# Which of the rules' effects a pass may write onto a row that someone has edited by hand is one decision,
# made in `decide_rule_effects` and nowhere else. Every apply path builds the row's protection with
# `hand_edit_protection` and writes only what the decision returns. The decision in force: a rule never
# overwrites a field set by hand, and everything else it does still applies. Tags are outside it: every
# matching rule's tags apply, and a tag removed from a row by hand stays removed. The alternatives weighed,
# and why this one was taken, are in docs/data-model.md → *Rules and hand edits*; adopting one replaces the
# body of `decide_rule_effects`, whose inputs (the ranked matches and the protection) carry what each needs.


@dataclass(frozen=True)
class HandEditProtection:
    """What on a row a rule may not write. `tag_blocks` is whether a tag removed by hand stays removed."""
    category: bool
    name: bool
    tag_blocks: bool = True


NOTHING_PROTECTED = HandEditProtection(category=False, name=False)


def hand_edit_protection(category_source, category_overridden, display_name_source, *,
                         held: bool = False, full_force: bool = False) -> HandEditProtection:
    """The protection a row's provenance gives it. A category is protected when it was set by hand — a
    `manual` source, or the lock as `category_lock_for` reads it (a legacy manual row carries the bit with
    no source recorded, and a legacy `import` row's bit is void) — when a feature owns it
    (`FEATURE_OWNED_CATEGORY_SOURCES`), or when a link needs the row where it is (`held`, which the caller
    resolves: `services/link_held_rows.py` and `reimbursements.ClaimedRows`). A name is protected when it was typed by hand.

    `full_force` is the explicit "let this rule own its matches" apply: it overrides what was set by hand —
    category, name and a hand-removed tag — but never a category a feature owns or a link holds."""
    feature_owned = held or (category_source or "") in FEATURE_OWNED_CATEGORY_SOURCES
    if full_force:
        return HandEditProtection(category=feature_owned, name=False, tag_blocks=False)
    return HandEditProtection(
        category=(feature_owned or category_source == "manual"
                  or bool(category_lock_for(category_source, category_overridden))),
        name=display_name_source == "manual",
    )


@dataclass(frozen=True)
class RuleEffects:
    """The category and clean name a pass may write; None for either means leave that field alone."""
    category_id: Optional[str]
    clean_name: Optional[str]


def decide_rule_effects(result, protection: HandEditProtection) -> RuleEffects:
    """The rules' scalar effects a pass may write onto a row, given what on it was set by hand.

    `result` is what `categorize_transaction` returned (None when nothing matched); its `matched_rules`
    are the matching rules in precedence order. The policy here is per field: the winning rule for each
    field is chosen exactly as with no hand edits, and a protected field is then left alone. A row's hand
    edit therefore never hands a field to a lower-precedence rule."""
    if not isinstance(result, dict):
        return RuleEffects(None, None)
    return RuleEffects(
        category_id=None if protection.category else result.get("category_id"),
        clean_name=None if protection.name else (result.get("clean_name") or None),
    )


def rule_scalar_effects(effects: RuleEffects, *, fallback_name: str) -> dict:
    """The name fields a matched rule sets, in one place: ``display_name`` = the rule's clean name if the
    decision lets it write one, else ``fallback_name`` (the row's existing or raw name). Every rule-apply
    site consumes this identically — CSV import, sync, ``recategorize_all`` and its preview count — so the
    derivation can't drift between them, and a future scalar action is added *here* rather than at each
    site.

    ``renamed_by_rule`` reports whether the name came from a rule's clean_name (vs. the fallback) so a
    caller can stamp ``display_name_source`` consistently — ``'rule'`` when the rule authored the name,
    otherwise leave the existing provenance untouched (the fallback is not a rename)."""
    return {"display_name": effects.clean_name or fallback_name, "renamed_by_rule": bool(effects.clean_name)}


def effect_rule_ids(result, rules_by_id, rule_tags_by_id=None) -> set:
    """Rule ids that supply a *live effect* for a categorize `result` on a row — the signal `last_effect_date`
    tracks. That's the winning category rule (the first matched rule whose category equals the winning one),
    the winning rename rule (first matched rule whose clean_name equals the winning one), and every matched
    rule that contributes a tag. The other two actions are credited where they happen: an alert in
    `rule_alerts.record_arrivals`, a charge in the rule's series in `recurring_detection`.
    `rules_by_id` maps id → rule row/dict; `result` is what categorize_transaction returns (or None). Used by
    apply sites to stamp which rules just did something, and by the backfill."""
    if not isinstance(result, dict):
        return set()
    matched = result.get("matched_rule_ids") or []
    ids: set = set()
    cat = result.get("category_id")
    if cat:
        for rid in matched:
            rule = rules_by_id.get(rid)
            if rule is not None and rule["category_id"] == cat:
                ids.add(rid)
                break
    clean = result.get("clean_name")
    if clean:
        target = str(clean).strip().lower()
        for rid in matched:
            rule = rules_by_id.get(rid)
            if rule is not None and (rule["clean_name"] or "").strip().lower() == target:
                ids.add(rid)
                break
    if rule_tags_by_id:
        for rid in matched:
            if rule_tags_by_id.get(rid):
                ids.add(rid)
    return ids


def bump_rule_effect_dates(conn, dates_by_rule) -> None:
    """Advance each rule's `last_effect_date` to the given transaction date if newer (monotonic max). Called
    at apply sites with a `{rule_id: newest_txn_date_it_affected}` map accumulated over a pass."""
    for rule_id, date in (dates_by_rule or {}).items():
        if not date:
            continue
        conn.execute(
            "UPDATE category_rule SET last_effect_date = ? WHERE id = ? AND (last_effect_date IS NULL OR last_effect_date < ?)",
            (date, rule_id, date),
        )


class RulePass:
    """The rules one pass applies, loaded once, and the credit the pass owes them.

    Every path that runs the rule set over rows goes through one, so each matches a row the same way and
    each credits the rules it applied (`docs/data-model.md` → *Rule use, trash and cleanup*): the pass calls
    `credit` for each row it writes and `save_credit` before its transaction commits. `rules` narrows the
    pass to a subset (the alerting rules); by default it is every live rule. A rule applied on its own
    (`routers/rules.py` `_apply_rule_to_existing`) does not use one: it is credited for every live row it
    matches, one another rule wins included, because the user asked it to take them."""

    def __init__(self, conn: sqlite3.Connection, rules: Optional[list] = None):
        rules = load_categorization_rules(conn) if rules is None else rules
        self.prepared = PreparedRules(rules)
        self.by_id = {rule["id"]: rule for rule in rules}
        self.tags_by_rule = load_rule_tags_by_id(conn)
        # Only pay the per-row evidence parse when at least one rule opts into source-text matching.
        self.needs_source_text = any(rule["match_source_text"] for rule in rules)
        self._effect_dates: dict = {}

    def categorize(self, conn: sqlite3.Connection, merchant_name, raw_name, amount, *, owner_id, account_id,
                   source_text=None, effective_account_id=None, effective_account_type=None):
        """`categorize_transaction` against this pass's rules, for a row given field by field."""
        return categorize_transaction(
            merchant_name, raw_name, amount, conn, owner_id=owner_id, account_id=account_id,
            effective_account_id=effective_account_id, effective_account_type=effective_account_type,
            rules=self.prepared, rule_tags_by_id=self.tags_by_rule, source_text=source_text,
        )

    def source_text(self, evidence_json):
        """The source text a stored row's evidence offers the rules, or None when no rule reads it."""
        return source_match_text_from_json(evidence_json) if self.needs_source_text else None

    def categorize_row(self, conn: sqlite3.Connection, row):
        """`categorize` for a stored row, read from its columns: `merchant_name`, `raw_name`, `amount`,
        `owner_id`, `account_id`, `effective_account_id`, `effective_account_type` and
        `import_evidence_json`."""
        return self.categorize(
            conn, row["merchant_name"], row["raw_name"], row["amount"],
            owner_id=row["owner_id"], account_id=row["account_id"],
            effective_account_id=row["effective_account_id"],
            effective_account_type=row["effective_account_type"],
            source_text=self.source_text(row["import_evidence_json"]),
        )

    def credit(self, result, txn_date: Optional[str]) -> None:
        """Note the rules that supply a live effect on a row dated `txn_date` (`effect_rule_ids`). A
        trashed row is not a live effect, so its caller passes None."""
        if not txn_date:
            return
        for rule_id in effect_rule_ids(result, self.by_id, self.tags_by_rule):
            if txn_date > self._effect_dates.get(rule_id, ""):
                self._effect_dates[rule_id] = txn_date

    def save_credit(self, conn: sqlite3.Connection) -> None:
        """Write the credit noted so far, inside the caller's transaction. A pass that commits more than
        once calls it before each commit; the dates only move forward, so saving twice is harmless."""
        bump_rule_effect_dates(conn, self._effect_dates)
        self._effect_dates = {}

    def discard_credit(self) -> None:
        """Forget the credit noted since the last save, for a caller that rolled back the rows it was for."""
        self._effect_dates = {}


def category_lock_for(category_source, category_overridden) -> int:
    """The `category_overridden` value to write when a *stashed* categorization is put back — an Amazon or
    wallet link's prior, a reimbursement's captured state, an Undo snapshot, a held duplicate's payload.

    Those snapshots outlive the rule that produced them: every one taken before trusted-import rows stopped
    being locked records `import` with the bit set, and writing it back verbatim would re-lock the row
    against the rules, silently and for good. An `import` row is never locked, so the bit is derived for
    it; every other source keeps the bit it was stashed with, which is what preserves a legacy manual row
    that carries the lock with no source recorded."""
    if category_source == "import":
        return 0
    return 1 if category_overridden else 0


# Rows per statement when reading the rows a categorization pass covers. A whole-ledger pass reads them a
# page at a time rather than as one list (`scale-and-limits.md` → *Three independent bounds*), and a scoped
# pass splits its id list, since one statement can bind only so many values.
_CANDIDATE_PAGE = 500


def _recategorize_candidates(conn: sqlite3.Connection, txn_ids: Optional[list[str]]):
    """The rows a categorization pass reaches, yielded a page at a time: every row when `txn_ids` is None,
    else those of `txn_ids`. A row with a hand-set or feature-owned category is reached too — its rename and
    tags still apply — and `decide_rule_effects` keeps its category. Keyset-paged on the id, which no pass
    rewrites, so the caller may update rows between pages."""
    base = f"""SELECT t.id, t.date, t.merchant_name, t.display_name, t.raw_name, t.amount,
                      {joined_group_owner_sql()} AS owner_id, t.account_id,
                      COALESCE(a.parent_account_id, t.account_id) AS effective_account_id,
                      COALESCE(p.type, a.type) AS effective_account_type,
                      t.category_id, t.category_source, t.category_overridden, t.display_name_source,
                      t.import_evidence_json, t.imported_category, t.trashed_at
               FROM   txn t
               JOIN   account a ON a.id = t.account_id
               LEFT   JOIN account p ON p.id = a.parent_account_id"""
    if txn_ids is not None:
        ids = list(dict.fromkeys(txn_ids))
        for start in range(0, len(ids), _CANDIDATE_PAGE):
            chunk = ids[start:start + _CANDIDATE_PAGE]
            yield from conn.execute(f"{base} WHERE t.id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
        return
    after = ""
    while True:
        page = conn.execute(f"{base} WHERE t.id > ? ORDER BY t.id LIMIT ?", (after, _CANDIDATE_PAGE)).fetchall()
        yield from page
        if len(page) < _CANDIDATE_PAGE:
            return
        after = page[-1]["id"]


class _RowPlan(NamedTuple):
    """What a recategorize pass would write to one row. `changed` covers the category, its source and the
    name; the tags are reported by the sync itself (or its dry run)."""
    result: object                      # categorize_transaction's result, for effect dates and conflicts
    category_id: Optional[str]
    category_source: Optional[str]
    display_name: str
    name_source: Optional[str]          # display_name_source to write; None leaves it as it is
    changed: bool
    tag_target: set | list
    falls_back_to_label: bool           # reconcile cleared it and it still carries a file label


class _RecategorizePass:
    """The rules and tag state a recategorize pass loads once, and the one per-row decision both the run
    (`recategorize_all`) and its count (`preview_recategorize_count`) make, so the count is what a run
    changes."""

    def __init__(self, conn: sqlite3.Connection, retain_unmatched: bool):
        self.conn = conn
        self.retain_unmatched = retain_unmatched
        self.rules = RulePass(conn)
        self.tag_rows_by_txn = load_rule_tag_sync_rows(conn)
        from backend.services.reimbursements import ClaimedRows  # lazy: it imports this module
        self.claimed = ClaimedRows(conn)

    def plan(self, txn) -> _RowPlan:
        result = self.rules.categorize_row(self.conn, txn)
        # Unlike a single-rule apply, a row a link keeps out of the totals is not `held` here. It can owe its
        # excluded category to a rule (a PayPal money-movement `Type` rule), and has to leave that category when
        # the rule is removed. One the link itself moved is protected by its `enrichment` source.
        matched_category = result.get("category_id") if isinstance(result, dict) else None
        protection = hand_edit_protection(
            txn["category_source"], txn["category_overridden"], txn["display_name_source"],
            held=self.claimed.holds(txn["id"], matched_category))
        effects = decide_rule_effects(result, protection)
        matched_tag_ids = result.get("tag_ids", []) if isinstance(result, dict) else []
        name_effects = rule_scalar_effects(effects, fallback_name=txn["merchant_name"] or txn["raw_name"])
        current_name = txn["display_name"] or txn["merchant_name"] or txn["raw_name"]
        display_name, name_source = current_name, None
        if name_effects["renamed_by_rule"]:
            display_name, name_source = name_effects["display_name"], "rule"
        elif not self.retain_unmatched and txn["display_name_source"] == "rule":
            # A reconcile takes a rename no rule makes any more back to the name the row arrived with.
            display_name, name_source = name_effects["display_name"], "import"

        # Category: a rule match sets/changes it to 'rule'; a protected category is never touched; on no
        # match we retain (leave it) or, in a reconcile pass, clear it (a `cleared` row keeps its marker so
        # a rename/tag-only match doesn't silently drop it — see settle_rejected_suggestion_rows). A
        # reconcile never clears an `import` row: it is already the fallback a cleared row is about to be
        # offered.
        falls_back_to_label = False
        if effects.category_id is not None:
            category_id, category_source = effects.category_id, "rule"
        elif protection.category or self.retain_unmatched or txn["category_source"] == "import":
            category_id, category_source = txn["category_id"], txn["category_source"]
        else:
            category_id = None
            category_source = "cleared" if txn["category_source"] == "cleared" else None
            falls_back_to_label = category_source is None and bool(str(txn["imported_category"] or "").strip())
        changed = (category_id != txn["category_id"] or category_source != txn["category_source"]
                   or display_name != current_name or name_source == "import")

        # Tags follow the category: reconcile syncs to exactly the matched set (dropping rule-tags whose
        # rule no longer matches); retain is additive — it unions the matched tags with the row's existing
        # rule-applied tags, so a rule-tag survives its rule the same way the category does.
        if self.retain_unmatched:
            existing = {tid for tid, row in self.tag_rows_by_txn.get(txn["id"], {}).items() if row["rule_present"]}
            tag_target = existing | {str(t) for t in matched_tag_ids if t}
        else:
            tag_target = matched_tag_ids
        return _RowPlan(result, category_id, category_source, display_name, name_source, changed,
                        tag_target, falls_back_to_label)


def recategorize_all(conn: sqlite3.Connection, *, txn_ids: Optional[list[str]] = None,
                     retain_unmatched: bool = True) -> int:
    """Re-run the rules over the ledger (or `txn_ids`), writing only what `decide_rule_effects` allows: a
    hand-set category or name is kept, and so is a category a feature owns — an excluded Amazon funding
    charge or a suppressed wallet leg, which a rule reclaiming would un-exclude and count twice; a split,
    whose allocations are the categorization; a refund, which follows its payment; a row whose money a
    reimbursement claims, unless the rule's category is a Reimbursable one too. Such a row still takes
    the rules' tags, and a rule's rename unless the name was typed by hand.

    Trusted-import rows are included because a file's categories rank *below* the rules: at import a rule
    beats the file's label, so a rule created after the import must beat it too, or the outcome would
    depend on whether the rule or the file arrived first. A matched `import` row becomes `rule` — and so
    leaves the rule-suggestion learning set, exactly as a row a rule claimed at import never entered it.

    **`retain_unmatched` decides what happens to a rule-categorized row that now matches nothing** — the
    behavior a user hits after deleting a rule, narrowing its scope, or renaming a transaction:

      * **`True` (default — retain):** the pass is *monotonic*. It only ever sets or changes a category or
        rule-tag, never removes one. A row a rule previously categorized keeps that category (and its
        rule-applied tags) even though no rule claims it now; the row stays `category_overridden = 0`, so a
        future rule can still reclaim it. This is why the routine "Run categorization" can never strip a
        category a rule once set — deleting an obsolete rule does not silently un-categorize its history.
      * **`False` (reconcile):** a no-match rule row falls back to what import would have given it with no
        rule in the way — its **file category**, when its batch is trusted for categories and the label
        still names an active category — and otherwise to uncategorized (a `cleared` row keeps its marker);
        its rule-tags are removed either way, and so is a rename no rule makes any more, back to the name
        the row arrived with. A no-match `import` row keeps its category: nothing claimed it, so it already
        holds exactly that fallback. Reserved for a **scoped** pass (`txn_ids` set) invoked deliberately: the opt-in "re-evaluate this rule's transactions" on a rule
        edit/delete, and the money-movement "remove a type" path. Scoping it to one rule's rows is what
        keeps this from mass-reverting the orphaned-rule rows retain has accumulated across the ledger.

    `txn_ids` restricts the pass to a specific row set (for the scoped reconcile); `None` is the whole
    ledger. A row already at its correct category matches identically either way — retain vs. reconcile
    only differ on the no-match case."""
    if txn_ids is not None and not txn_ids:
        return 0
    rule_pass = _RecategorizePass(conn, retain_unmatched)
    updated = 0
    label_fallback_ids: list[str] = []  # reconcile-cleared rows that still carry a file label
    results: list = []  # (txn id, result) for the rule conflicts this pass met (`rule_conflicts`)
    for txn in _recategorize_candidates(conn, txn_ids):
        plan = rule_pass.plan(txn)
        results.append((txn["id"], plan.result))
        if plan.falls_back_to_label:
            label_fallback_ids.append(txn["id"])
        if plan.changed:
            set_parts = ["category_id = ?", "display_name = ?", "category_source = ?"]
            values = [plan.category_id, plan.display_name, plan.category_source]
            if plan.name_source:
                set_parts.append("display_name_source = ?")
                values.append(plan.name_source)
            conn.execute(
                f"UPDATE txn SET {', '.join(set_parts)} WHERE id = ?",
                (*values, txn["id"]),
            )
        tags_changed = sync_rule_tags_for_transaction(conn, txn["id"], plan.tag_target)
        if plan.changed or tags_changed:
            updated += 1

        # Credited whether or not this pass changed the row. A trashed row is not: crediting it would make
        # a rule whose only recent matches are in the trash read as recently used, which is the judgement
        # the cleanup window and the stale-rule signal rest on.
        rule_pass.rules.credit(plan.result, txn["date"] if txn["trashed_at"] is None else None)

    if label_fallback_ids:
        # Deferred import: the label adoption is the import pipeline's own (it mints the Unassigned leaf a
        # label names, honours the batch's owner/account scope and a deleted label's suppression), and
        # that module imports this one. Reusing it is what keeps "what import would have done" one rule.
        from backend.routers.import_export.core import adopt_file_categories

        adopt_file_categories(conn, label_fallback_ids)
    rule_pass.rules.save_credit(conn)
    # Deferred: `rule_conflicts` reads the rules through this module.
    from backend.services import rule_conflicts

    rule_conflicts.record(conn, results)
    return updated


def preview_recategorize_count(conn: sqlite3.Connection) -> int:
    """The count on the rule-suggestions page's apply button: how many rows a default (retain) run of
    `recategorize_all` would change, decided by the same per-row plan.

    Not cached, although it runs the rules over the whole ledger: the page asks again after each accepted
    suggestion, which changes the rules, so a stored count would rarely be reused. The page does not wait
    for it."""
    rule_pass = _RecategorizePass(conn, retain_unmatched=True)
    pending = 0
    for txn in _recategorize_candidates(conn, None):
        plan = rule_pass.plan(txn)
        if plan.changed or would_sync_rule_tags_change(
                conn, txn["id"], plan.tag_target, existing_rows=rule_pass.tag_rows_by_txn.get(txn["id"], {})):
            pending += 1
    return pending


# Built-in starter rule catalog: (keyword, leaf category name, amount_min, amount_max).
# Single source of truth for the opt-in starter rule set — surfaced for selection (the starter-rules
# catalog endpoint) and seeded on demand (generate-starter, demo). Rules target leaf categories by
# NAME, so the matching starter leaves must already exist (_seed_default_categories(include_leaves=True)).
DEFAULT_RULE_SEEDS: list[tuple[str, str, float | None, float | None]] = [
        ("whole foods",  "Groceries",        None, None),
        ("trader joe",   "Groceries",        None, None),
        ("kroger",       "Groceries",        None, None),
        ("safeway",      "Groceries",        None, None),
        ("aldi",         "Groceries",        None, None),
        ("costco",       "Groceries",        None, None),
        ("doordash",     "Dining Out",       None, None),
        ("uber eats",    "Dining Out",       None, None),
        ("grubhub",      "Dining Out",       None, None),
        ("mcdonald",     "Dining Out",       None, None),
        ("starbucks",    "Coffee & Drinks",  None, None),
        ("chipotle",     "Dining Out",       None, None),
        ("restaurant",   "Dining Out",       None, None),
        ("cafe",         "Coffee & Drinks",  None, None),
        ("uber",         "Rideshare",        None, None),
        ("lyft",         "Rideshare",        None, None),
        ("shell",        "Gas",              None, None),
        ("chevron",      "Gas",              None, None),
        ("exxon",        "Gas",              None, None),
        ("bp",           "Gas",              None, None),
        ("parking",      "Parking & Tolls",  None, None),
        ("netflix",      "Streaming Services", None, None),
        ("spotify",      "Streaming Services", None, None),
        ("hulu",         "Streaming Services", None, None),
        ("apple.com",    "Streaming Services", None, None),
        ("amazon prime", "Streaming Services", None, None),
        ("youtube",      "Streaming Services", None, None),
        ("electric",     "Electricity",      None, None),
        ("water bill",   "Water",            None, None),
        ("comcast",      "Internet",         None, None),
        ("verizon",      "Phone",            None, None),
        ("at&t",         "Phone",            None, None),
        ("cvs",          "Pharmacy",         None, None),
        ("walgreen",     "Pharmacy",         None, None),
        ("amazon",       "Online Shopping",  None, None),
        ("target",       "Household Supplies", None, None),
        ("walmart",      "Household Supplies", None, None),
        ("best buy",     "Electronics",      None, None),
        ("airbnb",       "Hotel",            None, None),
        ("hotel",        "Hotel",            None, None),
        ("delta",        "Air Travel",       None, None),
        ("united",       "Air Travel",       None, None),
        ("payroll",      "Salary",           None, None),
        ("direct dep",   "Salary",           None, None),
]


def seed_default_rules(conn: sqlite3.Connection, *, keywords: list[str] | None = None) -> int:
    """Seed built-in starter rules (opt-in). `keywords` optionally restricts seeding to a subset by
    keyword (the user's checkbox selection); None seeds the whole catalog. Returns the number of rules
    actually created.

    Each goes through `create_rule_core`, so a starter rule is created only where no live rule holds its
    matcher. A rule the user already has there is left as it is, whatever it files to, which also makes
    this safe to re-run. A trashed rule does not hold its matcher."""
    # Lazy import, as in `money_movement.create_money_movement_rules`: `rules` is a router that imports
    # this module.
    from backend.routers.rules import RuleCreate, create_rule_core

    def cat_id(name: str) -> str | None:
        # Rules target leaf categories; restrict to leaves so a group sharing a leaf's name isn't picked.
        row = conn.execute(
            "SELECT id FROM category WHERE name = ? AND parent_id IS NOT NULL AND is_active = 1", (name,)
        ).fetchone()
        return row["id"] if row else None

    wanted = None if keywords is None else {str(k).strip().lower() for k in keywords}
    created = 0
    for keyword, cat_name, amt_min, amt_max in DEFAULT_RULE_SEEDS:
        if wanted is not None and keyword.lower() not in wanted:
            continue
        cid = cat_id(cat_name)
        if not cid:
            continue
        result = create_rule_core(
            conn, RuleCreate(keyword=keyword, category_id=cid, amount_min=amt_min, amount_max=amt_max),
        )
        if result["status"] == "created":
            created += 1
    return created
