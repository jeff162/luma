# Data Model

What each field and state means, the invariants that hold between them, and the reason for each. How
they are exposed through the API and the UI is in `architecture.md`.

## Contents

- [Core hierarchy](#core-hierarchy)
- [Owners](#owners)
- [Accounts](#accounts)
- [Transactions](#transactions)
- [Categories](#categories)
- [Tags](#tags)
- [Filtering transactions](#filtering-transactions)
- [Rules](#rules)
- [Recurring series](#recurring-series)
- [Import batches and data sources](#import-batches-and-data-sources)
- [Duplicate detection](#duplicate-detection)
- [Syncs](#syncs)
- [Data problems](#data-problems)
- [Data validation](#data-validation)
- [Watched import folders](#watched-import-folders)
- [Transaction links and Amazon order import](#transaction-links-and-amazon-order-import)
- [Backups](#backups)
- [Preferences](#preferences)
- [Schema evolution](#schema-evolution)
- [Reporting assumptions](#reporting-assumptions)
- [Transaction splits](#transaction-splits)
- [Attached documents](#attached-documents)
- [Multi-payment purchases](#multi-payment-purchases)
- [Reimbursable expenses](#reimbursable-expenses)
- [Open](#open)

## Core hierarchy

```mermaid
erDiagram
    owner |o--o{ account : "owns"
    connection |o--o{ account : "feeds"
    account ||--o{ txn : "holds"
    import_batch |o--o{ txn : "brought in"
    category |o--o{ category : "groups"
    category |o--o{ txn : "classifies"
    txn ||--o{ txn_split : "divided into"
    category |o--o{ txn_split : "classifies"
    category |o--o{ category_rule : "assigned by"
    recurring_series |o--o{ txn : "groups"
    txn ||--o{ txn_link_member : "takes part as"
    txn_link ||--o{ txn_link_member : "joins"
```

The diagram shows only the core tables and the main links between them. The sections below cover the rest,
such as tags, duplicate decisions and sync history.

- an **owner** is a person or a shared household bucket
- an **account** belongs to at most one owner
- a **transaction** belongs to one account
- a transaction is assigned to one leaf category or, when **split**, to a set of allocations that each
  name a leaf and together sum to its amount
- a **leaf category** belongs to a top-level category group

## Owners

A row of `owner` is a household member or the built-in **Shared** owner. An owner holds accounts, scopes
some rules and divides dashboard views. Backed up.

- **Shared always exists**, is found by its name and cannot be renamed or deleted. It means something only
  while there are at least two personal owners, so when deleting an owner leaves fewer, Shared's accounts are
  left with no owner too.
- **Deleting an owner deletes the rules limited to them**, those in the trash and the recurring series they
  define included. Clearing the limit instead would apply the rules to everyone's transactions. Accounts are
  left with no owner, and transactions keep their categories.
- **A rule is limited to a person, never to Shared.** On a rule, Shared reads as "everyone", which is what no
  owner already means, and it would match only the accounts Shared holds. A rule for a shared account is
  limited to that account. A rule limited to Shared before this was refused still works and can be edited, and
  is deleted when Shared's accounts are released.
- **No owner means nobody has set one**, not that the account is shared.
- **Matching across accounts tests whether two owners are compatible**, not equal (`owners_compatible`): the
  same owner, or either side Shared or with no owner. Merging accounts has its own, stricter rule.
- `flag_new_for_review` sets whether the owner's transactions arrive flagged, and is stored on each row as
  it arrives (see [`needs_review`](#needs_review)). `count_uncategorized_in_tasks` sets whether the
  owner's uncategorized transactions count toward the Task, and is read when the task is counted, so
  switching it changes the count for older rows too. A row with no owner always counts.

**A transaction's owner is its account group's**: the owner of the group's top account, read through the
account and never stored on the row. Every filter, summary, rule and task reads it that way
(`group_owner_sql`, `services/account_groups.py`), so it cannot disagree with the account. A member's own
`owner_id` lies dormant while it is in a group and applies again once it is detached.

**A change of owner re-applies the rules** to the group's rows, since a rule can be scoped by owner. Merging
or detaching an account counts when the group's owner differs (see
[Changing an account's settings](#changing-an-accounts-settings)).

### Owner lens

Each user can narrow the pages about owned data to chosen owners with the Owner view switch. It is a view
and not a permission: anyone can switch it off, and it never changes what a write does. A rule created under
the lens gets no owner scope from it.

- **It is a per-user preference** and needs at least one real owner: Unassigned on its own narrows nothing.
- **It only narrows.** It combines with an owner chip so that both must hold, so a chip can narrow inside the
  lens and never widen past it. A bulk "select all matching" resolves the same narrowed rows the list showed.
- **A page not scoped by owner ignores it**, and so do a report opened from one and the CSV export.
- **A list of things other than transactions is narrowed by whose rows each item reaches.** An account
  reaches its owner, a recurring series the owners of its rows, and a rule its scope's owner or, with no
  owner or account scope, the owners of the rows it matches now (`services/rule_owner_reach.py`). An item
  that reaches nobody yet shows to everyone, since it could apply to anyone.
- **A figure about one series is not narrowed** in that series' own report, since it is a fact about the
  series.
- **A task follows the lens when what it reports belongs to owners**, and otherwise stays whole
  (`_narrow_to_lens`, `routers/tasks.py`). An administrator sees every watched folder's files, because they
  can fix the folder whoever's account it feeds.
- **Tasks are dismissed on the whole count, before the lens applies**, because a dismissal keeps the lowest
  count it has seen: a narrowed count would lower it, and the task would come back when the lens was switched
  off.
- **The navigation badge uses the lens on every page**, scoped or not, so the number does not change as the
  user moves between pages.
- **The navigation dots are the Tasks list grouped by page.** There is no attention state apart from the
  tasks. A condition that should put a dot on a page becomes a task first, which gives it dismissal.

## Accounts

A row of `account` is a bank, card, wallet or marketplace account, created by mapping a connection, by a
file import, or by hand. An account is what transactions are owned and reported by, and it can be grouped
with others that stand for the same thing.

| Table | A row is | Kept |
| --- | --- | --- |
| `account` | an account | source of truth, backed up |
| `connection` | a link the app holds a credential for | source of truth; its fields are split across the two parts of a backup ([Backups](#backups)) |
| `connection_account` | an account a connection offers, and what the user decided about it | source of truth, backed up |
| `account_balance` | a balance one source stated for one account on one date | source of truth, backed up |
| `account_pair_distinct`, `suspect_pair_distinct`, `amazon_charge_distinct` | two things the user marked as different | source of truth, backed up |
| `account_tag` | a tag on an account ([Tags](#tags)) | source of truth, backed up |
| `txn_wallet_mention`, `wallet_mention_term` | a transaction whose text names a wallet, and the texts looked for | derived, not backed up |

### Data-source linkage

**A `connection` row is the link the app holds a credential for, and its kind depends on the provider.**
For Plaid it is an *account connection*: one bank login with its own token, usable only with the app secret
in `provider_config`, which is Plaid's *provider connection*. For SimpleFIN it is the *provider
connection*: one bridge credential, whose links to institutions SimpleFIN manages outside the app. These
docs say "connection" for the row and name the kind only where the two behave differently: revocation,
exposure, restore and removing a provider.

- **`external_account_id`** is the provider's handle for the account, and what a sync finds the account by.
  It is unique, so one provider account feeds at most one local account.
- **`connection_id` is NULL** for an account fed by files or by hand, and for one whose connection was
  removed. The handle outlives the connection, which is how a reconnect finds its accounts again.
- **`provider`** is the provider that feeds the account now, or `csv` or `manual`. It does not show where
  the rows already on the account came from; each row carries its own provenance.
- **`subtype`** is the provider's own classification, stored as given. Nothing in the app depends on it.
- **`connection.nickname` is display only.** `institution` stays the provider's value, and a label stored
  from it (a sync card's title, a log row) keeps what it was written with. The nickname is put in where a
  label is read for the screen (`services/connection_names.py`). NULL shows the institution.

The provider seam and how a credential is found are in `architecture.md` → *Data providers*.

### Connection account mapping

`connection_account` holds what the provider offers, what the user decided about it, and that account's
coverage (see [Coverage](#coverage)). It is a connection's counterpart of a
file import's account step.

- **Connecting a bank creates no local account.** `mapping_mode` is NULL until the user maps each
  provider account, and nothing lands until then.
- **The provider's names, type and mask are kept apart from the local account's**, so the mapping screen shows
  the bank's name for an account after the local one is renamed.

| mode | effect | what duplicate detection gets |
| --- | --- | --- |
| `existing` | the chosen account is fed by the connection | exact matches and coverage apply directly |
| `group` | an account of its own in the chosen account's group | exact matches across the group. A sibling is a different physical account, so coverage does not span the pair |
| `new` | a plain new account | possible duplicates are flagged for review only |
| `skip` | no local account, and the choice is remembered | the rows are counted as skipped, and refreshing the accounts does not bring the account back |

- **Mapping can be repeated at any time**, right after linking or months later, because linking again to start
  over may not be possible with a metered provider.
- **Grouping an account Luma already has is a merge**, with the same refusals and the same effects
  (`services/account_merge.py`).
- **A `group` choice is acted on once, and then follows the account.** Detaching the account or making it the
  primary turns the stored choice into `new`, and moving it to another group changes the target. Refreshing the
  accounts or saving another row's mapping therefore never moves an account back. Choosing `new` in place of
  `group` detaches the account.
- **A provider account whose handle a local account already holds is adopted as `existing`.** Disconnecting
  removes the mapping but not the handle, so without this a reconnect would start a second copy of every
  account. It only fills a blank decision and never replaces one the user made.
- **A local account is fed by one provider account.** Two pointing at the same one would have one of them lose
  its rows, and a provider that reissues ids after a re-link produces exactly that pair. Every mapping write
  and every pull settles it (`_resolve_shared_claims`):
  - the one the user has just chosen wins, and choosing two at once is refused
  - otherwise the one the provider listed most recently wins (`last_listed_at`)
  - with no listing to go on nothing is retired, so the outcome never depends on the order of a request.
- **The provider account that lost becomes a `skip` with `replaced_by` set**, and is hidden from the mapping
  screen. If the winner later stops feeding the account, it comes back as a visible skip.
- **A winner that did not feed the account before has its coverage cleared**, because that coverage recorded
  history whose rows were dropped.
- **Coverage is backed up with the ledger**, because the two have to be restored together: an old ledger under
  a newer coverage claim would reject the very rows a sync brings back.

### Type

`account.type` is one of `depository`, `credit`, `savings`, `loan`, `investment`, `other`, the
marketplace `amazon`, or one of the two wallets, `paypal` and `p2p`. Any other is refused, because nothing would
act on it, and a provider's unfamiliar type becomes `other`. The user can change it. Rules and
filters read the type of the group's top account, so a member counts as its group's type.

- **A type is set automatically only where the user has not chosen one.** A recognized PayPal import types an
  account it creates as `paypal`. Approving a PayPal source's money-movement types gives that source's
  accounts the type while theirs is still generic, because the rules that approval makes are scoped by type.
- **A file import never offers an `amazon` account as a target**, since Amazon files have their own importer.
  PayPal files use the ordinary one.

**The type indicates whether an account is a wallet; there is no separate switch**: an account that pays from
a bank or card and cashes out to one, whose rows form [wallet funding pairs](#wallet-funding-pairs).
Credit, loan and the deposit types are not wallets: a card purchase has no same-time mirror on another
account, and its later payment is an ordinary transfer.

- **`wallet_match_text` is the text a bank or card row contains when it is this wallet's other side**,
  because the type does not name the service (`services/wallet_accounts.py`). NULL means it has never been
  set, and it is filled in when the account becomes a wallet. An empty string means it was cleared, so no
  rows are matched and it is not filled in again. A member's own text is used only where its group's top
  account has none.
- **Which rows name a wallet is stored** (`services/wallet_mentions.py`), because finding them is otherwise a
  text search of every row. Triggers keep it. It holds more rows than really match, so a reader confirms each
  one with `names_wallet`.

### Names and labels

`display_name` is the label used outside the Accounts page. A standalone account keeps it equal to
`name`; a merged child inherits its parent's, so a merged account appears under the group's name.

**Where the contributing accounts have to be told apart, each is labelled with its own `name`**, and with the
group's where the group is not already plain: a duplicate report, an import's card, an account report's source
column. The reader may be going to look for the row at the bank or in the file, where the group's name means
nothing.

**An account is labelled by a name alone.** The mask is detail for the Accounts page, filter-list
hints, suggested names and last-four matching; it is never appended to a name. Users put digits in names
when they want them, and a suffix would repeat them or, on a merged account, add a number the group's name
does not carry. The one exception is a row a duplicate report shows that is not in the ledger: it carries the
source's own label, digits included, since that is all there is to identify it by.

### Account groups

`parent_account_id IS NULL` marks a top-level account, the group's **root**. A member keeps its own name and
mask on the Accounts page and resolves through its root everywhere else. Groups are one level deep:
regrouping a root under another top-level account makes every member, the old root included, a direct child
of the new one.

**Merging sets `parent_account_id` and moves nothing**, which is what lets a detach reverse it.

- **Every change to `parent_account_id` goes through `set_account_parent`.** It changes which account every
  row counts as being on, so it owes a full recurring scan, which the caller settles after its commit. It
  refuses an account as its own parent and a second level, either of which would drop accounts from every list
  that starts from the roots.
- **The group's settings are the root's** (`ROOT_SETTINGS`). A member's own copies lie dormant until it is
  detached. A close date is the exception (see [Closing an account](#closing-an-account)).
- **Making a member the primary swaps it with the root and changes nothing else** (`make_root`): the group
  keeps its settings and tags, and takes the new root's name. Making the old root the primary again restores
  both exactly.
- **A stored key that contains the root's id is rewritten when the root changes**
  (`services/group_root_change.py`), because such a key is compared as text and nothing resolves it: the
  dismissals of balance flags and of recurring signals, and a transfer series' key. A new key that embeds an
  account id has to be added there. Merging one group into another rewrites the series keys and not the
  balance flags', since the merged group has another balance. A detach rewrites nothing.
- **A primary that has gone quiet is suggested for replacement** (`services/group_primary.py`), since a
  replaced card is the usual cause and a card cannot be closed on its own while it is the root.

### A stored account id is a reference into a mutable graph

Because a merge rewrites nothing, an account id stored in another table can become a child after it was
written, while the transactions it was meant to select resolve to the group root. Every account
comparison has two sides that must resolve the same way: the **row side** (the group root of the account a
transaction sits on) and the **stored side**. A raw stored id compared against a resolved row side selects
nothing and raises nothing.

`services/account_groups.py` holds the resolution for queries and for id lists. How a column behaves depends
on whether it names a **matching scope** or a **specific account row**:

- **A scope resolves**: which rows a rule governs, a series owns, an import's coverage describes or an Amazon
  payment card charges. A filter resolves the ids it is given too, so a member's id means its group.
- **A specific reference stays raw**, and a merge is meant to change what it selects. An account's tags lie
  dormant while it is merged. A distinct-accounts pair is deleted by a merge, which contradicts it. A data
  source or a connection names where rows are written, and a member is a legitimate destination.

`backend/tests/test_account_group_references.py` fails until a new foreign key into `account` is classified
as one or the other. Repointing a stored id is correct in one place, `reassign_account_references`, where
the account row is about to be deleted and the merge can no longer be reversed.

**To read a group's transactions, look up its account ids first and bind them as values**
(`group_account_ids`). Comparing the joined account's root can only be tested after the join, so it reads the
whole ledger, and SQLite may do the same for a subquery because it cannot tell how few ids it returns. The
index that serves these reads is on account and date.

### Changing an account's settings

Some results are worked out once, when a row arrives, from the settings of its account, and then stored: a
rule's category, and a wallet pairing. **A write that changes an account's type, owner or wallet match text
calls `settle_account_change` after it commits** (`services/account_settings_followups.py`), or those results
go stale with no sign of it. A merge or a detach calls it too, for the accounts whose group's settings differ
from the ones they had. A new stored result that reads an account's settings is settled
there as well.

### Removing an account

A transaction always has an account, so removing an account has two possible outcomes for its transactions:
they move to an account the user names, or they are deleted with it. The choice is required once the account
holds any row, so history is never destroyed implicitly.

- **Both outcomes are permanent.** Deletion does not go through the transaction trash, because a trashed row
  still names the account that is about to stop existing. After a move nothing distinguishes the moved rows
  from those already on the target, and undoing it would need a record of every row that moved.
- **What happens to everything else that names the account is declared for both outcomes**
  (`services/account_references.py`), and a test fails for a reference that is not. The rules it
  follows:
  - **When the transactions move, what selects them follows**: rules, recurring series, import coverage,
    Amazon funding cards and a data source's account map.
  - **When the transactions are deleted, a rule or series scoped to the account is deleted too.** Its foreign
    key would clear the scope instead, and no scope means every account.
  - **A connection's mapping is released, not moved**, because moving it would feed an account the user never
    mapped. The mode is cleared with the account, since a mode with no account looks like a finished mapping.
  - **What describes the account itself goes with it**: its tags, stated balances and distinct-accounts pairs.
- **A group's root cannot be removed** until its members are removed or ungrouped, or another member is made
  the primary. Which member takes its place is a separate decision from where the transactions go.

`account.trashed_at` is no longer set. The column stays because every backup carries it.

### Closing an account

`account.closed_on` is the last day an account was open; NULL is open (`services/closed_accounts.py`).
Closing removes nothing and changes no row, because the account's history is still real. What it records is
that nothing dated after that day should arrive.

- **Any account can be closed.** A root's date closes the group, members and all. A member's closes that
  account alone, as a replaced card is, while the group goes on. The earlier of the two applies to a member's
  rows.
- **A close date is never in the future**, or a transaction could arrive "after" a close that had not
  happened.
- **A transaction dated after the close is imported like any other** and raises a Task. Refusing it would
  lose a charge that did happen, which is exactly what someone needs to see. It is worked out from the dates
  and not recorded at arrival, so a close date the ledger already contradicts is reported at once. The
  transaction date is what is compared, so a purchase made before the close and posted after it is not
  reported.
- **A closed account can still be chosen**, because older statements of it still belong on it. It is never
  offered as the one-click match for a new value, which is more likely its replacement.
- **A data source's mapping to a closed account has to be confirmed again for a file with rows dated after
  the close**, because those rows may belong to the account that replaced it, and only the person importing
  can know. A watched folder parks the file. The confirmation holds for that import only. A connection needs
  none: the provider identifies each account exactly.
- **A balance a closed group still holds is flagged**, since a remainder usually means the final payment or
  transfer is missing. A closed member is not flagged: a group has one balance, and a replaced card's usually
  moves to its successor with no transaction to show for it.
- **A recurring charge due after the close is neither upcoming nor missed** on a series scoped to the group.

### Distinct-pair assertions

Three tables record that two things the app would pair are different. Each stores its pair in a fixed order,
so a pair has one row whichever side came first, and goes when either side is deleted.

- **`suspect_pair_distinct`**: "these two rows are not the same charge", written by *Keep* on a possible
  duplicate. It does not apply to the accounts. The pair is recorded before the flag that names it is
  cleared, because afterwards nothing on the row shows what it was compared with, and a later scan would
  raise it again. It also keeps what the flag was, so an undo restores the original finding.
- **`account_pair_distinct`**: "these two accounts are different physical accounts", written only when the
  user decides about the accounts themselves (see
  [Pairs kept apart](#pairs-kept-apart)). Recording one also
  clears the flags already raised between the two accounts, and no later scan compares them.
- **`amazon_charge_distinct`**: "these two charges are distinct purchases", from *Not duplicates* on the
  Amazon reconciliation report. A group of charges counts as settled only when every pair in it is asserted.

### Account balances

`account_balance` holds the balances a source **stated** for an account (`services/account_balances.py`). A
balance on any other date is worked out from a stated one and the transactions in between, so no stored
figure has to follow later edits to the ledger.

- **`balance` is the household's position**: positive for money held, negative for money owed. Each source
  converts its own sign on the way in (`building-a-connector.md` → *Balances*), so nothing that reads a
  balance depends on the account's type. A transaction's `amount` lowers the position on every type alike.
- **`available` is what can be spent now, as the source reports it**: funds in a bank account, or remaining
  credit on a card. It is not a position and takes no sign.
- **A balance describes one physical account**, so it stays on that account's own row through a merge and
  goes with the account when it is removed.
- **A source has one balance per account and date**, and stating it again replaces it, because a provider
  reports the same day on every sync. **Different sources can state the same date**, so a reader takes the one
  recorded last.
- **`source` is who stated it, and how it can be removed depends on it.** `provider` figures cannot be,
  since the next sync would state them again. `import` figures come from a file's balance column and go when
  that import is undone. When two files state one date, undoing the later one leaves that date without a figure:
  the earlier file's was replaced, not kept. `manual` ones are entered by hand, are never dated in the future, and are removed
  one at a time.
- **A file's balance column is used only if it follows the amounts.** Its direction and sign are read from the
  file. A column that does not read as a running balance is refused, and its transactions still import.
- **Nothing is recorded for a provider account with no local account, or in another currency**, for the same
  reason its rows are discarded.

**The balance today is the group's** (`current_balances`), because a group is one account to the rest of the
app.

- **It starts from the latest balance any member stated** and is carried forward through the group's live
  rows that posted later. A source counts rows by when they posted, so posting date is what is compared. The
  stated balance is taken as its day's closing figure, and pending rows are left out, as no source counts
  them.
- **It is stale once its source should have stated a newer one** (`STALE_AFTER_DAYS`). A closed group is never
  stale.
- **Two members both being fed balances are reported**, since only the latest can count.

**A running balance is worked back from today's** (`running_balances`). Earlier stated balances do not
restart it, because a figure that jumps where a stated balance sits would hide a discrepancy instead of
showing it. It counts in the order the list is sorted by, or the figures would not read as a running total.

### Balance reconciliation

An account's stated balances are compared with its transactions to find a missing or extra one
(`services/balance_reconciliation.py`). A finding is only a report: it changes no balance and no row.

- **A stated balance is a snapshot taken at some moment, not a day's close.** A source can date a row days
  before its balance reflects it, or deliver the row days after. So a snapshot is never compared with the
  rows through its own date alone, and a difference that goes away again was lag or a correction and is not
  reported.
- **A discrepancy is the difference changing and staying changed.** The first stated balance is the baseline
  whatever it is, because nothing earlier can show what it already includes.
- **A group whose transactions cannot account for its balance is not checked.** That is detected from the data
  where a balance never moves while rows arrive: a wallet whose feed sends its payments and not its funding.
  Otherwise the user sets it (`account.skip_balance_reconcile`).

**A discrepancy names what probably explains it** when exactly one transaction fits its amount and dates
(`services/balance_explanations.py`). It stays a discrepancy and is not listed as a data problem by itself, because a
late transaction looks the same; the user adds the named one.

- **An extra one** is a row on the account of that amount, without which the balances reconcile.
- **A missing one** is the other side of a transfer: another account has a money-movement row of that amount, and no
  row in the opposite direction is near it on any other account. Categories are not compared for that, and a row in
  this account's Trash counts, because the source did send it.
- What is in a data problem already is still named, and what was dismissed is not.
- It rests on categories, data problems and other accounts, which the epoch below does not watch, so it is worked out
  on each read and never cached.

**The findings are cached** in `db_meta`, as are the balance totals' history flags, and are worked out again
when `balance_history_epoch` moves (`db/epochs.py`). A new field either one reads has to be added to that
epoch's list, or an edit to it leaves the cached result stale with no sign of it.

**A dismissal is stored against what was dismissed**: the group and the date the finding rests on. A later
or different finding on the same group is therefore reported afresh. Balance findings share the
`recurring_signal_dismissal` table with the recurring signals and the rule checks
(`services/signal_dismissals.py`), and a dismissal is the household's, not one user's.

### Balance totals

The balance total is the sum of the counted groups' balances on a date (`services/balance_totals.py`).

- **A group counts unless its root is excluded from the totals or of type `other`**, which does not
  identify what the account is. An `other` account keeps its `exclude_from_balance_totals` value, so giving it
  another type restores the user's choice.
- **Only the owner filters narrow the totals.** The other filters select transactions, and a balance belongs
  to an account.
- **Assets and liabilities split by the sign of each group's balance**, so the account type is not needed.
- **A past date uses the nearest stated balance on or before it**, carried forward. Before the first one, it
  is worked back from it. A figure entered to correct an old error therefore does not move the history
  before it. This differs on purpose from the running balance, which keeps a discrepancy visible: the totals
  want each date's best figure.
- **A group is left out before its records begin**, since its balance is unknown and working back would only
  repeat the earliest known figure. The user can set a later start where the early history cannot be trusted
  (`account.balance_totals_from`), which changes the totals and nothing else.
- **After its close date a group holds nothing**, whatever its last figure was. A remainder is flagged on the
  account and not carried in the totals.
- **A group whose records begin inside a period opens it at zero**, so a period's change is always its end
  less its opening. That is right for an account opened in the period, and overstates the change for one
  whose records merely start late.
- **An investment account is treated like any other**: its stated balances and the money moving in and out.
  Holdings are not tracked.
- **A history its transactions do not explain is flagged**: one that, worked back, goes well onto the wrong
  side of zero for the account's type, which means rows are missing. The remedies are a balance from an old
  statement or a later start date. Neither is filled in for the user, because a figure made up to fit would
  hide the warning without making the history right.

## Transactions

A row of `txn` is one movement of money on one account, as a source reported it or a person typed it. It is
the table every total, list, rule and duplicate check reads. Backed up.

- **What the source said is kept apart from what Luma or the user made of it.** `raw_name`,
  `imported_category`, `import_evidence_json` and the source ids hold the source's own values, so a rename or
  a new category never loses what arrived. `date`, `amount` and `merchant_name` are the values in use.
- **`recurring_series_id` is derived.** A scan writes it and can write it again; what the user decided about
  membership is in `recurring_membership_override`.
- **`category_id` is not the category of a split row.** While `is_split = 1` it holds the category from before
  the split, so a query about categories reads the allocations (see [Transaction splits](#transaction-splits)).

### Where a row came from

`import_batch_id` names the import card a row arrived on, for a file and for a sync.
`external_transaction_id` is the provider's id and `source_transaction_id` a file's (see
[external_transaction_id](#external_transaction_id) and [source_transaction_id](#source_transaction_id)).

**A row with neither a batch nor a provider id was entered by hand.** It is treated like any other: the rules
run on it when it has no category, and a later import or sync of the same charge recognizes it. It is not
flagged for review, since the person who would review it just typed it.

### content_hash

`content_hash` is a digest of the date, the amount and the description as the source gave it (`make_hash`). It
is how a charge is recognized when it arrives again, such as in a second import of a file.

- **Every writer uses `make_hash`.** A second implementation would give the same charge a different digest,
  and the match would silently never happen.
- **A change of date or amount restamps it.** Otherwise the row can no longer be matched to a later copy of
  itself. A rename does not, since the display name is not part of it.
- **An order imported from a marketplace is never restamped.** Its digest uses the order id, which cannot be
  rebuilt from the row, and the old one still matches its file.

### Amount and sign

`amount > 0` is money out; `amount < 0` is money in. Every source is converted to this when it is read.

A file can give the direction in three ways, and they do not agree about which way is positive:

- **A sign** follows the file's own convention, where positive is money in, so `-50.00` and `(50.00)` are
  money out. In a two-column file the column gives the direction and a sign reverses it, so a negative
  amount in the debit column is a refund.
- **A `DR` or `CR` suffix** names the direction. It wins over a sign and over the column the amount is in.
- **A direction column**, beside an unsigned amount, is the only one read when a file has it.

**An amount that is not well formed is refused, never guessed.** `1.234` is a different number with a decimal
point than with a decimal comma and nothing in the cell says which, so each data source states its separator
(`decimal_separator`). The separator belongs to the source and not to the ledger's currency, since one ledger
can receive files written both ways. A row blank in both amount columns is a real zero.

### Dates

`date` is when the charge was made, where the source says so, and the posted date otherwise. Every list,
report and total uses it, because it is the day a charge is remembered by and the month it belongs in.

`date_source` is `manual` once the user has changed `date`, and a data connection sending the row again then
leaves it, taking its other values. Accepting a provider's corrected transaction from *Data problems* takes its
date too.

`posted_date` is when the charge settled. NULL means the source gave one date without saying which it is, or
the charge has not settled. It is there because two sources often date one charge differently, so duplicate
detection accepts a match on either date. An account's balance also counts a row by when it posted.

- **A row with neither date is dropped.** A date taken from the import or the end of the window could not be
  told from a real one.
- **A provider's placeholder is not a date.** SimpleFIN requires the posted field, so a pending row carries
  `0` there, which would otherwise read as 1970.

### Finding rows by amount or month

- **A lookup by amount compares `ROUND(amount, 2)` and includes `trashed_at IS NULL`.** Both are needed for
  SQLite to use `idx_txn_amount_round`. Without it, a check run once per incoming row reads the whole ledger
  each time: 109 seconds against 1 on a large import.
- **A month is a range of dates** (`date >= first AND date < next`), so an index on `date` can be used. A
  `LIKE` or a function around the column reads every row.

### Editing amount and date

**Only a hand-entered row's amount can be edited.** A synced amount is written again whenever the provider
revises it, and an imported one would stop matching its own file. A split or reimbursed row is refused as
well: the parts and the claims were checked against the amount when they were saved and are not checked again,
so they would silently stop adding up.

A date can be edited on any row. Both edits restamp `content_hash` and owe a recurring rescan (see
[When a scan runs](#when-a-scan-runs)). An amount edit also runs the rules, since a rule can match on amount.

### Category provenance

- `category_source` records where the current category came from: `manual`, `import` (the file's own
  category), `rule`, `cleared` (the user removed the file's category), `enrichment` (a feature moved the row
  out of the totals), `split` or `refund`. NULL means nothing has set one.
- `category_overridden = 1` means automatic categorization must leave the category alone. It is set for
  `manual` and `split` only.

What each source allows is in
[How an existing transaction's category can change](#how-an-existing-transactions-category-can-change).

### How an existing transaction's category can change

| `category_source` | Locked | What can change it |
| --- | --- | --- |
| `manual` | yes | a manual edit, or a rule applied with hand edits overridden |
| `split` | yes | removing the split |
| `enrichment` | no | the feature that set it, or a manual edit |
| `refund` | no | its payment, or a manual edit, which ends the following |
| `rule`, `import`, `cleared`, NULL | no | any rule, or a manual edit |

- **Features own `split`, `enrichment` and `refund`** (`FEATURE_OWNED_CATEGORY_SOURCES`), and no rule takes them.
  A split's parts are stored nowhere else, and taking an `enrichment` category would count the money twice. The
  rule's name and tags still apply.
- **A row that a link keeps out of the totals is protected from a rule applied on its own, whatever its source**
  (`services/link_held_rows.py`), because a hand edit can make such a row `manual`. Unlinking it, or filing it in
  a counted category, releases it. *Run categorization* checks only the source.
- **A row a [reimbursement](#reimbursement-records) claims money in stays in the Reimbursable group, whatever its
  source.** A rule can move it to another category in the group. Removing it from the record releases it.
- **`import` is not locked.** A rule wins over a file's category on arrival, so one created later has to win too,
  or the result would depend on which came first.
- **A stored categorization is put back through `category_lock_for`.** Older ones locked `import` rows, and
  copying that lock would keep rules off the row for good.
- **`cleared` means the user discarded the file's category.** Rules can still set one, but the file's label is
  not used again. NULL could not show the difference.

**Running the rules again never removes a category.** A row that no rule matches any more keeps what it had, so
deleting an old rule does not uncategorize its history. Removing them is a separate choice, limited to the
transactions of the rule being edited or deleted, or of a money-movement type being removed. Each then gets what
it would have had without that rule: another rule's category, the file's, or none. The rule's tags and name are
taken back too.

### Name fields

- `raw_name`: the text exactly as the source gave it
- `merchant_name`: the cleaned name, where the source or the import supplies one. Rules match on it and
  `raw_name` together
- `display_name`: the name shown
- `display_name_source`: `manual`, `rule`, `import` or `enrichment` (filled from a source with more detail).
  NULL is treated as not manual

**Rules and duplicate detection never read `display_name`**, so renaming a row changes neither which rules
match it nor which rows it is compared with. Nothing automatic overwrites a `manual` name, except a rule the
user applies to existing transactions (see [Rules and hand edits](#rules-and-hand-edits)).

A separate check number, from a file or a provider, is added to `merchant_name` and `display_name` and not to
`raw_name`, so duplicate detection is unaffected. A provider's row keeps it when it posts or is sent again.

### import_evidence_json

The descriptive part of the original source row: the source's name for the account, its description, and
further text fields such as a memo or a reference. Duplicate detection, rules with `match_source_text`, the
ledger search and the transaction's Origin block read it.

- **It is a selection, not the whole row.** Ids and figures would add noise to the text matching. A connection
  names the fields it keeps; a file's are chosen by their headers, unless the user picked the columns.
- **Its shape is read by SQL** in the ledger search, so a change of shape changes that query too.
- A field can carry a role that keeps it out of duplicate matching; see
  [Evidence field roles](#evidence-field-roles).

### needs_review

`needs_review = 1` marks a row that arrived and has not been looked at. It is independent of categorization: a
row a rule categorized can need review, and a reviewed row can have no category.

- **Set on arrival**, by every import and sync, unless the row's owner has it switched off
  (`owner.flag_new_for_review`). A row with no owner is always flagged. Changing the switch, or an account's
  owner, changes no stored row.
- **Cleared when someone has plainly looked at the row**: a category set by hand, a split or a reimbursement
  saved, or a row marked reviewed. Automatic categorization never clears it.
- **Cleared on a row a pairing takes out of the totals**, such as a card charge linked to its Amazon order.
  The order carries the review. Undoing the pairing flags the row again only if it was flagged before.
- **A row is flagged later in two cases**: by a person, through the bulk editor, and when a source's new amount
  [changed its split or its claims](#when-a-source-revises-the-amount), whatever the owner's setting.
- A duplicate scan prefers to keep a reviewed row, and a row that arrived unflagged counts as reviewed.

### Pending rows

A pending row is replaced when its charge posts, so it is shown in lists and left out of totals. A list opened
from a figure leaves it out too, so that its rows add up to the figure.

**An import never sets a row aside as a copy of a pending one.** The pending row goes when the charge posts,
which would leave neither copy. The posted copy is imported and flagged, and resolving the flag keeps it.

### Trash and duplicate resolution

`trashed_at` marks a row as removed. It stays in `txn` until the trash is emptied, and **every query for the
ledger must leave it out**.

**Trash and restore through `trash_txns` and `restore_txns`** (`services/txn_trash.py`), never with an
`UPDATE`. A move changes what recurring detection reads, and these record the rescan it owes. Trashing a row
that is already trashed keeps its original `trashed_at`.

#### A possible duplicate

`suspect_duplicate_of` names the row this one may be a copy of, and `suspect_duplicate_reason` says how closely
their texts agree: `cross_account` (identical), `cross_account_fuzzy` or `cross_account_weak`. How a flag is
raised is in [Soft duplicates](#soft-duplicates).

- **Only an identical match is ever confirmed without the user**, when both rows are on one account or in one
  group, and not among repeats of one purchase, where only the dates tell the visits apart
  (`_ambiguous_among_repeats`). The other two always wait for a decision.
- **The user decides about the pair**: *keep* both rows, *reject* the new one, or *replace* the existing one
  with it. None of these says anything about the two accounts.
- **After a replace, the surviving row takes the other row's category**, fixed as a manual one, unless its own
  file is the only one of the two trusted for categories. A missing category is never copied.
- **A replace takes the split and the reimbursement claims too**, whichever file is trusted. It is refused when
  both rows have one, or when an Amazon order or a wallet payment counts the surviving row's money.
- **The reason says how the texts agreed when the flag was raised, not how the accounts are related now.** The
  relationship is worked out from the current grouping whenever it is shown, so merging or detaching accounts
  needs no backfill.
- **`suspect_resolved_at` is set by every resolution.** Resolving a row that has it succeeds, because another
  action may have cleared the flag first; resolving a row that was never flagged is an error.

#### Why a row left

`rejection_reason` is NULL for an ordinary delete.

- `duplicate_confirmed`: the row is a copy, and `suspect_duplicate_of` still names the one kept.
- `provider_removed`: the provider stopped reporting it. The Trash labels it, so it does not look like
  something the user deleted.

A live row always has NULL here, so a restore clears it.

`dedupe_resolved_by` records who confirmed a duplicate, which determines how it is undone:

| value | confirmed by | undone by |
| --- | --- | --- |
| `user` | a decision in the duplicate report | *Undo reject* in the report |
| `auto_merge` | an account merge | detaching the accounts |
| `auto_cross_source` | an exact match between two sources on one account, which no detach can separate | the duplicate report |
| `amazon_merge` | *Merge → keep one* in Amazon reconciliation | restoring from Trash |
| `amazon_discard` | *Discard* in Amazon reconciliation, which names no row kept | restoring from Trash |

- **A confirmed duplicate is not in the Trash**, except the two Amazon values. Its report is where it is
  restored from, and emptying the Trash would remove the only way back.
- **Clearing a card's duplicate report moves its confirmed duplicates to the Trash**, since the report they
  were restored from is gone. `auto_merge` rows stay, because a detach still restores them.
- **Deleting the row that was kept restores every copy of it**, however the copy was confirmed: the charge
  would otherwise be in the ledger nowhere. The copies are found through `suspect_duplicate_of`, so a deletion
  reads it before clearing it.
- **A row rejected at import is not a trashed row.** It was never in `txn`; its values are in
  `import_batch_duplicate`, and *Import anyway* on its card adds it (see
  [Duplicate detection at import](#duplicate-detection)).

## Categories

A row of `category` is a **group** (no `parent_id`) or a **category** inside one (a *leaf*). A group is a
reporting rollup; a leaf is what a transaction, a split part or a rule names. Backed up.

### Two levels

- **Only a leaf is assigned.** A label in a file, and a starter rule's target, are looked up among leaves only.
- **There are exactly two levels.** Reports roll a leaf up into its group and stop, so anything deeper would be
  counted in neither. Every write refuses a parent that is not an active group, and a group that still holds
  categories cannot be placed in another.
- **Names are unique among groups and among leaves**, ignoring case and spacing. A leaf and a group may share a
  name, because nothing looks a name up without knowing which it wants.

### What a group carries

- **A leaf's type is its group's** (`category_type`, `expense` or `income`). Moving the leaf or retyping the
  group changes the leaf with it, a deleted one included. Otherwise a group's total would stop equaling the sum
  of its categories (see [Reporting assumptions](#reporting-assumptions)). A NULL type inherits.
- **The group's `exclude_from_totals` wins over the leaf's**, so a leaf cannot put itself back into totals its
  group is left out of.
- **A category has no owner.** Personal or shared, essential or discretionary, is a tag on the group, the
  category or the transaction (see [Tags](#tags)).

### System groups

Luma files into three groups itself. Each is found by `system_key`, never by name, so a rename cannot lose it,
and none can be deleted or moved into another group, which would leave the next write to create a second one.

- **`Unassigned`** holds the categories an import created that nobody has placed yet. It counts in reports like
  any other group. It cannot be renamed.
- **`Transfers`** holds money movement Luma recognizes itself, such as a card charge matched to its order. It
  starts excluded from totals, and the user may change that, since nothing is computed from it.
  - **The two categories Luma files into have a key too**: *Money movement* and *Amazon purchase*. A row is given
    back only while it is still where Luma put it, so losing track of the category would leave the row excluded.
  - **They can be renamed, or moved to another excluded group, and not deleted** or moved to `Reimbursable` or a
    group that counts, because both records of one payment would then count.
- **`Reimbursable`** holds money owed back. Its exclusion is locked, because the outstanding balance depends on
  it (see [Reimbursable expenses](#reimbursable-expenses)).

### Seeding

**A new database gets groups and nothing else.** The groups are there so that *Group Imported Categories* has
somewhere to put labels. Starter categories and rules are added only on request, so someone bringing their own
categories has none they did not choose and no rule that changes their data. A later start creates a missing
system group and changes nothing the user has.

### Lifecycle flags

- **`import_pending`**: an import created the category and it is waiting in *Group Imported Categories*. Placing
  or deleting it clears the flag for good, so a category made by hand or recovered never appears there.
- **`set_aside`**: a waiting category the user chose not to place now. It is an ordinary category otherwise, and
  imports keep using it.
- **`is_active = 0`**: deleted. **Only deletion suppresses a label**: a later import leaves its rows
  uncategorized instead of creating the category again. Removing the category permanently ends that.

`import_source_batch_id` names the import that created a category, so undoing that import can remove it. It is
cleared once another import uses the label, and undo never removes a category that is placed or in use.

**Nothing that is live points at a deleted category.** A delete moves what pointed at it to the replacement, or
clears it when there is none:

- **Transactions** become uncategorized and keep their `imported_category`. They are unlocked either way, since
  a delete is not a judgment about any one of them.
- **A row a link or a payment owns** moves too and keeps its `category_source`, so a refund still follows its
  payment and an unlinked charge still gets back what it held. A delete is refused if it would put matched Amazon
  charges back into the totals.
- **What a link keeps to put back**, and the category chosen for Amazon charges, follow in the same way.
- **A split's parts** follow in the same way and the transaction stays split, because its parts are recorded
  nowhere else. The category from before the split is repointed too.
- **Rules**, those in the trash included, move to the replacement with the recurring series they define, or are
  deleted with them. A rule has to name an active category.
- **Other recurring series** follow their charges to the replacement. With none they are no longer limited to a
  category; left on the deleted one they would match nothing, and their charges would be proposed again as new.
- **Category choices saved in a data source or an import card** are category ids inside JSON (`column_map`,
  `config_snapshot`), which no foreign key reaches.

**A deleted group is removed outright**, since it is not a label to suppress. Its categories are deleted as
above and move to `Unassigned`: with no parent they would read as groups, and their labels would no longer be
suppressed.

**Recovering a category** returns it to its group, or to `Unassigned` if the group is gone. It does not take
back the transactions the delete cleared.

**Anything that removes a category for good has to count split parts as use.** The foreign keys clear a
reference instead of refusing, so money filed in a missed one becomes uncategorized with nothing on screen
saying so. The empty-category cleanup also counts the category a split had before it was split; the counts on
the Categories page and in the delete confirmation do not, since they say what is filed there now.

## Tags

A tag is a label that cuts across categories. `tag` holds its name, color and order. A transaction's **effective
tags** come from four places, and every filter, report and list uses them:

| Source | Table |
| --- | --- |
| the transaction, added by a rule or by hand | `txn_tag` |
| its category | `category_tag` |
| its category's group | `category_tag` |
| its account, or the group's main account | `account_tag` |

All are the source of truth and backed up.

- **`txn_tag` keeps the rule's part and the user's part separately** (`rule_present`, `manual_state`), so running
  the rules again never undoes a hand edit.
- **Removing a tag by hand blocks it on that transaction, whatever its source** (`manual_state = -1`). Only
  applying a rule that adds the tag, with hand edits overridden, clears the block.
- **A merged account's own tags are unused while it is merged** and apply again when it is detached. Tags copied
  to the main account during the merge belong to that account and stay.

## Filtering transactions

One set of filters narrows the transaction list, every summary and chart, the CSV export and "select all
matching". A total and the list it opens have to hold the same rows, and a bulk action has to change exactly the
rows that were counted.

### Filter exclusion ("is not")

- **Within one filter the chosen values OR; across filters everything ANDs.** Exclusions each remove their own
  rows.
- **A row the include form would not match survives the exclude form.** "Not Groceries" keeps uncategorized
  rows. SQL's `NOT IN` drops them, since a comparison with NULL is unknown, so exclusion is always built as the
  negation of the include form (`negate_membership`).
- **A bucket such as *Uncategorized* or *Unassigned* is a value like any other**, so excluding it removes the
  rows it names.
- **A tag filter reads effective tags** (see [Tags](#tags)), so "not Business" also drops a row that has the tag
  only through its account.

### Filter facets

A *facet* is one kind of filter: account, category, owner, payee, tag or attribute. Each is declared once in
`services/transaction_facets.py` and once in `lib/filterParams.js`, and every endpoint takes the whole set.
**An endpoint that does not know a filter does not fail; it answers unfiltered**, and its total stops matching
the list it opens.

- **Only a bulk selection refuses a filter it does not know.** Every filter narrows, so dropping one there would
  change more rows than were counted. Elsewhere an unknown parameter is ignored.
- **Two ways of naming the same thing are one facet, and they OR.** Account by name or by type, category or
  group, payee by name or by fragment. As two facets they would AND and match almost nothing. An account type
  also covers an account added later.
- **A payee fragment is compared with the name the row shows**, so every row returned shows why.
- **The slice a drill opens is a scope, not a chosen value.** It ANDs with the page's filters
  (`group_id`, `category_id`). As one more value it would OR, and the list would hold more than the figure that
  opened it. The same holds for the tag report's exact set of tags and the Transactions toolbar's filter
  (`require_all_tag_ids`, `require_all_attribute_ids`).
- **A report compares the amount filter with each split part**, because parts are what it counts. The unscoped
  list compares the whole transaction.
- **The CSV export is the list**: the same filters, rows and order.

### Attributes

An attribute is a yes-or-no property of a transaction, such as having an attachment, belonging to a recurring
series or needing review. Most match a marker shown on the row and use the same name.
`services/transaction_attributes.py` holds the list.

- **A relationship is one attribute covering both sides**: the expense and its repayment, the payment and its
  refund.
- **"Is not X" returns every row that is not X**, so no attribute may be unknown for a row.
- **An unknown attribute is ignored**, so an old link still narrows by the rest.
- **Recurring is an attribute, not a tag**, because values within a facet OR: "Business" and "Recurring" together
  have to mean both.

## Rules

A rule matches transactions by merchant text and optional limits, and gives them a category, a new name, tags,
a recurring series, an alert, or any combination.

| Table | A row is | Kept |
| --- | --- | --- |
| `category_rule` | a rule, live or in the trash | source of truth, backed up |
| `rule_tag` | a tag a rule adds | source of truth, backed up |
| `rule_alert_hit` | a transaction a rule's alert caught when it arrived | source of truth, backed up |
| `rule_overlap_dismissal` | a checkup finding the user dismissed | source of truth, backed up |
| `rule_conflict` | two rules seen competing for a transaction | derived, not backed up |

**Every condition and action is declared in `services/rule_fields.py`**, because several places have to
consider all of them and one that misses a new one fails quietly. `tests/test_rule_fields.py` fails until a new
one is declared and has a case for each of those places.

### The matcher

The matcher is the set of conditions that select transactions: merchant text, owner, account, account type,
amount range and direction. Amounts are compared without their sign; direction limits a rule to debits or
credits.

- **Merchant text is a set of alternatives and a set of filters.** At least one alternative and every filter
  must appear, in any order and ignoring case. Alternatives let one rule cover the several descriptions one
  payee arrives under. They all share the same filters; a filter for only one of them needs a second rule.
- **Rules match the names as they arrived** (`merchant_name` and `raw_name`), never `display_name`. That holds
  what a rule or the user last wrote, so matching it would let one rule match another's output, and a second run
  would give a different result from the first.
- **`match_source_text` also matches the text the import captured** (`import_evidence_json`), without the
  source's name for the account. Every path that applies rules has to supply that text, or the result depends on
  how a row arrived.
- **A list that is too long is refused, not shortened** (`MAX_MATCH_CLAUSES`). Dropping a filter would store a
  broader rule than the one written.
- **A matcher an older version cannot read must match almost nothing there, never more than was written.** This
  is why alternatives are stored under different JSON keys from filters alone.
- **A rule with no text needs an owner, account or account type**, or it would match the whole ledger.
- **An owner limit names a person**, never [Shared](#owners). An account limit covers the account's group.
- **An account type limit reads the account**, not the batch's `source_kind`, which older batches do not have.

Changing an account's owner or type can change which rules match its transactions (see
[Changing an account's settings](#changing-an-accounts-settings)).

### One rule per matcher

**At most one live rule has a given matcher.** With two, row order would choose between them, and editing one
would leave the other running. Priority is not part of the matcher, since it does not change which transactions
match.

The schema does not enforce this. Every write that creates a rule, changes its conditions or brings one back
checks `live_rule_with_matcher`. When another rule has the matcher, the new one is:

- a **duplicate**, which adds nothing and is not written
- **mergeable**, when it only adds what the other rule lacks
- a **conflict**, when the two disagree on a category, name or alert message. The user resolves it; it is never
  merged.

A merge keeps the surviving rule's priority, because bulk creation sends the default and would reset one the user
set. When an edit merges a rule away, its recurring series moves to the surviving rule, unless that rule has its
own.

When a removed account's transactions move to another account, its rules move too and can meet a rule already
there. Nobody is asked at that point, so a conflict keeps the rule already there and puts the moved one in the
trash.

### Precedence

When several rules match, precedence ranks them. `rule_specificity_order_sql` is the only definition, and
everything that ranks rules uses it, so a preview or the checkup cannot disagree with an import.

1. **Priority**, set by the user. The other terms are inferred, and inference fails where neither text contains
   the other: "electronic payment" and "northgate" both match "NORTHGATE MUTUAL ELECTRONIC PAYMENT", and the
   longer one is the generic one. Priority outranks everything, so a low rule loses even to a broader one.
2. **Limits**: owner, then account, then account type, then none.
3. **Text length.** Longer text containing shorter text matches fewer transactions. An alternative makes a rule
   broader, so only the shortest one counts, with every filter.
4. **Amount range**, narrower first. `>= 3000` beats `>= 300`, which counting bounds would not show.
5. **Direction**: debits or credits before both.
6. **Rule id**, so that a tie always has the same result.

**A priority change is applied at once** to the transactions the rule matches, keeping hand edits. If it waited
for the next run it would appear to have done nothing.

### How matching rules combine

Every matching rule contributes. Precedence picks a winner for each action separately:

| Action | Comes from |
| --- | --- |
| Category | the first matching rule that sets one |
| Name | the first matching rule that sets one, which can be a different rule |
| Recurring series | the first matching rule that has one (see [Rule-backed series](#rule-backed-series)) |
| Tags | every matching rule |
| Alert | every matching rule, for a newly arrived transaction only (see [Rule alerts](#rule-alerts)) |

So which of two rules wins matters only where both set a category, a name or a series and the results differ.
Deleting a rule is a different matter: its tags, alert and series go with it even where it never won.

### Rules and hand edits

**A rule never overwrites a field set by hand, and everything else it does still applies.** The winner is chosen
first, ignoring hand edits, so a protected field is left alone and not passed to the next rule. A category owned
by a feature or held by a link is protected in the same way. Tags still apply, except one removed from the
transaction by hand.

Applying a rule to existing transactions can override hand edits when the user asks for it, but never a category
that a feature owns or a link holds.

`decide_rule_effects` makes this decision, and every path that applies rules writes only what it returns.

Three policies were weighed, and each has a fair case:

- **Skip the field** (in force). Mistakes show and correct themselves: an unwanted rename or tag appears on the
  row, and removing it by hand protects it from then on. The cost is that a row someone reviewed can still gain a
  rename or tag they did not anticipate.
- **Skip the row on any hand edit.** A hand edit shows that the user has looked at the row and may have settled
  other fields too, so rules leave it alone entirely. Predictable, but a rule written later never reaches the
  row, and the omission shows nowhere: a tag report quietly comes up short. "Any hand edit" also needs a
  definition (category, name, tags, notes, a split, a duplicate decision), and each field counted widens what
  rules silently stop reaching.
- **Skip the rule** whose actions touch a hand-set field. Whether a rule reaches a row then depends on what else
  the rule does: adding a category to a tag-only rule would stop it tagging hand-categorized rows. And a skipped
  rule hands its other fields to a lower-precedence rule, so editing a row's name could change its category,
  unless the skipped rule still wins and writes nothing.

Adopting another replaces the body of `decide_rule_effects`; its inputs carry what each policy needs.

### Rule checkup

The checkup reports rules that may not do what the user expects. Each kind of finding is described in
`services/rule_overlaps.py` and `services/rule_range_drift.py`.

- **A pair is a problem when its winner is arbitrary and changes the result**: amount ranges that partly overlap,
  texts where neither contains the other, or rules equal on everything but id. One rule inside another is not a
  problem, since the narrower one is meant to win.
- **A different priority settles a pair**, because it is the user's answer. The exception is a narrower rule with
  the lower priority. It is still reported, because the priority is more often on the wrong rule than intended.
- **An arbitrary winner that changes the result cannot be dismissed.** Anything else can. A dismissal covers the
  situation as well as the pair, so the finding returns when the situation changes.
- **A rule is offered for deletion only when that changes no transaction.** Both rules must take the same
  actions, neither may have a recurring series, and the other must match everything this one does. For rules that
  do not nest, that last part is judged from the ledger so far.
- **A charge just outside a rule's amount range is reported**, because a bill that grows past the limit loses its
  category and its place in the series with no other sign. Widening the range moves the limit and applies the
  rule in one transaction.
- **Conflicts are also recorded when rules are applied**, so they show without a checkup. A new path that applies
  rules records them too (`services/rule_conflicts.py`). Each is tested again when read, so fixing a rule clears
  it.

### Rule alerts

An alert creates a task when a matching transaction arrives. It is for activity that should not happen, such as a
charge from a cancelled merchant. A charge on a closed account needs no rule (see
[Closing an account](#closing-an-account)).

- **An alert records an arrival, not a match.** Every path that brings in transactions calls `record_arrivals` in
  the same database transaction. Applying rules to existing transactions never does, or saving an alert would
  report the account's whole history. A transaction entered by hand is not an arrival.
- **Editing the rule keeps what it caught; turning the alert off clears it.** Turned on again, it starts from the
  next arrival.
- **What it caught is backed up**, because nothing can work it out again.
- **Under the owner lens, the count covers that owner's transactions**, whoever the rule is limited to.

### Rule use, trash and cleanup

- **`last_effect_date` is the date of the newest transaction the rule had an effect on**, not the day it ran, and
  it only moves forward. Running the rules again therefore does not make an old rule look used.
- **Every action counts as use**, including an alert and a charge in the rule's series. So does winning a
  transaction whose category is protected. In an ordinary run, a rule that always loses is unused.
- **`deleted_at` puts a rule in the trash.** It stops matching and no longer holds its matcher. It keeps its
  tags, and its series is stored with it (`trashed_series_json`), since the name, cadence and removed
  transactions are the user's. It cannot be restored while a live rule has its matcher.
- **Cleanup trashes unused rules the user has reviewed** and leaves their categories in place unless asked.
- **`is_managed` marks a rule Luma maintains.** Cleanup and the checkup skip it.

What happens to a rule when its category is deleted is in [Lifecycle flags](#lifecycle-flags).

### Creating rules

Every path that creates a rule uses `create_rule_core`, which checks the matcher. Rules change transactions, so
rules created in bulk are reviewed before any is written (see [Rule suggestions](#rule-suggestions)).

### Rule suggestions

A suggestion proposes a rule for a merchant from the categories its files gave it. **Only a file's category can start
one.** Rows the user categorized by hand add weight to a category the file already used for that merchant, and never
propose a new one, or keeping one exception would suggest a rule for it.

A review covers one batch, one data source, or every batch that uses its file's categories. Its decisions are stored
with what it covers: in the batch's `config_snapshot`, the source's `column_map`, or `import_workflow_state`.

**When owners file one merchant differently, each owner gets a suggestion limited to them.** Rules limited to an owner
count towards this, so accepting one owner's suggestion does not turn another's into a rule for everyone. A rule in the
trash does not count. [Shared](#owners) gets one for each account, since a rule cannot be limited to Shared.

**The owner filter only hides suggestions.** They are always worked out from every owner's rows, because whether a
merchant is split by owner is part of a suggestion's id, and decisions are stored by that id. A suggestion for everyone
is shown with its full count, since accepting it makes a rule for everyone's rows.

**When one merchant has several file categories, they are resolved together.** Each row ends as one of these:

| Category chosen for the row | Result |
| --- | --- |
| the category of the accepted rule | the rule claims it |
| another category, different from the file's | `manual` |
| the file's own category | stays `import`, so a later rule can still claim it |
| none | `cleared` |

Rejecting a suggestion settles its rows the same way and leaves `manual` rows alone. A row can also be given another
file category, which keeps it `import` and so keeps it counting towards suggestions.

**A suggestion is worked out again from the ledger on every read, unless it has been split.** Editing its matcher, or
accepting it for some of its rows, divides the rows in a way that could not be worked out again. Each part then owns
its rows, and they are left out of every other suggestion until it is decided (`partition`).

- **Accepting applies the rule to the suggestion's own rows only.** The entry then owns that rule. Taking the decision
  back restores the rows and puts the rule in the trash if the review created it.
- **A review action changes rules, transactions and review state in one transaction**, and its undo reverses all three.
  No route writes review state on its own.
- **Deleting a transaction for good removes it from every review that names it**, and removes an entry left with no
  rows, whose count, report and undo would all be empty. The rule it created stays. Trashing is not deleting.
- **Clearing decided suggestions can be undone, and changes no rule or transaction.**

## Recurring series

A recurring series (`recurring_series`) is an obligation whose charges repeat on a schedule: a subscription, a
bill, a periodic tax. It has a cadence, an expected amount, a next due date and a status.
`txn.recurring_series_id` links a transaction to its series. That link is derived: a scan rewrites it, so
nothing else may set it as a lasting choice.

Detection is in `backend/services/recurring_detection.py`.

### Identity and grouping

- **A series is one payee, category and direction of money.** One payee can bill for several things, and
  category separates them. Where two subscriptions share all three, their price points separate them
  ([Amount](#amount)).
- **The payee is the name the transaction shows**, so renaming a merchant's spellings to one name groups them.
  A series follows its transactions through a rename.
- **Regular timing is what makes a series.** A payee with many irregular charges gets none, whatever its name.
- **A payee that has gone quiet gets no new series.** Read at a longer cadence, the same old charges would
  look current, so a stopped monthly charge would come back as a semiannual one.
- **`name_source` records whose the label is.** A `detected` label follows the charges. A `user` label was
  typed, and no scan changes it. A rule-backed series is named from its rule and a transfer from its accounts.
  The label never affects matching.

### Amount

- **`amount_mode` is `variable` or `fixed`.** A `variable` series ignores amount, because a bill recurs on
  schedule while its amount moves. A `fixed` one takes only charges near its price. The detector uses `fixed`
  only where price is all that separates two series of one payee.
- **The *Amount* button sets the mode on any series except a rule-backed one**, whose rule holds the amount
  limits.
- **`amount_min` and `amount_max` are derived** from the charges the series holds. `expected_min` and
  `expected_max` are the user's, take precedence, and are never rewritten.
- **`expected_amount` is the median charge.** For a transfer it is a magnitude, since the accounts carry the
  direction.
- **A `fixed` series also takes charges slightly outside its range**, so a price rise stays in the series that
  should report it.
- **A range is extended to a new price, never moved to it.** Every scan matches the series again, so a range
  moved to the new price would drop the earlier charges.

### Membership

- **A transaction belongs to at most one series**, and `occurrence_count` is the number linked.
- **A series takes one charge per date**, the one closest to its usual amount. A real double charge is a
  question for duplicate detection.
- **A second record of counted money belongs to no series.** An Amazon order's card charge is one: the order
  carries the series.
- **A scan reads about 25 months.** Older charges drop out of an active series. An ended series keeps the ones
  it has.
- **Removing a transaction is remembered** in `recurring_membership_override` and applied on every scan.
  Nothing can be forced in: a charge that only shares a payee, such as a late fee, would distort the series.
  One that belongs is brought in by correcting its name or widening the rule.

### Curation and lifecycle

- **A detected series is the detector's until the user acts on it.** Each scan deletes and rebuilds it with a
  new id, so anything that has to last is keyed by its identity: payee, category, account and, for a `fixed`
  series, price.
- **Confirming, editing, ending or rejecting a series, or removing a transaction from it, makes it the
  user's.** A scan then updates its amounts and dates but never its cadence, and does not propose another
  series over it. A blank category or account on either side counts as a match, since a series rejected while
  uncategorized has to stay rejected once its charges are categorized.
- ***Back to suggested* returns a detected series to the detector.** One with a removed transaction is kept as
  it stands, since rebuilding it would put the transaction back.
- **`suppressed` means it was never recurring.** The series holds no transactions and stays on record so it is
  not proposed again. `suppressed_member_ids` records what it held, which cannot be worked out again later.
- **`ended` means it was real and has stopped.** It keeps its transactions and is not forecast. A charge on or
  after its frozen due date makes it active again. Only the user ends a series.
- **`created_at` is when the series was first detected**, not when it was last rebuilt.

### Rule-backed series

A rule with `is_recurring` set has a series whose members are the transactions the rule matches.

- **A rule's series comes first.** No other series takes a transaction it matches. Where two recurring rules
  match one transaction, rule precedence decides, so its category and series come from the same rule.
- **Ending the series leaves the rule recurring**, so a later charge can resume it.
- **Rejecting or deleting the series turns the flag off.** A rule with no other action goes to the trash with
  its flag still on, so restoring the rule brings the series back.
- **Deleting the rule or turning off its flag removes the series.** Merging the rule into another moves the
  series to the surviving rule, unless that rule has its own.

### When a scan runs

- **Any write that changes what a series is read from owes a rescan**: a category, name, date, amount or trash
  state, transactions added or removed, or a link that makes one a second record. `owe_recurring_rescan`
  covers the payees touched, including the one a renamed transaction left. `owe_full_recurring_scan` is for a
  change no list of payees can name, such as which account a transaction resolves to or which categories are
  money movement. `test_recurring_rescan_on_edit.py` fails for a writer that owes nothing.
- **The debt is recorded in the write's transaction (`recurring_rescan_owed`) and settled after it commits**,
  because a scan inside the write would hold the write lock for all its reading. A scan that fails leaves the debt for the next one.
- **An overdue debt is retried when the app loads, and Tasks reports it**, since series and findings are out
  of date until it is settled.
- **A full scan, covering every payee, runs about once a day**, when the app loads.

### Money movement and transfer pairs

**Money movement is money that did not enter or leave the household**: any category excluded from totals,
except under Reimbursable, whose money did. Everything that asks this uses `money_movement_sql`. Reports ask
whether a transaction counts, and read the exclusion alone.

A recurring transfer between two tracked accounts is one series holding both sides. `account_id` pays and
`counterpart_account_id` receives.

- **The two sides are matched by amount, category and date, never by name**, because two banks describe one
  transfer differently.
- **A transfer has both sides or neither.** Removing one side from a series removes the other.
- **A transfer takes its transactions from any series matched by name**, which would be reading one payment's
  two descriptions. It does not take them from a rule-backed series.
- **A tie is left to the user, from either side.** When candidates are equally close in date, or two payments are
  equally close to one receipt, none is paired and the review asks. `transfer_pair_decision` keeps the answer until it is taken back or one of its transactions is purged.

One obstacle, tracked in [`backlog/recurring-detection.md`](backlog/recurring-detection.md): a pair that
does not recur is shown nowhere, because pairs are not stored.

### Signals

Upcoming, missed, new and changed-amount findings are derived on read.

- **Only a series the user has accepted is forecast or reported missed or changed.** A suggestion raises only
  *Newly detected*. An upcoming charge is never a task.
- **A charge is late by the data, not the calendar.** Lateness is measured from the newest transaction on the
  series' account, so a month without an import reports nothing.
- **A closed account's series raises nothing due after the closing date.**
- **A changed amount is judged against earlier charges**, since the stored range already includes the new one.
  A change that has already repeated is not reported again.
- **The charge from a year earlier is shown, not judged.** On a varying bill the finding quotes it, so a
  seasonal rise can be recognized. Hiding a finding that matches last year would also hide a real price rise.
- **What dismissing a changed amount does depends on how steady the earlier charges were**, not on
  `amount_mode`. With steady amounts it settles that charge only. Otherwise the amount becomes part of the
  accepted range. A one-off dismissal leaves the charge out of later comparisons.
- **Several missed charges in a row suggest that a series has ended.** The finding offers to end it and
  changes nothing itself.

`recurring_signal_dismissal` stores dismissals, shared by all users. It also holds those of rule checks and
balance findings. A backup carries it with the series, removed transactions and transfer answers, but not the
rescans owed.

## Import batches and data sources

- **`csv_import_profile`** is a data source: how to read one kind of file, and what the user chose for it.
- **`import_batch`** is one import, and the unit Undo works on. It is shown as a card in the import history. A
  connection's syncs write batches too (see [Sync import cards](#sync-import-cards)).

**A batch records choices as they were for that file.** The source's settings can change afterwards, and undo and
review need the ones the rows were read with. `config_snapshot` holds them as JSON: the column mapping, the account
and category choices, the formats, and the counts of what happened (`import_summary`).

- **`status`** is `completed` or `undone`. An undone batch stays as a row, without its transactions, and no longer
  counts as an import of its file.
- **`file_content_hash` with `status` is the guard against importing a file twice.** It is NULL for a sync, for
  a marketplace import, which keeps its files' hashes in `config_snapshot`, and for a file whose every row was refused, so that the file can be imported again once the cause is fixed. For the same
  reason such an import does not prove a source to a [watched folder](#watched-import-folders).
- **`source_kind`** names an importer other than the ordinary CSV one: a marketplace, PayPal, or a connection's sync.
  NULL is an ordinary file.
- **`txn.import_batch_id` is how the ledger knows a row was not entered by hand**, so a batch is never deleted while
  it has transactions.

**A file that offered any rows keeps its card.** A corrected amount or a refused row is recorded nowhere else.

### What a batch counts

Every row a file offered is counted once, as one of these, and `row_count` is their sum:

- **imported**: added to the ledger. It falls when the row is deleted for good.
- **`skipped_count`**: refused for a reason other than duplication, including rows of an account set to Skip.
- **`deduped_count`**: refused as a duplicate and listed in the duplicate report. It never counts a row the report
  does not hold, except after the report is cleared, when the card stops showing it.
- **`ignored_count`**: the source [restating its own earlier import](#restatements-of-an-earlier-import). These are
  counted and not listed, because the transaction already in the ledger is the record.
- **`updated_count`**: corrected a transaction already held. The transaction does not show that it changed, so the
  card is the only record.

**Deleting imported transactions for good goes through `delete_transactions`** (`services/import_batch_totals.py`),
or the card goes on counting rows that no longer exist. It finds the per-account count to lower by the source
account the row arrived under, since the row may have moved to another account since.

### Rejected rows

`import_batch_rejected_row` holds one row per refused line, as written, with the date, description and amount as far
as they could be read. An uploaded file cannot be read again, so this is the only answer to what a file left out.

- Every kind of refusal is recorded, including rows of an account set to Skip. Duplicates have their own report.
- **The record is capped for each batch and the counts are not**, so the report says when it holds only some of the
  rows. The rows that indicate a problem are kept first.
- Trailing text that looks like a footer is one row naming the range.

### What a batch covers

`covers_start` and `covers_end` are the span of transaction dates the file carried, which the import history orders
and groups by. They are written with the batch, because coverage is a property of the file: trashing one of its rows
later does not change what the file contained. `covers_source` says where the span came from:

- `statement`: the period a statement declares, which wins where there is one
- `rows`: the dates of the transactions and duplicates. A file whose every row was a duplicate still covers them.
- `items`: a marketplace items file still waiting for its orders, dated by its items

All three are NULL for a file with no such dates, and the history then places it by when it was imported.

### Clearing a card's stored detail

The duplicate report is the largest thing the import history stores, so it can be cleared together with the rejected
rows (Settings → *Database* → *Import storage*). `detail_cleared_at` marks the batch, which tells a cleared card from
one that refused nothing. **Only those records go.** Everything else on the batch is still read elsewhere, by the
duplicate file guard, by duplicate detection, or by a later import (`services/import_detail_storage.py`).

### Zero-amount rows

A `$0.00` row is usually a placeholder for a pending charge. **It is kept only where refusing it would lose the
charge**: where the provider later revises that row and ignores a revision to one Luma does not hold. A source whose
zero is a finished record, such as an Amazon order paid by gift card, keeps it too.

Each source declares which it is, and there is no default, because the answer for one source says nothing about the
next. What each declares and why is in `building-a-connector.md` → *Zero-amount rows*. A refused one is a rejected row
like any other.

### One ledger currency

`txn.amount` stores no currency, so the ledger holds one, and which one is a setting shared by everyone
(`services/ledger_currency.py`). Two currencies saved together could not be told apart, and both would join every
total.

- **A row is tested against the ledger's currency, never against the default one.**
- **Changing the setting converts nothing**, so it needs a confirmation once the ledger holds transactions.
- **Rows in another currency are refused and reported.** Some providers state the currency for an account and others
  for each transaction, which decides whether the warning names the account or the rows
  (`building-a-connector.md` → *Currency*).
- **`connection_account.provider_currency` is what the provider states for the account**, and NULL means it states
  none, which is accepted. An account in another currency receives no rows, and has to claim no coverage either.
- **A file can state the currency in a column.** A blank cell is taken to be the ledger's.

### Data sources

- **A source's name is unique** after trimming and ignoring case.
- **`header_fingerprint` is the column layout of the last file imported through the source**, and a file with the same
  layout is matched to it. An import that takes at least one row rewrites it, so a column the vendor adds is learned
  once. An import whose every row was refused does not, since it does not show that the mapping reads the layout. A
  source with no layout yet is matched by `filename_pattern`. PayPal is recognized by its content instead, since one PayPal source
  takes two file layouts.
- **`column_map` holds more than the columns.** It is JSON, and also holds the category choices for the file's labels,
  the source's [rule suggestion](#rule-suggestions) review, and the account map: for each value in the file's account
  column, the account it goes to or that it is skipped. An import saves the map and the data source editor changes it. A
  watched folder can use only values that have an answer there.
- **`amount_convention` says where the direction of an amount is**: in its sign (`single_signed`), in separate debit
  and credit columns (`two_column`), or in a direction column (`single_unsigned`). See
  [Amount and sign](#amount-and-sign).
- **`enrich_from_source` adds the detail of a refused duplicate to the transaction it matched**, without asking. It is
  for a source trusted to describe a charge better than the one that arrived first, and each addition can be undone
  from the duplicate report.

### Categorization at import

The first of these that applies sets the category:

1. **The category the user chose for the file's label** while setting up the import. It counts as a manual edit.
2. **A rule.** The file's label then creates no category, which would be left empty.
3. **The file's label**, if the batch uses the file's categories.
4. Otherwise the row is uncategorized.

- **The order in which a rule and a file arrive never decides the result.** File categories are a starting point for
  rows the rules have not claimed, so turning them on or off for a batch later follows the same order, as does every
  later pass (see [How an existing transaction's category can change](#how-an-existing-transactions-category-can-change)).
- **`use_imported_categories` is set on the source and again on each batch.** It can be limited to some owners or, for
  an account with no owner yet, to that account. A user preference sets how a new source starts.
- **A label matches a category and never a group.** With no match, the category is created under `Unassigned`.
- **A label whose category was deleted creates nothing** and leaves the row uncategorized, so that a deletion holds
  when the file is imported again. One that was only set aside is still used.
- **Labels that mean uncategorized**, such as `Unassigned`, create no category.
- **`imported_category` keeps the label**, whichever category wins.
- **`category.import_source_batch_id` is the batch that created a category**, kept only while no other batch uses it,
  so that undoing the batch can remove it.

## Duplicate detection

The same charge often arrives more than once: a file is exported again with an overlapping range, or two sources
describe one account. Detection happens in two places, and which one catches a row decides what the user sees:

- **While importing**, a row that is certainly held already is **refused**. It never enters the ledger.
- **After importing**, a row that may be a copy of one from another source is **flagged** and stays in the ledger
  until someone decides ([Soft duplicates](#soft-duplicates)).

Refusing a real transaction is the worse mistake, because nothing in the ledger shows that it is missing. A
match on a looser date or wording flags and does not refuse.

All of it is in `backend/services/duplicate_detection.py`, whose docstring has the order of the rules. A file import
and a sync run the same rules.

### What refuses a row

Only transactions held before the import count. **Repeated rows within one file are all imported**, since a source
does not list one charge twice.

- **The source's own id** is tried first (see [source_transaction_id](#source_transaction_id)).
- **Coverage**: the date is in a range that an earlier import covered for the same source account.
- **An identical row**: the same date, amount and payee.
- **The trailing days** of an earlier import, matched one-to-one (see [The terminal window](#the-terminal-window)).
- **Similar text** with the same date and amount.

When several apply, the report gives coverage as the reason, so that a file imported again reads as one story.

**An account's name in a file identifies it only within limits.** Two banks can each export a "Checking". A
matching name means the same source account only within one data source, or where both were filed on the same account
or [linked group](#accounts).

**A sibling's history does not refuse a row.** Accounts in one group can be different real accounts:

- Coverage from another source counts only if it was claimed for the receiving account itself.
- Trailing days and similar text reach the rest of the group only once the receiving account holds transactions, or
  when a connection's account was mapped onto it.
- An identical row elsewhere in the group refuses only when the import created the account in that group, or a
  connection's account was mapped to it. Otherwise it is imported and flagged.

**A named payment on a covered date is imported when nothing in the ledger matches it.** The earlier import never
saw it: a payment made from a wallet's balance reaches no bank. A row with no name is refused on coverage alone.

**A connection's own coverage never refuses its rows.** A late charge inside the range is new, because the claim is
"everything the provider has reported is here", not "nothing more will arrive".

**Either of a row's two [dates](#dates) can match**, here and in the comparison after an import. Only an identical row
is found by `date` alone.

**Two different check numbers are two checks**, however alike the rows are.

**A verdict lasts as long as what it rests on.** When the import a row was refused against leaves the ledger, the
row is judged again, and imported if nothing else accounts for it. The same happens when the account holding the
match is deleted with its transactions, and a row removed as a confirmed duplicate of one of them is restored.
Neither happens for a match that was already in the Trash, because that was a decision about the transaction.

### The duplicate report

A row of `import_batch_duplicate` is one refused row of a batch. The transaction it would have been is nowhere else,
so *Import anyway* and a new judgement both work from this record. Backed up.

- **`values_json`** is the row as the file had it, and **`txn_payload_json`** the transaction it would have become.
- **`matched_transaction_json`** is what it matched: one transaction, or for a coverage refusal the range and the
  candidates found in it.
- **`review_substate`** is set when the refusal is worth checking: nothing was found on the covered date
  (`no_match`), the match is days away (`matched_near_date`), or another row was given that transaction
  (`contested`). NULL means settled, not unclassified.
- **`reviewed_at`** is when someone marked it as reviewed, and does not change the sub-state.
- **`enriched_*`** record the detail the refused row added to its match, which is how it is undone. NULL means it
  added nothing.

**A report gives each existing transaction to one row** (`services/duplicate_pairing.py`). More rows than
transactions can mean that a real one was refused, so a row left over asks for review. This never changes what was
refused.

### Restatements of an earlier import

A source exported again repeats rows it has already sent. Such a row is a **restatement**: it is counted in
`ignored_count` and leaves no report record, because the transaction in the ledger is the record.

A row is one only when there is nothing to ask about it:

- it was refused by the same source account's own coverage, or its id matches a held row with an equal amount
- it has no `review_substate`
- it added no detail to its match, since that record is needed to undo it

### source_transaction_id

`txn.source_transaction_id` is the id a file gave the row. NULL means the file had none. It is not unique, and
means something only within the data source that issued it, which is the source of the row's batch
(`services/source_transaction_ids.py`).

- **The same id is the same transaction**, whatever else differs. An equal amount is a restatement, a different
  amount corrects the held row in place, and a pending row settles in place. Where several held rows share the id and
  none has the amount, nothing is changed and the report shows it.
- **Different ids from one source are two transactions**, however alike they look.
- **A row without an id never clears one**, so files with and without the column can be imported in any order. A held
  row with no id takes the one on the row that matches it.
- **A source's id also applies to a row that came from elsewhere**, once the source has clearly repeated that row
  and been refused. It can then confirm the row, and never correct it: another source wrote the amount, so a
  difference goes to the report.
- **Only PayPal's ids can rule out a row from another source** (`REFUTES_RESTATED_SOURCE_KINDS`). PayPal keeps one
  id through every status. Another source might give one transaction a second id, and ruling it out would import a
  copy.

### Coverage

Coverage is the range of dates for which a source has reported everything it had. **Never claim more than was
received**: a range nobody fetched refuses real transactions.

- **A file claims a range for each account in it**, on `import_batch_account`.
- **A connection claims one range for each account**, on `connection_account`, and none on its import cards. One
  sync brings scattered changes and not a range, so only the whole run of syncs can make the claim
  ([History and coverage](#history-and-coverage)).

A row of `import_batch_account` is one source account in one batch. Backed up with the batch.

- **`csv_value`** is the name the source used for the account, empty for a file that names none.
- **`account_id`** is where its rows were filed. Moving the transactions later does not change it. NULL means they
  were not imported or the account is gone.
- **`was_skipped`** marks an account whose rows were left out, which covers nothing.
- **`terminal_date`** is the newest date on any dated row of the account, including rows that were left out, because
  the source had reached that date. NULL on a sync card, as are both coverage dates.

### The terminal window

The last days of an export are incomplete, because most sources lag the bank. Those days are left out of coverage,
and their rows are matched one-to-one against what is held.

- **`terminal_window_days` is how many days that is**, set on a data source and on each connection account. `1` suits
  a source that publishes its own records and has no lag.
- **The default is wide on purpose** (`DEFAULT_TERMINAL_WINDOW_DAYS`). Too narrow refuses real transactions, and
  too wide only means that more rows are matched one by one.
- **An import that is all trailing days covers nothing**, and its rows are still matched.

**A changed amount in these days is a correction**, such as a restaurant tip. When one row and one held transaction
of the same source account are left over with the same date and description, the held one takes the new amount and
keeps the user's edits. It stays in its original batch, so undoing the later import does not restore the old amount.

### Soft duplicates

After an import or a sync, each new row is compared with the ledger for the same amount, similar text and a date
within `CROSS_ACCOUNT_DATE_WINDOW_DAYS`. The window is wide because two sources date one charge differently, and the
text is what tells a copy from a coincidence. The flag and its resolutions are described in
[A possible duplicate](#a-possible-duplicate).

- **Two rows from one source are never a pair.** A source does not report a charge twice, so they are a real repeat.
  Rows on two accounts of one file are distinct too. A hand-entered row has no source, and is compared only with
  rows on other accounts.
- **The comparison uses what the sources wrote and never `display_name`**, so a rename neither hides nor creates a
  match. A cleaned-up payee name alone gives the weakest match, because every branch of a chain has the same one.
- **Each row is paired once.** A new row takes one held row, and a held row takes one copy from each other source.
  Without this, a purchase that repeats every few days would pair several times.

**Some pairs are never duplicates** (`_never_duplicates`):

- rows on accounts of types that cannot be one real account, such as a card and a checking account: a match there is
  two sides of one movement
- a [wallet funding pair](#wallet-funding-pairs)
- charges of two different [Amazon orders](#amazon-orders), or two different orders. Two charges of one order are
  compared, since a copy can add up to the order's total and look like a split shipment
- rows that their source, or PayPal, gave different ids
- a pair the user kept, or two accounts the user said are different

**An identical match is confirmed without asking** when both rows are on one account or in one group. This also
happens when accounts are merged, so the order of importing and merging does not matter.

- **It is left for review among repeats of one purchase**, where only the date tells them apart, unless the two rows
  are on the same day and no other is.
- **The posted copy stays** when the other is pending, and takes over the user's edits. A pending row with a split or
  a link stays instead. When both have one, the flag is left for review.
- **Any other copy removed gives its split and its claims to the one kept**, also when the user discards it. When
  the one kept has a split, a claim or a category set by hand, an automatic match is left for review, and a
  discard leaves the work on the discarded copy. A merge in Amazon reconciliation is refused instead, since the
  charge it keeps cannot be split.
- **Its place in a purchase and in a refund pairing goes to the one kept as well.** Two copies in one purchase were
  one payment, so one leaves it. Copies in different purchases are handled like two splits: a replace and an Amazon
  merge are refused, an automatic match is left for review, and a discard leaves the link on the discarded copy.
- **The split is copied and the claims move**, so undoing brings the removed copy back split, and no debt is
  counted twice. A copy restored because the kept one is leaving the ledger takes both back, with the links.
- **A flag whose match has left the ledger is never confirmed.** It would remove the only copy.

**A change to the matching rules applies to transactions already held.** Raise `DUPLICATE_DETECTION_VERSION` with any
change that could alter a flag, and every ledger is compared again once.

### Pairs kept apart

A row of `suspect_pair_distinct` is two transactions the user kept as different charges, and a row of
`account_pair_distinct` is two accounts the user said are different. Both are the source of truth for that decision,
and are backed up.

- **A pair is stored once**, lower id first, so a query has to order its ids the same way.
- **`flagged_txn_id` and `reason`** are the flag as it was, so that undoing the decision can restore it. NULL means
  there is no flag to restore.

**Many flags between two accounts are one question: are these the same real account?** It is asked when an account
is mapped and in the duplicate report, and never inferred.

- **Different** clears every open flag between the two and stops new ones.
- **Same** merges them, and confirms only the identical matches. Similar rows inside one account may be two real
  transactions.
- **Undoing *different* turns the comparison back on** and leaves decisions about single rows as they are.
- **An account is never paired with itself**, which would switch detection off for it.

### Checks owed to new rows

Some checks run after an ingest commits and look only at the rows it brought, including the soft-duplicate comparison
and the link from a new charge to its Amazon order. No later ingest goes over those rows again, so a check that failed
without a record would never be made.

A row of `ingest_followup_owed` is one such check still to be made (`services/ingest_followups.py`).

- **The ingest records each check it owes in its own transaction**, and the check deletes the record in the
  transaction that settles it. A failed check, or a process that stopped first, leaves it standing.
- **The ingest settles its own checks at once.** App load retries one that is still owed after a short wait
  (`OVERDUE_MINUTES`), which leaves alone an ingest that is still working.
- **A check has to be safe to run twice on the same rows**, since two settles can overlap.
- **A check that goes over the whole ledger owes nothing**, because the next ingest runs it again.

A backup does not carry these, and replacing the ledger clears them.

### Evidence field roles

Each entry in `import_evidence_json.extra_text_fields` has a role, and **only descriptive text is compared for
duplicates**. A value that unrelated rows share would otherwise count as identical text, which is confirmed without
asking.

- **descriptive**: free text that names the charge. An entry with no role is descriptive.
- **categorical**: a repeated label, or a date, check number or id.
- **linked**: copied from another row linked to this one. It is not this row's own text, so it is never added to
  another transaction either.

Rules and search read all three. How a new source assigns them is in `building-a-connector.md` → *Adding a file
importer*.

## Syncs

### external_transaction_id

`txn.external_transaction_id` is the provider's id for a synced row, NULL for any other. A sync that receives
a row again finds it here, so an overlapping pull is harmless.

- **An id is unique across the ledger.** Each adapter stores ids under its own prefix, and under the account's
  too where the provider's ids are unique only within an account, as SimpleFIN's are. Without that, a second
  account's rows look already held and none of them arrive
  (`test_two_accounts_issuing_the_same_transaction_ids_both_import`).
- **A connection holds one record per refused transaction.** A refused row is not in the ledger, so its record
  in the duplicate report carries the id (`services/held_sync_rows.py`). A sync that receives the row again
  judges it again, since what it was refused against may be gone. Refused, it updates that record and keeps
  `reviewed_at`; accepted, it comes in and the record goes. *Import anyway* removes every other record of the
  transaction.

### History and coverage

A connection's coverage is kept on `connection_account`, for each provider account. Duplicate detection refuses
other sources' rows on the strength of it, so claiming too much loses genuine transactions, and claiming too
little only leaves a duplicate for review.

- **Coverage extends only over what a pull received.** A failed pull claims nothing past its last committed
  page, and the trailing edge never moves back.
- **A walking provider** reports how far it fetched for each account. Reporting no account means nothing new was
  reached, which is not the same as being unable to report.
- **A provider with only a change feed** cannot report that, and the depth requested is a limit the bank may not
  have met. An account's claim starts at the oldest transaction received for it, by the provider's
  date and not one the user set, and is made when the connection's history is complete. An account that received
  nothing claims nothing.
- **An account mapped after a change feed has passed its transactions is owed them** (`history_owed`), because they
  were dropped and the feed does not repeat them. The next sync asks for that account's history by date, and
  nothing is claimed for the account until it has. Reading the feed again from its start would lose the removals
  and corrections made since the cursor, and bring back rows deleted for good from the other accounts.
- **`history_complete`** means the provider has nothing older for the account, which a coverage date cannot
  show. Only this may stop a request for older history.
- **`history_empty_streak`** counts the empty stretches a walk has met in a row, kept so that a paused walk can
  still conclude the history has ended.
- **Removing a connection's rows clears everything claimed about its accounts' history.** A claim left behind
  would keep the same rows from coming back.

### Sync state on a connection

- **`transactions_cursor`** is an opaque resume token, or an adapter's own checkpoint where the provider has no
  change feed.
- **What a metered provider has spent is stored apart from the cursor** (`provider_request_budget`), because a
  failed pull takes back its cursor and cannot take back its requests (`building-a-connector.md` →
  *Request budgets and pausing*).
- **A page is applied whole or not at all**, together with the cursor and coverage that describe it. No write
  transaction is held across a request to the provider.
- **Removals wait until every page is in.** A posted row and the removal of its pending version can be on
  different pages, and removing first would lose the user's edits. The provider does not repeat a removal, so
  `deferred_removals` keeps those not yet applied, for the next pull if need be.
- **`paging_start_cursor`** is where an unfinished run of pages began, `''` for one that began with no cursor. If
  the provider's data changes during a run, the run is fetched again from there. This column and
  `deferred_removals` are kept, reset and backed up with the cursor.
- **A pending row converts in place when it posts**, from a sync or a file, so the user's edits stay. One the user
  put in the Trash stays there; one the provider dropped does not stop a posted row from arriving. Where the
  provider does not link the two: `building-a-connector.md` → *Pending rows a source stops sending*.
- **`initial_sync_complete`** is set when the history is complete, not when the provider has nothing more to send
  for now. Setting it early would leave the rest unfetched.
- **Only a history pull may extend coverage backward.** A routine pull can carry the same depth, so the caller
  states which it is (`full_history`).
- **`last_synced_at` is the last success**, so a failing connection reads as stale. `last_sync_warnings` describes
  the latest successful pull.
- **`reauth_required`** means retrying cannot help. A successful pull clears it, or a reconnect that has fetched
  from the provider.
- **`sync_started_at`** marks a running sync and is ignored once stale, so a sync that died does not block the
  next.
- **`last_sync_summary`** is what the last pull did, including the rows it added or revised (`row_ids`). A list
  over the cap is dropped whole, since a partial one would misstate its extent.
- **`captured_fields`** lists the optional details to keep. NULL means the adapter's defaults.

### Three stores describe a sync

A fact's store depends on what may remove it.

- **Connection status**, on `connection` and `connection_account`, is durable.
- **The sync log**, `connection_sync_log`, is pruned by age and can be cleared, so nothing the user relies on may
  come from it. A row is one operation at the provider, and keeps a copy of whatever the next sync overwrites.
  `connection_id` has no foreign key, since the record of a disconnect outlives the connection. An action Luma
  refuses before reaching the provider is not logged, except a sync, whose refusal is a failure of the
  connection. The log is in the data backup, and restored only when the connections are replaced
  (*A connection is split across the two parts*).
- **The transactions received** are on import cards, like a file's.

**Skipped rows are counted by reason**, never as one total alone, because most reasons are routine. Only rows held
by another existing connection raise `attention`, since that is how colliding ids look. A reason that is counted
and not shown would be in the total and nowhere else (`test_every_skip_counted_is_shown`).

`warnings` are problems the user can act on, and are also on the connection's card. `advisories` are not, and are
only in the log.

### Sync import cards

- **The first backfill is one card.** After it, a row goes on the card for its own month.
- **A sync finds its card by a marker in `config_snapshot`**, the month or the first backfill. A write to the
  snapshot has to keep it, or the next sync starts a second card.
- **A row is filed once.** A later change of its date does not move it, so a reviewed card does not change.
- **A card is created only when it has something to report**: a row added, refused, or skipped for lack of an
  account. A row already held is not reported.
- **A skipped row is counted once, however often it is received.** It is in no ledger to be found in, so
  `import_batch_sync_skip` holds the provider ids of the skipped rows a card already counts. It is backed up,
  since the counts are.
- **A card's dates are not a coverage claim.** It holds whatever a pull happened to bring.
- **A card's title keeps the name it was written with.** A nickname replaces that name where the title is shown.
- **`provider` is kept on the card**, so its provider can be named after the connection is removed.
- **There is no Undo for one card**, because the cursor is past its rows and a later sync would not bring them
  back. *Remove synced transactions* removes all of a connection's rows, deletes the cards and resets the cursor.
- **An emptied sync card is deleted** unless it holds a duplicate report. A file's card stays, since it records a
  file the user supplied.
- **`import_batch_account.csv_value`** is the provider account's label, not its id, because duplicate detection
  matches on it. An account that was skipped and later mapped stops being marked skipped once a row lands.

## Data problems

A source sometimes sends wrong data: an extra copy of a deposit with a garbled amount, a charge dated the
wrong day. A **data problem** tracks such rows until the source is right
(`services/data_problems.py`). `data_problem` is the problem, `data_problem_txn` its transactions, and
`data_problem_mark` what outlives it. All three are backed up.

- **Flag, never block or correct.** A garbled copy can look like a genuine charge, so the row stays in the
  ledger and its totals until the user removes it.
- **The source saying it is fixed is not the fix.** Only a check against its data marks a problem fixed.
- **Evidence is the source's record**, the provider's response or the file's line, never Luma's stored
  row, which could be wrong through a fault of Luma's. On `data_problem_txn`, `record_json` is that record as
  first received and `latest_json` as last received, each with Luma's reading of it (`{"row", "record"}`; a
  file's has only `record`). `statement_json` holds what the account statements show of each
  transaction, with the lines that show it.

**What is recognized.** A live, posted row is a suspect when another row of the same source, on the same
account and posting date with the same description, has an amount the suspect's whole-number amount could be
a garbling of: the same amount without its cents, or one at least `FAR_TOO_LARGE` times smaller.
Descriptions are compared without their dates and numbers, because a copy can carry its date in front. The
row beside it may be in the trash, since the real copy may have been set aside as a duplicate. A row is
checked when it first enters the ledger, which for one held back as a duplicate is when it is let in.
*Import anyway* is the exception, because the user has looked at the row and chosen it. Rows already held
when the feature arrived are checked once, and only a connection's: a file's look-alikes are nearly all
genuine, and years of them at once would bury the real ones. A file imported without a saved source is never
checked, and its rows cannot be reported, since there is no source to report them to.

**Wrong dates and amounts** are added by hand, with the right value. An extra copy the check misses is added
the same way. A connection's rows can also be named by the provider's id, one or several at once, which
reaches a row set aside as a duplicate and so in no list to click.

**Status** is `found`, `reported`, `claimed_fixed` (the source says so) or `fixed` (a check says so).

- New suspects join their source's open `found` problem of the same kind, so several make one report.
- **A report on some of a problem's suspects splits them off** into a problem of their own, with the statement
  lines that state their amounts, because each report has its own ticket, answer and fix. The rest keep the
  original problem. `ticket` is what the source calls the report. `reported_at` is a day alone when the user
  gave it, for a report sent outside Luma.
- A check that finds the data still wrong returns `claimed_fixed` to `reported` and sets `still_wrong_at`,
  which Tasks shows.
- **Closing deletes the problem, its evidence and the report text.** Nothing closes by itself.

**The ledger and the source are resolved apart.** Adding, removing or correcting in the ledger does not touch the
problem's status, which is about the source, and `ledger_right` says whether the ledger still needs anything.

**A mark is all that remains.** `settled` (dismissed, or closed while the ledger still has it wrong or lacks it)
stops it from being listed again, and data validation from raising it. A missing transaction has no received row to
name, so its mark is keyed by account group and matched by amount and date. `keep_out` is set when a suspect is removed: a sync that receives that row again skips it
(`skipped_bad_copy`) while its amount, dates and description are unchanged, so emptying the Trash does not let
it back, and a corrected version does come in. Restoring the row from the Trash clears its mark. It can then be
listed again, but only when another row arrives for that account and day.

**A missing transaction** (`missing`) is one the source never sent, found by [data validation](#data-validation) or as
the likely cause of a [balance discrepancy](#balance-reconciliation). Its values and `record_json` come from the other
export, with account numbers cut to their last four digits and whose export it is, or from the other side of the
transfer (`other_side`), named by the source's ids. That side's category is given to the row if it is added to the
ledger, which would otherwise count as income or spending.

- **It is fixed when a record not sent before matches it**: the same amount, dated within `CHECK_MARGIN_DAYS`, whether
  a sync delivers it (`settle_arrivals`) or a check finds it. `record_json.known` holds the ids already received for
  that amount when it was listed, so an equal charge from the day before is not taken for it.
- **Adding it to the ledger always lists it here too.** Duplicate detection does not compare a hand-entered row with
  its own account's, so a transaction sent later with another date would be counted twice unnoticed. `txn_id` is the
  hand-entered row. Once the ledger has both, *Keep the one sent* moves the user's edits to the source's row.

**Checking a connection** asks the provider for one account's records over the dates involved, including the
expected ones, through `ProviderAdapter.fetch_records`. It does not depend on the sync's position and changes
nothing in the ledger. The first check stores the original record. It runs after a sync, while the vault is
open, at a limited rate for each problem, and on request.

| The provider's answer | Result |
| --- | --- |
| sent, same values | `unchanged` |
| sent, with the expected value | `fixed` |
| sent, with other values | `changed` |
| not sent, but an identical record has an id the ledger does not hold | `unchanged`, under the new id |
| not sent, but a record the ledger does not hold has the expected value and is otherwise the same | `fixed`, under the new id |
| not sent, though the listing is whole and another row of that day is | an extra copy is `fixed`; another kind is `gone` |
| anything else | `unknown` |

A missing transaction is `fixed` as above, `unchanged` when the listing is whole and reaches back to its day, and
otherwise `unknown`.

The other row has to be there for an absence to count, because a provider that stops returning old dates
would otherwise look like one that fixed them.

**A correction reaches the ledger only when asked**, and it does not have to wait for the source. *Correct in ledger*
writes the provider's correction once a check has found one, and until then the right value recorded with the
problem. A date written that way counts as the user's (`date_source`), so a source that sends the row again does not
put its own back. A sync ignores changes to a posted row of a provider with no change feed, so a row now sent with
values that are neither the wrong ones nor the right ones offers those separately. An amount is refused on a split or
reimbursable row, whose parts rest on it.

**A file's problem cannot be checked**, since there is nothing to ask again. It carries the line from the
file, kept when the import finds the row, and is closed by hand. So is one whose connection was removed.

**The account statement is the independent proof.** It comes from whoever holds the account: a bank, a
card company, or a payment service such as PayPal. Its text is read in memory, and only the lines
that show something about the problem's transactions are kept, never the file, with account numbers cut to their
last four digits (`services/statement_evidence.py`).

- The user is asked only for statements, not to pick lines from them: what matters is whether the statements so far
  cover every transaction, and which accounts and days still need one.
- **A statement covers a transaction only once it is known to be that account's.** It has the real transaction on
  that day, or another of the same account's and some line for the day. A statement for another account or period
  lacks the wrong transaction too, which proves nothing.
- An extra transaction the statement does have is reported as such, since it may be genuine.
- **One the statement lacks is shown among its whole day**, what the source sent beside what the statement has,
  because an extra copy can differ from the real transaction by its cents alone. The pairs are worked out when
  the statement is read, since the partner of a transaction can be dated up to `NEAR_DAYS` away, on a line that is
  not kept otherwise.

A problem names transactions by id with no foreign key, because it outlives the row it is about. A `found`
suspect is dropped once its row is permanently deleted without being removed here (an undone import). One in the
Trash stays.

## Data validation

Data validation compares what a connection delivered with a file from elsewhere, such as the bank's export
(`services/data_validation.py`). It finds what Data problems cannot recognize: a transaction that never arrived, and
a false one that looks genuine. **The file is never imported**, so its rows add no duplicates or import history, and
neither it nor the result is kept. **It finds and records; Data problems resolves**, so nothing here changes the
ledger. What the user leaves unrecorded is raised again the next time, and what is already recorded or was dismissed
is not.

- **The bank's file is evidence for the problems already recorded** in its account and days, added when
  it is compared. An aggregator's is not, because it can be wrong too, or have the same supplier as the connection. So
  the user has to say whose the file is.
- **The file has to match first.** One where fewer than half the rows match is probably another account's, so it gives
  no evidence, and nothing it shows is ticked for recording.
- The account is known and the file reaches either side of the day, so an extra transaction is contradicted even on a
  day the file has nothing for. The rows before and after it are kept as the evidence.

- **Only days a connection covers are judged**, from its first transaction in the account group. Earlier rows
  came from files, possibly the same source as the one being compared, so agreement there proves nothing.
  `coverage_start_date` is not that day: the provider's earlier rows were set aside as duplicates of the files'.
- **The latest days are not judged**, because a source can deliver late (`REPORT_AFTER_DAYS`).
- **Pairing is one to one, by exact amount and nearest date**, on either the charge or the posting date.
  Descriptions are not compared. Rows just outside the judged days still pair, so that two sources dating one
  transaction on either side of an edge is not a difference.
- **One left over on each side can be a single transaction with a wrong amount.** The dates have to be close, and
  either the descriptions name someone in common or one amount is the other with lost cents or a moved decimal
  point. Each has to be the other's single best choice. It is shown as a possibility, because a false transaction
  and an unrelated missing one can fall on the same day.
- **Exchanged dates are found only in a file with both a charge and a posting date.** Equal charges whose dates were
  crossed have the same dates on both sides, so they pair, and only the combinations differ. A date that merely
  differs is not reported, since sources often date a charge a day apart. The posting date is taken as saying which
  transaction is which, so the charge date is the wrong one. That does not hold across merchants, so such a group
  is shown but cannot be recorded.
- **A file row that matches only a row in the Trash is reported as that**, not as missing.
- An account is read with its signs reversed when that is what makes most of its rows match, since card exports
  often write charges as positive amounts.

## Watched import folders

A data source can name a folder on the server (`csv_import_profile.watch_dir`), and a file saved there is imported
with nobody present (`routers/import_export/watch.py`). The result is an ordinary batch, reviewed like any other.

- **An unattended import never creates or guesses an account.** A row in the wrong account splits the ledger, and
  nothing reports it later. Every other mistake shows on the file's card and can be undone.
- **A file is parked when the saved source does not answer a question the import page would ask**, such as an
  account value with no mapping, columns the source has not seen, or rows dated after their account closed (see
  [Closing an account](#closing-an-account)). An exact name match is not enough, since nobody is there to approve
  it. A blank account cell does not park the file: that row is refused and recorded.
- **A source has to be proven before it runs alone.** A CSV source needs one import by hand that took at least one
  row, which shows that its column mapping is right. A PayPal statement needs an earlier one for the same PayPal account, imported by
  hand, because that import chose the account. An Amazon source needs none: it has no column mapping, and its
  account and cards are checked on every file.
- **A file is tried again at every scan when its fix lies outside the file**: a parked file waits on the ledger, and
  one that could not be opened waits on its permissions. So does one that could not be deleted.
- **A file whose import failed is not tried again**, because the cause is unknown. It waits until the file changes or
  is imported by hand.
- **A file whose import was undone is not imported again**, or the next scan would reverse the undo.

**A file is deleted only if the source is set to delete files, and only while Luma can prove it holds the
contents.** The file's import has to still be in place, and its content is compared with the recorded hash
immediately before the delete. An Amazon file with rows that matched no order is kept until those orders are
imported, because until then it can be imported again.
What this ability risks is in `security-model.md` → *Reading and deleting outside the data directory*.

**A restore from another system turns watching off and keeps the path**, because the path is another machine's and
may name a different folder here. `watch_enabled` is separate from `watch_dir` for this, and
`watch_restore_pending` marks the folder until someone says whether to use it here.

**`import_watch_file` is a cache of what the last scan found**, one row per file: its size and modified time, so that
an unchanged file is not read again, and why it is waiting. It is not backed up, since it describes a folder the
restoring machine may not have. The lasting record that a file was imported is on its batch
(`import_batch.file_content_hash`, or the hashes in `config_snapshot` for Amazon).

## Transaction links and Amazon order import

### The link primitive

A row of `txn_link` states that some transactions belong together, and a row of `txn_link_member` puts one
transaction in it (`services/txn_links.py`). `kind` is the relationship, `role` is the transaction's part in it,
`external_ref` is the outside thing it stands for, such as an order number, and `metadata_json` holds what that
kind needs.

| kind | roles | what the feature changes |
| --- | --- | --- |
| `amazon_order` | `order`, `charge` | the charge is excluded ([Amazon orders](#amazon-orders)) |
| `wallet_funding` | `leg`, and `purchase` or `refund` | the leg is excluded ([Wallet funding legs](#wallet-funding-legs)) |
| `wallet_pair` | `wallet`, `counterpart` | both rows, one or neither is excluded ([Wallet funding pairs](#wallet-funding-pairs)) |
| `wallet_pair_declined` | `wallet`, `counterpart` | nothing; the user said these two are not a pair |
| `wallet_pair_reviewed` | `row` | nothing; the user said this row has nothing to pair with |
| `refund` | `payment`, `refund` | the refund takes the payment's category ([Refunds](#refunds)) |
| `purchase` | `payment` | nothing ([Multi-payment purchases](#multi-payment-purchases)) |
| `reimbursement` | `expense`, `repayment` | nothing ([Reimbursable expenses](#reimbursable-expenses)) |

Links are the source of truth for what they record, and are backed up.

- **A link only associates.** Creating or deleting one changes no transaction. The feature that owns the kind makes
  any change, and keeps what the row held before in `metadata_json` so that it can be put back.
- **What a feature changed is put back only while it still stands.** A category the user has chosen since
  is theirs, and unlinking or undoing an import leaves it alone.
- **An excluded charge, a wallet pair and a followed category hold only while both transactions are in the ledger.**
  When one goes to the Trash or is deleted, the other gets back what it held. Otherwise money stays excluded with
  nothing left to count it. An Amazon charge gets it back at once, and the other two at the next import or sync.
- **A wallet funding leg stays excluded whatever becomes of its payment**, because it is still money moved from the
  user's own bank.
- **Deleting a transaction removes its membership and not the link**, because the feature may have something to put
  back.
- **Every kind is declared in `services/link_kinds.py`**, and a link of any other is refused. Undo, the Trash,
  deletion and the rule passes each have to handle a kind that changes a row, and one that does not gives a wrong
  total that nothing reports. `tests/test_link_kinds.py` runs every such kind through all of them.
- **Nothing in the schema stops two links with one `external_ref`.** A feature that needs one looks it up first
  (`find_link`).

### Amazon orders

A card statement shows only that Amazon was paid. An orders export says what was bought, so each order becomes one
transaction on a chosen Amazon account, described by its items and categorized by the user's rules. The card charge
that paid for it is moved to an excluded category and linked to it.

| Table | A row is | Kept |
| --- | --- | --- |
| `amazon_pending_item` | an order's items, from an items file | source of truth, backed up |
| `amazon_funding_map` | the account one payment card charges | source of truth, backed up |
| `amazon_charge_reviewed` | a charge with no order that the user has acknowledged | source of truth, backed up |

**What counts**

- **The money counts once, on the order.** Only a charge linked to an imported order is excluded, so Amazon
  spending with no order still counts. An order whose card is not tracked is the only record, and counts.
- **The user can choose the category the charge moves to.** The default is *Amazon purchase* under `Transfers`, and
  is used again if the chosen one is deleted without a replacement. One that is not excluded counts the money
  twice, which the import form warns about and allows. A change applies to later links only.
- **An order's amount is the cash paid, less any refund.** Points and gift-card balance are left out, because the
  export does not say how much of them was used.
- **An order paid without cash is recorded in the excluded category at zero.** If it names a card but gives no
  amount, a single charge on that card for the full total shows that the card paid all of it, and the order is
  treated as cash. A charge that another order in the import could have been paid with shows nothing.
- **A blank `payments` field does not mean points.** The exporter leaves it blank when it could not read the
  payment, so an order with a positive total is cash for that total.
- **Amazon's own categories are not used.** The user's rules categorize.

**Matching orders to charges**

- **Orders and charges can arrive in either order.** An orders import looks for charges, and a sync or file import
  that brings a charge looks for its order (see [Checks owed to new rows](#checks-owed-to-new-rows)). This runs before
  wallet pairing, which could otherwise claim the charge.
- **Orders of one amount are linked only when there are as many charges as orders** among those competing
  for the same charges. Which charge goes with which order does not change the totals. An extra charge may be a
  duplicate, so those are left for the report.
- **A charge may be dated long after its order and not long before**, because Amazon bills when it ships.
- **A pending charge competes but is not linked**, by hand either. The posted row can arrive under another id, which
  would leave the order linked to a row in the Trash.
- **A split charge is never linked, and a linked charge cannot be split**, because its parts count whatever category
  the row has. The order is the one to split.
- **A charge a reimbursement claims money in is not linked either**, because linking would move that money out of the
  Reimbursable group.
- **The search stays on cards the order's owner could hold, unless the order names the card.** One person's card can
  pay on another's Amazon account, and then the order says so. An order that names no card is matched only to a charge
  whose payee looks like Amazon.
- **Unlinking is remembered.** No automatic pass offers that charge to that order again until the user links them.
- **An order can have several charges.** A split shipment bills in parts. A part paid with card rewards is missing
  from the export and appears on the card as a charge and an equal credit. Adding that charge raises the order's
  amount to what the purchase cost, and the credit stays income, so totals do not change.
- **An order copies its charges' text into its evidence**, so that a rule written for the charge (`Kindle Svcs`)
  categorizes the order, which is the row that counts. The copy has the `linked` role and is not used to find
  duplicates.
- **Everything an order takes from its charges is worked out again whenever they change**
  (`refresh_order_from_charges`): the amount and the text. Every write that adds or removes a charge has to call it.

**Importing again and undoing**

- **An order is identified by its order id**, and an id already held is not imported again, including while the order
  is in the Trash. Once it is deleted for good it can be imported again, from a file that has not been imported
  before.
- **Trashing an order gives its charges back, and restoring it links them again**, unless a charge has been split,
  trashed or linked elsewhere since.
- **Trashing a charge frees its order**, which is matched again at once, so that it takes the copy that was kept.
  Restoring the charge links it again only if nothing has taken its place.
- **The items file adds detail to orders and creates no transactions.** Its items are kept in `amazon_pending_item`.
  `consumed_batch_id` is the import that brought their order, and NULL means they are waiting for one. Undoing that
  import makes them wait again, and so does deleting the order for good.
- **The two files give the same result together or apart, in either order.**
- **Undoing an import that brought only the charge keeps the order and its link.** The link belongs to the order.
- **An import's Amazon account is recorded on the batch**, because an items file has no transactions to read it from.

**Which card pays from which account.** `amazon_funding_map` is keyed by a card's last digits and network, because
imported accounts rarely have a card number to match.

- **`funding_account_id` NULL means the user does not track that card.** No charge is looked for. A card with no row
  is not known yet, and any account whose number does not contradict it is searched.
- **`amazon_account_id` NULL is the default for every Amazon account.** A row that names one overrides it there.
- **A mapping whose account is missing from a restored backup is dropped.** Keeping it with a NULL account would turn
  it into "not tracked".

**The reconciliation report** lists what the matching could not settle, and offers a match, a merge or a dismissal
(`amazon_reconciliation`).

- **Charges are called copies of each other only when they are on one account.** Equal charges on two accounts are
  two transactions, and merging them would remove a real one.
- **Copies are not merged while another unmatched order has that amount**, whichever import it came from, since they
  may be separate purchases.
- **An order without a charge, or a charge without an order, needs attention until the user acknowledges it.** Both
  are often harmless, but a real mistake looks the same. Linking clears the acknowledgement.

### Wallet funding legs

A wallet's export shows a purchase paid from a bank as two rows: the payment, and an equal deposit that covered it.
The deposit is the **leg**. Left alone it reads as income, so it moves to the excluded *Money movement* category and
is linked to the payment (`services/money_movement.py`).

- **A leg is a nameless credit with exactly one named debit equal to it on the same day.** Real money received has a
  name and no matching purchase. If either side has two candidates, nothing is paired.
- **A reference stated by the source wins over this.** A PayPal statement names the payment each deposit covered.
  Only a deposit is accepted this way, because a refund names its payment too and is real money back.
- **A withdrawal that passes a refund on to the bank is the refund's leg.** The refund stays paired with its payment.
- **The captured `Type` is not required**, since not every source has one.
- **The payment may already be in the ledger.** When the file's own copy is refused as a duplicate of one held
  transaction, the leg is linked to that transaction.

### PayPal source recognition

- **A PayPal file is recognized by its content**, and belongs to a PayPal data source, which cannot be deleted. One is
  created when none was chosen; a hand-made source that was chosen becomes one.
- **`Type`, `Item Title` and `Transaction ID` are always captured**, whatever the user chose. Pairing reads the first
  and last, and the title is the best description of what was bought. `Transaction ID` and the statement's other
  fields are categorical, because their values would otherwise be compared as text for duplicates.
- **A hold is not a transaction.** It changes no balance, and the payment it held for is a row of its own.
- **A statement belongs to one PayPal account, and an account in the ledger holds the statements of one.** The first
  import ties them, which catches one person's statement going into another's account. The tie is read from completed
  imports, so undoing them removes it.
- **A payment in another currency is recorded at the amount PayPal converted to pay it**, since that is what it cost
  this ledger. The original amount is kept as a `Currency conversion` field.
- **Only an unambiguous conversion is used** (`services/paypal_conversions.py`). Any other row in another currency is
  refused. In a statement so is a deposit or withdrawal that names it: the payment is not in the ledger, and the
  deposit would pair away the card charge that is its only record.
- **The user approves which `Type`s are money movement.** Each becomes an ordinary rule for `paypal` accounts, marked
  `is_managed` so that the cleanup of unused rules leaves it alone.

### Wallet funding pairs

A wallet account (see [Type](#type)) holds the real transaction. The money it took from a card or bank, or sent to
one, appears on that account too, and would count twice. `services/wallet_pairs.py` links the two rows after every
import and sync.

- **Money into or out of the wallet is a transfer, and neither side counts.** Both rows move to *Money movement*.
- **A payment made directly from a card or bank counts once, on the wallet**, which records what was bought. If the
  user already filed the wallet row as money movement, the card row is the one that counts, and nothing changes.
- **The card row is excluded only because its wallet row is in the ledger.** A rule that excluded every PayPal charge
  would lose the spending of someone who does not track the wallet.
- **A card row a pairing has excluded cannot be split**, because its parts would count beside the wallet row. The
  wallet row is the one to split.
- **A pairing never moves a split row or one a reimbursement claims.** The parts decide what a split counts as, and
  the claim depends on the category. A row that is already [money movement](#money-movement-and-transfer-pairs) stays
  where it is.
- **A cash-out filed under Reimbursable is moved**, because the repayment is already recorded there.

**What can pair**

- **The other row names the wallet, has the same amount, is dated close to it (`PAIR_WINDOW_DAYS`) and is on an
  account whose owner is compatible.** A household can have two wallets paid from different cards, so an equal amount
  is not enough.
- **A pending card row can pair; a pending wallet row waits.** Pairing it would exclude the card row while the pending
  wallet row counts nowhere.
- **A row an Amazon order, a wallet leg or a reimbursement already uses is not offered.**
- **A synced wallet has no `Type`, so its money in is not paired**: a payment received looks the same as a top-up.
  The bank row still counts.
- **Only an unambiguous pair is made without the user**: one candidate that no other row wants, or a set of equal rows
  where any choice has the same effect. A user can pair two different amounts.

**When a pair ends**

- **A pair holds only while what it was made on is still true** (`_heal`): both rows in the ledger, their amounts as
  recorded on the link, a wallet on one side only, and compatible owners. When one fails, the next pass releases it and
  the rows can be offered again. The recorded amounts are compared, not the two rows, since a user may have paired
  different ones.
- **Changing a wallet's match text releases nothing.** It decides what is offered, not what was already settled.
- **What the user decides is kept.** Unpairing declines that pair for good, and acknowledging a row keeps it from
  needing attention. A decision runs the pass again, since it can leave another row with one candidate.
- **The pass never runs from a report.** It runs after an ingest, after a decision, and after an account's type, owner
  or match text changes.

**The review**

- **Each wallet account has its own**, because it may be another person's. The analysis still covers every wallet,
  since two can want one bank row.
- **A bank or card row naming the wallet, with no wallet record, is listed only on an account already paired with that
  wallet, within the dates its rows cover.** Elsewhere it may belong to a wallet nobody tracks, where counting it is
  right.
- **A funding leg whose payment is already paired needs nothing more.** The card charge is the money it brought in.

### Refunds

A refund reduces spending only if it is in the category of what was bought. Where the source states which payment a
refund returns, `services/refund_links.py` pairs the two, and the refund takes the payment's category.

- **Only a stated reference pairs.** Nothing is guessed from amounts and dates. A refund without one is an ordinary
  transaction.
- **A `Type` can only rule a row out**, when it names money movement. Those rows use the same reference and are
  [wallet funding legs](#wallet-funding-legs). Most files have no `Type`, so requiring one would pair nothing.
- **A refund is on the same account group, in the other direction, and for no more than was paid.** One that was
  converted from another currency can be more, because the rate moved. The difference stays in the category.
- **The refund follows its payment.** A trigger (`trg_refund_follows_payment`) moves it whenever the payment's category
  changes, because a category is written from many places.
- **It does not follow a split payment**, which has no single category.
- **A refund a reimbursement claims money in stays where it is**, and keeps that category if the pairing ends.
- **The copy kept from a duplicate takes the removed one's place**, whether that was the payment or the refund. A
  refund that follows takes the kept payment's category. The pair is not checked again, because the source stated it
  and the kept copy may be on another account.
- **A refund the user categorized is linked and left where it is.** Categorizing one later ends the following.
- **The two can arrive in either order, in different imports.**

A refund is not a [reimbursable expense](#reimbursable-expenses): nothing is owed back.

## Backups

A backup is always everything, in two parts, and the restore chooses which to put back. The **data** part is
the whole data database, with the attached document files, and holds no secret. The **accounts** part is the
people and how they sign in, the sign-in settings, the backup keys, and the data-source credentials as
ciphertext with the vault slots that open them. The credentials and the vault slots travel as one part because
either alone restores and never syncs (`security-model.md` → *Secrets in backup and export*).

| Table | A row is | Kept |
| --- | --- | --- |
| `backup_history` | a backup that was made, or that this system was restored from | backed up; a restore keeps the live rows or takes the file's (*The backup history*) |
| `restore_state` | the restore now running or interrupted, one at most | never backed up |
| `backup_recipient` | a public key that encrypted backups are sealed to | source of truth, in the accounts part |
| `credentials_export` (control database) | one member's passphrase that went into one backup | not backed up; an accounts restore keeps the rows of everyone it keeps |

A file says what it holds without being decrypted: its `kind`, whether it has the credentials, and when it was
made. The restore can then offer its choices before anyone has produced a private key. A file with no `kind` is a
data backup.

### The data backup

- **Every table and column is carried unless it is listed with a reason** (`EXCLUDED_TABLES` and
  `EXCLUDED_COLUMNS`, `backend/tests/test_backup_restore.py`). A test fails for any other, because an omitted
  column restores at its default without a sign: for `txn.trashed_at` that would bring every trashed row back.
- **It holds the ledger as it was at one moment**, though other requests go on writing while it is made. Tables
  read at different moments could hold a row without the row it refers to.
- **Neither making nor restoring one may hold the ledger in memory**, so rows and files are streamed, through
  temporary files beside the database rather than in the system's temporary directory, which is in memory on many
  Linux installs.
- **The ledger and the accounts are verified before anything is changed.** A document file is checked as it is
  written, so a damaged one costs that file and not the restore. The checks find accidental damage only; only an
  encrypted backup is protected against tampering.

### Restoring the data

**The ledger is replaced in one transaction**, so a restore that fails leaves it as it was. References are
repaired just before it commits, with one of three results:

- An optional reference is cleared.
- A row that means nothing without its reference is dropped, such as an attachment with no transaction.
- A row is also dropped when an empty reference would mean something else. A rule whose category is missing would
  stop filing and keep the rest of what it does, unlike one that never had a category, which is kept. A rule limited to an account that is
  missing would apply to every account, and an Amazon card mapped to no account is one the user marked as
  untracked.

Every foreign key of a backed-up table needs one of these, since a single row that breaks a key without one fails
the whole restore. `test_every_foreign_key_of_a_backed_up_table_has_a_repair` holds the list to the schema.

**The document files are written after the ledger commits**, since files cannot be part of the transaction.
`restore_state` records which side of that commit a restore reached, and the two phases mean opposite things:

- **`staging`:** nothing was changed. One left by a shutdown is cleared at the next start.
- **`documents_pending`:** the ledger is live and some of its files may be missing. The phase is written in the
  same transaction as the ledger, so it exists exactly when that ledger does, which is why the row is in the data
  database. Whatever could add a document meanwhile is refused, because the phase ends by deleting every file the
  ledger does not name.

`operations.md` → *Restore is a destructive operation* has the ways to finish an interrupted restore.

### Older and newer backups

A backup records its file format (`version`) and the schema its rows conform to (`schema_version`). A restore
takes the columns that both the file and the current schema have: one added since gets its default, and one
dropped since is ignored.

- **A renamed column has to be translated explicitly**, or its value is lost. A transaction restored without its
  provider id, for example, would be added again by the next sync.
- **Data that newer migrations derive is worked out after the rows are in** ([Schema evolution](#schema-evolution)).
- **A backup from a newer schema loses the columns this version does not have**, so it needs confirmation (below).

### The compatibility guard

A backup carries the `instance_id` and the sign-in mode of the system it came from. Restoring the ledger needs an
explicit confirmation in any of three cases:

- **The backup is another system's and there is data here to lose.** An empty system takes any backup, and this is
  the only one of the three that being empty settles.
- **It was made in the other sign-in mode.** Not checked when the accounts part is restored too, since the sign-in
  setting comes with it.
- **It is from a newer schema.**

A restore of the accounts part alone is checked for none of them, because all three are about the ledger.

**Every restore of the data gives the system a new `instance_id`**, because the ledger has gone back in time or
come from elsewhere. Backups made before it, the restored file included, are no longer this system's own, and
restoring one asks for the confirmation. The id also names the browser's cached UI state, which therefore starts
afresh.

**A restore leaves the workspace id alone.** It records which control database the ledger belongs to
(`architecture.md` → *The two databases, and what separates them*), and restoring data does not change that.

### The backup history

`backup_history` is what the user has to go by in finding a backup: when it was made and by whom, its filename, the
keys it was sealed to, whether it holds the credentials, and its size by part. The maker is a name and not an id,
since the row can outlive the people of the system it came from.

- **Restoring this system's own backup keeps the live history**, which already has every row in the file and every
  backup made since. Any other restore takes the file's history and adds a row for the file itself, since a backup
  never holds its own row. Repeating an interrupted restore keeps the history the first run settled.
- **Retention is a count, not an age**, since backups are made by hand: an age would keep a handful of rows for one
  system and hundreds for another. A trashed row takes no place in the count, and goes once it is older than the
  oldest row kept.
- **A row can be wrong, so it can be renamed or trashed.** It is written before the file is saved, and a browser
  without a save picker reports neither whether the save happened nor the name it used.
- **`database_check` is the result of checking both databases when the backup was made**, NULL where that was not
  done. A failed check never stops a backup, since a copy of a failing database is worth more than none; the result
  is what stops that copy being trusted later as a good one.

### A connection is split across the two parts

The credential is in the accounts part. Everything else about a connection is in the data part, the point its next
sync resumes from included, because that is a claim about which rows are already held.

**Restoring the data and the credentials replaces the connections**, since both halves of every row are then the
backup's. A connection the backup does not have is removed as a disconnect without revoking would remove it, and the
result names it, because its access may still be live at the provider. The sync log is replaced with them.

**Restoring the data alone reconciles them**, because the credential it leaves alone is on the same row:

- **A connection in both**, by id or by the provider's own handle, takes the backup's state and keeps its
  credential.
- **One only in the backup** is created without a credential, so that its accounts, mappings and import cards
  have something to belong to.
- **One only here** keeps its credential and returns to its never-synced state, since its rows went with the old
  ledger.
- **Any left with no credential is flagged for reconnecting.** The backup's own flag described a connection that had
  one.

**The resume point is reset instead of restored when the backup cannot vouch for it**: the backup is undated or
older than `RESTORED_CURSOR_MAX_AGE_DAYS`, or the connection has a different provider handle now. What describes a
running sync stays with this system, and the data is not restored while one is running.

**The request budget kept is whichever copy was written last**, because the spending belongs to the credential, and
the latest copy is on whichever system used it last. Two systems syncing one credential within a few hours can
have spent more than either copy says. That costs at most a refused request, which a metered adapter recovers from
(`building-a-connector.md` → *Request budgets and pausing*).

**Restoring credentials writes them onto the rows and never replaces a row**, because deleting a connection takes its
account mappings with it. So the two parts can be restored in either order.

**A connection may hold no credential.** A vault reset leaves one in that state too, since its mappings, coverage and
import cards are worth keeping. Code that needs the credential checks with `connection_has_credential`, which does
not need the vault open. A disconnect then removes the row here and reports that nothing was revoked, and a sync
leaves the connection out unless it was asked for by name.

### The accounts part

`security-model.md` → *Secrets in backup and export* has which vault slots go in, when the credentials are left out,
which passkeys and credentials a restore withholds, and why an administrator of the file has to prove themselves.
The rest is here:

- **It carries the people and what they sign in with, and only the settings that control sign-in.** Everything else
  in the control database describes this machine and stays; `backend/tests/test_accounts_backup.py` lists each table
  left out with its reason.
- **It replaces and never merges.** Someone in both the file and this system keeps their row, so what is recorded
  against their id here survives; someone not in the file is deleted. Everyone is signed out.
- **Without the credentials, the vault and the credentials here stay as they are**, less the slots of the people
  removed. If nobody left can open the vault, the credentials are cleared as a vault reset clears them.
- **The data is restored first, then the accounts**, and no transaction spans the two databases. Restoring the same
  file again completes an interrupted one, since every step is a replacement.
- **`credentials_export` lets a passphrase change name the backups it affects**: those a former passphrase opens
  still. A row identifies the wrapping that went into the file by a digest, so it can be compared with the current
  one and gives nothing away. It also records what else opens that file and which vault key it is under, for the
  vault reset. While the backup's history row is in the trash the row is skipped, since that is how the user
  reports a backup that was never saved.

### Backup keys

- **A generated private key is returned once and never stored**, and its public half is added only after the user has
  saved it, so no backup is sealed to a key nobody kept.
- **Enabled means eligible.** An encrypted backup is sealed to every enabled key unless some are chosen. Naming one
  that is unknown or disabled is an error, because a file sealed to fewer keys than intended is found out only when
  it has to be opened.
- **The UI says "backup key" and the code says "recipient"**, which is the name written into every encrypted file.

## Preferences

A row of `ui_preference` is one setting, under a user's id or, for a setting of the whole ledger, under a shared
scope (`SHARED_SCOPE_ID`). It is in the data database, so a data backup carries it, and `services/preferences.py` is
the one way in.

**What may differ from person to person is per user**: columns, collapse and sort state, the dashboard view they
prefer, their saved filters and tag reports. **What describes the shared data is stored once**, because everyone reads
the same data and a copy per user would be lost in a restore onto a system with other users. It has two places:

- **A setting the user chooses for the ledger** goes in the shared scope of `ui_preference`, such as how long the sync
  log is kept. Not in `db_meta`, which backups leave out.
- **State the app keeps while working** goes in `import_workflow_state`, one JSON value per key, such as the category
  workspace's draft and the marker that demo data is loaded. A few settings are there as well, the ledger currency
  among them, and stay there.

**How dates and numbers are written is per person; the currency is not.** The currency says what the stored numbers
mean ([One ledger currency](#one-ledger-currency)), while the date order and number format say how one person writes
them, so two people can read the same ledger as `1 Feb` and `Feb 1`. The search box reads what is typed in that
person's format, since `01/02/2026` and `1.234` mean something different in each. The server takes the format from the
store and not from the request, so the list, the CSV export and a bulk action over everything matching all read a
search the same way.

**A preference about how the app fits the screen is also per kind of screen**, because a layout that fits a desktop
does not fit a tablet: column widths, the display size, a pane's width, a floating panel's place.

- **The kind is the screen, not the window** (its pointer, its size, and on a touch screen its orientation), so
  resizing a window keeps its layout.
- **A screen with no layout of its own starts from the latest one saved on any device**
  (`useDeviceLayoutPreference`).
- **A preference about the device's hardware never starts from another device's** (`useDevicePreference`), such as the
  margin for a band the screen draws over the app: what one screen needs is wrong on the next. The same touch screen
  in its other orientation is the exception.

**Preferences belong to users who exist.** They are keyed by user id alone, so a row for anyone else can never be
read. Deleting a user deletes theirs. A restore keeps them only for the people who exist once it is done: each takes
all their settings from the backup if it has any and otherwise keeps their own. The shared scope always comes from the
backup.

**A restore clears the page each person last had open**, so everyone starts at the dashboard. Otherwise whoever
restored would return to the restore page.

## Schema evolution

**A new database and an upgraded one are built by different code.** `init_db` creates a new one in the current
schema, and `run_migrations` brings an existing one forward (`backend/db/migrations.py`). A change made to only one
of them affects only users with older databases, so a test compares the two results
(`backend/tests/test_schema_paths_agree.py`).

- **v17 is the oldest version that can be upgraded.** A database from before the rename to Luma has no upgrade path
  and comes across by backup and restore.
- **A failed upgrade leaves the database at its old version, unchanged**, so that it can be run again.
- **A migration that derives data from existing rows also has to run after a restore.** A restore loads old rows into
  the current schema, so only the data half of each migration newer than the backup is missing. That half is a
  function registered in `POST_RESTORE_DATA_INIT`. It runs once, on data older than itself, and may do damage if it
  is repeated.

When the schema changes:

- **Change `init_db` and register a migration.** Raise `CURRENT_VERSION` last: a development server applies the
  migration as soon as the file is saved.
- **Register the data half, or record in `RESTORE_NEEDS_NO_DATA_INIT` why a restore does not need it.** A test
  fails otherwise.
- **Test a change to existing data from a database at the version before it.** A new database proves nothing about
  an upgrade.
- **Expect `init_db`'s CREATE script to have run first.** It creates a missing table in today's shape, so a migration
  that adds a column to it checks for the column. An index or trigger on a column a migration adds is created after
  the migrations, because the column does not exist when the script runs.
- **Check that a table or column exists before changing its data**, because the tests for one migration run the whole
  chain on a small, partial schema.
- **State the value on insert when a migration has changed a column's default.** SQLite cannot change the default of
  an existing column, so older databases keep the old one.

### db_meta

`db_meta` holds facts about this copy of the database, as keys and values: its schema version, its identity
(`instance_id` and the workspace id), the epochs that show when a cached result is stale, some of those results, and
when background work last ran. None of it is backed up, because none of it is true of another copy. A setting the
user chose goes in `ui_preference` instead, which is backed up.

## Reporting assumptions

### What a total counts

- **A category's type places its transactions on the income or expense side, not their sign.** A refund counts in
  its expense category and reduces it. Only an uncategorized transaction is placed by its sign.
- **Pending and trashed transactions are left out.** The transaction list shows pending ones, so its total
  includes them, except when it is opened on the spending, income or cash flow view.
- **`exclude_from_totals` leaves a category out of every total, unless the user named what to report on.** Opening
  one group, category or merchant, or including a group or category with a chip, shows all of its activity:
  including `Transfers` reports the transfers. A tag, account or payee chip names no category, so the exclusion
  still applies. Reports and the lists behind them share `append_totals_exclusion`, so that a list shows the
  transactions its figure counted.
- **A split counts as its parts** (see [Reading split rows](#reading-split-rows)).
- **A group's total equals the sum of its categories.** It holds because a category's type is its group's (see
  [What a group carries](#what-a-group-carries)). No single figure looks wrong when it breaks, so it is tested
  (`backend/tests/test_report_sign_filters.py`).
- **The spending and income trends leave out a category with no type**, which is one still in `Unassigned`, so a
  trend can be lower than the total beside it. An import's unsorted labels are largely card payments and
  transfers. In the breakdown they mostly cancel out; placed by sign, they would inflate both trends. Moving the
  category into a group ends it.

### Totals in the client

**The server works out every total and count.** The transaction list arrives in pages, so adding up the rows on
hand gives a figure that is too low and looks right. `limit=0` returns every matching row and is only for a list
known to be short.

### Sign

**A total is a signed net.** Income is negated so that it reads as positive, and money going the other way stays
negative: a category whose refunds outweigh its spending is below zero and lowers the total. Dropping the sign
would show those refunds as spending, and a breakdown would no longer agree with its trend.

- **A chart that cannot draw a negative value draws zero.** The number shown beside it keeps its sign.
- **Which categories are selected and how they are signed use the same type.** A category with no type of its own
  takes its group's in both, or received income reads as a large negative expense.

### Averages

- **An average is per elapsed day, scaled to a month, quarter or year.** Dividing by the bars drawn would count a
  partial month as a whole one. The days run from the first transaction in the window to the last.
- **There is no average for a window shorter than one whole unit.** Four months of spending turned into a yearly
  figure is a forecast.
- **Same-span mode uses the mean of its bars**, because each is the same window in another period and they are
  equal in length.
- **One setting, the trend span, limits how far back the multi-period charts reach**, so that they agree on what
  an average covers. It bases the average on recent history instead of on all the data. It is a limit and not a
  second period: a selection longer than the span is drawn whole.

`lib/periodAverage.js` and `lib/trendSpan.js` are the only implementations.

### Cash flow

Cash flow covers every transaction except those in excluded categories, netted.

- **`exclude_from_totals` is the only exclusion.** What is left out of spending is left out of cash flow. A second
  setting would drift from the first.
- **A credit card payment is excluded, and the card's purchases count on their own dates.** An inflow that funds
  spending counts as income if its category counts; a transfer to savings does not.
- **Inflow is the sum of the categories that net money in for the period**, and outflow of those that net it out.
  Adding up transactions by sign gives the same net with larger figures on both sides, which would not match the
  diagram.
- **A category's side is the sign of its net, not its type**, so it can change sides between periods. Its color,
  order and identity do not depend on the side.
- **A rolling window is calendar months**, a month with no transactions included. A shorter ledger starts where
  its data starts.
- **A tag report has no cash flow view**, since one combination of tags can hold categories of both types.

## Transaction splits

A split divides one transaction's amount across categories. The transaction stays one row of `txn`, and each row
of `txn_split` is a *part* of it: a category, an amount and an optional label naming what it covers. There are no
child transactions, so nothing can count twice, and editing, undo and import handle one row. The parts exist
nowhere else. They are backed up, and deleted with their transaction.

SQLite cannot enforce a sum across rows, so `services/txn_splits.py` checks these when a split is saved:

- **The parts add up to the transaction's amount, to the cent.** The amount of a split row cannot be edited by
  hand, and one a source revises is handled [below](#when-a-source-revises-the-amount).
- **Every part moves money in the transaction's direction**, so what a reimbursement can claim from a row has one
  direction.
- **There are at least two parts, each filed in a leaf.** One part is a category assignment.
- **A card charge is not split while an [Amazon order](#amazon-orders) or a [wallet payment](#wallet-funding-pairs)
  counts its money.** Its parts would count as well. The order or the payment is the one to split.
- **Parts may share a category**, because they record items and two items can belong together. A summary
  therefore counts distinct transactions, not rows.

**A split is never lost silently.** No rule takes one, and a row that replaces its duplicate takes the split with
it ([Soft duplicates](#soft-duplicates)).

- **`txn.category_id` keeps the category from before the split**, which removing the split restores. While
  `is_split` is set, a query about what a category holds reads the parts.
- **A part can be uncategorized**, though one cannot be saved that way: its category was deleted, or a source
  raised the amount. It does not fall back to the category from before the
  split.
- **A tag on the transaction applies to every part.** A tag on a category applies only to the parts filed there.

### When a source revises the amount

A sync, an import or a charge leaving an Amazon order can change the amount of a transaction that is already split
or claimed by a [reimbursement](#reimbursable-expenses). The new amount is always taken, because it is what the
bank says, and there is nobody to refuse. `services/amount_revision.py` then fits the rest to it, without guessing
which part changed:

- **An uncategorized part absorbs the change, up or down.** Nobody decided that figure, so nothing is reported.
- **More money with no such part becomes one**, and the row needs review: the user might have put it somewhere.
- **Less money than the categorized parts hold removes the split.** The row is left uncategorized and needing
  review, not returned to the category from before the split, which the user had replaced. A change of sign, or
  to zero, does the same.
- **A claim on the whole of an unsplit transaction follows the amount.** Any other claim stays if it still fits
  and is released if it does not. The category stays, since the money is still owed back.
- **A removed split releases its claims**, because the Reimbursable money that backed them is gone.
- **A completed record whose claim changes or is released is reopened**, since the amounts it was completed on no
  longer hold. What completing it moved stays where it is, unlike a reopening by hand: putting it back can fail,
  and the claims are already right without it.
- **What was removed is kept where the user will look**: on the transaction until it is reviewed
  (`txn.amount_change_json`), and on a record that lost a claim or was reopened. A record left with no
  transactions is deleted, and the transaction names it.

### Reading split rows

- **A query that totals or filters by category reads `txn_effective_sql`**, which gives one row per part with the
  part's category and amount. Selecting from `txn` raises no error and files the whole amount under the old
  category.
- **A query about the payment itself reads `txn`**: duplicate detection, rule matching, recurring detection and
  import.
- **The transaction list shows a split once, at its full amount, until a filter depends on category.** It then
  shows the matching parts, so the rows add up to the figure that opened the list.
- **`split_part_id` identifies a row that is one part.** `t.id` does not, since two parts can share a
  transaction, a category and an amount.
- **An attribute that depends on category needs a second test for the unexpanded list**
  (`Attribute.unexpanded_sql`). There a split is *Uncategorized* or *Excluded from totals* when any part is.
- **In the CSV export a whole split has `--split--` for its category**, because an empty cell would read as
  uncategorized.

An imported order's items can pre-fill a split. The amount paid is divided in proportion to list price, and an
item with no price is left blank instead of guessed.

Which changes a split blocks is in
[How an existing transaction's category can change](#how-an-existing-transactions-category-can-change).
Similar mechanisms are told apart in [`mechanism-index.md`](mechanism-index.md).

## Attached documents

A **document** is a file or pasted text attached to a transaction, such as a receipt. The row (`document`) is the
record, and the file is stored under `documents/` beside the data database. Both are in the data backup.

- **A document can be stored before its transaction exists.** `txn_id` is NULL until it is attached. The file is
  the same either way, so attaching and detaching never touch it.
- **Every wipe of the ledger names `document`**, because a stored document has no transaction to be deleted with.
- **A document outlives its transaction, unless the Trash is emptied or the ledger wiped.** Any other
  delete, such as undoing an import or removing an account, returns it to the stored set first
  (`return_documents_to_stored`), so that it can be attached again after a re-import. It keeps the date it was
  added.
- **A document follows its transaction into the Trash and back.**
- **The row kept from a pair of duplicates takes the documents of the other.** A file it already has stays with the
  other. Undoing does not move them back, unless the kept row is leaving the ledger.
- **An identical file is kept once** on a transaction, and once in the stored set. Two copies of a receipt could
  not be told apart, so the copy already there stays.

### Storage

- **Documents are files, not blobs**, so a backup and a restore copy them without holding one in memory.
- **They sit beside the data database, not in `DATA_DIR`**, so a `DB_PATH` override keeps them with the ledger that
  refers to them.
- **The file is written before its row, and deleted after it.** The two cannot share a transaction, and in this
  order a crash leaves an unused file instead of a document that will not open.
- **Files are removed by comparing the folder with the rows**, never one by one beside each delete. The sweep also
  clears what a crash left. One that can run while a document is being added has to spare recent files, whose row
  may not be committed yet.
- **`sha256` and `byte_size` describe the stored file**, not the upload. The digest shows whether a restored file
  is complete and finds a second copy.
- **A missing or damaged file never costs the ledger.** A backup is made without a missing file, and a restore
  reports one it could not write or that fails its digest, and finishes. A file that is there but cannot be
  opened does stop a backup, because it is a setup mistake that can be fixed.

### Content

- **A large photo is reduced when it is added, and the original is not kept.** A PDF is stored unchanged.
- **A saved email is stored as its HTML or text**, named by its subject, because no browser opens an `.eml`.
  Pasted text is never read as an email, since a receipt can open with a line that looks like a header.
- **Formatted text is stored as HTML**, which keeps a receipt's table, unless it is converted to plain text.
- **Editing a text document replaces it, so its id changes.** Rewriting the file would leave a moment when the
  digest does not match it. Anything holding the id has to take the new one.
- **HTML comes from someone else and is shown as untrusted** (`security-model.md` → *Rendering documents a user
  supplied*).

### Text and search

- **`document.text` is for search only.** Its spacing is collapsed and its length capped; the file has the
  original. NULL means there is no text, as for a photo, and the document works without it.
- **`text_source` records where the text came from**, because the sources differ in reliability: `verbatim` for
  pasted text, which a later extraction must not replace, `html_text`, or `pdf_text` for a PDF's own text layer.
- **`document_fts` is maintained by triggers.** Rows are removed by cascade and added by a restore, where no
  application code runs. It is derived and is not backed up.
- **A stored document is not found by a ledger search until it is attached.** A row found through its document is
  marked, since nothing else on the row shows why it matched.

## Multi-payment purchases

A deposit and a final payment are several movements of money that buy one thing. A **purchase** groups them: a
`txn_link` of kind `purchase` (`services/purchase_links.py`).

**Nothing is excluded, restated or netted.** Every payment is real money on its own date, so the totals are
already right. The link adds the relationship, and no report reads it.

- **A transaction belongs to at most one purchase**, or one payment would count whole in two purchase totals.
  Dividing one payment is a [split](#transaction-splits).
- **A purchase has at least two payments.** One left with fewer is deleted, whether the payment was unlinked or
  deleted for good. A payment in the Trash still belongs, since it can be restored, but is not counted.
- **Payments may differ in sign.** A refund is part of what the purchase cost.
- **Every member has the role `payment`.** The dates show which came first.

`external_ref` is an invoice or order number. `metadata_json` holds a `label` and an `expected_total`, signed as
the ledger signs amounts. **`unaccounted` is the expected total less the linked payments.** It may be a payment
not made or one not linked, and nothing in the ledger shows which. NULL means no expected total was entered, which
is different from zero.

## Reimbursable expenses

Money goes out as an expense and comes back later, often in another month. Both movements are recorded
correctly, but the first month overstates spending and the later one shows an inflow that is not income.

### The holding category

The part owed back is filed in a category in the excluded **`Reimbursable`** group, and so is the repayment. Each
month is then right on its own, and **what is still owed is the group's balance**, with nothing paired. A
repayment that never arrives needs no assumption.

- **Every active category in the group counts.** The user creates them, named for what the money is for, so the
  name stays true after repayment.
- **The group stays excluded and stays a group** (see [System groups](#system-groups)). Counting it would bring
  back the overstated month, and moved into another group it would no longer be found.
- **An empty category here is normal**: nothing is owed at the moment. The empty-category cleanup leaves the
  group alone but offers its empty categories like any others.
- **The outstanding total equals the group's balance**, whatever has happened to the records below.
  A filter on the report marks matching entries and never changes the total.

### Reimbursement records

A record names who owes the money and pairs an expense with its repayment. It is optional, except that settling
needs one. It is a `txn_link` of kind `reimbursement` (`services/reimbursements.py`): `external_ref` is the
person or employer, and `metadata_json` holds the claims, a reminder date and, once completed, the completion.

- **A claim is how much of one transaction's Reimbursable money belongs to this record.** One charge split between
  two friends is two debts, so a transaction can be in several records. It has one claim in each, and claiming
  again replaces it.
- **A claim is an amount, not a split part's id**, because saving a split replaces its parts. The part's label is
  kept for display only.
- **Claims on a transaction never exceed the Reimbursable money it holds**, and have its sign. What is left over is
  *unclaimed* and still counts as owed.
- **That has to stay true when the transaction changes.** A source's new amount is handled
  [above](#when-a-source-revises-the-amount). Any other write that recategorizes a claimed row, changes its
  split or its amount, or moves or deletes the category it is in has to leave enough to cover the claims.
  Otherwise the report shows money nobody owes, or shows nothing owed when something is. An edit is refused with
  the reason. A bulk edit reports how many rows it skipped. A write nobody is there to refuse (a rule, a file's
  labels, a refund following its payment, an undo) leaves the row where it is (`ClaimedRows`).
- **A claim's sign gives its role**: positive is an expense, negative a repayment.
- **The amount expected back is not stored.** It is the sum of the expense claims.

### Settling and completing

A repayment rarely equals the expense. Repaid short is a real cost and repaid over is a real gain, and the amounts
alone cannot tell a short repayment from one still to come. So the user completes a record, and chooses the
category for any difference.

- **A shortfall settles on an expense**, which restates the original month: that money was spent then.
- **A surplus settles on the repayment**, in the month it arrived. Settled on the expense it could need a part of
  the opposite sign.
- **Settling reduces only this record's claim**, so another record's share of the same charge is untouched.
- **A completed record leaves nothing of its own in the group.** A fully repaid pair stays there and nets to zero.
- **A completed record still lists its transactions**, one written off in full included, since nothing else
  records what was written off. It shows the claims it was completed on. What it still claims is less by what
  completing moved, and that is what every total and check reads.
- **Reopening puts back what completing changed**, from a saved copy of the transaction's split, category and
  provenance. If the transaction or a category in the copy has changed since, restoring would discard that
  change, so it is refused with the reason and the amount to put back in the group. Once the group holds that
  amount again, reopening brings back only the claim and leaves the transaction as it is.
- **A record is complete only while its claims balance.** Completing leaves them balanced, so one that loses a
  transaction to the Trash or to deletion is open again, and what it is owed is back in the outstanding total.
  Restoring the transaction completes it again. This is worked out on every read and nothing is written. Changing
  its claims while it is open drops the completion, and what completing moved stays where it is.
- **A record with only repayments is a credit.** It completes like a surplus.

### Reminders

- **The date belongs to the record**, since one charge can be two debts with two dates. Unclaimed money has only
  the household default.
- **No date means follow the default, and an empty one means no reminder.** The two are stored differently so that
  turning a reminder off lasts.
- **The default is shared by the household and backed up.** Zero turns it off.
- **Time is counted from the oldest expense**, so recording a debt late or receiving part of it does not postpone
  the reminder.
- **Only money still owed is due.** A surplus, a credit or a completed record raises nothing.
- **Reminders are grouped by the owner of the expense**, where the household has more than one personal owner.

## Open

Decisions still owed about what is stored or counted, each naming the backlog item that will settle it. See
`AGENTS.md` → *Obstacles and owed decisions*.

- **Should each account have its own currency?** The ledger holds one today
  ([One ledger currency](#one-ledger-currency)).
  → [`backlog/per-account-currency.md`](backlog/per-account-currency.md)
- **Should applying a rule when it is saved spare what was set by hand?** It overrides hand edits today
  ([Rules and hand edits](#rules-and-hand-edits)).
  → [`backlog/rule-and-tag-improvements.md`](backlog/rule-and-tag-improvements.md)
- **Do categories from an online categorizer count in totals before they are reviewed?**
  → [`backlog/online-categorizer.md`](backlog/online-categorizer.md)
- **Is a second date for cash-basis timing (`cash_date`) worth having?** A figure for one period would then
  open a list with purchases dated outside it.
  → [`backlog/cash-basis-reporting.md`](backlog/cash-basis-reporting.md)
- **Should a transfer pair that is not a recurring series be stored?** Pairs are worked out on each scan, so
  nothing else can tell that a row is half of one
  ([Money movement and transfer pairs](#money-movement-and-transfer-pairs)).
  → [`backlog/recurring-detection.md`](backlog/recurring-detection.md)
- **What should happen to a named row in a covered range whose only match is a coincidence?** It is refused
  today, even when its real match is on another account or nowhere. Also open: a history of duplicate
  decisions, with undo for a whole batch.
  → [`backlog/duplicate-detection-improvements.md`](backlog/duplicate-detection-improvements.md)
- **Can a document belong to an order, and can one document cover several transactions?** Today it is attached
  to one transaction.
  → [`backlog/document-extraction.md`](backlog/document-extraction.md)
- **Can detail be added to transactions already held, from the stored rows of refused duplicates?** Also open:
  undoing one [wallet funding leg](#wallet-funding-legs).
  → [`backlog/amazon-paypal-improvements.md`](backlog/amazon-paypal-improvements.md)
- **Which of the invariants here should a checker test, and should it repair or only report?**
  → [`backlog/data-consistency-checker.md`](backlog/data-consistency-checker.md)
