# Backlog

Work that has not been built yet. Each file is one project, written so it can be picked up cold. A file
is not a commitment to build: an idea can turn out to be a bad one once investigated, and then its file
is deleted.

**Each file opens the same way:** a title naming the outcome, a short *What it is* in user terms (what
someone would see or be able to do, and why it is wanted), and a *Where it stands* line (not started,
parked on what, ready to build, or started). A file ready to build also lists **Done when**: the few
results that show the work is finished, each checkable in the app or by a test, so the work can be judged
before it is accepted and the finished change checked against it. It is a floor, not a ceiling: the
agent checks its own work against it before reporting done, and a request for more is simply more work,
never something to flag as beyond the list. When a request adds a lasting result, the list grows to
include it. Code names and mechanism come after
that. A file holding several small items gives each one a line in *What it is*.

**A project's design lives in its file until the work is accepted and started.** Until then the topic docs
are untouched, apart from an `## Open` entry that keeps the item reachable. On the go, the agreed design
is written into the topic docs with the *not yet built* marker (`AGENTS.md` → *When the docs and the code
disagree*), and the file is cut down to *What it is*, *Where it stands*, *Done when* and links to those
doc sections. If started work is abandoned, the marked statements come out of the docs and the file is
deleted, or parked with the reason.

**A file describes the work remaining, not its history.** When part of a project ships, the markers on
what shipped come out of the topic docs, any durable fact still only in the file moves there (or into a
comment beside the code), and the file is cut down to what is left. What was tried, what shipped and
when belong in git history. A rejected approach stays only where it would stop the next attempt from
repeating it.

**When a project ships, its file and its line here are deleted.** Project filenames are transient, so a
code comment cites `docs/<doc>.md` → *Section name* and never a path under here. Before deleting a file,
grep for what still points at it (code, markers and `## Open` entries in the topic docs, the sibling
project files and this index) and repoint or remove those references in the same change.

**Why many small files rather than one long one:** someone picking up one project should be able to read
one file, not scan a monolith for the paragraph that applies.

## Ready to build

- [Accounts in more than one currency](per-account-currency.md) — each account has its own currency and
  the app shows one currency at a time; nothing is converted. Five decisions are owed, each with a
  recommendation.
- [Showing what was bought on eBay](ebay-purchase-detail.md) — import eBay's purchase history and
  add the item to the card charge that paid for it, so the row reads `eBay: <item>`. No decisions owed.
- [Splits, reimbursements and purchases that stay correct when a transaction changes](split-and-claim-integrity.md) —
  rules, syncs and duplicate decisions can leave a split or the outstanding total wrong with nothing showing it.
- [Watched folders and upgrades that fail safely](import-and-upgrade-fixes.md) — an undone import can lose its
  file, and a failed upgrade can stop the app from starting. Five small fixes.

## Sign-in

- [An administrator can require a second factor](require-second-factor.md) — a switch that makes every
  account sign in with an authenticator code or a passkey. One design pass owed: the setup step at sign-in.

## Import and bank connections

- [Importing Quicken files, spreadsheets and bank OFX downloads](import-input-formats.md) — QIF (the way
  out of Quicken, highest value), XLSX (cheapest) and the OFX family.
- [Data problems: what is left to recognize](provider-data-problems.md) — adding several from a
  selection, dates out of order, and a transaction that never arrived.
- [More bank-connection services, mostly outside the US](provider-candidates.md) — research on which
  service to add next. One change to the SimpleFIN connector would open several of them at once.
- [Connecting straight to the bank](ofx-direct-connect.md) — OFX Direct Connect, with no service in the
  middle. Parked: few banks still support it, and it needs the user's bank login.
- [Amazon, PayPal and import-mapping improvements](amazon-paypal-improvements.md) — eight independent
  items, such as pasting Amazon orders instead of saving a file, and an experiment with pulling them
  during a sync.
- [Duplicate detection improvements](duplicate-detection-improvements.md) — a history of duplicate decisions with
  batch undo, and a rejection that rests on the right reason.
- [Import history that stays fast as it grows](import-history-paging.md) — load the import history a
  page at a time. Blocked on four screens that read all of it.

## Ledger, rules and reporting

- [Recurring page: unscheduled transfers, and speed](recurring-detection.md) — transfers on no schedule
  are shown nowhere; edits slow down as the ledger grows.
- [Reports by when the money actually left the bank](cash-basis-reporting.md) — a second date on card
  purchases, the date the card payment covered them.
- [A cash-flow Trends view whose two charts agree](cash-flow-trends-view.md) — the yearly and monthly
  charts pick their periods separately, yet a click on one moves the other. No design agreed.
- [Managing and building tag reports](saved-tag-reports.md) — one place to manage saved tag reports, and
  a richer report builder.
- [Categorizing merchants Luma has never seen](online-categorizer.md) — an opt-in AI categorizer for a new
  ledger, and cleaned-up keywords when building a rule.
- [Small rule and tag improvements](rule-and-tag-improvements.md) — show where a transaction's tag comes from, and a
  rule option that stops lower rules from applying.

## Documents, backups and data checks

- [Reading receipts](document-extraction.md) — searchable photographed receipts, line items read
  from invoices, and a view of what documents take up space.
- [Smaller backups when there are many attached documents](document-incremental-backups.md) — back up
  documents separately. Not needed until documents are the bulk of a backup.
- [Finding data that is quietly wrong](data-consistency-checker.md) — a checker for data that passes the
  database damage check but no longer makes sense.

## Help

- [Searching the help pages](help-topic-search.md) — a search box on the Help index. Waits on a way to
  match article text.
- [Help that points at the screen](in-page-help-explain-mode.md) — an "explain this" mode that outlines
  the controls with help topics, and a guided tour on the same mechanism.

## Running a server

- [A server that brings its own HTTPS proxy](bundled-proxy.md) — Caddy inside every build, run on its own
  port so a server reaches HTTPS with nothing installed and no root. One check owed first: that macOS
  loads it.

## Code health

- [Periodic code-health audits](code-health-audits.md) — duplicated code (two passes on each side), docs
  checked against code (every topic doc once; next, a second pass after each doc's documentation
  review), and work recomputed on every request at a cost that grows with the ledger (page loads,
  `/tasks`, the background catch-up and the passes after an import or a sync done; next scope not chosen).
- [Reference docs that state intent, not a retelling of the code](documentation-review.md) — review each
  reference doc for goals, concerns, decisions, contracts and patterns, and cut what only copies the code.
  `architecture.md` and `scale-and-limits.md` are done; `data-model.md` is in progress, a section at a time.
- [Small UI cleanups to batch](cleanup-pass.md) — the import card's rejected count, button labels that
  flash for an instant, and dates in the Stored documents dialog.
- [Screens that refresh themselves when the data they show changes](query-cache-invalidation.md) —
  replaces a hand-written refresh list. Maybe never needed.
- [Lint on ESLint 10](eslint-10.md) — parked until eslint-plugin-react and eslint-plugin-jsx-a11y release
  support; one command checks.
