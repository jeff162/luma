# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Transaction attributes — filtering by what a row *is* rather than by what it is filed under.

The other facets ask which account, category, owner, payee or tag a transaction belongs to. These ask a
different kind of question: does it carry an attachment, is it part of a recurring series, is money owed
back on it, has it been looked over yet. The vocabulary is deliberately **the row's own marker strip**
(`components/TransactionRow.jsx`) plus the two states the ledger already had toggles for, so that
filtering and reading use one set of words: whatever the row shows you, you can ask for.

**One vocabulary, three consumers.** The keys below are simultaneously the attribute facet's values (the
FilterBar's Attributes tab, multi-select with "is not"), the Transactions toolbar's single-select quick
filter, and the `?only=<key>` deep link that a Tasks nudge points at. They are plain readable words
rather than the `__sentinel__` shape the category and tag facets use, because those exist to avoid
colliding with real ids in a namespace shared with uuids, and this namespace holds nothing else.

**Every predicate must be NULL-free**, so that `negate_membership`'s COALESCE guard is belt-and-braces
rather than load-bearing. `EXISTS` is never NULL, and the column tests here are all written as `IS NULL`
/ `IS NOT NULL` or against `NOT NULL DEFAULT 0` columns. A future attribute that cannot meet that has to
say so, because "is not X" must return every row that is not X — including rows where X is unknown.

Adding an attribute is one row in `ATTRIBUTES`. It reaches the filter, the API vocabulary endpoint, and
therefore both UI surfaces without any of them being edited.
"""

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Attribute:
    key: str
    # What the surfaces call it. Held here rather than in the frontend so that adding an attribute does
    # not mean editing a parallel label table that can drift out of step with the predicate.
    label: str
    # The one-line explanation the pickers show. Says what the filter *selects*, not what the underlying
    # feature is for — the help topics carry the latter.
    description: str
    # A predicate correlating on the outer `t`, true for rows carrying the attribute.
    sql: str
    # Whether the FilterBar offers it as its own row. `uncategorized` is the deliberate exception: the
    # Categories tab already owns that bucket, and offering it twice in one popover would leave the user
    # deciding which of two identical-looking controls to use. It stays in the vocabulary because the
    # toolbar quick filter and the `?only=` link both need it.
    in_filter_bar: bool = True
    # The predicate for the plain `txn` table, where a split is one row whose `category_id` is the prior
    # its parts replaced, when that differs from `sql`, which then reads an expanded row source (one row
    # per part; `services/txn_splits.py`). None where the two row sources need no different predicate.
    unexpanded_sql: Optional[str] = None

    def predicate(self, *, expanded: bool) -> str:
        """The predicate for a row source that is, or is not, expanded into split parts."""
        return self.sql if expanded or self.unexpanded_sql is None else self.unexpanded_sql


AFTER_CLOSE_KEY = "after-close"
EXCLUDED_FROM_TOTALS_KEY = "excluded-from-totals"
UNCATEGORIZED_KEY = "uncategorized"

ATTRIBUTES: tuple[Attribute, ...] = (
    Attribute(
        key="needs-review",
        label="Needs review",
        description="Recently imported or synced and not yet looked over.",
        sql="t.needs_review = 1",
    ),
    Attribute(
        key=UNCATEGORIZED_KEY,
        label="Uncategorized",
        description="No category assigned.",
        sql="t.category_id IS NULL",
        in_filter_bar=False,
        # A split row is categorized by its parts, so it is uncategorized when any part is. Keyed on
        # whether parts exist, not on `is_split`, as the expansion seam is. An OR of two indexed lookups
        # rather than a CASE, which would read the whole ledger for the count the Tasks poll makes.
        unexpanded_sql=(
            "((t.category_id IS NULL AND NOT EXISTS (SELECT 1 FROM txn_split s WHERE s.txn_id = t.id)) "
            "OR t.id IN (SELECT s.txn_id FROM txn_split s WHERE s.category_id IS NULL))"
        ),
    ),
    Attribute(
        key="attachment",
        label="Has attachment",
        description="One or more documents are attached — a receipt, an invoice, a statement.",
        sql="EXISTS (SELECT 1 FROM document d WHERE d.txn_id = t.id)",
    ),
    Attribute(
        key="recurring",
        label="Recurring",
        description="Part of a recurring series.",
        sql="t.recurring_series_id IS NOT NULL",
    ),
    Attribute(
        key="reimbursable",
        label="Reimbursable",
        description="Money is owed back against this transaction, or it repays something.",
        sql=(
            "EXISTS (SELECT 1 FROM txn_link_member m JOIN txn_link l ON l.id = m.link_id "
            "        WHERE m.txn_id = t.id AND l.kind = 'reimbursement')"
        ),
    ),
    Attribute(
        key="purchase",
        # "Multi-payment purchase" is the domain term (mechanism-index.md, data-model.md,
        # architecture.md), and the label has to be that precise rather than shorter. "Part of a
        # purchase" fails because nearly every debit is a purchase, so it names no distinction; and
        # anything built on "part" — "multi-part purchase" — collides with splits, whose allocations
        # *are* the parts, and which mechanism-index.md names as the one pair that actually gets
        # confused with this. What separates them is that this divides a purchase across **payments**
        # and a split divides one payment across categories, so "payment" is the word that must survive.
        label="Multi-payment purchase",
        description="One payment of a purchase paid for in several — a deposit and a balance, an instalment plan.",
        sql=(
            "EXISTS (SELECT 1 FROM txn_link_member m JOIN txn_link l ON l.id = m.link_id "
            "        WHERE m.txn_id = t.id AND l.kind = 'purchase')"
        ),
    ),
    Attribute(
        key="refund",
        # Both sides of the pairing, as `reimbursable` covers both sides of its own: the row marks each
        # with the same link glyph, and someone looking for refunds wants the payment beside the money
        # that came back on it. See services/refund_links.py.
        label="Refunded",
        description="A payment money came back on, or the refund that returned it.",
        sql=(
            "EXISTS (SELECT 1 FROM txn_link_member m JOIN txn_link l ON l.id = m.link_id "
            "        WHERE m.txn_id = t.id AND l.kind = 'refund')"
        ),
    ),
    Attribute(
        key="split",
        label="Split",
        description="Divided across more than one category.",
        sql="t.is_split = 1",
    ),
    Attribute(
        key="note",
        label="Has a note",
        description="Carries a note.",
        sql="TRIM(COALESCE(t.notes, '')) <> ''",
    ),
    Attribute(
        key="duplicate",
        label="Possible duplicate",
        description="Flagged as possibly the same transaction as another, and not yet resolved.",
        sql="t.suspect_duplicate_of IS NOT NULL",
    ),
    # Not on the row's marker strip: it is the list a rule alert's Task opens (`services/rule_alerts.py`), so
    # like `uncategorized` it is reached from that link and the quick filter rather than the FilterBar.
    Attribute(
        key="rule-alert",
        label="Caught by a rule alert",
        description="Matched a rule's alert as it arrived.",
        sql=(
            "EXISTS (SELECT 1 FROM rule_alert_hit h JOIN category_rule r ON r.id = h.rule_id "
            "        WHERE h.txn_id = t.id AND r.alert = 1 AND r.deleted_at IS NULL)"
        ),
        in_filter_bar=False,
    ),
    # Not on the marker strip either: the list the closed-account Task opens (`services/closed_accounts.py`).
    # A row is late against its own account's close or its group's, whichever came first.
    Attribute(
        key=AFTER_CLOSE_KEY,
        label="After its account closed",
        description="Dated after the day its account was closed.",
        sql=(
            "EXISTS (SELECT 1 FROM account a LEFT JOIN account p ON p.id = a.parent_account_id "
            "        WHERE a.id = t.account_id "
            "          AND (t.date > a.closed_on OR t.date > p.closed_on))"
        ),
        in_filter_bar=False,
    ),
    # The ⊘ marker a report row carries beside a total that leaves it out (the list feed's
    # `excluded_from_totals` is this predicate). The parent group's flag wins over the leaf's, as in every
    # summary (data-model.md → `exclude_from_totals`). An account report's footer counts these and opens
    # the list on them; the FilterBar leaves it to the quick filter, where it sits beside the other
    # states a row can be in. A whole split carries it when any part does, since a total leaves that
    # part out.
    Attribute(
        key=EXCLUDED_FROM_TOTALS_KEY,
        label="Excluded from totals",
        description="Filed under a category or group that totals and charts leave out, such as Transfers.",
        sql=(
            "EXISTS (SELECT 1 FROM category xc LEFT JOIN category xpc ON xpc.id = xc.parent_id "
            "        WHERE xc.id = t.category_id "
            "          AND COALESCE(xpc.exclude_from_totals, xc.exclude_from_totals, 0) = 1)"
        ),
        in_filter_bar=False,
        unexpanded_sql=(
            "CASE WHEN EXISTS (SELECT 1 FROM txn_split s WHERE s.txn_id = t.id) "
            "THEN EXISTS (SELECT 1 FROM txn_split s JOIN category xc ON xc.id = s.category_id "
            "             LEFT JOIN category xpc ON xpc.id = xc.parent_id "
            "             WHERE s.txn_id = t.id "
            "               AND COALESCE(xpc.exclude_from_totals, xc.exclude_from_totals, 0) = 1) "
            "ELSE EXISTS (SELECT 1 FROM category xc LEFT JOIN category xpc ON xpc.id = xc.parent_id "
            "             WHERE xc.id = t.category_id "
            "               AND COALESCE(xpc.exclude_from_totals, xc.exclude_from_totals, 0) = 1) END"
        ),
    ),
    Attribute(
        key="pending",
        label="Pending",
        description="Not yet settled — the amount or date may still change.",
        sql="t.is_pending = 1",
    ),
    # Where the row came from. The first two entries here not drawn from the row's marker strip, which
    # the vocabulary note above makes the rule — allowed because the words are still ones the interface
    # uses about a row rather than new jargon: the detail panel's Origin block and the merchant hover
    # card already say which file or connection a row arrived on. What they add is asking *across* rows,
    # which those surfaces cannot do: "everything that came from a file, before 2015" is the shape of a
    # cleanup, and until now the only way to express it was one import card at a time.
    #
    # `external_transaction_id` is the discriminator rather than the batch's `source_kind` because it is
    # the provider's own id — definitionally present on a synced row (it is what makes a sync idempotent)
    # and never written by the file importers. That keeps both predicates on `txn` with no join, and
    # NULL-free as the note above requires. A synced row also carries an `import_batch_id` (its
    # per-period sync card), which is why the file test excludes the provider id rather than merely
    # asking for a batch.
    Attribute(
        key="from-connection",
        label="From a connection",
        description="Arrived through a data connection's sync rather than a file.",
        sql="t.external_transaction_id IS NOT NULL",
    ),
    Attribute(
        key="from-file",
        label="Imported from a file",
        description="Arrived in an imported file — a statement, an export, a marketplace order file.",
        sql="t.external_transaction_id IS NULL AND t.import_batch_id IS NOT NULL",
    ),
)

ATTRIBUTES_BY_KEY = {attribute.key: attribute for attribute in ATTRIBUTES}
ATTRIBUTE_KEYS = frozenset(ATTRIBUTES_BY_KEY)


def attribute_membership(keys: list[str], *, expanded: bool) -> Optional[tuple[str, list]]:
    """Membership for a set of attribute keys, OR'd together (the within-facet rule every facet follows).

    Unknown keys are ignored rather than raising. A key is a value inside a filter parameter, not a
    parameter name, so a stale one arriving from an old link should narrow to what it can still express
    instead of failing the whole request — the same way a deleted tag id in `tag_ids` simply matches
    nothing. A *parameter* the endpoint does not know still 400s, which is where the strictness belongs.
    """
    predicates = [ATTRIBUTES_BY_KEY[key].predicate(expanded=expanded) for key in keys if key in ATTRIBUTES_BY_KEY]
    if not predicates:
        return None
    return f"({' OR '.join(predicates)})", []


def attribute_require_all_sql(keys: list[str], *, expanded: bool) -> Optional[tuple[str, list]]:
    """An AND constraint over attribute keys — "carries all of these" — independent of the OR facet.

    The facet ORs its values, which is right for a multi-select picker where two ticks mean "either".
    But the ledger's toolbar filter is a *separate control*: someone who has already excluded an account
    in the FilterBar and then picks "Needs review" here is narrowing again, and folding that key into the
    facet's OR list would make a second filter **widen** the result — the one behaviour a filter must
    never have. So it applies as its own AND, exactly as `require_all_tag_ids` does for tags.
    """
    predicates = [ATTRIBUTES_BY_KEY[key].predicate(expanded=expanded) for key in keys if key in ATTRIBUTES_BY_KEY]
    if not predicates:
        return None
    return " AND ".join(f"({predicate})" for predicate in predicates), []


def attribute_vocabulary() -> list[dict]:
    """The attribute list as the UI consumes it — labels and all, so no surface keeps its own copy."""
    return [
        {
            "key": attribute.key,
            "label": attribute.label,
            "description": attribute.description,
            "in_filter_bar": attribute.in_filter_bar,
        }
        for attribute in ATTRIBUTES
    ]


__all__ = [
    "AFTER_CLOSE_KEY",
    "EXCLUDED_FROM_TOTALS_KEY",
    "UNCATEGORIZED_KEY",
    "ATTRIBUTES",
    "ATTRIBUTES_BY_KEY",
    "ATTRIBUTE_KEYS",
    "Attribute",
    "attribute_membership",
    "attribute_require_all_sql",
    "attribute_vocabulary",
]
