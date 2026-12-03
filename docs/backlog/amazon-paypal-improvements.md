# Amazon, PayPal and import-mapping improvements

## What it is

Eight independent improvements around Amazon order import, PayPal, and adding detail from one import to
transactions already in the ledger:

- **Paste Amazon orders instead of saving a file**: copy the order table from the AZAD browser extension
  and paste or drag it into Luma.
- **Find out what a plain AZAD install exports**, so the import does not depend on AZAD's preview
  features.
- **Undo one wallet funding pairing** the user disagrees with.
- **Add newly chosen detail columns to old rows** without re-importing the file.
- **A simpler column-mapping screen**: one row per column in the file, each with a dropdown for what it
  means.
- **Find out why many orders have no charge of their amount**, in a ledger whose cards are imported.
- **Map an AZAD export's columns by hand** when an AZAD release renames a column Luma needs, instead of
  waiting for a Luma release that knows the new name.
- **Pull recent Amazon orders as part of a sync**, by having Luma run AZAD in a headless browser
  instead of the user exporting a file.

**Where it stands:** none started; all are polish, and each can be done on its own. Hand-mapping AZAD
columns is parked: not wanted unless AZAD format changes keep breaking the import. The headless sync is
an experiment to try before deciding anything; it is not known to be feasible or worth it.

The built system is in `data-model.md` (enrich-on-duplicate, `display_name_source`, evidence capture and
roles, *Transaction links and Amazon order import*, wallet funding-leg suppression, *PayPal source
recognition*) and `architecture.md` → *Amazon order import contract*.

## AZAD ingestion without a file

Polish; the CSV path works. AZAD shows its result as an on-screen table in the same browser Luma runs in,
so a **paste or drag target** in Luma could read the clipboard's `text/html` (or tab-separated
`text/plain`) selection from AZAD's plain-table view and parse it exactly like the CSV. AZAD has to be set
to "Show → all entries" so paging does not truncate the selection. "Drag" here is ordinary HTML5
drag-and-drop of the same selection; there is no cross-origin window-to-window drag.

Ruled out:

- **A Luma browser extension or an AZAD fork that posts to the backend.** Best experience, but a new
  artifact tied to Amazon's page structure, against keeping the front end swappable.
- **Reading AZAD's table from another browser window.** A web app cannot read a cross-origin window.
  Luma driving its own browser is a different idea: see *Amazon orders through a headless browser*.

## AZAD "preview features" gating

Find out which item fields a plain (non-preview) AZAD install exports. Keep the ingestion loosely coupled
to the extension. The `order url` column is an authenticated per-account deep link: a click-through in
the UI only, never a runtime data source.

## Undoing one wallet funding-leg pairing

The structural `wallet_funding` suppression is always on and deliberately high-precision, but there is no
action in the report to undo one pairing the user disagrees with. The user-approved PayPal `Type` rules
already cover editing the vocabulary; this is only the per-pair undo for structural pairs.

## Re-deriving enrichment from stored raw values

Capture happens at import time, so already-imported rows carry only what was captured then, and picking
up newly selected evidence columns needs a re-import. Enrich could instead re-derive detail from a
duplicate row's stored raw `values_json` using the *current* capture config.

## A column-per-row mapping screen

The import screen has a mapped-fields table plus a separate "capture extra detail" panel. The alternative
is one row per file column with a meaning dropdown (the field roles, **Ignore**, **Capture as detail**),
defaults pre-filled from keywords and shape, scrollable for wide files. Every column is visible in one
control.

It rewrites `ImportColumnMappingSection` / `ImportMappingFieldGrid` and touches amount-convention
derivation and the account picker. The backend (`evidence_columns`, the role classifier) does not depend
on the screen's shape. Questions to settle:

- Amount still needs an explicit pick among the numeric columns (PayPal has four: `Amount`, `Total`,
  `Fees`, `Balance`), so a column-first list still special-cases the required fields.
- How two-column debit/credit and the account column fit a column-first layout.

## Orders with no charge of their amount

Investigate before building anything. In a household ledger whose cards are all imported, a large share
of one person's Amazon orders stay in *No charge found* because no charge of the order's amount exists
within the matcher's window on any account — not because a charge is ambiguous or named oddly (the
service names Amazon bills under are handled by `AMAZON_PAYEE_FAMILIES`). Candidate causes, none checked
yet:

- the order was paid on a card that is not in the ledger, or through a gift card the export does not show;
- Amazon combined several orders into one charge, which a one-order match cannot see (the split
  suggestion covers one order billed as several charges, not the reverse);
- the order's `total` differs from what was charged (tax or a promotion settled later).

How to look: open that person's card in the reconciliation report, filter to *No charge found*, and compare
a sample of orders with the card statements around their dates. Which cause dominates decides the fix: a
card mapping, a many-orders-to-one-charge suggestion, or an amount tolerance.

## Hand-mapping an AZAD layout Luma cannot read

Parked; pick it up only if AZAD format changes keep outrunning Luma releases. Today the gap is absorbed in
code: each column the parser reads lists every header a release has used for it
(`architecture.md` → *Amazon order import contract*), so a renamed column is one line and a fixture in
the next release. Until that release, a file missing a required column is refused with a sentence naming
the column.

The CSV importer already has a mapping screen, and opening it to an AZAD file would let the user name the
renamed column themselves. Questions to settle:

- **What a saved hand mapping does once a release supports the layout.** It would be keyed by the file's
  header, the same header the built-in table now reads. Either the built-in table wins and the mapping is
  dropped (said once, or silently), or the mapping wins until the user deletes it, which keeps an old
  reading of the layout after the built-in one has moved on (for example, a column whose meaning changed).
- **The fields are AZAD's, not the ledger's.** The CSV mapper's roles (date, amount, payee, account) do
  not describe an order's payments string or an item's price, so the screen needs the parser's own field
  list, and a mapping is only correct if it covers every required column.

## Amazon orders through a headless browser

An experiment to try and then judge, not a design. Luma would drive a headless Chromium with AZAD loaded,
sign in to Amazon with credentials the user stored, run AZAD's orders and items reports for recent
months, and import the result through the existing AZAD import. A sync only runs when the user starts one
(there is no background sync), so the user is there to enter a one-time code or approve the sign-in on
their phone, and the sync dialog would pass that request along.

Two versions, which answer different questions:

- **AZAD from the Chrome Web Store.** Purely a convenience: it saves exporting and dropping files. AZAD
  keeps up with Amazon's page changes as it does now. Luma still follows AZAD's CSV changes, and now also
  depends on AZAD's popup and report screens, which are not built to be driven.
- **A frozen AZAD build.** Luma ships a pinned AZAD (Apache-2.0, built from its repo) loaded unpacked, so
  its CSV format and its screens stay fixed until Luma updates the pin. Two avenues to explore: driving
  the pinned build's own screens, or calling its scraping code directly. The cost moves: every Amazon
  page change that breaks the scraper needs a Luma release that brings in the upstream fix. Today AZAD's
  own releases absorb those, and only a CSV change that breaks the import needs a Luma release.

**What decides whether to go further** is which happens more often: Amazon page changes (which
break a frozen build) or AZAD CSV changes that break the import (which break the Web Store version and
today's file import). Watch both before investing past a first trial.

What a trial should show:

- Whether Amazon accepts a sign-in from headless Chromium with a code or approval relayed, or puts up a
  captcha the user cannot see.
- Whether a saved session in the browser profile lasts long enough that most syncs skip the sign-in.
- How much driving AZAD's interface takes, and how easily it breaks, for the Web Store version.
- What bundling Chromium costs on each platform Luma ships to (the Windows portable kit and ARM64
  included).

Other costs to weigh, each already known:

- **The stored Amazon password** is a credential that can spend money, like the provider credentials Luma
  already encrypts (`security-model.md` → *Why provider credentials are the only things encrypted*). Unlike
  those, it cannot be revoked separately: retiring it means changing the password. And whoever holds it can
  change the account's sign-in details and lock the owner out.
- **Amazon's Conditions of Use** prohibit robots and data-extraction tools, which read strictly covers
  AZAD too. A user-started sync running AZAD's code is in the same gray area, except that the sign-in comes
  from Luma's browser with a stored password rather than the user's own session.

