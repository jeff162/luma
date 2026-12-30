# Changelog

All notable changes to Luma are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [Unreleased]

## [0.3.4] - 2026-12-29

### Added

- **Data problems**, on the Import page, follows up wrong data from a connection or file. Extra copies with a
  garbled amount are found after each sync and import, and any transaction can be reported for a wrong date or
  amount or as an extra copy. Each problem keeps the source's original data and lines from the account statement
  as proof, and writes the report to send. The ledger can be corrected right away, and later syncs check whether
  the provider's data was. A balance that does not reconcile names the transaction that probably explains it,
  when only one fits.
- **Data validation**, on the Import page, compares what a connection delivered with a file from the bank
  or another service, without importing it. It lists transactions that are missing from either side or seem to
  have a wrong amount or date, and the chosen ones are recorded in Data problems.
- **Top margin**, in Settings, keeps the top of the screen clear on a device that draws over it, such as an
  iPad running Luma from the Home Screen. It is set per device.

### Changed

- The vault now opens for the task at hand instead of for the day. A sync or a new connection asks for the
  passphrase or a passkey, and the vault locks again after five minutes without use. **Vault settings**
  replaces the separate unlock and lock buttons: opening it unlocks the vault and closing it locks it.
- A rule can no longer be limited to the Shared owner, which matched only the shared accounts and not everyone's.
  Limit it to the shared account instead. Rules already limited to Shared keep working.
- Adding a sign-in passkey asks for the current password, and an administrator's own password is changed under
  **Security** in Settings instead of in the user list.

### Security

- A sign-in left part-way through ends when the account's password is changed, the account is disabled or wrong
  codes pause it. A browser left on the **Set password** step could replace a password chosen since, and one
  waiting for a two-factor code could still finish. A captured passkey sign-in can no longer be repeated.
- Two-factor can no longer be moved to another authenticator without a code from the current one.
- A device that has not signed in can no longer add false entries to the **Error log** or flood it until the real
  errors are gone.

### Fixed

- Changing a transaction's category no longer erases its note. Notes already lost this way cannot be recovered.
- A date changed by hand is kept when a data connection updates the transaction. Dates changed before this version
  are not recognized as changed by hand until they are set again.
- Replacing the vault key, or closing the vault while a bank is being connected, can no longer lose stored bank
  credentials or lock members out.
- A Plaid connection receives as much history as was chosen when it was connected, where Plaid had sent only its
  default of 90 days. Plaid sets this when the bank is linked, so a bank connected before this needs to be
  disconnected and connected again to get more, and **Fetch more history** is no longer offered for Plaid.
- A Plaid account mapped after the bank's first sync receives its earlier transactions. An account that has
  already received newer ones without them is not corrected; **Remove synced transactions** followed by a sync
  brings the rest.
- **Remove synced transactions** no longer leaves the older transactions missing after the next sync, and a sync
  that fails partway no longer leaves part of its changes behind.
- Transactions from a file are no longer dropped as duplicates because another file's account has the same name,
  such as "Checking", or for dates a Plaid connection never received.
- A pending transaction keeps its notes, category and tags when the posted one replaces it, and one in the Trash
  stays there.
- Splits, reimbursements, purchases and refunds stay correct when the bank changes an amount, a duplicate is
  removed, a transaction is trashed or a rule changes a category. Category and outstanding totals could be wrong
  with nothing showing it.
- Card charges matched to Amazon orders or to PayPal and other wallet payments are no longer counted twice or left
  out of the totals. This could follow from splitting a matched charge, deleting an order, or linking a charge that
  was pending or could have paid for more than one order. Charges left out by orders already deleted are corrected.
- Restarting Luma no longer undoes changes to the built-in category groups, or brings back ones that were deleted
  or renamed.
- Deleting a category moves its rules to the replacement, and deleting an owner deletes the rules limited to that
  owner. The confirmation says which rules will be deleted.
- Recurring series keep their transactions, amounts and names, and stay up to date, through later scans and changes
  to rules and categories. A series marked **Not recurring** no longer comes back as a suggestion.
- **Rule checkup** and rule suggestions no longer remove or replace a rule that still does something the other rule
  does not, or leave two rules with the same conditions.
- A watched folder set to delete files after import keeps a file whose import was undone or is not complete.
- A change that could not be saved, or a list that could not be loaded, now says so throughout the app. Many
  failed with nothing on screen, and a list could show as empty or load forever.
- An upgrade that fails partway leaves the database as it was and runs again at the next start. It could leave a
  database that Luma could not open.
- Restoring a backup keeps rules that have no category, and one from an older version no longer marks duplicates
  that need review as settled.

## [0.3.3] - 2026-12-15

### Security

- Caddy's admin interface is no longer open to every program on the server. A Caddy that Luma runs from
  beside the program answers on a socket only the server's account can open (Linux, macOS) or has none
  (Windows), and the Docker setup uses a socket shared only with the application. A Caddy installed
  separately is read wherever the new `PROXY_ADMIN_ADDRESS` says, which `--caddyfile` prints into its
  configuration; Settings → Security checklist reports whether it is on a socket.
- A Caddy left running by a server that was killed is replaced at the next start instead of reused with
  its old settings. On Windows it now ends with the server, including when the console window is closed.
- Copying selected transactions from the Transactions page guards cells against spreadsheet formulas, as
  every other copy and export already did.
- A watched folder no longer reads a file through a link that leads outside the folders the server may
  watch.

### Fixed

- A Plaid sync that skips a transaction in another currency says so on the connection card, including a
  single foreign charge in an account held in the ledger's currency, which was skipped without a word.
- Amazon items files from AZAD 1.16.28 import again; that release split the price into unit and total
  price columns. Digital-order items, whose price AZAD writes twice, now get their price. A file from an
  AZAD release whose format Luma can't read is refused with a note naming the missing column instead of
  "not an Amazon export", and one missing only some detail imports with a note saying what it lacks.
- A merchant's total in its detail panel shows spending as negative, like the rows above it.
- A connection whose credentials the provider refuses while refreshing its accounts is marked for
  reconnecting.
- Category and tag pickers show categories an import or another device added, without reloading the page.
- Tasks and the import history no longer pause for a couple of seconds after categorizing a transaction,
  and recompute their reconciliation counts faster after other edits, most of all with wallet accounts.
- Restoring a backup over a ledger with merged wallet accounts no longer fails.
- A restore that was interrupted no longer blocks every later one. If it stopped before changing anything, it is
  cleared at the next start. If only its documents were left, Backup / Restore says so, and it is finished there or
  by restoring the same backup again. If the backup is gone, it can be finished without the missing documents.
- A backup made while something else was being saved could hold a row without the one it belongs to, and could not
  be restored. A backup now holds everything as it was when it began, and a restore repairs such a file.
- Amazon imports keep to the Amazon account's owner. Orders match charges, and unaccounted charges are
  reported, only on that owner's cards, shared or unowned cards, and a card the order names; another
  person's charge could match an order or be reported on the wrong import.

## [0.3.2] - 2026-12-03

### Changed

- The backup history keeps a number of backups (50 by default) rather than a number of days, and scrolls
  in its own box on Backup / Restore.
- A backup carries the sync log. Restoring the data together with the credentials brings it back with the
  connections; a restore that keeps this system's connections keeps its log.
- Account pickers on the import screens open on the account last chosen in that panel, so mapping
  several cards or source accounts to one account takes a click each.
- Every transaction in a merged account group belongs to the primary account's owner, including those
  on a merged account that has an owner of its own.
- The duplicate report matches an Amazon charge by the code in its statement text, showing that match alone
  instead of every charge of the same amount.
- Stated balances are reconciled with the transactions allowing for lag, so a connection's balance running
  ahead of its transactions no longer reports a difference and its reversal. A difference that lasts four
  days is reported once, on the account and with a Task that becomes an alert after eight days, and can be
  dismissed. An account whose source sends only some of its transactions can be left unchecked, and one
  whose balance never moves while its transactions do is left unchecked on its own.
- A duplicate report gives each existing transaction to one row. A row left over is listed under the one that
  has its match and marked for review, since it can be a separate charge.

### Fixed

- A duplicate matched by its posted date no longer asks for review because its transaction date differs.
- Possible duplicates no longer name one transaction as the copy of two charges from the same source, and two
  different Amazon orders are no longer flagged as duplicates of each other.
- Duplicate cleanup could trash both copies of a charge: re-checking a connection's rows after mapping an
  account, or confirming a flagged duplicate whose other copy had since been trashed.
- A SimpleFIN pending charge too old to be reported again no longer widens every sync, and a routine sync
  stays within the Bridge's recommended range.
- A duplicate a connection sent again on a later sync was recorded again each time, filling the
  duplicate report with copies and inflating the import card's counts. Existing copies are removed.
- A duplicate brought in with Import anyway could keep the owner its account had when the import held
  it, so the owner filters and Owner view could show it under the wrong owner.
- A file whose row carried a transaction ID but no description, such as a PayPal withdrawal, could import a
  second copy of a synced transaction that an earlier file of the same source had matched. Its ID now
  recognizes it, and existing copies are removed. For PayPal, a different ID also keeps a look-alike from
  being taken for a synced transaction.
- PayPal authorizations and balance holds are no longer imported as transactions. They move no money, and
  an authorization could be taken for the payment it became or counted beside it.
- A PayPal card deposit could be listed as having no card charge when its payment had been matched to a
  synced copy already paired with that charge.
- A provider notice on a data connection, such as one bank needing its login fixed at the provider, now
  raises a Task, and the expanded connection card shows the provider's message, which had appeared only in
  a tooltip.

## [0.3.1] - 2026-11-23

### Added

- Account balance tracking. Balances appear on the Accounts page, can be entered by hand or imported
  from a CSV file, and the account report shows a running balance. A Balances dashboard charts them over
  time, and an account can be left out of it.
- A quick filter on reports for transactions excluded from totals.
- `luma --version` prints the version and, for a downloaded build, the commit it was built from.
- Accounts can be closed. A closed account is listed apart on the Accounts page and keeps its
  transactions; one dated after the close raises a Task. Closing one account of a merged group retires
  it alone, such as a replaced card number. An import whose data source sends an account to a closed one
  asks again where its rows go when the file has rows dated after the close, and a watched folder holds
  such a file.
- Tasks are listed newest first, marked New when they appeared or grew since the page was last opened,
  with occasional alerts above the steady flow of work.
- A merged group's primary can be changed, from the account's menu or by dragging it onto the primary;
  the group keeps its settings. A Task suggests it when the primary has gone quiet while another account
  in the group has not.
- An owner's transactions can be left out of the Uncategorized transactions task, from the owner's
  **Track uncategorized transactions** switch on the Accounts page's Owners tab.

### Fixed

- A long press on a touch device opens the Luma menu instead of starting a text selection.
- Escape closes only the topmost panel or dialog rather than everything open.
- Owner filters on the imported rule suggestions page now agree with the set of matching rules.
- A linked group's account report shows which member account each transaction came from, in place of
  the group name and the separate per-account filters.
- The preview of pasted HTML now removes links inside embedded SVG images, which it had missed while
  removing every other link.

## [0.3.0] - 2026-11-19

First public release. What it does is described under [Features](README.md#features) in the README;
from here on, this log records what changes between releases.

[Unreleased]: https://github.com/jeff162/luma/compare/v0.3.4...HEAD
[0.3.4]: https://github.com/jeff162/luma/compare/v0.3.3...v0.3.4
[0.3.3]: https://github.com/jeff162/luma/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/jeff162/luma/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/jeff162/luma/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/jeff162/luma/releases/tag/v0.3.0
