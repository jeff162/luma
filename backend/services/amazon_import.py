# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Parse an AZAD Amazon order-history export into structured orders.

The AZAD extension (``philipmulcahy/azad``) exports two related CSVs that join on ``order id``:

  * **orders** — one row per order, carrying the charge/link half: ``total``, ``tax``, ``shipping``,
    ``refund`` and the compound ``payments`` string (``"Fablecard ending in 4455: 2024-12-22:
    $9.55; "``).
  * **items** — one row per item, carrying the categorization half: per-item price, Amazon
    ``category``, ``ASIN``.

AZAD changes its column names between releases, and people run more than one release at once, so every
column this module reads is declared once, in :data:`ORDERS_COLUMNS` and :data:`ITEMS_COLUMNS`, with each
header it has been seen under and whether an import can go ahead without it (see the comment above them).

This module is the **source-pluggable parsing layer** for the Amazon feature (see
``docs/architecture.md`` → "Amazon order import contract"). It splits cleanly into:

  * a thin ``bytes/text → rows`` front-end (:func:`read_export`, which works out from the header which
    export a file is and which of its columns are missing), and
  * a reusable ``rows → structured orders`` core (:func:`parse_order_rows`, :func:`parse_item_rows`,
    :func:`merge`).

Keeping the front-end thin is deliberate: a future clipboard-paste path or a combined single-file AZAD
export is just another front-end feeding the same core, with no change to the downstream engine. This
layer only produces *facts* — the disposition (which leg is the cash charge, allocation, what counts)
belongs to the enrich-via-link engine that consumes these.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from typing import Optional

from backend.services.amount_text import DECIMAL_POINT, parse_amount_text

# Known non-cash payment instruments: value is redeemed at spend time but no cash leaves an account,
# and the export never carries the dollar figure for them (see doc — same class as the points question).
_NON_CASH_MARKERS = ("rewards point", "gift card")

# Two spellings of a card's last digits: "Visa ending in 1234" and the newer masked "Visa••••1234".
_LAST4_RE = re.compile(r"(?:ending in\s*|[•*]{2,}\s*)(\d{3,4})")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_AMOUNT_RE = re.compile(r"\$\s*([\d,]+\.\d{2}|[\d,]+)")


@dataclass
class PaymentLeg:
    """One payment method applied to an order, parsed from the compound ``payments`` string.

    ``amount`` is ``None`` when the export gives no dollar figure — either a bare card mention (the
    split isn't disclosed, as on points orders) or a non-cash instrument. ``is_non_cash`` marks a
    known non-cash instrument (Rewards Points / gift-card balance)."""

    method: Optional[str]
    last4: Optional[str]
    date: Optional[str]
    amount: Optional[float]
    is_non_cash: bool = False


@dataclass
class AmazonItem:
    description: str
    price: Optional[float] = None   # list price — reference detail only (kept in evidence), never a ledger amount
    category: Optional[str] = None  # Amazon taxonomy — parsed but deliberately unused (user categorizes their own way)
    asin: Optional[str] = None
    quantity: int = 1
    item_url: Optional[str] = None
    order_date: Optional[str] = None    # the items file's `order date` — promoted to an orphan order in merge
    source_file: Optional[str] = None   # which uploaded items file this row came from (import-detail provenance)
    source_file_hash: Optional[str] = None  # content hash of that file — the per-file batching key (see AmazonOrder)


@dataclass
class AmazonOrder:
    order_id: str
    order_date: Optional[str] = None
    total: Optional[float] = None
    tax: Optional[float] = None
    shipping: Optional[float] = None
    refund: Optional[float] = None
    order_url: Optional[str] = None
    # The orders file's concatenated `items` text (e.g. "Air Widget; Widget Picks; "). Used as the
    # description of the single coarse row when an order is activated before its per-item detail arrives.
    items_summary: Optional[str] = None
    payment_legs: list[PaymentLeg] = field(default_factory=list)
    items: list[AmazonItem] = field(default_factory=list)
    # Provenance: which export(s) contributed. `has_order_detail` (from the orders file) is what
    # *activates* an order — the charge match + link; `has_item_detail` (from the items file) is what
    # *refines* it into per-item rows. An order missing one side is an orphan (see doc). `source_file`
    # names the uploaded file this order's *order detail* came from (an orphan-item entry carries its
    # items file's name) — for the import-detail report's "which file did this come from?".
    has_order_detail: bool = False
    has_item_detail: bool = False
    source_file: Optional[str] = None
    # Content hash of the file this order's *order detail* came from (an orphan-item entry carries its items
    # file's hash). This — not the filename — is the key the importer batches by: one card per source file,
    # so distinct order-history periods land on their own cards instead of being bundled by drop. The hash
    # rather than the name so two genuinely different files that share a name still split into two cards
    # (identical content is already deduped away before batching).
    source_file_hash: Optional[str] = None


# --------------------------------------------------------------------------------------------------
# Value parsing
# --------------------------------------------------------------------------------------------------

# AZAD writes a digital order's item price twice over (`$2.99$2.99`); the amount is one copy of it.
_REPEATED_AMOUNT_RE = re.compile(r"(\$[^$]+)\1+")


def parse_money(value) -> Optional[float]:
    """Parse ``"$8.99"`` / ``"9.55"`` / ``"1,234.00"`` → float. Blank, ``None``, or an unparseable
    value (e.g. a spreadsheet ``=SUBTOTAL(...)`` formula) → ``None``. The export is read point-decimal,
    like the ``$`` its payment strings are matched by, so a comma-decimal value is unparseable rather than
    misread. One amount written several times over reads as that amount; different amounts run together
    stay unparseable, since there is no telling which is meant."""
    if value is None:
        return None
    text = str(value).strip()
    repeated = _REPEATED_AMOUNT_RE.fullmatch(text)
    try:
        return parse_amount_text(repeated.group(1) if repeated else text, DECIMAL_POINT)
    except ValueError:
        return None


def parse_quantity(value) -> int:
    try:
        n = int(str(value).strip())
        return n if n > 0 else 1
    except (ValueError, TypeError):
        return 1


def parse_payments(payments: Optional[str]) -> list[PaymentLeg]:
    """Split the compound ``payments`` string into legs. Each leg may carry a card ``last4``, a
    ``date``, and an ``amount``; any of these may be absent. Segments are ``;``-separated."""
    legs: list[PaymentLeg] = []
    for segment in (payments or "").split(";"):
        seg = segment.strip()
        if not seg:
            continue
        last4_m = _LAST4_RE.search(seg)
        date_m = _DATE_RE.search(seg)
        amount_m = _AMOUNT_RE.search(seg)
        last4 = last4_m.group(1) if last4_m else None
        date = date_m.group(0) if date_m else None
        amount = parse_money(amount_m.group(1)) if amount_m else None
        # The method label is what remains once the structured parts (card last-4, date, amount) are
        # stripped out and the separators cleaned up.
        method = seg
        method = _LAST4_RE.sub("", method)
        method = _DATE_RE.sub("", method)
        method = _AMOUNT_RE.sub("", method)
        method = method.replace(":", " ").strip()
        method = re.sub(r"\s+", " ", method).strip() or None
        is_non_cash = bool(method and any(m in method.lower() for m in _NON_CASH_MARKERS))
        legs.append(PaymentLeg(method=method, last4=last4, date=date, amount=amount, is_non_cash=is_non_cash))
    return legs


# --------------------------------------------------------------------------------------------------
# Row → structure core
# --------------------------------------------------------------------------------------------------

def _clean_key(key: str) -> str:
    # Strip a UTF-8 BOM (the AZAD files carry one on the first header) and surrounding whitespace.
    return (key or "").lstrip("\ufeff").strip()


def _normalize_row(row: dict) -> dict:
    # Keys are lower-cased so a column is found whatever case a release spells its header in.
    return {_clean_key(k).lower(): (v if v is None else str(v)) for k, v in row.items()}


@dataclass(frozen=True)
class ExportColumn:
    """One column the parser reads. ``names`` are the headers it has appeared under, lower-case, in the
    order a row's value is taken: the first one present *and non-blank in that row* wins, so a release
    that fills one of two columns per row still reads as one value. ``required`` columns are ones an
    import cannot be correct without. ``lost`` says what an import goes without when an optional column
    is missing, for the note shown with it; ``None`` marks one nothing reads yet, which is not worth a
    note."""

    names: tuple[str, ...]
    required: bool = False
    lost: Optional[str] = None


# Every column the two exports are read through. A renamed column is a new entry in its `names`; a new
# release's layout gets a fixture in `test_amazon_import.py`, so a supported layout cannot quietly stop
# reading. **Required** means the ledger would be wrong without it — the order id joins the two files, an
# order's date, total, payments and refund decide which charge it matches and what it nets to, and an item
# with no description has nothing to show. Anything else is optional: a file missing it imports with a
# note, rather than being refused over detail nothing in the ledger depends on.
ORDER_ID = ExportColumn(("order id",), required=True)
ORDER_URL = ExportColumn(("order url",), lost="order links")

ORDER_DATE = ExportColumn(("date",), required=True)
ORDER_TOTAL = ExportColumn(("total",), required=True)
ORDER_PAYMENTS = ExportColumn(("payments",), required=True)
ORDER_REFUND = ExportColumn(("refund",), required=True)
ORDER_TAX = ExportColumn(("tax",))
ORDER_SHIPPING = ExportColumn(("shipping",))
ORDER_ITEMS = ExportColumn(("items",), lost="order item lists")

ITEM_DESCRIPTION = ExportColumn(("description",), required=True)
# An item's price is its unit price. Older releases carry one `price` column; newer ones split it into
# `unit price` and `total price`, but an order page shows only one figure per item, so for a quantity
# above one AZAD fills just the column that figure is (the unit price, except on some grocery pages, which
# show the line total) and leaves the other blank. The old `price` held whichever figure the page showed,
# with nothing saying which, so it is read as a unit price, as it always was. `ITEM_PRICE` is the column as
# a header has it, for recognizing the export and noting its absence; a row is read through the two below.
ITEM_UNIT_PRICE = ExportColumn(("unit price", "price"))
ITEM_TOTAL_PRICE = ExportColumn(("total price",))
ITEM_PRICE = ExportColumn(ITEM_UNIT_PRICE.names + ITEM_TOTAL_PRICE.names, lost="item prices")
ITEM_QUANTITY = ExportColumn(("quantity",), lost="item quantities")
ITEM_ASIN = ExportColumn(("asin",), lost="item ASINs")
ITEM_ORDER_DATE = ExportColumn(("order date",), lost="dates for items whose orders are not imported yet")
ITEM_CATEGORY = ExportColumn(("category",))
ITEM_URL = ExportColumn(("item url",))

ORDERS_COLUMNS = (ORDER_ID, ORDER_URL, ORDER_DATE, ORDER_TOTAL, ORDER_PAYMENTS, ORDER_REFUND, ORDER_TAX,
                  ORDER_SHIPPING, ORDER_ITEMS)
ITEMS_COLUMNS = (ORDER_ID, ORDER_URL, ITEM_DESCRIPTION, ITEM_PRICE, ITEM_QUANTITY, ITEM_ASIN, ITEM_ORDER_DATE,
                 ITEM_CATEGORY, ITEM_URL)


def _cell(row: dict, column: ExportColumn) -> str:
    """The row's value for ``column``, stripped: the first of its names present and non-blank, else ``""``."""
    for name in column.names:
        value = (row.get(name) or "").strip()
        if value:
            return value
    return ""


def is_footer_row(row: dict) -> bool:
    """AZAD appends a spreadsheet footer whose numeric cells are ``=SUBTOTAL(...)`` formulas and whose
    order id is blank. Skip any row with no order id or a formula in a cell."""
    order_id = _cell(row, ORDER_ID)
    if not order_id or order_id.startswith("="):
        return True
    return any(isinstance(v, str) and v.strip().startswith("=") for v in row.values())


def parse_order_rows(rows: list[dict]) -> list[AmazonOrder]:
    """Parse the *orders* export (one row per order). Items are left empty here — they arrive from the
    items export via :func:`merge`."""
    orders: list[AmazonOrder] = []
    for raw in rows:
        row = _normalize_row(raw)
        if is_footer_row(row):
            continue
        orders.append(
            AmazonOrder(
                order_id=_cell(row, ORDER_ID),
                order_date=_cell(row, ORDER_DATE) or None,
                total=parse_money(_cell(row, ORDER_TOTAL)),
                tax=parse_money(_cell(row, ORDER_TAX)),
                shipping=parse_money(_cell(row, ORDER_SHIPPING)),
                refund=parse_money(_cell(row, ORDER_REFUND)),
                order_url=_cell(row, ORDER_URL) or None,
                items_summary=_cell(row, ORDER_ITEMS) or None,
                payment_legs=parse_payments(_cell(row, ORDER_PAYMENTS)),
                has_order_detail=True,
            )
        )
    return orders


def _item_price(row: dict, quantity: int) -> Optional[float]:
    """The row's unit price: as given, or worked out from a line total. Dividing usually leaves fractions
    of a cent, which are kept, so the price times the quantity is still the total."""
    unit = parse_money(_cell(row, ITEM_UNIT_PRICE))
    if unit is not None:
        return unit
    total = parse_money(_cell(row, ITEM_TOTAL_PRICE))
    return None if total is None else total / quantity


def parse_item_rows(rows: list[dict]) -> dict[str, list[AmazonItem]]:
    """Parse the *items* export (one row per item) into a mapping of ``order id → [AmazonItem]``."""
    by_order: dict[str, list[AmazonItem]] = {}
    for raw in rows:
        row = _normalize_row(raw)
        if is_footer_row(row):
            continue
        quantity = parse_quantity(_cell(row, ITEM_QUANTITY))
        by_order.setdefault(_cell(row, ORDER_ID), []).append(
            AmazonItem(
                description=_cell(row, ITEM_DESCRIPTION),
                price=_item_price(row, quantity),
                category=_cell(row, ITEM_CATEGORY) or None,
                asin=_cell(row, ITEM_ASIN) or None,
                quantity=quantity,
                item_url=_cell(row, ITEM_URL) or None,
                order_date=_cell(row, ITEM_ORDER_DATE) or None,
            )
        )
    return by_order


@dataclass
class OrderDisposition:
    """How an order's cash resolves — the input to the order engine (see doc). ``kind`` is ``'cash'`` (a
    real charge to match + exclude) or ``'non_cash'`` (points-/gift-funded — recorded excluded, not
    counted). ``charge_amount`` is the gross charge to find in the ledger; ``net_cash`` (gross minus any
    refund) is the order transaction's amount."""

    kind: str
    net_cash: float
    charge_amount: Optional[float]
    match_last4: Optional[str]
    match_date: Optional[str]
    # The paying instrument's network label (the leg's method, e.g. "Visa") — with
    # `match_last4` it identifies the instrument for the funding-source → account map (see doc).
    match_network: Optional[str] = None
    # A card the payments string *names* but gives no dollar amount for (non-cash orders only —
    # "Visa ending in 5093; Rewards Points;", the 2024+ points-order shape). The export
    # hides the card/points split, so classification lands non-cash; the importer probes the ledger
    # for a unique full-total charge on this card and upgrades the order to cash when one exists
    # (see the router's bare-card probe).
    bare_card_last4: Optional[str] = None
    bare_card_network: Optional[str] = None


def classify_order(order: AmazonOrder) -> OrderDisposition:
    """Apply the settled decision table to one order. An order is *cash* if its payment legs carry a
    positive dollar total (a card charge, or a bare off-card amount); it is *non-cash* if every leg
    is a non-cash instrument or a bare card mention with no amount (points / gift-card balance — the
    export never discloses their dollar figure), or if its cash legs sum to $0.00 (a free/promo order —
    no cash moved, so there is no charge to find). A non-cash disposition still carries any bare card
    mention (``bare_card_*``) so the importer's ledger probe can settle the undisclosed split. A refund
    reduces the net cash.

    A blank payments string is not evidence of points: the exporter leaves it blank when it could not read
    the payment (old orders, a changed order page). An order with a positive ``total`` and no payment legs
    is cash for that total, which is already net of any gift-card balance, with no instrument to search
    by; a blank total stays non-cash, since there is no figure to record."""
    if not order.payment_legs and order.total and order.total > 0:
        return OrderDisposition(
            kind="cash",
            net_cash=round(max(0.0, order.total - (order.refund or 0.0)), 2),
            charge_amount=round(order.total, 2),
            match_last4=None,
            match_date=order.order_date,
        )
    cash_legs =[leg for leg in order.payment_legs if leg.amount is not None and not leg.is_non_cash]
    # Round the summed legs to cents: summing floats manufactures sub-cent drift (0.1 + 0.2 =
    # 0.30000000000000004) that would otherwise fail the cent-level match against the cleanly-parsed
    # ledger charge. This — not the source data, which is 2-decimal — is why the amount is rounded.
    charge_amount = round(sum(leg.amount for leg in cash_legs), 2)
    if not cash_legs or charge_amount <= 0:
        bare = next((leg for leg in order.payment_legs
                     if leg.amount is None and not leg.is_non_cash and (leg.last4 or leg.method)), None)
        return OrderDisposition(kind="non_cash", net_cash=0.0, charge_amount=None,
                                match_last4=None, match_date=None,
                                bare_card_last4=bare.last4 if bare else None,
                                bare_card_network=bare.method if bare else None)
    refund = order.refund or 0.0
    net_cash = round(max(0.0, charge_amount - refund), 2)
    primary = next((leg for leg in cash_legs if leg.last4), cash_legs[0])
    return OrderDisposition(
        kind="cash",
        net_cash=net_cash,
        charge_amount=charge_amount,
        match_last4=primary.last4,
        match_date=primary.date or order.order_date,
        match_network=primary.method,
    )


def merge(
    orders: list[AmazonOrder],
    items_by_order: dict[str, list[AmazonItem]],
) -> list[AmazonOrder]:
    """Join parsed orders with parsed items on ``order id``. Orders present only in the items export
    (no charge/payment data yet) surface as orders with ``has_order_detail=False``; orders present only
    in the orders export surface with ``has_item_detail=False``. This is what makes the two files
    order-independent — each side fills in what it carries, keyed on ``order id``."""
    by_id: dict[str, AmazonOrder] = {}
    for order in orders:
        by_id[order.order_id] = order
    for order_id, items in items_by_order.items():
        order = by_id.get(order_id)
        if order is None:
            # Items with no matching order — carry the items file's name (so a discarded row is traceable)
            # and the items file's order date (the only date such an orphan has).
            order = AmazonOrder(
                order_id=order_id,
                order_date=next((i.order_date for i in items if i.order_date), None),
                source_file=next((i.source_file for i in items if i.source_file), None),
                source_file_hash=next((i.source_file_hash for i in items if i.source_file_hash), None),
            )
            by_id[order_id] = order
        order.items = items
        order.has_item_detail = bool(items)
    return list(by_id.values())


# --------------------------------------------------------------------------------------------------
# Thin source front-end: text → (kind, rows)
# --------------------------------------------------------------------------------------------------

# Every AZAD export, orders or items, carries these two; together they are what says "this is an AZAD
# export" before anything says which one or whether its layout is one this module reads. Mirrored by the
# front end's `lib/amazonDetect.js`, which routes a file dropped on the CSV importer by the same test —
# deliberately this loose one, so a layout the server cannot read still reaches the Amazon form and is
# told what is missing, instead of being taken for a bank CSV.
AZAD_SIGNATURE = frozenset({"order id", "order url"})


def _names(columns) -> set[str]:
    return {name for column in columns for name in column.names}


# What tells the two exports apart: the headers only one of them uses.
_ORDERS_ONLY = _names(ORDERS_COLUMNS) - _names(ITEMS_COLUMNS)
_ITEMS_ONLY = _names(ITEMS_COLUMNS) - _names(ORDERS_COLUMNS)


@dataclass
class ExportRead:
    """What :func:`read_export` makes of a file. ``is_azad`` says the header is an AZAD export's at all;
    ``kind`` is ``'orders'`` or ``'items'`` when it can tell which. ``missing_required`` names the columns
    the kind cannot import without (header names, as an AZAD release that has them spells them), and
    ``lost`` what an import goes without because an optional column is missing."""

    kind: Optional[str]
    rows: list[dict]
    is_azad: bool = False
    missing_required: list[str] = field(default_factory=list)
    lost: list[str] = field(default_factory=list)

    @property
    def importable(self) -> bool:
        return self.kind is not None and not self.missing_required

    def problem(self) -> Optional[str]:
        """Why an AZAD export cannot be imported, as a sentence for the person holding the file; ``None``
        when it can (or when it is not an AZAD export at all — that sentence is the caller's)."""
        if not self.is_azad or self.importable:
            return None
        if self.kind is None:
            return ("This looks like an AZAD export, but not like its orders or its items file. "
                    "AZAD may have changed its export format.")
        columns = _join([f'"{name}"' for name in self.missing_required], "or")
        return (f"This looks like an AZAD {self.kind} export, but it has no {columns} column, which an "
                "import needs. AZAD may have changed its export format.")

    def note(self) -> Optional[str]:
        """What an import of this file goes without, as a sentence; ``None`` when nothing is missing."""
        if not self.importable or not self.lost:
            return None
        return f"No {_join(self.lost, 'or')}: this file has no column for them."


def _join(parts: list[str], conjunction: str) -> str:
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} {conjunction} {parts[-1]}"


def check_header(headers: list[str]) -> ExportRead:
    """Classify an export by its header row (see :class:`ExportRead`), without its rows."""
    cols = {_clean_key(h).lower() for h in headers}
    if not AZAD_SIGNATURE <= cols:
        return ExportRead(kind=None, rows=[])
    orders_score, items_score = len(cols & _ORDERS_ONLY), len(cols & _ITEMS_ONLY)
    if orders_score == items_score:
        return ExportRead(kind=None, rows=[], is_azad=True)
    kind, columns = ("orders", ORDERS_COLUMNS) if orders_score > items_score else ("items", ITEMS_COLUMNS)
    absent = [column for column in columns if not cols.intersection(column.names)]
    return ExportRead(
        kind=kind, rows=[], is_azad=True,
        missing_required=[column.names[0] for column in absent if column.required],
        lost=[column.lost for column in absent if not column.required and column.lost],
    )


def sniff_kind(headers: list[str]) -> Optional[str]:
    """``'orders'`` or ``'items'`` for a header this module can import, else ``None``."""
    found = check_header(headers)
    return found.kind if found.importable else None


def read_export(text: str) -> ExportRead:
    """The thin front-end: decode CSV text into an :class:`ExportRead`. Rows are raw dicts; the core
    parses them."""
    reader = csv.DictReader(io.StringIO(text))
    found = check_header(reader.fieldnames or [])
    found.rows = [dict(r) for r in reader]
    return found


# The inverse of the router's `_order_evidence` item lines. That formatter is the only place an order's
# per-item list price is retained — it renders each item as `Label (×2, list $12.34, ASIN)` inside an
# `extra_text_fields` entry headed "Item" — so a consumer that needs the numbers back has to read them
# out of that text. Keeping the reader here, beside the price semantics it depends on, is what makes the
# coupling visible from both ends: a change to the formatter's shape breaks this, and the round-trip test
# is what catches it.
_ITEM_LIST_PRICE_RE = re.compile(r"list \$([0-9]+(?:\.[0-9]{1,2})?)")
_ITEM_QUANTITY_RE = re.compile(r"×([0-9]+)")


def parse_item_evidence(evidence: dict) -> list[dict]:
    """Recover an order's per-item detail from a transaction's stored import evidence.

    Returns one dict per item — ``{"description", "price", "quantity", "extended_price"}`` — with
    ``price`` None where the export gave none (a digital or promotional line often has no list price).
    An order that was imported from the orders file alone carries no "Item" entries at all and yields an
    empty list.

    ``price`` is the **unit** price, not the line total. Verified against real exports: among single-line
    orders with quantity > 1, the transaction amount repeatedly equals ``price × quantity`` exactly and
    never falls below it, which is only true of a per-unit figure. ``extended_price`` is that product —
    the figure a caller weighting items against each other wants, since weighting by the unit price alone
    silently under-counts a line the user bought several of.

    The prices are **list prices**, not what was paid: they exclude tax and shipping and predate any
    promo, so they do not sum to the transaction's amount and must never be used as ledger figures. Their
    one legitimate use is as *relative weights* — see ``txn_splits.proportional_allocation``.
    """
    items: list[dict] = []
    for field_entry in (evidence or {}).get("extra_text_fields") or []:
        if field_entry.get("header") != "Item":
            continue
        value = str(field_entry.get("value") or "")
        price_match = _ITEM_LIST_PRICE_RE.search(value)
        quantity_match = _ITEM_QUANTITY_RE.search(value)
        # The label is everything before the trailing parenthesized detail the formatter appended.
        label = value
        if "(" in value and value.rstrip().endswith(")"):
            label = value[: value.rfind("(")].strip()
        price = float(price_match.group(1)) if price_match else None
        quantity = int(quantity_match.group(1)) if quantity_match else 1
        items.append({
            "description": label or "item",
            "price": price,
            "quantity": quantity,
            "extended_price": None if price is None else round(price * quantity, 2),
        })
    return items
