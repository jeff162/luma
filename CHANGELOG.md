# Changelog

All notable changes to Luma are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [Unreleased]

### Added

- **Data problems**, on the Import page, follows up wrong data from a connection or file. Extra copies with a
  garbled amount are found after each sync and import, and any transaction can be reported for a wrong date or
  amount or as an extra copy. Each problem keeps the source's original data, takes lines from the account's
  own statement as proof, and writes the report to send or records one already sent, with its ticket number. The
  ledger can be corrected right away. A sync then checks whether the provider's data was corrected, and Tasks says
  when it was, or when a claimed fix was not. An extra copy removed here stays out of later syncs.
- **Data validation**, on the Import page, compares what a connection delivered with the bank's own export
  or another service's, without importing it. It lists transactions that are only in Luma, only in the file, or
  in the Trash, and those that seem to have a wrong amount or each other's dates. The chosen ones are recorded in
  Data problems, and the bank's own file is kept as evidence for those it covers.
- A balance that does not reconcile names the transaction that probably explains it, when only one fits: an extra
  one, or the missing other side of a transfer from another account. It can be added to the list of data problems
  from there.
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
- Text that a spreadsheet would run as a formula is now also kept as text in the formatted copy of a table, not
  only in the plain copy and the CSV export.

### Fixed

- Replacing the vault key can no longer lock members out, or lose the stored bank credentials, if it is
  interrupted or if a recovery code or passkey sets a new passphrase before it finishes.
- Closing the vault or signing out while a bank is being connected, or while credentials are being replaced, no
  longer loses the new credential.
- Two members setting the vault's first passphrase at the same moment no longer end up with different keys. The
  second one asks for access instead.
- A split or a reimbursement stays correct when the bank changes the amount of its transaction. A larger amount
  adds the difference to the split as uncategorized, and a split that no longer fits is removed, with what it held
  shown on the transaction. Category and outstanding totals could be wrong before, with nothing showing it.
- Removing a duplicate no longer loses the split, reimbursement or documents of the copy that is removed. They go
  to the copy that is kept, whether the duplicate was replaced, discarded or found when accounts were merged. The
  copy that is kept also takes the other's place in a multi-payment purchase and stays linked to its refund.
- Trashing a repayment after its reimbursement was completed puts the money back in the outstanding total. The
  reimbursement stayed complete, and nothing showed that the money was owed again.
- Rules, a file's categories and undoing an accepted suggestion no longer move money a reimbursement claims out of
  the **Reimbursable** group. The reimbursement stayed open, but what it was owed dropped out of the outstanding
  total.
- The category list stays where it is scrolled instead of jumping back to the current category, and the arrow keys
  work in it without a search.
- Changing a transaction's category no longer erases its note. Notes already lost this way cannot be recovered.
- **Refresh accounts** no longer puts a detached account back in the group it was mapped to, or hides the whole
  group after one of its accounts was made the primary.
- Grouping an existing account from a connection's account mapping follows the same rules as merging it on the
  Accounts page. It could put an account in a group of another type or owner, or a group inside a group.
- Deleting an account with its transactions brings back transactions on other accounts that had been left out or
  removed as duplicates of the deleted ones.
- Emptying the Trash no longer lets a duplicate of a deleted transaction be imported later. It could when the
  Trash held the last transaction of a sync.
- Choosing a new account for one that a connection's mapping had grouped takes it out of the group.
- Merging or detaching a wallet account pairs its transactions with their bank and card charges straight away.
- A vault that locks partway through connecting a bank, adding a passkey, replacing the vault key or
  replacing connection credentials asks to be unlocked and then finishes, rather than having to start over.
- A sync that fails partway no longer leaves behind transactions the provider had removed, or part of a page of
  new ones. If Plaid's data changes while it is being read, the sync starts that read again instead of failing.
  The checks for duplicates and matching Amazon orders that follow a sync or import are run again if they fail.
- After **Remove synced transactions**, a connection whose full history had already been fetched brings that
  history back on the next sync. The older transactions used to stay missing.
- A Plaid connection receives as much history as was chosen when it was connected, where Plaid had sent only its
  default of 90 days. Plaid sets this when the bank is linked, so a bank connected before this needs to be
  disconnected and connected again to get more, and **Fetch more history** is no longer offered for Plaid.
- Transactions from a file are no longer refused as duplicates for dates a Plaid connection never received.
- A Plaid account mapped after the bank's first sync receives its earlier transactions. They used to be left out,
  and only transactions from after the mapping arrived. An account that has already received newer ones this way
  is not corrected; **Remove synced transactions** followed by a sync brings the rest.
- A sync's import card counts a transaction it left out once, not again on every sync.
- A change that could not be saved now says so and gives the reason, throughout the app. Many failed with
  nothing on screen, and some messages appeared where they were scrolled out of view.
- A list that could not be loaded says so and offers Retry, instead of showing as empty or loading forever.
- An imported file keeps its card in the import history when it only corrected transactions already held, or when
  every row was refused. The card used to be dropped, leaving no record of what changed or was left out.
- Two accounts that different files call by the same name, such as "Checking", are no longer treated as one when
  checking for duplicates. Importing one could drop its transactions as duplicates of the other's, or change an
  amount on the other account.
- Editing a recurring rule so that it merges into another rule no longer loses its recurring series.
- Restoring a deleted rule from the trash, or undoing a change while reviewing rule suggestions, no longer
  resets its recurring series to monthly or loses the series' name and the transactions removed from it.
- Deleting an owner deletes the rules limited to that owner. They used to stay and apply to everyone's
  transactions. The confirmation now lists what will be deleted.
- **Rule checkup** no longer offers to delete a rule that still does something the other rule does not: one that
  also matches the imported text, or one with its own recurring series. It also reports two rules with the same
  conditions, which merging accounts can produce.
- Removing an account and moving its transactions to another no longer leaves two rules with the same conditions.
  They are merged, or if they disagree the removed account's rule goes to the trash.
- Undoing a change while reviewing rule suggestions is refused if it would bring back a rule with the same
  conditions as a newer one.
- A rule that only tracks a recurring series shows when it was last used, and is no longer offered for clean-up
  as never used.
- Marking a series as not recurring, or deleting it, no longer deletes its rule when the rule also raises an
  alert.
- Accepting a suggested recurring rule whose category disagrees with an existing rule's reports the conflict. It
  used to keep the existing category without saying so.
- Replacing an existing rule with a suggested one also brings the suggestion's tags and alert.
- Re-evaluating a rule's transactions, when deleting or editing the rule, also takes back the name it gave them.
- Restarting Luma no longer undoes changes to the built-in category groups. It turned **Exclude from totals**
  back on for Transfers, reset the other groups' exclusion and income or expense type, and brought back groups
  that had been deleted or renamed.
- Deleting a category with a replacement moves its rules to the replacement. They used to be deleted without
  saying so. With no replacement they are still deleted, and the confirmation now says so.
- A confirmed recurring transfer keeps both sides of every payment and its usual amount. The next scan used to
  drop one side when both posted on the same day, and to set the amount to zero otherwise.
- Deleting a category no longer empties the recurring series confirmed for its transactions and suggests them
  again as new ones.
- A recurring series marked as ended keeps its transactions. They used to drop out of it as they passed about two
  years old. Renaming an ended series no longer makes it active again.
- A series marked **Not recurring** no longer comes back as a new suggestion after it, or its transactions, are
  renamed. Restoring one brings its transactions back at once instead of after the next scan.
- A transaction removed from a recurring series stays out when the series goes back to Suggested.
- When one payee bills two subscriptions at different prices, dismissing a finding about one no longer hides the
  same finding about the other.
- Recurring series are brought up to date after every change that affects them. Pairing a wallet transaction,
  linking an Amazon charge, completing a reimbursement, applying an import's categories or changing which
  categories are excluded from totals used to leave them out of date until the next daily scan.
- Deleting a group keeps its categories' labels out of later imports, as deleting a category does. An import
  used to create them again.
- Turning off a file's categories for an import, or applying its category mappings, no longer lets a rule
  categorize a refund whose payment is uncategorized. The refund stopped following its payment.
- Undoing an import no longer removes a category that part of a split transaction uses.
- A category's report includes recent split transactions. Its chart used to end at the category's last transaction
  that was not split.
- The Duplicate detection report names a merged account by its own name, followed by the group's, so a
  transaction can be looked up at its source. It showed only the group's name for every account in the group.
- A watched folder set to delete files after import keeps a file whose import was undone. It used to delete it,
  leaving neither the transactions nor the file. An Amazon file with rows that matched no order is also kept until
  those orders are imported.
- A file a watched folder could not delete is tried again at every check, and one whose import failed is no longer
  listed once it has been imported by hand.
- Trashing or deleting an Amazon order puts its card charge back in the totals. The charge used to stay excluded,
  so the money was counted nowhere, and a deleted order could not be imported again. Orders already deleted are
  corrected.
- An Amazon import no longer links a pending charge, a split charge, or one that two orders of the same amount could
  both have been paid with. A charge already linked to an order can no longer be split, which counted it twice.
- A pending charge can no longer be linked to an Amazon order by hand. When it posted, the order could be left with no
  charge, and the money counted twice.
- Merging duplicate Amazon charges is no longer offered while an order from another import has the same amount and no
  charge, since the second charge may be that order's.
- Amazon orders whose items are imported later are categorized by rules that match the items, and keep the items when
  their import is undone and they are imported again.
- Changing a card's payment account for an Amazon account that others were merged into takes effect. The old one could
  stay in use.
- A card charge paired with a PayPal or other wallet payment can no longer be split, which counted it twice. The
  payment can be split instead.
- Unlinking an Amazon charge or undoing an import keeps a category chosen since for the charge.
- A refund follows the copy that was kept when its payment is trashed as a duplicate.
- An upgrade that fails partway leaves the database as it was and runs again at the next start. It could leave a
  partly upgraded database that Luma could not open.
- The categories imports file transfers and matched Amazon charges into, **Money movement** and **Amazon purchase**,
  can no longer be deleted, or moved to a group that counts toward totals, which counted the same payment twice.
  They can still be renamed, or moved to another excluded group, and unlinking a payment then still puts its
  category back.
- Deleting a category no longer leaves a transaction to be filed in it later, when a payment is unlinked, a change
  to rule suggestions is undone or a refused transaction is brought in. A refund still follows its payment after
  the payment's category is deleted. Transactions already in a deleted category become uncategorized.
- A rule, a transaction or a setting can no longer be given a deleted category.
- A date changed by hand is kept when a data connection updates the transaction. Dates changed before this version
  are not recognized as changed by hand until they are set again. An earlier date set this way no longer causes
  transactions from a file to be refused as duplicates.
- A pending transaction in the Trash stays there when the posted version arrives. It used to come back as new.
- Notes, categories and tags set on a pending transaction are kept when it is removed as a duplicate of the posted one,
  and a pending transaction that was split is no longer removed.
- Pasted text that starts with a line such as "Date:" is attached as it is. It was read as an email, and lost its first
  lines or was refused.
- A synced check keeps its number when it posts.
- Two equal payments that could both match one transfer received are listed under **Transfers to match**. One of
  them used to be picked.
- Removing an account and moving its transactions to another applies the rules and wallet pairing of the account
  they move to.
- Approving a PayPal source's money-movement types takes effect when its account is merged into another.
- Rejecting a rule suggestion no longer changes the category of a split transaction, a refund or a payment kept out
  of totals.
- Undoing an import no longer removes a category that a data source's settings use.
- Restoring a backup keeps rules that have no category, such as one that only renames or adds a tag.
- Restoring a backup from an older version no longer marks duplicates that need review as settled, or drops them
  from the duplicate report.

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

[Unreleased]: https://github.com/jeff162/luma/compare/v0.3.3...HEAD
[0.3.3]: https://github.com/jeff162/luma/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/jeff162/luma/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/jeff162/luma/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/jeff162/luma/releases/tag/v0.3.0
