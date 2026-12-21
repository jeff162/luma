# Data Model

What each field and state means, the invariants that hold between them, and the reason for each. How
they are exposed through the API and the UI is in `architecture.md`.

## Contents

- [Core hierarchy](#core-hierarchy)
- [Owners](#owners)
- [Accounts](#accounts)
- [Transactions](#transactions)
- [Categories](#categories)
- [Rules](#rules)
- [Recurring series](#recurring-series)
- [Import batches and profiles](#import-batches-and-profiles)
- [Watched import folders](#watched-import-folders)
- [Transaction links and Amazon order import](#transaction-links-and-amazon-order-import)
- [Backups](#backups)
- [Schema evolution](#schema-evolution)
- [Reporting assumptions](#reporting-assumptions)
- [Transaction splits](#transaction-splits)
- [Attached documents](#attached-documents)
- [Multi-payment purchases](#multi-payment-purchases)
- [Reimbursable expenses](#reimbursable-expenses)
- [Open](#open)

## Core hierarchy

`Owner -> Account -> Transaction -> Category (leaf) -> Category group`

- an **owner** is a person or a shared household bucket
- an **account** belongs to at most one owner
- a **transaction** belongs to one account
- a transaction is assigned to one leaf category or, when **split**, to a set of allocations that each
  name a leaf and together sum to its amount
- a **leaf category** belongs to a top-level category group

## Owners

Owners are household members or shared buckets (Alice, Bob, Shared). An owner holds accounts, scopes
some rules, divides dashboard views, and decides whether its new transactions arrive flagged for review
(`owner.flag_new_for_review`, see [`needs_review`](#needs_review)).

`owner.count_uncategorized_in_tasks` (default on) decides whether the owner's uncategorized rows count
toward the Uncategorized transactions task (`routers/tasks.py`). Unlike the review switch it is read
whenever the task is counted and stores nothing on a row, so switching it off takes every one of the
owner's uncategorized rows out of the count, older ones included, and switching it back puts them in. A
row with no owner always counts. The task's link carries an "is not" owner chip for each owner switched
off (`link_filters`), so the list it opens holds the rows it counted.

**A transaction's owner is its account group's**: the root's `owner_id`, read through the account and
never stored on the row (`group_owner_sql` in `services/account_groups.py`). It is the owner axis every
filter, summary, rule and task reads, so it cannot disagree with the account, and changing an owner
rewrites nothing. A filter selects an owner's rows as a set of accounts (`owner_accounts_sql`), which
keeps the transaction table's account index usable.

- **An owner is set on the group's top account.** A member's own `owner_id` lies dormant, as its other
  root-read settings do, and is its owner again once detached. Making a member the primary keeps the
  group's owner (`ROOT_SETTINGS`).
- **A change of owner re-applies the rules** to the group's rows, since a rule can be scoped by owner:
  setting the top account's owner, and merging or detaching an account whose group owner differs.

### Owner lens

Each user can narrow the scoped pages (Dashboard, Transactions, Accounts, Rules, Recurring, Tasks) to
chosen owners with the Owner view switch. It is a view filter and not a permission: anyone can switch it
off, and it never changes what a write does. A rule created under the lens gets no owner scope from it.

- **Stored per user** as the `ui.ownerLens` preference: on or off, and the chosen owner ids, where
  `unassigned` stands for rows with no owner, as in the owner facet. The view needs at least one real
  owner; Unassigned on its own narrows nothing. The set is kept to owners that still exist.
- **Only the scoped pages read it** (`OWNER_LENS_ROUTES`). Categories, imports and settings are not
  scoped by owner, so a report opened from one of them is not narrowed, and the Settings CSV export
  ignores it.
- **A transaction read sends it as `owner_lens`**, which rides the facet dependency
  (`services/transaction_facets.py`). It ANDs with the owner chip instead of ORing into it, so a chip can
  narrow inside the lens and never widen past it. It is in `FACET_PARAM_NAMES`, so a bulk "select all
  matching" resolves the same lensed rows the list showed.
- **A list held whole is narrowed by what each item reaches.** An account reaches its owner. A recurring
  series reaches the owners of its rows, or for a suppressed series, of the rows it held when suppressed.
  A rule reaches its owner scope, its scoped account's owner, or otherwise the owners of the rows it
  matches now (`services/rule_owner_reach.py`). That is a ledger scan, so its answer is cached in
  `db_meta` against `rule_reach_epoch`, which triggers move on a write to the rules, to an account's
  owner, group or type, or to a transaction field a rule compares. Categorizing or tagging a row leaves
  it alone. An item
  shows when it reaches a lens owner, and an item that reaches no one yet (an empty series, a rule that
  matches nothing) shows to everyone, since it could apply to anyone.
- **Recurring signals are narrowed on the server**, by their series, and counted again over what is
  left, so the Needs attention badge counts only findings the list shows.
- A single series' own report is not narrowed: its count is a fact about the series.
- **A task follows the view when what it reports belongs to owners**: one counting rows or accounts is
  recounted over the chosen owners' (uncategorized transactions, the recurring findings, unreconciled
  balances, Amazon orders to review by the Amazon account imported into), and one about a single owner's
  account or group shows only to that owner. A watched folder's files follow the owner of the one account
  its source imports into, except for an administrator, who can fix the folder whoever's account it feeds;
  a source that reads its accounts from the file stays whole. Tasks about the rule checkup, connections or
  the installation stay whole. `_narrow_to_lens` (`routers/tasks.py`) holds the list. Dismissal runs first, on the whole count, because a dismissal mark ratchets down to the lowest
  count it sees: a narrowed count would lower it, and the task would come back as soon as the view was
  switched off. The navigation badge counts what the Tasks page will show, so it is narrowed by the view
  as chosen on every page, not only on the scoped ones (`choiceParams`); otherwise it would change as the
  user moved between pages.
- **The navigation dots are the Tasks list grouped by page.** Another page's nav item carries a dot when
  a task the Tasks page shows links to it (`lib/navTaskAttention.js`), so dismissing, muting or resolving
  the task clears the dot. There is no attention state apart from the tasks; a condition that should dot a
  page becomes a task first, which gives it dismissal.

## Accounts

An account is a bank, card, wallet or marketplace account, created by mapping a connection, by a CSV
import, or by hand. It is a reporting and ownership dimension. The balances a source states for it are
kept beside it (see [Account balances](#account-balances)).

### Data-source linkage

**A `connection` row is the link the app holds a credential for, and its kind depends on the provider.**
For Plaid it is an *account connection*: one bank login with its own token, usable only with the app secret
in `provider_config`, which is Plaid's *provider connection*. For SimpleFIN it is the *provider
connection*: one bridge credential, whose links to institutions SimpleFIN manages outside the app. These
docs say "connection" for the row and name the kind only where the two behave differently: revocation,
exposure, restore and removing a provider.

An account fed by a data connection carries `external_account_id` (the provider's per-account
handle, the upsert key on connect and sync, `UNIQUE`), `connection_id` (FK to `connection`,
`ON DELETE SET NULL`) and `provider` (the provider key, or the `csv` / `manual` sentinels). CSV and
manual accounts, and any account whose connection was removed, have `connection_id IS NULL`.

The per-bank credential lives on the `connection` row. The aggregator's app-level credential, one per
provider, lives in `provider_config` with its secret vault-encrypted. The provider seam and the
credential resolver are in `architecture.md` → *Data providers*.

A connection is shown by `connection.nickname` where the user set one, otherwise by `institution`
(`services/connection_names.py`). The nickname is display only. `institution` stays the provider's value:
a re-link rewrites it, account creation is passed it, and labels stored from it keep the value they were
written with, a sync card's title (see [Sync import cards](#sync-import-cards)) and a sync log row's
`institution`. Those are rewritten where they are read for the screen. A removed connection takes its
nickname with it, so what it left behind reads as recorded. Blank, or the institution's own name, stores
NULL.

### Connection account mapping

`connection_account`, keyed `(connection_id, external_account_id)`, is a connection's account mapping:
the counterpart of a CSV import's account step. It records

- what the provider offers: `provider_name`, `provider_official_name`, `provider_type`,
  `provider_subtype`, `provider_mask`, `provider_currency`. These are kept apart from the local account
  so the mapping screen still shows what the bank calls an account after the local one is renamed
- what the user decided: `mapping_mode`, `account_id`, `target_account_id`
- that account's coverage: `coverage_start_date`, `coverage_through_date`, `terminal_window_days`,
  `history_complete`, `history_empty_streak` (see [Coverage has two shapes](#coverage-has-two-shapes))
- `replaced_by`: the provider account of the same connection that took over the local account this one
  fed. Set only on a `skip` row
- `last_listed_at`: the last day a pull's provider listing (`complete_listings`) returned this account
  whole. NULL for a provider that lists nothing. Kept here rather than read from the sync log, which is
  prunable and which a restore leaves empty

Connecting a bank writes these rows with `mapping_mode = NULL` and creates no local account. Nothing
lands until the user says what each provider account is.

| mode | effect | what duplicate detection gets |
| --- | --- | --- |
| `existing` | the connection linkage is stamped onto the chosen account | same-account exact-hash and coverage rules apply directly |
| `group` | a new account whose `parent_account_id` is the target's group root | the group's compare target, so exact-hash matches resolve across the group. Not an alias: a sibling is a different physical account, so coverage does not span the pair |
| `new` | a plain new account | the soft-flag sweep only |
| `skip` | no local account, and the choice is remembered | sync counts the rows as skipped, and *Refresh accounts* does not recreate the account |

- **Mapping is idempotent and revisitable**: the same call after Link or months later, because for a
  metered provider re-linking to start over may not be available.
- **A provider handle already held by a local account is adopted as `existing`.** The handle outlives
  the mapping row, which a disconnect cascades away, so a reconnect would otherwise start a second copy
  of every account.
- **Switching an already-linked account to `group` or `new` reuses that account**, found by its handle or,
  when another provider account has taken the handle, by the row's own `account_id`.
- **A local account is fed by one provider account.** `account.external_account_id` is a single handle,
  and sync resolves rows through it, so two provider accounts left pointing at one local account mean one
  of them has its rows dropped. A provider that reissues ids after a re-link on its side produces exactly
  that pair. Every mapping write settles it (`_resolve_shared_claims`), and so does every pull, once its
  listings are recorded:
  - the provider account a request newly points at the account wins; two newly pointed at it in one
    request are refused, as there is no telling which replaces the other
  - otherwise the one listed most recently wins, the handle's holder among several listed the same day
  - with no listing to go on, nothing is retired and the holder keeps the handle, whatever order a save
    names them in.

  The others become `skip` with `replaced_by` set and leave the mapping screen. A winner that did not hold
  the handle has its coverage cleared, since its walk recorded history whose rows were dropped; a mapping
  save then pulls that history, while one settled by a pull is left to *Fetch more history* (the routine
  window catches its new rows, and after a reissue the old id had delivered the rest). A winner that later
  stops feeding the account hands back the rows it replaced, as visible skips.
- **Only `existing` and `group` feed the alias machinery** (`account_duplicate_compare_targets`,
  `explicit_alias_csv_values`), and only an alias unlocks the coverage rules. Two accounts kept apart
  get the soft-flag sweep and auto-confirmation of exact in-group matches.
- **The table rides the data backup.** Nothing in it is a credential, and a data restore has to wipe
  coverage: a restored three-month-old ledger with a surviving coverage claim would hard-reject the rows
  a re-sync brings back.

### Type

`account.type` is one of `depository`, `credit`, `savings`, `loan`, `investment`, `other`, the
marketplace `amazon`, or one of the two wallets, `paypal` and `p2p`. It is user-editable, and it is what the account-type rule
scope and the account-type filter match (see [Rules](#rules) and *One facet registry, both halves*). Both
read the type of the row's *effective* account, so a merged child counts as its group's type.

- A recognized PayPal import sets `type = 'paypal'` on a **newly created** target account only.
- Approving a PayPal source's money-movement `Type`s also types that source's accounts `paypal` while
  they are still generic (`depository`, `other`, `p2p`), because the money-movement rules are scoped by
  account type. A non-generic type the user set is never overwritten.
- `amazon` is a marketplace kind and is hidden from the generic CSV importer. `paypal` is not; PayPal
  files use the generic importer.

**A wallet is what the type says, never a separate switch** (`services/wallet_accounts.py`): an account
that pays from a bank or card and cashes out to one, whose rows form
[wallet funding pairs](#wallet-funding-pairs). Credit, loan and the deposit types are not wallets: a card
purchase has no same-time mirror on another account, and its later payment is an ordinary transfer.

- **`account.wallet_match_text`** is the text a bank or card row contains when it is this wallet's other
  side; the type does not name the service. NULL is never set, and is filled the moment an account becomes
  a wallet (`fill_wallet_match_text`, from every write that creates or retypes an account): `PayPal` for a
  `paypal` account, else the account's name, else its institution. The name comes first because a
  provider's institution label carries suffixes no bank descriptor repeats.
- **Becoming `paypal` sets `PayPal`** whatever the text was, since the type names the service. Any other
  retype keeps the text.
- **A row names the wallet** when its text contains the match text, or one of the other forms of the
  service that text names (`descriptor_forms`). PayPal's text also finds `PP*` at the start of a word: one
  card writes `PAYPAL *MERCHANT` on some charges and `PP*MERCHANT` on others, with no pattern the rows
  reveal. Only the service's own text carries its forms, so text the user changed finds just itself.
- **`''` is the user saying this wallet has nothing to find**, and is kept. Text is otherwise at least
  three characters, since shorter text matches inside unrelated descriptors.
- It is read from the group root when that has a value, else from the row's own account, the way type is.
- **Which rows name a wallet is stored** (`services/wallet_mentions.py`), because wallet pairing and its
  review would otherwise search the text of every row. `txn_wallet_mention` holds each row whose text
  contains a wallet's lowercased match text or one of its forms, keyed by that text, and
  `wallet_mention_term` the texts and forms it covers. It is a superset, confirmed row by row with
  `names_wallet`, since a form there counts only at the start of a word. Triggers keep it, on the four
  text columns of `txn` and on an account's type, match text and parent; a text new to the table is
  looked for in every row. It is derived, is not backed up, and is settled against the wallets at every
  start.

### Names and labels

`display_name` is the label used outside the Accounts page. A standalone account keeps it equal to
`name`; a merged child inherits its parent's, so inside a group it names the group. A member is named by
its own `name` where one has to be told from another, such as an account report's source column.

**An account is labelled by that name alone.** The mask is detail for the Accounts page, filter-list
hints, suggested names and last-four matching; it is never appended to a name. Users put digits in names
when they want them, and a suffix would repeat them or, on a merged member, add a number the group's name
does not carry.

A duplicate report names a ledger row's account the same way (`_account_label_sql`). The incoming side of
a hard reject is not in the ledger and shows the source's own label, digits included, since that is all
there is to identify it by.

### Account groups

`parent_account_id IS NULL` marks a top-level, selectable account. A child keeps its own name and mask
on the Accounts page and resolves through its parent everywhere else. Groups are one level deep:
regrouping a parent under another top-level account makes every member, the old parent included, a
direct child of the new one.

Merging sets `parent_account_id` and moves nothing, which is what lets a detach reverse it.

**Making a member the primary** (`POST /accounts/{id}/make-primary`, `account_groups.make_root`) swaps it
with the root: every other member, the old root included, becomes its direct child. Nothing is detached, so
no duplicate pairing changes.

- **The group keeps its settings.** The new root takes the old root's root-read settings (`ROOT_SETTINGS`)
  and its tags, and leaves its own with the old root, where they lie dormant as a member's do. Making the old
  root the primary again restores both exactly.
- **The group takes the new root's name**, since a root's display name is its own name.
- **Answers keyed by the root follow it** (`services/group_root_change.py`). A stored account id resolves at
  read time, but a key that embeds the root's id is compared as text: the balance flags' dismissals
  (`balance_history`, `closed_balance`), the recurring signals' dismissals, whose series fingerprint names
  the account scope, and a transfer series' `transfer:<from>:<to>` key. All are re-keyed to the new root.
- **A closed member is refused**, since the root's close date closes the whole group.

**Merging a whole group into another** makes the target's root the merged group's, so its series keys are
re-keyed the same way. Its balance flags' dismissals are not, since the merged group has another balance.
**Removing an account with its transactions moved** to another is the same as a merge here: its series keys
take the target group's root (`reassign_account_references`). A detach re-keys nothing: the group's answers stay with the group, and nothing tells which were about the
account leaving.

**A quiet primary is suggested for replacement** (`services/group_primary.py`): when an open group's root has
had no live transaction for 90 days while exactly one other open member has, a Task per group suggests making
that member the primary, since a replaced card is the usual cause and the old card cannot be closed on its
own while it is the root. The task's id names the member, so putting it away holds for that suggestion.

### A stored account id is a reference into a mutable graph

Because a merge rewrites nothing, an account id stored in another table can become a child after it was
written, while the transactions it was meant to select resolve to the group root. Every account
comparison has two sides that must resolve the same way: the **row side**
(`COALESCE(parent_account_id, account_id)`, the effective account a transaction sits on) and the
**stored side**. A raw stored id compared against a resolved row side selects nothing and raises
nothing.

`backend/services/account_groups.py` holds both forms of the resolution: `effective_account_id_sql` for
queries, `effective_account_id` / `account_group_member_ids` for id lists. API filters resolve the ids
they are given in SQL (`account_membership` in `services/transaction_facets.py`), so a child id passed
as `account_ids` means the group it belongs to. No list filter selects one member of a group; a list
tells members apart by each row's own account (`source_account_raw_name` and `source_account_mask`).

How a column behaves depends on whether it names a **matching scope** or a **specific account row**.

- **Scopes resolve.** `category_rule.account_id` (which rows a rule governs), `recurring_series.account_id`
  (which rows a series owns), `amazon_funding_map.funding_account_id` and `amazon_account_id`, and
  `import_batch_account.account_id` (dedupe coverage, through `duplicate_detection.scope_id_for`).
- **Specific references stay raw**, and a merge is meant to change what they select.
  `account_tag.account_id` attaches a tag to one account row, so a merged child's tags lie dormant and
  return on detach. `account_pair_distinct` asserts something about two account rows, and a merge
  deletes the row. `connection_account` and `csv_import_profile` name a write target, where a merged
  child is a legitimate destination because its rows roll up through the row side.

`backend/tests/test_account_group_references.py` derives every foreign key into `account(id)` from the
schema and fails until a new one is classified. Filter behavior is pinned in
`backend/tests/test_merged_account_filters.py`.

Repointing a stored id is correct in one place, `reassign_account_references`
(`services/account_references.py`), where the account row is about to be deleted and the merge can no
longer be reversed.

### Removing an account

`txn.account_id` is `NOT NULL`, so removing an account has two possible outcomes for its transactions:
they move to an account the user names (`transactions=reassign&target_account_id=…`) or they are deleted
with it (`transactions=delete`). The parameter is required once the account holds any row, so history
is never destroyed implicitly. An empty account is removed without a question.

- **Deletion does not go through the transaction trash**, because a trashed row still carries the
  `account_id` that is about to stop existing.
- **Both outcomes are permanent.** After a reassignment nothing distinguishes the moved rows from those
  already on the target, so an undo would need a per-row record of what moved, the unbounded
  accumulation `scale-and-limits.md` rules out.
- **What follows the transactions is declared.** `services/account_references.py` holds one row per
  foreign key into `account(id)` with a disposition for each removal path: `FOLLOW` (re-point at the
  account taking the history), `CLEAR`, `DELETE_ROW`, `CASCADE`, `CALLER`, `STRUCTURAL`. Both paths
  derive their statements from it, so a reference with no disposition is a test failure
  (`tests/test_account_reference_disposition.py`).
- **`recurring_series.account_id` follows.** Its foreign key is `ON DELETE SET NULL`, and a NULL account
  scope means every account, so leaving it to the key would widen a one-card series to the whole ledger.
- **`amazon_funding_map` follows.** Its foreign key cascades, which would delete the instrument mapping
  for the history being moved.
- **A connection's mapping is released, not moved**: `connection_account.account_id`,
  `target_account_id` and `mapping_mode` are cleared. `account.external_account_id` is `UNIQUE`, so
  re-pointing would feed an account the user never mapped. The mode is cleared with the target because
  a mode with no target reads as decided while `apply_account_mapping` skips it.
- **A group root refuses removal** until its children are removed or ungrouped, or another member is made
  the primary. Removing a root would mean choosing which member takes its place, a separate decision
  from where the transactions go.

`account.trashed_at` is vestigial. Nothing sets it; migration 64 cleared it, and that step replays
after a restore because an older backup can carry trashed accounts. The column stays because every
backup carries it, and the read paths that filter on it are left in place.

### Closing an account

`account.closed_on` is the last day an account was open; NULL is open (`services/closed_accounts.py`).
Closing removes nothing and changes no row: the transactions, balances, rules and series stay, and the
account stays in every filter and report, because its history is still real. What it records is that
nothing dated after that day should arrive.

- **Any account can be closed.** A group root's date closes the group, members and all. A member's closes
  that account alone, as a replaced card is, while the group goes on. A member's rows are late against the
  earlier of its own date and the group's. On the Accounts page a closed member is listed with the closed
  accounts under its group's top row, and an open group whose other members are all closed reads as a single
  account.
- **Never in the future.** A close date is a fact about the past, and one ahead of today would let a
  transaction arrive "after" a close that had not happened.
- **A transaction dated after the close is imported like any other.** Refusing it would lose a charge
  that did happen, which is exactly what someone needs to see. Live rows dated after their close date
  are the `after-close` attribute and raise a Task (`after_close_txns`), dismissed by count and
  mutable as a rule alert's is. Derived from the dates rather than recorded at arrival, so a close date the
  ledger already contradicts is reported at once: either the date or those rows are wrong. The transaction
  date is what is compared, so a purchase made before the close and posted after it is not reported.
- **A closed account is still offered** by the account pickers, after the open ones and marked closed,
  because older statements of a closed account still belong on it. It is listed among a mapping row's
  possible matches but never offered as the one-click match, since a new value is more likely its
  replacement.
- **A data source's mapping to a closed account is not taken as answered for a file with rows dated after
  the close**, because those rows may belong to the account that replaced it, and only the person importing
  can say. The import's mapping step shows that account value as undecided, naming the closed account and
  its date (`closedAccountCheck.js`, reading each value's latest date from `POST
  /import-export/preview/account-dates`), and the watched-folder scan parks the file (`_late_on_closed`).
  Choosing the closed account again answers it for that import: the source still points there, so the next
  file with later rows asks again. A file of only older rows imports as before, and a saved Skip is not
  affected, since skipping is not a claim about the account. A connection needs no such question: the
  provider names each account exactly, so late rows go on it and raise the Task.
- **A balance a closed group still holds by the ledger is flagged on its row**, since a closed account holds
  nothing and a remainder usually means the final payment or transfer is missing. A closed member is not
  flagged: a group has one balance, and a replaced card's usually moves to its successor with no
  transaction to show for it. Only the user knows
  whether it matters, so it can be dismissed; the dismissal is in the shared `signal_dismissals` store,
  keyed to the group and its close date, so closing again on another date asks again.
- **A closed group's balance is never stale** (see [Account balances](#account-balances)), and the balance
  totals count nothing for it after the close (see [Balance totals](#balance-totals)). A closed member
  changes neither, since the group's balance goes on.
- **A recurring charge due after the group's close is neither upcoming nor missed** on a series scoped to
  the group, since it cannot arrive there.
- Backed up with the account row.

### Distinct-pair assertions

Three sparse tables record that two things the system would pair are different. Each stores its pair
canonically (`*_low < *_high`), cascades with either side, and rides the data backup.

- **`suspect_pair_distinct`**: "these two rows are not the same charge". Written by *Keep* on a
  soft-flag suspect. `resolve_suspect` records the pair before clearing the `suspect_duplicate_of`
  pointer that names it. Both dedupe sweeps skip a recorded pair. It carries `flagged_txn_id` and
  `reason` so an undo (`POST /accounts/duplicate-pairs/reopen`) restores the original finding instead
  of re-deriving one under matching rules that may have changed. It says nothing about the accounts.
- **`account_pair_distinct`**: "these two accounts are different physical accounts". Written only by an
  explicit answer to the account question (see
  [Are these two accounts the same account?](#are-these-two-accounts-the-same-account)). The sweep
  skips every pair of rows across the two accounts. A merge deletes the row, since it contradicts it.
- **`amazon_charge_distinct`**: "these two charges are distinct purchases", from *Not duplicates* on the
  Amazon reconciliation report. The unaccounted grouping will not chain an asserted pair, and an
  order-anchored duplicate bucket is skipped only when every pair in the group is asserted. A re-import
  that adds a new copy forms new, unasserted pairs.

### Account balances

`account_balance` holds the balances a source **stated** for an account, one row per account, date and
source (`services/account_balances.py`). A balance on any other date is derived from a stated one and the
ledger in between, so no stored figure has to follow later edits to the ledger.

- **`balance` is the household's position**: positive for money held, negative for money owed. Each source
  converts its own sign on the way in (`building-a-connector.md` → *Balances*), so derivation and totals
  never ask an account's type. A transaction's `amount` lowers the position on every type alike.
- **`available` is what the source says can be spent now**, funds in a bank account or remaining credit on
  a card, as stated. It is not a position and takes no sign.
- **Keyed to the raw account row**, not the effective account, because a balance describes one physical
  account. A merge leaves it in place, and removing the account deletes it, since the account taking the
  history has a balance of its own.
- **A source restating a date replaces its figure for that date**, since a provider re-reports the same day
  on every sync. `source` is `provider`, `manual` or `import`.
- **`import` is a balance read from a file's balance column** (`column_map.balance`): each date's closing
  figure, recorded against the import (`import_batch_id`) and removed when it is undone, never on its own
  (`account_balances.balances_from_column`). Whether the file runs oldest or newest first, and whether it
  states a card's balance as what is owed, are read from the file: between neighbouring rows the balance
  changes by the later row's amount, and the reading that holds for 90% of them is taken. A column no
  reading fits is refused for that account, and its transactions still import. Only with no two
  neighbouring balances to compare does the account's type decide the sign. Pending rows give none, and
  a row skipped as a duplicate still gives its balance, which describes the account rather than the row.
- **`manual` is a balance entered by hand** (`PUT /accounts/{id}/balances/manual/{date}`), for an account
  nothing reports one for, or to set one right. It is a position like any other, never dated in the
  future, and the only kind the user can remove one at a time: a provider's next sync would restate its
  own, and an imported one goes with its import. On a connected account the next report is a later date
  and takes over as the anchor.
- **Nothing is recorded for a provider account with no local account** (unmapped, or Skip), or for an
  account in another currency, for the reason its rows are discarded.
- Backed up (`account_balances`): a provider reports only its current balance, so nothing re-derives an
  earlier one.

**The balance today is derived per group** (`current_balances`), and is what the Accounts page shows on a
group's top row.

- **It anchors on the latest balance any member stated**, the latest recorded among those on one day,
  because a group is one account to the rest of the app.
- **It is carried forward through the group's live, posted rows that posted after the anchor**
  (`posted_date`, else `date`), since a source's balance counts rows by when they posted. A stated balance
  is taken as that day's closing balance, so a row posted on the anchor's own date is already in it. A
  pending row is left out, as no source's balance counts one.
- **It is stale after `STALE_AFTER_DAYS` with no newer balance**, by the anchor's source: 7 days for
  `provider`, since a connected account restates its balance on every sync, and 35 for `manual` and
  `import`, since a balance entered by hand or imported is usually from a monthly statement. A closed
  group is never stale, since nothing will state a newer balance for it.
- **A second member stating a balance within `LIVE_FEED_WINDOW_DAYS` (7) of the anchor is reported**
  (`also_reporting`):
  two live feeds into one group, of which only the latest can count.

**A running balance runs back from today's** (`running_balances`): the balance just after each row is
today's balance with the later rows' movement undone. Earlier stated balances do not restart it, because
a figure that changes where a stated balance sits would hide the discrepancy instead of showing it.

- **It counts in the order of the date the list is sorted by**, transaction date or posting date
  (`BALANCE_DAY_SQL`). Counted by one date and listed by the other, the figures would not read as a running
  total down the list. A list sorted by anything else gets none.
- **Within a day, credits count before debits** (`IN_DAY_ORDER_SQL`), as banks generally post them, then
  by id. The list's date sorts break ties the same way, in the sort's direction.
- The transaction list adds it on request (`running_balance_account_id`), outside the filter, so a
  download or a bulk selection never carries it.

**Stated balances are reconciled with the transactions, allowing for lag**
(`services/balance_reconciliation.py`). A stated balance is a snapshot taken at some moment, not a day's
close, and a source can date a row days before its balance reflects it or deliver the row days after the
balance moved. So no snapshot is compared with the rows through its own date alone.

- **A snapshot reconciles at an opening level** when the ledger's balance at the close of some day within
  `RECONCILE_LAG_DAYS` (2) either side of its date, worked from that level, equals it, or does with only
  some of the next day's rows (up to eight a day are tried in every combination; a busier day is taken
  whole or not at all). Rows count by posting date, as for today's balance.
- **Consecutive snapshots sharing a level reconcile.** One no lag explains starts a new level. A level the
  snapshots leave to return to the one before it was lag or a correction and is dropped, however long it
  lasted, so what is reported is the level changing and staying changed: a row missing or one too many.
- **The first level is the baseline, whatever it is**, because rows dated just before the first stated
  balance may not be in it yet and nothing earlier can show which.
- **A discrepancy is `{since, amount}`**: the first snapshot no lag explains, and how much higher or lower
  the balances have stood than the transactions account for. It also carries that snapshot's balance and
  the last one before it that the transactions do account for (`agreed_on`, after any excursion that was
  dropped), and `rows_from`..`rows_to`, the transaction dates that can hold the row behind it: posted from
  the lag before `agreed_on` to the lag after `since`, reaching back to the date of any row posted in that
  span. The account's report lists those dates when the discrepancy is clicked. It is reported once it has lasted
  `REPORT_AFTER_DAYS` (4), a separate figure from the lag because what it waits for is delivery: a source
  has sent the rows behind a balance days after the balance moved. It shows on the account's page, its
  Accounts-page balance and its Balances row. A Task reports the accounts with one, as an alert once it has
  lasted `ESCALATE_AFTER_DAYS` (8). Dismissing one is shared, in the `signal_dismissals` store, keyed to the account and `since`,
  so a later discrepancy on the account is reported afresh. The findings are cached in `db_meta` against
  `BALANCE_HISTORY_EPOCH_KEY`, which every input moves; the age and the dismissals are applied on read.
- **A group whose transactions cannot account for its balance is not reconciled.** Automatically when every
  stated balance is the same over at least `REPORT_AFTER_DAYS` while rows posted between them
  (`passes_through`): a wallet paying from a bank whose feed sends the payments but not the funding, so its
  balance stays $0. It is judged from the data, so it stops applying once the balance moves. Otherwise the
  user says so with `account.skip_balance_reconcile`, offered below an account's discrepancies and in the account's
  menu, for a feed that sends only some of an account's rows. It is read from the group root and set only
  there, like `exclude_from_balance_totals`.

**`account.exclude_from_balance_totals`** keeps an account's balance out of the balance totals. It is read from the
group root, as type is, so a member's own value lies dormant until it is detached, and the API refuses to
set it on a member. An `other` account is out whatever the column says, because the type says nothing
about what the account is; the column keeps its value so a retype restores the user's choice.

### Balance totals

The balance total is the sum of the counted groups' balances on a date (`services/balance_totals.py`),
shown on the Dashboard's Balances frame.

- **A group counts unless its root is trashed, excluded from the totals, or of type `other`.** Only the owner
  filters (chips and the owner lens) narrow it, read from the group root. The other facets select
  transactions, and a balance belongs to an account.
- **A balance on a past date comes from the nearest stated balance on or before it**, carried forward
  through the rows posted after it; before the first stated balance it is worked back from that one. Each
  stated balance counts from its own date on, so a figure entered to correct an old error does not move
  the history before it. On today's date this is the balance `current_balances` gives. It differs from the
  running balance, which runs back from today so a discrepancy stays visible; the totals want each date's
  best figure, and the discrepancy is shown on the account.
- **Before a group's coverage begins it is left out**, not given the flat figure working back would
  produce. Coverage begins at its earliest stated balance or posted row.
- **Assets and liabilities split by the sign of each group's balance**, so no account type is asked.
- **A group whose coverage begins inside a period opens it at zero**, so the period's change is always the
  end's total less the opening's. That is right for an account opened in the period, and overstates
  the change for one whose records merely start late.
- **After its close date a group holds nothing**, whatever its last figure was, so a group closed inside a
  period ends it at zero, and one closed before the period (before its opening, or before its end where
  it has none) is left out. A remainder the ledger still shows is flagged on the account instead (see
  [Closing an account](#closing-an-account)), not carried in the totals.
- **An investment account is treated like any other**: its stated balances and the money moving in and
  out. Holdings are not tracked.
- **A history its transactions do not explain is flagged.** Worked back from the first stated balance, a
  balance that goes more than `HISTORY_TOLERANCE` onto the wrong side of zero for its type (owing on a
  held account, holding on an owed one, far from zero either way on a wallet or marketplace) says rows are
  missing, as with a wallet imported from statements that carry no balance. The flag shows on the account's
  Balances row, its Accounts-page balance and its account page, and changes no figure. It is judged only
  for a group the totals count (`COUNTED_GROUP_SQL`), since leaving the group out of them is one of its
  remedies; excluding a group hides its flag and dismisses nothing. Dismissing it is shared, in the
  `signal_dismissals` store, keyed to the account and the stated balance the history was worked back
  from, so entering an earlier balance judges the new history afresh. Later history is not judged here: the
  stated balances are reconciled with it (see *Stated balances are reconciled* above).
- **The flag offers two remedies besides dismissal.** One is a balance from a statement on
  `balance_date`, which gives the earlier history its own starting point and keeps it: the day before the
  group's rows switch from imported files to a connection where they do (`connection_seam`: the day before
  its first synced row, with earlier rows from elsewhere), and otherwise the day before `suggested_from`.
  The other is a start date, `suggested_from`: the earliest day from which the worked-back history stays
  on the right side. Nothing is entered for the user: the missing amount is not in the ledger, and a
  figure made up to fit would hide the warning without making the history right.
- **`account.balance_totals_from` is the first date the totals count a group from**, read from the group root
  and set only by the user. Before it the group is left out, as before its coverage begins, and the flag
  judges only the history from it. It changes nothing else: the account's own balance, running balance and
  checks are unaffected. A balance entered before it later does not move it.

## Transactions

`txn` is the central fact table.

### Amount and sign

`amount > 0` is money out; `amount < 0` is money in.

`parse_amount` is the one parser behind both the import and the mapping preview (`architecture.md` →
*Preview contract*). A cell carries at most one of two direction signals, and they point opposite ways:

- a **bare sign** is in the file's convention (positive is money in) and is inverted for storage, so
  `-50.00` and `(50.00)` are debits
- a **`DR` / `CR` suffix** names the direction outright and is read as written. It wins over a sign, and
  in a two-column file it overrides the column it sits in

Otherwise the column supplies the direction and the cell's own sign reverses it, so a negative
debit-column cell is a refund. A two-column row blank on both sides is `0.0`, which is a real amount.

A third shape states the direction in its own column (`column_map.direction`, with the amount unsigned).
There the column is the only signal read: a `DR` / `CR` suffix in the amount cell does not override it,
since a file carrying both has already said which way it means.

The number is read in the source's **decimal separator** (`csv_import_profile.decimal_separator`, `point`
for `1,234.56` or `comma` for `1.234,56`), by `services/amount_text.py`. The same characters are a
different number in each, so the parse is strict: thousands groups of three, one decimal mark, and around
them only a currency symbol, a sign or parentheses. A cell that is not well formed in the stated
separator is refused, never guessed. The separator belongs to the source, not the ledger currency, since a
ledger in one currency can receive files written either way. A config or snapshot without one means
`point`. A data source does not adopt an earlier file imported with the other separator. The Amazon order
export is always read `point`.

### Dates

`date` is when the charge was made, the transaction date, wherever the source gives one, and the posted
date otherwise. Every list, report and total uses it, because it is the day a charge is remembered by
and the month it belongs in.

`posted_date` is when the charge settled. It is nullable and set only where the source supplies a
posting distinct from an undifferentiated date; a CSV with one date column leaves it NULL. It exists for
duplicate detection: two sources routinely date one charge on different bases, so every date test in
the ladder asks whether either date applies. A balance also counts a row by when it posted, and the
account report offers a Posted column only for a group where some live row posted on a day other than
its date, since elsewhere the column would repeat the date.

- A posted timestamp of `0` from a provider is read as absent. SimpleFIN's protocol makes the field
  mandatory, so a pending row carries `0` there.
- When a pending row settles, the sync fills `posted_date` and re-stamps the provider-owned fields.
- A row with neither date is dropped at the adapter. Dating it from the import time or the window bound
  would be indistinguishable from a real date.

### Hand-entered rows

A transaction can be entered by hand (`POST /transactions`). What makes it behave like every other row
is its provenance:

- no `import_batch_id` and no `external_transaction_id`, since it belongs to no ingestion event
- `content_hash` from the importers' own `make_hash`, which is how a later import or sync of the same
  charge recognizes it. A second hash implementation would never match
- an uncategorized entry is run through the rules, as an imported row is
- `needs_review = 0`, since the person who would review it just typed it

### Editing amount and date

An amount is editable in place (`PATCH /transactions/{id}/amount`) only on a hand-entered row that is
neither split nor part of a reimbursement.

- **Not a row from a source.** A synced row's amount is re-stamped whenever the provider revises it,
  and `content_hash` digests the amount, so an edit would stop the row matching its own file.
- **Not a split or a reimbursement.** A split's allocations are checked against the amount only when
  the split is saved. A claim is checked against the receivable when it is made, and the edits that
  could move the receivable afterwards are refused separately (see
  [Reimbursement records](#reimbursement-records)); an amount is refused outright here, because unlike a
  reallocation it is never legitimately corrected downward past a claim.

The edit restamps the hash, re-runs the rules (a category set by hand stays), and triggers a recurring
rescan.

`date` is editable through the bulk editor, which restamps the hash too. A marketplace row is the
exception: its hash is computed from the order id and cannot be rebuilt from the row's fields, so it
keeps the stale one, which still matches its file.

### Category provenance

- `category_source` records where the current category came from: `manual`, `import` (a category
  present in the file), `rule`, `cleared`, `enrichment`, `split`, `refund`, or NULL.
- `category_overridden = 1` means automatic categorization must leave the category alone. It is set for
  `manual` and `split` only.

What each source allows is in
[How an existing transaction's category can change](#how-an-existing-transactions-category-can-change).

### Name fields

- `raw_name`: the literal imported or provider-supplied text
- `merchant_name`: the cleaned name, when the source or a rule supplies one
- `display_name`: the name the row shows
- `display_name_source`: `manual` (a deliberate rename), `rule` (a rule's `clean_name`), `import`, or
  `enrichment` (filled from a richer source by enrich-on-import). NULL is treated as not manual

Automatic name-setting never overwrites `manual`; only the explicit full-force rule apply may (see
[Rules and hand edits](#rules-and-hand-edits)).

A paper-check row whose file carries a separate check-number column gets `"Check #<n>"` folded into
`merchant_name` and `display_name`. `raw_name` and `content_hash` are untouched, so duplicate detection
is unaffected.

### import_evidence_json

A compact subset of the original source row. It feeds cross-source duplicate detection,
`match_source_text` rules, the ledger search, and the transaction detail's Origin block. The ledger
search's SQL reads `description.value` and `extra_text_fields[].value` directly, so a change of shape
moves that query too.

- **CSV** keeps the source account and description labels plus up to `MAX_IMPORT_EVIDENCE_TEXT_FIELDS`
  further columns whose headers match a keyword list of descriptive free text (memo, note, reference,
  payee, counterparty and similar). Identifier and figure columns are left out because they would add
  noise to the text matcher that reads the same fields. `column_map.evidence_columns`, when present, is
  authoritative.
- **A connection** writes the same shape but selects by declaration (`ProviderAdapter.capture_fields()`):
  an adapter knows its fields by name, where a CSV header is a guess. The account slot carries the
  provider account label and the description slot the provider's original description, which is what
  lets a synced row be a terminal-window candidate.
- Each `extra_text_fields` entry may carry `role: "categorical"`; see
  [Evidence field roles](#evidence-field-roles).

### needs_review

`needs_review = 1` marks a freshly imported or synced row nobody has looked over. It is workflow state,
independent of categorization: a rule-categorized row can need review, and a reviewed row can be
uncategorized.

- **Set** on every import and sync insert unless the row's owner has flagging off. Hand-entered rows
  start at `0`.
- **Cleared** by a manual category edit (the actions that write `category_source = 'manual'`), by
  saving a split or a reimbursement's allocations — the row has plainly been looked at — or by an
  explicit mark-reviewed, per row or over a whole import card. Automatic categorization never clears it.
- **Cleared on a row a pairing moves into the background**: an Amazon card charge linked to its order, and
  whatever a wallet funding pair excludes. The row that counts carries the review, and there is nothing
  left to decide about the excluded one. The pairing keeps the old value with the prior category it already
  keeps, and undoing the pairing raises the flag again only if it was raised before
  (`services/review_flagging.py`).
- **Set back on by hand**, through the bulk editor's *Review status*, which is the one writer that
  raises the flag after arrival apart from undoing a pairing.
- **`owner.flag_new_for_review`** (default on, read through `services/review_flagging.py`) is per owner
  because the flag is written at ingest, where a sync has no user to ask but every row has an owner. A
  row with no owner is always flagged.
- **It governs arrival only.** Each run reads the owners that have it off once, before its insert loop.
  Changing the switch, or an account's owner, rewrites no stored row.
- The merge-time duplicate scan keeps a reviewed row over an unreviewed one, and a row that arrived
  unflagged counts as reviewed.

### Pending rows

A pending transaction appears in lists and is left out of summary totals. A list requested with `view`
(spending, income, cash flow) is the set behind a figure, so it drops pending rows and
excluded-from-totals categories too.

The import duplicate ladder never names a pending row as what an incoming row duplicates, the ledger
probe for a covered payment included: a pending row is superseded when its charge posts, and naming it
would set the posted copy aside. A posted copy from another source is imported and flagged against the
pending row instead, and resolving that pair keeps the posted copy.

### Trash and duplicate resolution

`trashed_at IS NOT NULL` soft-deletes a row. Every read path filters it out; the row stays in `txn`
until the trash is emptied.

Every move into or out of the trash goes through `trash_txns` / `restore_txns`
(`services/txn_trash.py`), because a move changes what recurring detection reads and so owes a rescan
(see *When a scan runs*). A flow that also records why a row left writes its dedupe provenance beside the
move. A move skips rows already in the target state, so trashing again keeps the original `trashed_at`.

**`suspect_duplicate_of`, `suspect_duplicate_reason`, `suspect_resolved_at`** carry the soft-duplicate
flag (see [Soft duplicates](#soft-duplicates)).

- The reason is `cross_account` (texts identical, punctuation aside), `cross_account_fuzzy` (a
  near-miss) or `cross_account_weak` (shared distinctive tokens). The last two are
  `REVIEW_ONLY_SOFT_FLAG_REASONS` and are never auto-confirmed.
- The reason records the account relationship that created the flag. The relationship a report states
  is derived at read time from the effective roots then in force (`_IN_ACCOUNT_RULE_KEYS`), so a merge
  or a detach re-describes every flag with no backfill. The tier is not re-derived, since a merge does
  not change the evidence about two rows.
- A flag is resolved by **keep** (clears the flag on that row), **reject** (trashes the incoming row) or
  **replace** (the incoming row survives and the matched row is removed). None of the three says
  anything about the accounts.
- A flag is also cleared with no decision (`clear_flag_between`) when its rows become a PayPal funding
  pair, or when a matcher change means the rules would no longer raise it.
- On **replace** the surviving row keeps its own category only when its file is the sole one with
  `use_imported_categories` set. Otherwise it takes the existing row's category as a manual override,
  and never copies a NULL.
- Resolving a row that already carries `suspect_resolved_at` succeeds, because a bulk action issues one
  request per row and asserting a pair distinct clears every flag between it. A row with neither field
  was never a suspect, and an action on it is an error.

**`rejection_reason`** says why a trashed row left the ledger. NULL is ordinary trash.
`'duplicate_confirmed'` means a soft-flag suspect was accepted as a real duplicate. The pointer in
`suspect_duplicate_of` is kept as the record of which row was canonical. `'provider_removed'` means a
sync trashed the row because its provider stopped reporting it (a change feed's `removed`, or a pending
row gone from a complete listing). It sits in the Trash's deleted section, labelled so it does not read
as the user's delete, and Restore clears it, since live-row reads require the column to be NULL.

**`dedupe_resolved_by`** says who confirmed it:

| value | meaning | undone by |
| --- | --- | --- |
| `user` | decided in the duplicate report (a Reject, or the row a Replace removed) | *Undo reject* in the report |
| `auto_merge` | `promote_in_group_suspects_to_confirmed`, as a side effect of an account merge | detaching the accounts |
| `auto_cross_source` | the same sweep, for an exact match between two sources on **one** account. Kept apart from `auto_merge` because no detach can separate rows that share an account | the duplicate report, as for `user` (`REPORT_RESTORABLE_RESOLUTIONS`) |
| `amazon_merge` | Amazon reconciliation *Merge → keep one*; `suspect_duplicate_of` names the survivor | restoring from Trash |
| `amazon_discard` | a per-copy *Discard* on the reconciliation report; no survivor pointer | restoring from Trash |

- **Settings → Trash and empty-trash exclude confirmed duplicates**, except the two Amazon values. Those
  rows belong to their file's duplicate report, and deleting them from Trash would remove the restore
  path. The Amazon removals were deliberate deletions, so they stay in Trash and restore from there
  (`POST /transactions/{id}/restore` clears the dedupe tags).
- The row-level *Trash* on an unaccounted Amazon charge is not tagged: it means "not in my ledger at
  all", which is an ordinary delete.
- **Clearing a card's duplicate report hands its confirmed duplicates to the Trash.** `rejection_reason`
  and `dedupe_resolved_by` are cleared in the same write, because the report was where those rows were
  restorable from. `auto_merge` rows are not released; their undo is a detach.
- **Deleting the canonical row restores every copy that deferred to it**, whatever the marker says. A
  confirmed duplicate is a statement about a pair, and the deletion removes its referent. The copy
  returns as an ordinary transaction with its dedupe tags cleared. `undo_batches`
  (`import_export/core.py`) does this for a file's Undo, a re-import replace, and the removal of a
  connection's synced data, and it reads `suspect_duplicate_of` before the sweep that clears dangling
  pointers. A detach, by contrast, leaves the canonical row in place and restores `auto_merge` only.
- A row hard-rejected at import (`import_batch_duplicate`) was never inserted, so no trash restore
  reaches it. *Import anyway* on its card is the path, and when the import its verdict leaned on leaves
  the ledger the row is judged again (`rejudge_orphaned_rejections`; `architecture.md` → *Duplicate
  detection*).

## Categories

### Two levels

Categories are **groups** (top level) and **leaf categories** (children), for example the group
`Food & Drink` with leaves `Groceries` and `Dining Out`.

- **A transaction is assigned only to a leaf.** The assignment endpoints reject a group id, imports
  resolve a file label to a leaf (creating one under `Unassigned` if none matches), and seed rules look
  up leaves only. A group is a reporting rollup.
- **The two levels are enforced at the API.** A parent must be an active top-level group, a group that
  holds categories cannot be placed inside another, and nothing can be placed inside itself. Requiring
  every parent to be top-level rules out depth and cycles together. A move that would break the shape
  is refused.
- **Names are unique within a kind** after trimming and case-folding. A leaf and a group may share a
  name, because the only path that resolves a bare name to an assignable category looks at leaves.

### What a group carries

- **`category_type`**: `expense` or `income`. A leaf's type is its group's: moving a leaf rewrites its
  type, retyping a group carries every leaf with it (inactive ones included), and a leaf cannot be given
  its own. A leaf may hold NULL and inherit. This is what keeps a group's total equal to the sum of its
  slices (see [Reporting assumptions](#reporting-assumptions)).
- **`exclude_from_totals`**: removes the group and its leaves from charts and totals. It is `NOT NULL`,
  so a parent always wins `COALESCE(parent.exclude_from_totals, leaf.exclude_from_totals, 0)`.
- **`sort_order`**: the order shared by the Categories page and the pickers. A new group joins its
  section alphabetically unless the user has reordered it.

Colour is derived in the UI from stable ids and names; none is stored. Categories and groups have no
`owner_id`. Dimensions such as personal/shared or essential/discretionary are tags, attached to a group,
a leaf or a transaction through `category_tag` / `txn_tag`.

### System groups

- **`Unassigned`** holds categories an import created that the user has not yet placed. It takes part in
  filters and reports, cannot be renamed or deleted, and may be hidden while empty.
- **`Transfers`** (`system_key`, excluded) is where the app files money movement of its own: the Amazon
  importer's matched card charge, wallet funding legs. Its `exclude_from_totals` is the user's to
  clear, since nothing computes against it.
- **`Reimbursable`** (`system_key = 'reimbursable'`, excluded) holds money owed back. Its exclusion is
  locked (see [Reimbursable expenses](#reimbursable-expenses)).

A keyed group is resolved by key before name, so a rename cannot lose it, and it cannot be deleted or
moved inside another group. Every lookup requires `parent_id IS NULL`, so a reparented group would make
the next write create a second one.

### Seeding

A new data database is seeded with the group skeleton only: the top-level groups with their type and
exclusion, plus the system groups. It gets no leaves and no rules. Starter leaves and rules are added on
request through `POST /categories/generate-starter`, which is idempotent, and by the demo dataset.

Groups ship because the import's *Group Imported Categories* workspace needs buckets to drop labels
into. Leaves and rules do not, so that a user bringing their own categories has no taxonomy and no
data-mutating rules imposed. The built-in rules target leaves by name, so withholding the leaves
withholds the rules.

### Lifecycle flags

A category carries `is_active` (default 1), `set_aside` (default 0) and `import_pending` (default 0).

- **`import_pending = 1`** marks a label waiting in the *Group Imported Categories* workspace, which
  shows only active `Unassigned` leaves with the flag. Import sets it when it creates a leaf for a
  label. It is cleared when the category is placed in a group or deleted, and is never set again, so a
  user-created or recovered category under `Unassigned` does not appear in the workspace.
- **`set_aside = 1`** parks a pending label out of the "still needs sorting" pool. The category stays
  active, keeps its transactions, and future imports of the label still categorize to it.
- **`is_active = 0`** is a soft delete, and the only state that suppresses a label from future imports.

Deleting a **leaf**:

- rewrites the branch's transactions first (`_rewrite_branch_categorizations`). With no replacement they
  become uncategorized (`category_id`, `category_source` NULL, `category_overridden = 0`) and keep their
  `imported_category` text; with a replacement they move to it. An inactive category is therefore
  referenced by no live transaction
- **rewrites the split allocations too, and they are the row's categorization.** A part filed in the
  branch follows the replacement, or is left naming nothing, which the expansion seam already reads as
  uncategorized; the row stays split, because its allocations exist nowhere else. A split row's own
  `category_id` is the stashed prior rather than a categorization, so that value is repointed while
  `category_source = 'split'` and its lock bit stay as they are
- clears `import_pending` and keeps `parent_id`, which is how reactivation returns it to its group
- deletes every rule that targets it; the categorizer also skips any rule whose target is inactive
- removes it from `GET /categories` and `/categories/flat`; it appears in `GET /categories/inactive`

**Whether a category is in use is one question** (`_categories_referenced_by_transactions`), asked by
the delete preview, the usage summary and the empty sweep alike. It reads the expansion seam as well as
`txn.category_id`, because a split's money is filed in `txn_split` and the column holds only the prior.
Both columns are `ON DELETE SET NULL`, so a reader that misses the allocations reports a category as
unused and the removal then moves that money to *Uncategorized* with nothing on screen saying so.

Deleting a **group** removes the row outright, since a group is a container and not an import label.
Its leaves are deactivated like any leaf, and their `parent_id` is nulled by the foreign key, so they
reactivate under `Unassigned`.

**Reactivation** sets `is_active = 1`, clears `set_aside`, leaves `import_pending = 0`, and restores the
leaf to its former group when that group is still an active top-level group, else to `Unassigned`. It
does not recategorize the transactions the deletion cleared.

**Permanent delete** (`DELETE /categories/{id}/forever`) accepts only an inactive category, which is
what makes it safe: nothing references one. It refuses anyway while a split allocation still names the
branch — the state the delete above no longer produces, so reaching it means a backup predating that
rewrite, and the foreign key would otherwise null the allocation. Afterwards the label is no longer
suppressed, so a future import creates a fresh pending leaf.

**Empty cleanup** (`POST /categories/empty-cleanup`) removes, outright, every active non-system leaf
that is not import-pending and that no transaction (trashed or not, allocations included) and no rule
references, then every non-system group left without children. The set is recomputed server-side. It
removes rather than deactivates, so a leaf it misread as empty would be destroyed instead of parked.

**Undo of an import** removes only still-pending leaves that import created.

### Filter exclusion ("is not")

The shared transaction filter accepts each facet (account, group, category, owner, payee, tag,
attribute) as an include set and an exclude set (`exclude_*` parameters). It feeds the list, the bulk
"select all matching" resolver, every `/transactions/summary/*` endpoint and the CSV export.

- **Combination.** Within a facet, include ids OR and exclude ids AND; across facets everything ANDs.
  Groups and leaf categories are one facet (see *One facet registry, both halves*).
- **Exclusion is the NULL-safe negation of the same membership expression the include path builds**:
  `COALESCE((membership), 0) = 0`. A bare `NOT IN` is SQL-unknown for a NULL category and would drop
  every uncategorized row from "not Groceries". The invariant is that a row the include set does not
  match survives that facet's exclusion.
- **Excluding a synthetic bucket is the inverse.** Excluding *Uncategorized* is `category IS NOT NULL`
  (sign-scoped for the expense and income buckets); excluding the owner `unassigned` bucket removes the
  rows of the account groups no one owns, since that is the set the user named.
- **The tag facet's membership is an `EXISTS`** (`effective_tag_match_sql` in
  `services/transaction_tags.py`): the tag is direct, or inherited from the leaf, its group or the
  effective account, and is not blocked on the row. `EXISTS` is never NULL, so exclusion is a plain
  `NOT`. A row tagged only through its account is therefore excluded by "not that tag".
- **Untagged** (`UNTAGGED_FILTER_ID`) is the rows with no effective tag at all. Real ids and the bucket
  OR within the facet (`tag_filter_membership_sql`).
- **`require_all_tag_ids`** is a separate AND constraint ("has all of these",
  `effective_tag_match_all_sql`) that applies alongside the OR `tag_ids`. The tag-report drill uses it
  to scope rows to an exact signature. The app-wide filter bar does not offer it.
- The frontend carries `mode: 'include' | 'exclude'` on each selection and splits selections by type and
  mode (`ui-patterns.md` → *Pickers and filters*).

### One facet registry, both halves

`services/transaction_facets.py` declares each facet once: a `Facet` row (membership builder, the two
parameter names, negation, separator), a `TransactionFacets` dependency carrying the query parameters,
and `append_facets`, which walks the registry. `lib/filterParams.js` is the frontend counterpart.
Adding an axis is a row in each.

The registry exists because an endpoint that has not learned a facet does not fail; it answers
unfiltered, and a total stops matching the list it drills into.

- `_BULK_FILTER_KEYS` on the bulk endpoint is built from `FACET_PARAM_NAMES` and `AMOUNT_PARAM_NAMES`.
  A key missing there would widen the set a bulk action resolves past the count on screen.
- `tests/test_transaction_facets.py` asserts every faceted endpoint accepts every facet and the amount
  filter.
- **The amount filter travels with the facets but is not one.** The FilterBar's amount filter (a
  debit/credit side and a magnitude range, `AmountFilter` / `append_amount_filter`) has no chip and no
  include/exclude pair, so it is its own dependency, taken by every endpoint that takes the facets.
  Reports compare each split part's amount, because that is what they count; the unscoped ledger
  compares the whole transaction.
- **A facet may be named in more than one way, and the ways OR.** The payee facet takes whole names
  (`payees`) and fragments (`payee_contains`) as variants of one facet, because two facets would AND.
  The fragment is compared against the name the row shows, so a row is never returned for a raw
  descriptor it does not display. `GET /transactions/payee-names` lists the names a fragment selects.
  The account facet likewise takes ids (`account_ids`) and types (`account_types`), so "credit cards
  plus one checking account" is one selection, and an excluded account can be carved out of an included
  type. A type covers an account added after the chip was picked. The category facet takes groups
  (`group_ids`) and leaves (`category_ids`) the same way, because both are picked from one tree.
- **A drill's slice is a scope, not a facet value.** A drill into one group or category of a breakdown
  sends it as `group_id` or `category_id`, to the list feed and to the trend endpoints alike, which AND
  with every facet, so the list and the trend bars are the rows behind the slice's figure under the
  page's filter. `group_id` is a group's own leaves, as the group breakdown counts it: uncategorized rows
  are their own slice there, even though the Categories page shows them under Unassigned. Folded into `group_ids` / `category_ids`
  it would OR with the filter's own selection and widen the list past the slice.
- **The CSV export takes the list feed's whole filter, row source and order**
  (`transaction_list_filters`, `transaction_list_scope` in `routers/transactions.py`), so the file holds
  the rows on screen. `tests/test_export_matches_ledger.py` asserts the dependency names every filter
  the list accepts.

### Attributes — filtering by what a row is

The other facets ask what a transaction is filed under. The attribute facet
(`services/transaction_attributes.py`, `attribute_ids` / `exclude_attribute_ids`) asks what it is:
carries an attachment, belongs to a recurring series, has money owed back, needs review. The vocabulary
is the row's own marker strip, so reading a row and filtering for it use the same words.

- **A relationship is one attribute covering both sides.** `reimbursable` holds the expense and the
  repayment; `refund` holds the payment and the money that came back.
- **`purchase`** is labelled *Multi-payment purchase*, because splits and multi-payment purchases are
  the pair `mechanism-index.md` records as confused, and "payments" is the word that separates them.
- **`from-connection` and `from-file`** are provenance. The discriminator is
  `external_transaction_id`: it is present on every synced row and never written by a file importer, so
  both predicates stay on `txn` with no join. The file predicate excludes the provider id instead of
  asking for a batch, because a synced row has an `import_batch_id` too. A hand-entered row matches
  neither.
- **Keys are plain words** (`attachment`, `needs-review`) and double as the `?only=<key>` deep link.
- **Every predicate is NULL-free**, so "is not X" returns every row that is not X.
- **An unknown key is ignored; an unknown parameter is a 400.** A stale key from an old link narrows to
  what it can still express, as a deleted tag id does.
- **`in_filter_bar`** marks `uncategorized` as absent from the filter bar, because the Categories tab
  already offers that bucket. The ledger's quick filter and `?only=` links still use it.
- **`rule-alert`** is not on the marker strip and not in the filter bar. It is the list a rule alert's
  Task opens: every live row a live alert caught.
- **`after-close`** is likewise the list the closed-account Task opens: rows dated after their account or
  its group closed (see [Closing an account](#closing-an-account)).
- **`excluded-from-totals`** is the rows a report marks ⊘: filed under a category or group with
  `exclude_from_totals`, the parent's flag winning as it does in every summary. It is not in the filter
  bar; the quick filter offers it. An account report's footer counts it over the whole window and opens
  its list on it.
- `GET /transactions/filter-attributes` serves the vocabulary with labels and descriptions, so the
  frontend holds no copy.
- **`require_all_attribute_ids`** is the AND counterpart, sent by the ledger's toolbar filter. Values
  within a facet OR, so folding the toolbar's key into `attribute_ids` would widen the result. It is not
  a facet and is named by hand in `_BULK_FILTER_KEYS`.

Recurring is an attribute and not a tag, because facets AND with each other: "Business" and "Recurring"
together must mean both.

## Rules

A rule (`category_rule`) matches transactions by merchant text and optional scopes, and assigns a
category, a rename (`clean_name`), tags, a recurring series, an alert, or any combination.

### The matcher

- **Merchant text** is a set of **alternatives**, at least one of which must appear, then **filters**,
  every one of which must also appear: `(alt₁ or alt₂) and f₁ and f₂`, each a case-insensitive
  `contains`, in any order. It is how one rule claims the several descriptors one payee arrives under.
  A plain rule is a single `keyword`. Filters alone are stored as
  `{"op":"and","clauses":[{"type":"contains","text":"…"}]}`; with alternatives, as
  `{"op":"any_and","any":[…],"all":[…]}`. `MAX_MATCH_CLAUSES` caps each list, and a longer one is
  refused rather than cut, since a dropped filter would store a broader rule than the one written.
- **The text matched is the names as they arrived**: `merchant_name` and `raw_name`
  (`categorizer.name_match_text`), plus the import evidence for a `match_source_text` rule. Never
  `display_name`, which holds what a rule's `clean_name` or the user last wrote: matching it would let
  one rule match another's output, so a second categorization pass would not see what the first saw,
  and a rename meant for one rule could hand the row to an unrelated rule with a longer keyword. A
  rule-suggestion keyword is taken from the same two names, so an accepted suggestion matches the rows
  it came from.
- **Every alternative gets the same filters.** "`alt₁` must also contain X but `alt₂` need not" is two
  different conditions, and belongs in two rules.
- **Canonical form**, owned by `build_match_expr`: each list is trimmed, lowercased, de-duplicated and
  sorted, and a single alternative folds into the filters, so two spellings of one matcher store one
  form and matcher identity cannot fork a duplicate. `match_expr` is NULL for a single-keyword rule.
  `keyword` is derived from every text (alternatives, then filters, space-joined) so it stays the search
  target. `merchant_matcher` parses a stored matcher, and every match site uses
  `merchant_matcher_matches`.
- **An alternatives matcher carries no `clauses` key, so a build that predates it fails closed.** Such a
  build reads only `clauses`, finds none, and falls back to `keyword`, which as one joined substring
  matches essentially nothing. Storing the filters under `clauses` would instead have it fire on the
  filters alone, far more broadly than the rule was written.
- **`match_source_text`** (default off) tests the text against the row's captured import free text as
  well: the `import_evidence_json` description slot and extra fields, not the account label. The
  per-row evidence parse runs only when the rule set holds at least one such rule. Import and sync both
  pass the evidence at insert, so the rule applies the same way whichever route a row arrived by.
- **Amount** conditions compare absolute values. **Direction** (debit or credit) is a separate scope
  applied through the sign.
- **Owner** scope, **account** scope (one account, resolved through its group), and **account type**
  scope (`account_type`), which matches every account whose effective account
  (`COALESCE(parent, self)`) has that type.
- **No merchant text** (an empty `keyword`, no `match_expr`) matches every transaction in the rule's scope,
  so such a rule must carry an owner, account or account type: without one it would match the whole
  ledger. The rule checkup skips its pairs with rules that have text, since it nests every one of them
  and precedence settles each pair on scope or text length.
- The type scope is the account's type and not the batch's `source_kind`, because a type applies to
  every row on the account, while `source_kind` is stamped only on batches imported after that field
  existed.
- **Changing an account's owner or type re-applies the rules to its rows** (`settle_account_change`), as
  "Run categorization" does: hand-set categories, names and tags are kept, and so is a rule category
  nothing matches any more, so flipping an owner away and back loses nothing.

### One rule per matcher

A matcher is the keyword, the clause set, owner, account, account type, amount range, direction and the
`match_source_text` flag. Priority is not part of it, since it does not change which rows match. At most
one live rule exists per matcher, because duplicates would make
"which rule wins" depend on row order and leave one copy firing after the other is edited.

Saving a rule whose matcher exists is classified and reconciled:

- **duplicate** (adds nothing): reported, not written
- **mergeable** (adds a category, rename, alert or alert message the existing rule lacks, or new tags):
  folded into the existing rule
- **conflict** (a category, rename or alert message that disagrees): reported for the user to resolve

`create_rule` and `update_rule` take `on_existing = reject` (classify and report, the default) or
`merge`. When an edit makes a rule collide with a different rule, the merge folds the edited rule into
the other and deletes the edited one. The edited rule's recurring series moves to the surviving rule, name,
cadence and removed transactions included, unless that rule already has one, so an edit that brings only a
series is mergeable rather than a duplicate. A create that adds only recurring is still reported as a
duplicate, and its callers offer or make the merge. A merge keeps the surviving rule's priority, because the bulk
callers send the default and must not reset a rule set to low. Tags still union across different matching rules.

### Precedence

Precedence is computed, apart from one term the user sets. `categorizer.rule_specificity_order_sql` is
the one definition, used by the engine, by the preview and apply in `routers/rules`, by the rules list,
by rule-backed recurring series, and by the rule checkup.

1. **Priority** (`priority_level`), higher first. Every other term is inferred from the rules, and the
   inference is blind where two matchers do not nest: a generic `electronic payment` and a payee's
   `northgate` both land in "NORTHGATE MUTUAL ELECTRONIC PAYMENT", and text length picks the generic one
   for no reason about either rule. Setting the generic rule low answers every such pair at once. It
   outranks everything, so a low rule loses even to a normal rule it is nested inside. Stored as an
   integer so another level needs no schema change; `categorizer.RULE_PRIORITY_LEVELS` lists the levels
   the API accepts. The column is not called `priority`, because older backups carry a column of that
   name with another meaning and restore copies any payload column the table has.
2. **Scope**, in this order: an owner-scoped rule, then one pinned to a single account, then one
   covering an account type, then a global one.
3. **Text length**: `LENGTH(keyword)`. For a multi-clause rule that is the summed clause length, so a
   rule whose clauses are a superset of another's is always longer and wins where both match. An
   alternative widens a rule rather than narrowing it, so a rule with alternatives is as broad as its
   shortest one: its length is that alternative plus every filter, with the joined keyword's separators,
   which ranks it exactly as the AND rule of its shortest alternative. It is computed from `match_expr`
   in the ORDER BY rather than stored, so no write path can leave it stale.
4. **Amount span**: `COALESCE(amount_max, sentinel) − COALESCE(amount_min, 0)`. A range contained in
   another has the smaller span, so `>= 3000` beats `>= 300`. Counting bounds cannot distinguish them.
5. **Direction**: a rule limited to debits or to credits before one taking both.
6. **Rule id**, so a tie is stable across a `VACUUM` or an index change.

**A priority change moves the rows at once.** Saving a new priority re-derives every row the rule matches
(the retaining pass Categorize runs, so hand categorizations stay), since those are the only rows whose
winner it can change and a priority that waits for the next Categorize looks like it did nothing. The
priority is also part of a rule-backed series' fingerprint, so the next scan reconciles the series.

Two ranges that overlap without one containing the other have no principled winner; that case is
reported, below.

### How matching rules combine

Matching does not stop at the first rule. Every rule is tested against every row, and every rule that
matches contributes (`categorizer.categorize_transaction`). Precedence picks a winner for each action
separately:

| Action | Comes from |
| --- | --- |
| Category | the first matching rule, in precedence order, that sets one |
| Rename | the first matching rule that sets one, which need not be the rule that set the category |
| Tags | every matching rule: they are added together |
| Alert | every matching rule with one, for a row new to the ledger only; see *Rule alerts* |
| Recurring series | the first matching rule that is recurring, decided by the recurring scan; see *Rule-backed series* |

So which of two matching rules wins changes a row only where both set a category and the categories
differ, or both rename and the names differ. A category or rename only one of them sets applies either
way, and both rules' tags apply either way. Two recurring rules count the same way as two categories: a
row belongs to one series, so only the winner's series gets it. The rule checkup's test for this is
`rule_overlaps._outcomes_agree`.

Deleting a rule is a different question from which rule wins: its tags, rename and series go with it
even where it never decided anything, which is why the checkup offers a delete only when both rules
carry the same actions (`_actions_agree`).

### Rules and hand edits

**A rule never overwrites a field set by hand, and everything else it does still applies.** The winner
for each action is chosen as above, with no regard to hand edits; a field holding a hand-set value is
then left alone. A hand-set category is kept even when the rule's category is the same, so the row stays
`manual`. A name typed by hand (`display_name_source = 'manual'`) is kept. A category a feature owns
(split, refund, `enrichment`) or a link holds is protected the same way. **Tags are outside it**: every
matching rule's tags apply, and a tag removed from a row by hand stays removed. A full-force apply is the
exception the user asks for: it overrides a hand-set category, a typed name and a removed tag, but never a
category a feature owns or a link holds.

The decision is made in one place, `decide_rule_effects` (`services/categorizer.py`), from the row's
protection (`hand_edit_protection`) and the matching rules in precedence order; every apply path —
import, sync, *Run categorization*, a single-rule apply and their previews — writes only what it returns.

Three policies were weighed, and each has a fair case:

- **Skip the field** (in force). Mistakes show and correct themselves: an unwanted rename or tag appears
  on the row, and removing it by hand protects it from then on. The cost is that a row someone reviewed
  can still gain a rename or tag they did not anticipate.
- **Skip the row on any hand edit.** A hand edit says the user has looked at the row and may have
  settled other fields too, so rules leave it alone entirely. Predictable, but a rule written later never
  reaches the row, and the omission shows nowhere — a tag report quietly comes up short. "Any hand edit"
  also needs a definition (category, name, tags, notes, a split, a duplicate decision), and each field
  counted widens what rules silently stop reaching.
- **Skip the rule** whose actions touch a hand-set field. Whether a rule reaches a row then depends on
  what else the rule does: adding a category to a tag-only rule would stop it tagging hand-categorized
  rows. And a skipped rule hands its other fields to a lower-precedence rule, so editing a row's name
  could change its category, unless the skipped rule still wins and writes nothing.

Adopting another replaces the body of `decide_rule_effects`; its inputs carry what each policy needs.

### Rule checkup

- **Range drift** (`GET /rules/range-drift`, `services/rule_range_drift.py`). An amount range is a
  matching gate, so a bill that drifts past a bound loses the rule's category and its place in the
  rule's series with nothing else noticing. The finding is derived on read and shares the recurring
  signals' dismissal store (`services/signal_dismissals.py`). A row already carrying the rule's
  category is never reported, and a dismissal does not consume a rule's per-rule cap.
- **Widening is one transaction** (`POST /rules/{id}/widen`): the bound moves and the rule is applied
  together.
- **Overlaps** (`GET /rules/overlaps`, `services/rule_overlaps.py`). Five ways two rules contend. An
  **amount overlap** is two rules with the same matcher, priority and scope whose ranges intersect with
  neither containing the other. A **matcher co-match** is two matchers that neither repeat nor contain
  each other, under the same priority and scope, both matching a real transaction. A **matcher nesting** is one rule
  matching a subset of the other's rows, decided from the rules alone: its matcher sits inside the
  other's (every row it matches carries each of the outer one's filters and one of its alternatives) and
  its owner and account limits sit inside the other's. A **scope split** is a matcher inside another
  where the outer rule carries an owner or account limit the inner one lacks, so neither contains the
  other and the limit decides; it is reported only when a real transaction matches both and the two
  rules' outcomes differ, and only between rules of one priority. A **priority shadow** is a nesting
  whose inner rule has the lower priority, so the outer rule wins where both match, reported when the
  two outcomes differ: the inner rule's category or rename then applies only where the outer rule does
  not match, which is more often a priority set on the wrong rule than a plan. Which rule wins is read
  from `rule_specificity_order_sql`.
- **A priority difference settles a pair.** It is the user's own answer to which rule should win, so
  two rules of different priority are never an overlap, co-match or scope split, and a recorded
  `rule_conflict` between them stops counting.
- **The co-match check reads the ledger; nothing else here does.** Whether two unrelated keywords ever
  land in one merchant name is a fact about the transactions, not about `category_rule`. It matters
  because precedence settles such a pair on text length, and that term stands for containment —
  between matchers that do not nest there is no subset relation for it to stand for, so it decides on
  nothing. See *Scale and limits* for the scan.
- **A pair whose winner changes nothing is information, not a warning.** `_outcomes_agree` applies
  *How matching rules combine*: where the two rules do not both set differing categories, do not both
  set differing renames, and are not both recurring, the finding is reported as `amount_overlap_benign`
  or `matcher_co_match_benign`. The split is by kind
  rather than severity because dismissibility is keyed on kind, and it rides in the finding key, so an
  acknowledgement lapses as soon as the two rules stop agreeing.
- **`removable_rule_id`** names a rule whose deletion changes no row, and is the only rule a finding
  offers to delete. It requires both rules to carry the same category, rename, tags and recurring flag
  (`_actions_agree`), which is stricter than the benign test. For a nesting pair it is the inner rule,
  when the outer one's amount range and direction also take every charge the inner one does. For a
  benign pair it is a rule whose every transaction the other rule also matches, read off the co-match
  scan's per-rule counts; that is a fact about the ledger so far, not about the rules.
- Containment is not a finding, since precedence resolves it. Bounds are inclusive, so two rules split
  at one value overlap on that value. Managed rules, trashed rules and rules targeting an inactive
  category are left out; so are pending and trashed transactions, as evidence.
- **`rule_overlap_dismissal`**, keyed by the finding's fingerprint, is the check's only stored answer.
  `rule_overlaps.DISMISSIBLE_KINDS` admits the kinds whose winner changes nothing (nestings and the two
  benign variants), and the scope split and priority shadow, whose winner is decided by a limit or a
  priority the user set. A live amount overlap or co-match is settled only by the ordering's last terms:
  reproducibly, but on no basis that is about the two rules. The key carries the pair and the
  redundancy verdict, so a dismissal lapses when the situation changes. It is not a foreign key; a
  dismissal whose pair dissolves stops matching. It is shared across users and rides the data backup.
- **`rule_conflict`** (`services/rule_conflicts.py`) brings the two warnings forward to when the rules
  are applied, so they surface without the checkup being run. Every pass that applies rules (import,
  sync, Amazon order categorization, Run categorization, a rule's own apply) records the pairs it meets on
  a live, posted row not categorized by hand, judged by `rule_overlaps.conflict_kind`, the checkup's own
  test. One row per pair, ids sorted, carrying the newest transaction that showed it. It is a note, not a
  verdict: each read re-tests the pair against the current rules and that transaction and deletes what no
  longer holds, so an edit resolves it without another pass. The open count drives the `rule_conflict`
  task and the checkup button's badge; the task is dismissed by count, as every task is, while the pair
  itself cannot be acknowledged. Not backed up, since the next pass that meets a pair records it again.

### Rule alerts

A rule with `alert` set raises a Task when a matching transaction arrives (`services/rule_alerts.py`).
It is for activity that should not happen, such as a charge from a merchant that was cancelled, where
nothing written onto the row would get anyone's attention. A charge on a closed account needs no rule
(see [Closing an account](#closing-an-account)).

- **An alert records an arrival, not a match.** `rule_alert_hit` gets a `(rule_id, txn_id)` row only for
  a row new to the ledger: a file import, an Amazon orders import, a sync's added rows, a held duplicate
  brought in. Each path calls `record_arrivals` inside its own transaction. A transaction entered by hand
  is not an arrival: the person who typed it already knows it is there. Categorize, a rule's apply,
  the re-check after a rule edit and the re-apply after an account change never record one, so saving
  an alert rule does not report the account's history. A pending row that settles keeps its id, and the
  primary key makes a second hand-over a no-op.
- **A rule edit leaves what was caught.** Those rows matched when they arrived. Turning the alert off
  deletes the rule's hits and clears its message, so turning it on again starts from the next arrival. A
  collision merge moves the edited rule's hits to the rule it folds into.
- **The Task counts the rule's hits on live transactions.** One Task per live alerting rule.
  `alert_message` is its title; with none, the title describes the rule's condition. The count only
  rises, so a dismissal, per person and by count as for every Task, returns with the next arrival.
- **The Task is `mutable`**: a mute, kept with that person's dismissal marks (`ui.tasks.muted`), hides it
  however high the count goes, until it is dismissed or restored.
- **Under the owner lens the Task counts the caught rows' owners**, so a rule scoped to an account shows to
  that account's owner, and one that applies to everyone shows each owner their own rows.
- An alert that fires advances the rule's `last_effect_date`, so an alert-only rule is not a cleanup
  candidate while it is catching something.
- Backed up (`rule_alert_hits`): nothing re-derives a hit, so a restore without them would drop every
  alert still waiting to be seen.

### Rule hygiene columns

- **`last_effect_date`**: the newest transaction date the rule has applied a live effect to, kept as a
  forward-only maximum. It is the transaction's date, never wall-clock, so a re-run cannot drift it.
  Every path that applies the rules credits the rules it applied, through `RulePass`
  (`services/categorizer.py`), so a new path owes the same; the seed attributes a row the same way, and a
  rule alert that fires counts as an effect.
  A rule is credited for a row it wins even when an import or a manual edit holds that row's category;
  a rule that always loses to a more specific one reads as never used.
- **`deleted_at`**: the rules trash. The categorizer and the matcher-identity checks filter
  `deleted_at IS NULL`, so a trashed rule neither categorizes nor blocks re-creation of its matcher.
  Restore refuses with a 409 when a live rule now holds the matcher. A recurring
  rule's series is deleted on trash and kept on the rule in `trashed_series_json`, with the transactions
  removed from it, and restore brings it back as the same row.
- **`is_managed`**: 1 for rules the app maintains (the money-movement `Type` rules). Cleanup skips them.
- **Cleanup** (`POST /rules/cleanup`) trashes the reviewed set of live, unmanaged rules whose
  `last_effect_date` is older than a user-chosen window or NULL. Categorizations are left in place
  unless the user opts into a revert.

A rule must target an **active** category. Deleting a category deletes the rules pointing into it, and
the categorizer skips a rule whose target is inactive. A tag-only rule has no category and is
unaffected.

### How rules come into being

Four paths write `category_rule`, and all go through the matcher reconciliation above
(`create_rule_core`): turning a manual categorization into a rule; *Generate rules*, which derives
suggestions from rows that arrived categorized by their file (see [Rule suggestions](#rule-suggestions));
the opt-in starter rules, which are created only where no live rule holds the matcher; and the managed
money-movement `Type` rules.
Rules mutate transactions, so both bulk paths are reviewed per rule before anything is created.

### Concurrent writes

SQLite has no row versioning, so two writes to one field of one transaction are last-write-wins. Three
properties keep that narrow:

- edits are **field-scoped PATCHes** (`/category`, `/merchant`, `/notes`, `/tags`, `/uncategorize`), so
  two writers collide only on the same field
- a sync revision refreshes provider-owned fields and the content hash and leaves the user's category
  and name edits
- `category_overridden` keeps a manual categorization out of every automatic pass

What remains is two people writing the same field of the same row within seconds.

### How an existing transaction's category can change

`category_source` and `category_overridden` decide it:

| source | locked | who may change it |
| --- | --- | --- |
| `manual` | yes | another manual edit, or a full-force rule apply |
| `split` | yes | un-splitting only; no rule apply takes it |
| `rule` | no | any automatic pass |
| `import` | no | any automatic pass |
| `cleared` | no | any automatic pass |
| `enrichment` | no | the owning feature's reversal only; no rule apply takes it |
| `refund` | no | follows its payment; a manual edit ends that, and no rule apply takes it |
| NULL | no | any automatic pass |

`enrichment`, `split` and `refund` are `FEATURE_OWNED_CATEGORY_SOURCES` (`services/categorizer.py`),
whose category every automatic pass keeps by source. A locked or feature-owned category stops only the
category: the row still takes a rule's rename and tags ([Rules and hand edits](#rules-and-hand-edits)).

**A row a link holds out of the totals has its category protected from every single-rule apply, whatever
its source**
(`held_txn_ids_sql`, `services/link_held_rows.py`): an Amazon order's charge, a wallet funding leg, or a
PayPal pair row, while it sits in an excluded category. The source alone cannot carry this, because a
hand edit that files such a row back in an excluded category makes it `manual`, which the full-force
apply takes. Filing it in a counted category, or unlinking it, is the user's own decision and releases it.
*Run categorization* does not test the link, only the source: a held row whose excluded category a rule
set (a PayPal money-movement `Type` rule) must leave Money movement when that rule is removed.

- **A trusted import is not locked.** A rule beats a file's label at import, so a rule created later
  has to beat it too, or the ledger's categories would depend on which arrived first.
- **Every write-back of a stashed categorization derives the lock through `category_lock_for`.** Link
  priors, reimbursement completion records, undo snapshots and held duplicate payloads can predate the
  point where `import` stopped being locked, and restoring the bit verbatim would re-lock the row.
- **`enrichment`** marks a row a feature moved into an excluded category and joined to a `txn_link`
  that stashes its prior (an Amazon funding charge, a wallet funding leg, a PayPal pair). A rule
  reclaiming it would un-exclude the row and double-count the spend.
- **`split`**: the row's categorization is its `txn_split` allocations, and `category_id` is the stashed
  pre-split value. A full-force apply and a bulk category edit refuse a split row and report how many
  they declined, because the allocations exist nowhere else. `PATCH /transactions/{id}/category` and
  `PATCH /transactions/{id}/uncategorize` refuse outright — the second matters because it also resets
  `category_source` and the lock bit, which on a still-split row would take it out of
  `FEATURE_OWNED_CATEGORY_SOURCES` and hand the prior slot to the next automatic pass. A rule's rename
  and tags still apply.
- **`refund`**: the row carries its payment's category and a trigger moves it with the payment (see
  [Refunds](#refunds)). A category deletion rewrites it like any row and ends the following.
- **`cleared`** is a row whose file label the user discarded. It is rule-eligible and keeps its
  `imported_category` text, and it is skipped by the trust-flag re-derivation
  (`_set_batch_imported_category_usage`), which fills ordinary NULL rows. NULL alone could not carry
  that difference. `recategorize_all` keeps the marker when no rule matches.

The operations:

- **Run categorization** (`recategorize_all`) reaches every row and writes what
  [Rules and hand edits](#rules-and-hand-edits) allows. It only sets or changes a category, a rename
  and rule tags; a `rule` row that now matches nothing keeps its category, so deleting or narrowing a
  rule does not un-categorize history. A matched `import` row becomes `rule`.
- **Reconcile** (`recategorize_all(retain_unmatched=False)`) clears a no-match `rule` row and removes
  its rule tags. It runs only over an explicit row set (`txn_ids`): one rule's matched rows on a rule
  delete or edit with `?reconcile=true`, or the *Money movement* leaf's rows when a type is removed. A
  cleared row falls back to what import would have given it with no rule in the way: its file label's
  category as `import` when its batch is trusted (through `adopt_file_categories`), else uncategorized.
  A no-match `import` row is left as it is, and a protected category is never cleared.
- **Full-force apply** (`POST /rules/{id}/apply`, the rule editor's "apply to existing") re-categorizes
  every match whose category no feature owns and no link holds, `manual` included, to `rule` and
  unlocked, overwrites a typed name, and clears a hand block on the rule's tags. An explicit apply is the
  user asking the rule to own those rows. A feature-owned or link-held row keeps its category and takes
  the rename and tags: taking an excluded charge or leg would count its spend twice, and nothing the
  apply could intend needs that, since unlinking is what puts the row back in a counted category. A
  split's declined category is reported. The preview judges each row the same way (`_apply_protection`).
- **Preserve-manual apply** (`?preserve_manual=true`, or `_apply_rule_to_existing` over a row list)
  keeps what was set by hand — category, typed name, removed tag — and reclaims `import` rows.
- **Manual edits** write `manual` and the lock.

### Tags

Tags are separate from the category tree. A transaction's **effective tags** are the union of these
sources, most specific first:

- **direct** (`txn_tag`): added by a matching rule (`rule_present`) or by hand (`manual_state = 1`)
- **category** (`category_tag` on the leaf)
- **group** (`category_tag` on the leaf's parent)
- **account** (`account_tag` on the effective account). A child account's own tags are not consulted
  while it is merged and apply again on detach. The Accounts page offers to copy a child's tags the
  parent lacks onto the parent at merge; those become the parent's own and a detach does not remove
  them.

`manual_state = -1` on a `txn_tag` row **blocks** that tag on that transaction whichever source would
contribute it. Blocks are keyed `(txn_id, tag_id)` and survive rule reruns; only a full-force rule
apply (`clear_manual_blocks`, which requires `rule_present`) clears one.
`get_visible_transaction_tag_map` applies blocks last, and `get_blocked_transaction_tag_map` reports
them.

Recategorizing a transaction changes its effective tags in a way no client can compute, so every
endpoint that moves a transaction between categories answers with the resolved `tags` and
`blocked_tags`. Tag filters and aggregations match on effective tags.

## Recurring series

A recurring series (`recurring_series`) is an obligation whose charges recur: a subscription, a bill, a
periodic tax. It is a record of its own because recurrence has structure a flag cannot hold: a cadence
(`weekly` … `annual`, with a canonical `period_days`), an expected amount band, a projected
`next_due_date` and a lifecycle. `txn.recurring_series_id` links a row to its series; it is a cache the
detector maintains.

Detection is `backend/services/recurring_detection.py`; the API is `backend/routers/recurring.py`.

### Identity and grouping

- **The detection key is (payee, category, sign).** One payee can bill several things, and category is
  what separates them. Within a group, amount clustering separates same-category series, and a cluster
  must be amount-tight so a coincidental subset of noise does not pass as a series.
- **Both readings of a group are computed.** Two monthly charges a fortnight apart interleave into a
  plausible biweekly series, so the split by price point is preferred when the whole-set reading is
  amount-incoherent, the split explains at least as many charges, and each price point has a rhythm.
- **The payee is the name the row shows**, `display_name` first, then normalized (lower-cased,
  punctuation to spaces, trailing store numbers and domain endings dropped). A rename or a rule's
  `clean_name` therefore groups a vendor's spellings.
- **`payee_key` is derived** from the current members' names and not the editable label: every full scan
  rebuilds it for every series, so a normalization change cannot strand one, and a scoped scan rebuilds it
  for the series in its scope before matching, while the renamed rows still point at it, so a series
  follows its rows through a rename.
- **The label** is a rule-authored name if the members have one, else the most common name still
  appearing recently, else the newest member's. `name_source` says who chose it: `detected`, and a payee
  series is renamed from the rows it owns on every scan, so its name follows a rename of them; or `user`,
  set when the series editor saves a changed name, which no scan touches. A rule-backed series is named
  from its rule and a transfer from its accounts, whatever the value. The label does not affect matching.
- **Timing regularity is the primary signal.** A high-volume irregular payee scores itself out through
  gap variance, with no name blocklist.
- **A group that has gone quiet gets no series, not a slower one.** Recency is measured in periods, so
  the same stale charges read at a longer cadence pass a test they failed at the right one. When a
  group's rhythm is declined only for staleness, the amount-cluster fallback is not tried, since every
  cluster is at least as old as the group (`_declined_as_stale`).

### Amount

`amount_mode` is `variable` (the default) or `fixed`. A `variable` series ignores amount when matching,
because a bill recurs on schedule while its amount moves. A `fixed` series matches only charges inside
its band. The detector sets `fixed` only where a group resolved into more than one series and this one
sits at a single price point, since there the amount is all that tells them apart. Rule-backed and
manually created series are always `variable`; for a rule-backed one the rule owns the amount gate.

- **Every amount gate has a grace band**, narrower than the jump the detector splits price points on, so
  a price rise still matches and can be reported, and the gate cannot re-merge a split pair.
- **`amount_min` / `amount_max` are derived**: rewritten by every scan from the rows the series owns.
- **`expected_min` / `expected_max` are pinned by the user**, never rewritten, and win when set.
  Pinning marks the series user-owned.
- **A band is extended to take in a new price, never moved onto it.** Membership is re-derived from the
  whole ledger on every scan, so a band relocated to the new amount stops matching the series' own
  history. *Accept new amount* moves only the bound the charge falls outside, and is offered only on a
  `fixed` series; on a `variable` one the band gates nothing.
- **The sign is applied before the bounds are ordered.** The band editor works in magnitudes, and
  negating swaps which bound is lower.

### Membership

- **A transaction belongs to at most one series, and `occurrence_count` equals the linked-row count.**
  User-owned series claim in priority order (rule-backed first, then active before ended,
  account-scoped before account-agnostic, then confidence), each taking only unclaimed rows, and stats
  are written from exactly the rows owned.
- **An auto candidate is skipped when a user-owned series covers it**: same payee and category with an
  overlapping account scope, where NULL covers every account.
- **A row a link set aside as a second record of counted money is not a member of anything**
  (`is_second_record_sql`, `services/link_held_rows.py`): an Amazon order's card charge, and the
  excluded card or bank side of a PayPal payment pair. The counted row carries the series; the charge
  would surface the same obligation again as money movement, and transfer pairing cannot absorb it
  because both rows go the same direction. A PayPal transfer pair's legs and a wallet funding leg stay in
  the pool: they are held out of the totals but are not second records, and the transfer legs are the
  movement.
- **One charge per occurrence date.** When several share a date, the one closest to the series' typical
  amount is the member and the rest are left for other series. This is why there is no
  duplicated-charge signal: a real double charge is import dedupe's question.
- **`recurring_membership_override`** (`txn_id`, `series_id`, `state = 'excluded'`) keeps a matched row
  out of a series. It is its own table because membership is rebuilt each scan; `reconcile_series`
  subtracts exclusions before the one-per-date selection. Setting one confirms the series, so an auto
  series is not re-minted under a new id. Only `excluded` is written; a row that should belong and does
  not is corrected by fixing its name or the rule. `state = 'clear'` removes the override.
- The list feed carries `recurring_series_name`, `recurring_rule_id` and
  `recurring_excluded_series_id`, and the transactions filter accepts `recurring_excluded_series_id`.

### Curation and lifecycle

- **`source`, `confirmed`, `status`.** A scan rewrites `source='auto'`, `confirmed=0`,
  `status='active'` series wholesale. Manual (`source='manual'`), confirmed and suppressed series are
  user-owned and never overwritten. Confirm, suppress, edit, manual create, pin and exclude all make a
  series user-owned.
- **A user-owned series' cadence is never re-derived.** A scan rewrites its counts, amounts,
  `last_txn_date` and `next_due_date` from the rows it owns (`_write_series_stats`), and its label while
  `name_source` is `detected` (*Identity and grouping*), never `cadence` or `period_days`: confirming
  adopts the schedule along with the series.
- **A candidate matching a user-owned identity is not proposed.** The identity is
  `(payee_key, category_id, account_id, price point)`. A component NULL on either side matches
  anything: category is derived from member rows, which keep being recategorized, so a decision made
  while the charges were uncategorized must still cover them afterwards. The price point is NULL for a
  `variable` series; with it, two price points of one payee are separate identities.
- **`suppressed`** means the detector was wrong. The series owns no transactions and persists so the
  candidate is not proposed again. `suppressed_member_ids` snapshots what it held before the links are
  dropped, because membership is a periodicity fit and cannot be re-derived by query. `restore` clears
  it.
- **`ended`** means the series was real and has stopped. It keeps its transactions, is left out of
  forecasts, and has its `next_due_date` frozen. A scan reactivates it when a charge lands on or after
  that date, so a resubscription revives the same record. Only the user sets it; the missed-charge
  signal offers it and never writes it.
- **`created_at` means first detected.** An auto series is deleted and re-inserted with a new id on
  every scan, so `scan_and_store` carries `created_at` across by the identity tuple
  `(payee_key, category_id, scope_account_id)`. Anything that must outlive a rebuild is keyed by that
  tuple, not the id.

### Rule-backed series

A rule with `is_recurring` set owns a series (`source='rule'`, `rule_id`, `confirmed=1`) whose
membership is the rule's matches, through the same predicate rule apply uses
(`categorizer.rule_matches_row`). `is_recurring` is a valid rule action on its own.

- **A scoped scan reconciles the rule-backed series only when something could have changed what one
  holds**, and then all of them, against the whole window, since their members can span payees. That is
  when an edited row is linked to one or its rule matches an edited row as it now stands
  (`_rule_series_touching`, recorded with the debt as `series:<id>`), or when one's rule differs from the
  one it was last reconciled against (`rule_fingerprint`, compared on every scan so a rule edit on any
  path is caught). Nothing else can move their rows, because they claim ahead of every other series
  whatever their status. Creating, editing or removing one relinks them all at once
  (`relink_rule_series`).
- **Suppress** and **delete** clear the rule's `is_recurring` and drop the series, deleting the rule if
  that leaves it with no action. **End** keeps the flag, so a resubscription can resume it.
- Deleting the rule, merging it away, or unchecking the flag drops the series.
- **Two rule-backed series can match one row, and rule precedence decides which holds it**, ahead of
  status, so the row's series and its category come from the same rule (`_reconcile_priority`, ranked by
  `rule_specificity_order_sql`). They are reconciled together, never one alone, because reconcile does
  not take a row from a series outside the set it is given.

### When a scan runs

`scan_and_store` takes an optional `payee_keys` scope.

- **Scoped**: a completed import or sync reprocesses only the payees it touched. It does not stamp the
  watermark and does not re-derive payee keys.
- **Every path that writes a category, merchant name, date, amount, trash state, new rows or removes
  rows owes the payees it touched a rescan** (`owe_recurring_rescan`). Trash moves owe through the trash
  helpers, and the two hard deletes (`delete_transactions`, `undo_batches`) owe before the rows go, since
  a payee is read off the row. A path whose effect no payee list can name owes a full one
  (`owe_full_recurring_scan`): a global recategorize, a transfer-pair answer, and a change to the
  account a row resolves to, since a series' account scope and the two sides of a movement are read
  through it. Regrouping goes through `set_account_parent` (`services/account_groups.py`), and a
  removal that reassigns transactions owes from `reassign_account_references`. The scope
  is the payees the rows belong to now plus those they belonged to before, so the caller reads the prior
  keys before it writes. A no-op edit owes nothing and a bulk edit owes once, because a scan loads the
  whole detection window before it filters by payee.
- **The debt is recorded inside the write's transaction and settled after it commits**
  (`settle_owed_rescans`), in a connection of its own. A scan held inside the write held the write lock
  for all of its reading. The debt row in `recurring_rescan_owed` is what makes the split safe: a scan
  that fails, or a process that stops before it runs, leaves the debt standing, and **every scan settles
  what is owed within its scope**, so the next one retries it. A failed settle never fails the write it
  follows. `generation` moves each time a payee is owed again, and a scan deletes only the generation it
  read, so a write that lands during a scan keeps its own debt.
- **The checks an ingest owes the rows it brought are debts too** (`services/ingest_followups.py`): the
  duplicate sweep, the garbled-copy check and the marketplace order link each look only at those rows,
  so no later ingest goes over them again. Each is recorded in `ingest_followup_owed` inside the ingest's
  transaction and deleted in the transaction of the check that settles it. The ingest settles its own at
  once; one still owed after `OVERDUE_MINUTES` is retried by the duplicate catch-up at app load. A retried
  garbled-copy check has no file line to keep as evidence, so it lists the row without one. Refund and
  wallet pairing go over the whole ledger after every ingest and owe nothing.
- **An overdue debt** (older than `OWED_RESCAN_OVERDUE_MINUTES`) has lost its settling scan. App load
  settles it, and Tasks reports it, because the series, members and findings read off those payees are
  known to be stale until a scan runs. A younger debt is left to the scan already settling it. The table
  is derived state: not backed up, and wiped with the ledger.
- **A payee series holding a paired row is always in scope** (`_payee_keys_holding`), because a
  movement's two legs sit in different payee groups and an edit to one changes the other.
- **Full** (`run_auto_scan`): app load calls `maybe_auto_scan`, which runs a global scan when none has
  run or the last is older than about a day. `POST /sync/recategorize` triggers one directly, since it
  can rename payees across the ledger.
- The watermark is `db_meta.recurring_last_scan_at`, one per data database, because a database has one
  set of series whoever loads it first.

### Money movement and transfer pairs

A series whose category or group is `exclude_from_totals` is money movement, unless the category is a
Reimbursable leaf (`excluded_categories.money_movement_sql`). That is derived at read time and shown as a
badge. A receivable is excluded but its money did leave or arrive, so read as movement a repayment paired
with the expense it repays as a transfer between the two accounts. Transfer pairing, this badge and
[wallet funding pairs](#wallet-funding-pairs) all ask the question through that one helper; the reports,
which ask whether a row counts, read the exclusion alone.

A movement between two tracked accounts is **one series that owns both legs**
(`services/transfer_pairs.py`). `account_id` is the paying side, `counterpart_account_id` the receiving
side, and `payee_key` is a synthetic `transfer:<from>:<to>`, because its identity is the two accounts
and the category.

- **Rows are paired first and scored second.** Two rows pair when they have the same absolute amount and
  category, on different accounts, in opposite directions, within `PAIR_WINDOW_DAYS`. Names are not
  consulted, because two institutions describe one movement differently and change their descriptors
  over time. A window is used because the two sides post on their own schedules. Resolution is
  nearest-date-first across the whole pool, so the result does not depend on row order.
- **Only money-movement categories pair.** Same-amount opposite rows in counted categories are
  coincidences.
- **A movement is all-or-nothing.** Its occurrences are pairs, so a movement that cannot have all its
  rows is not inserted.
- **The pair takes its rows from a payee series.** `scan_and_store` passes paired rows to
  `reconcile_series` as `reserved`. Nothing is deleted: a confirmed payee series keeps the charges it
  holds outside the payment.
- **A rule-backed series wins over a pair.** `_rule_backed_holdings` is read before the reconcile, and a
  movement touching one of those rows defers whole.
- **A tie is asked** (`GET /recurring/transfer-review`): two same-day, same-amount candidates.
  `transfer_pair_decision` stores the answer (`receiving_txn_id`, or NULL for a dismissal), and
  `pair_money_movements` applies stored answers before it infers anything. An answer is kept until it is
  taken back or one of its rows is purged. The review lists it as resolved only while pairing still
  applies it (its rows live, in the window and money movement), so a row restored from the trash brings
  its answer back without asking again.
- **A paired row is never payee material**, even when its pairs score no rhythm.
  `detect_transfer_series` returns every paired row id, and the payee pass runs over the pool without
  them.
- The transfer pass reads every money-movement row in the window even on a scoped scan.

One obstacle, tracked in [`backlog/recurring-detection.md`](backlog/recurring-detection.md):

- **A pair that is not a series is shown nowhere.** Pairing is derived per scan and not stored, so no
  other surface can ask whether a row is half of a transfer.

### Signals

Upcoming, missed, new series and price change are derived on read (`services/recurring_signals.py`) and
not stored.

- **A price change is measured against the occurrences before the latest charge.** The stored band
  cannot detect one, because the scan has already widened it to include the new charge. Tightness is
  judged over the whole prior history and the range over the recent window, so a seasonal bill is not
  read as fixed-price. A step the previous occurrence already made is not reported again.
- **Excluding the charge a price-change finding names can raise the previous step in its place**, since
  that step was hidden only by the newer charge.
- **A dismissal on a `variable` series widens the range later charges are compared against**
  (`_load_accepted_amounts`), to the dismissed amount and no further. It is derived by joining the
  dismissals, so restoring one narrows the range again. It does not apply to a `fixed` series.
- **A one-off dismissal** (`recurring_signal_dismissal.one_off`) leaves the charge in the series and out
  of the history later charges are judged against (`_load_one_off_charges`). It is accepted only for
  the price-change kind.
- **Lateness is measured against data freshness.** "Now" for a missed charge is the newest live
  transaction on the series' account (the ledger's newest for an account-agnostic series), never later
  than today, so a month without an import raises nothing.
- **A charge due after the series' account closed is neither upcoming nor missed** (see
  [Closing an account](#closing-an-account)). An account-agnostic series is never closed.
- **`presumed_ended`** is a reading derived once a series has missed `_PRESUMED_ENDED_PERIODS` whole
  periods. It changes what the signal offers and writes no status.

`recurring_signal_dismissal` is the signals' only stored state. It is keyed by each signal's
fingerprint (a transaction id, or a series identity tuple plus a date) and not by series id. It has no
foreign key; a dismissal whose subject is trashed stops matching. It is shared across users and is per
finding.

## Import batches and profiles

- **`csv_import_profile`** is a saved data source: the mapping and settings for a recurring file format.
- **`import_batch`** is one import run, the unit a file's Undo removes. A connection's syncs write
  batches too (see [Sync import cards](#sync-import-cards)).

### What a batch counts

Five of these are `import_batch` columns; the other two are figures the card derives, and the
difference matters because only the columns record something the ledger cannot be asked again. The
columns are `row_count`, `skipped_count`, `deduped_count`, `ignored_count` and `updated_count`.

- **`skipped_count`**: every row the import refused for a reason other than duplication — a parse
  failure, another currency, a zero amount, or an account set to Skip.
- **`deduped_count`**: rows refused as duplicates that the batch's duplicate report can show. It is left
  out of the card's duplicates figure once `detail_cleared_at` is set, since the count's contract
  (`removed_duplicate_count`) is that it never names a row the report cannot show.
- **`ignored_count`**: rows turned away as this source restating its own earlier import, which is what
  an overlapping re-export mostly is. They are counted and not written to the duplicate report
  (`is_settled_source_restatement`, `prune_source_restatements`), because the transaction each
  duplicates is already the record and storing them dominated the report's size. It is kept apart
  from `deduped_count` so that count's contract holds.
- **`updated_count`**: rows that corrected a transaction already held. The corrected row does not say it
  moved, so the card is the only record.
- **`row_count`**: rows received — **the sum of all five populations**: imported, skipped, deduped,
  ignored and updated. The four that added nothing to the ledger are still rows the file offered, and
  leaving the ignored and updated ones out is what made a file of thousands of already-held rows read
  as a handful.

Two more are derived rather than stored, and are reported through `config_snapshot.import_summary`:

- **`imported_count`**: rows inserted. Recounted from the ledger on every history load
  (`refresh_batch_totals`), so it falls as rows are hard-deleted while the stored counters stay put.
- **`rejected_count`**: the part of `skipped_count` refused on the row's own content — zero-amount,
  another currency, a parse failure — leaving out the rows dropped for belonging to a skipped account
  (`account_skipped_count`). It is what the card's *Not imported* view totals (see
  [Rejected rows](#rejected-rows)), and being inside `skipped_count` it is inside `row_count` too.

`refresh_batch_totals` re-derives `row_count` and every headline summary figure from one set of parts,
so the card's row count and its summary cannot contradict each other.

A row counts as a **restatement** when all of these hold:

- the claim is Rule 1: this source's own coverage of this source account
- the source account is identified by a non-empty label, or by the same data source having filed onto
  the same account. `import_batch_account` records which account a source's rows were filed on per
  batch, and that does not change afterwards, so it identifies the source account when an aggregator
  renames it or a single-account file never names it. Rule 1 marks such a claim
  `covered.same_source_account`. Both the data source and the account must match
- the rejection is not one of `ADVISORY_REVIEW_SUBSTATES` (a covered date that paired with nothing, or
  paired only two days out). That list is shared with the card's "to review" count

A row the id rung recognizes with an equal amount is a restatement on the source's word (see
[`source_transaction_id`](#source_transaction_id)). A row that enriched its match keeps its record,
since the record is how the enrichment is undone; pruning therefore runs after auto-enrich. Until the
report is written `deduped` includes these rows, so a wholly restated file does not trip the
empty-batch delete and lose its `file_content_hash`.

Two single-account files on one account are covered like any other pairing: by Rule 1 under one data
source, by Rule 2 otherwise.

### Clearing a card's stored detail

`detail_cleared_at` marks a batch whose duplicate report was cleared (Settings → *Database* → *Import storage*). The
report holds, per refused row, the raw values, the matched transaction and the payload that would have
been inserted, and is the largest thing the import history stores. Everything else stays, because each
part is read elsewhere:

- the `import_batch` row: `txn.import_batch_id` is `ON DELETE SET NULL`, and its presence is how the
  ledger knows a row was not entered by hand
- `file_content_hash` and `status`: together they are the re-import guard, which is why the marker is
  its own column and not a `status` value
- `import_batch_account`: its `coverage_*` columns are the claim duplicate detection reads
- `config_snapshot`: a PayPal statement finds its account by reading earlier statements' snapshots

### What a batch covers

`covers_start`, `covers_end` and `covers_source` are the span of transaction dates the file carried,
which the import history orders and groups by. They are written with the batch, because coverage is a
property of the file: trashing one of its rows later does not change what the file contained.

- `'statement'`: a declared period, which wins where one exists
- `'rows'`: read from the batch's transactions and its deduplicated rows together, since a file whose
  every row matched an earlier import still covers those dates
- `'items'`: a marketplace items-only card, dated by its parked items

`import_batch_rejected_row` is not a source, because it is capped.

### Zero-amount rows

Whether a `$0.00` row is kept is declared by the source and read through `rejects_zero_amount`:
`zero_amount_rows` on a `ProviderAdapter`, and the registry in `services/source_capabilities.py` for the
CSV and Amazon importers. There is no default; an undeclared source fails.

A `$0` row is usually a pending placeholder. It is kept only where refusing it would lose the
settlement: where the provider later revises the row in place, keyed on an id the ledger holds only if
the placeholder was inserted.

| source | policy | reason |
| --- | --- | --- |
| Plaid | keep | a settling charge arrives only as a `modified` revision of the row it names |
| SimpleFIN | reject | no change feed; the settled charge arrives as an ordinary row. It sometimes reuses the placeholder's id, so `_settle_already_held` re-stamps provider fields |
| CSV, PayPal | reject | the settled charge is a row in a later file |
| Amazon | keep | a `$0` order is a finished record (gift card, promotion) |

A refusal is recorded as kind `zero_amount`, counted in `rejected_count`, and listed on the card. A sync
card records it through `config_snapshot.import_summary`, the key and shape CSV import writes, and
accumulates the counts across the month's syncs. The connector checklist is in
`docs/building-a-connector.md`.

### Duplicate detection at import

Detection blocks only rows that match transactions already in the ledger before the import starts.
Duplicate rows within one file are allowed.

- **Exact content hash** is the highest-confidence rule and is unconditional.
- **The ladder** (`backend/services/duplicate_detection.py`) then applies coverage, terminal-window and
  text rules within the same effective account scope.
- **Confidence decides whether a signal may hard-reject.** It does not decide the label: when several
  hard-reject rules apply, the broadest reason is reported, so a re-imported range reads as one reason.
- **The coverage, terminal-window and text rules hard-reject only when the receiving account itself
  appeared in the prior coverage**, or is an alias of one (a `connection_account` mapped `existing`). A
  new sibling account that only inherits its group's coverage passes to the soft-duplicate review,
  because the earlier import did not contain that account's transactions.
- **A connection's own coverage is excluded when that connection is ingesting.** A sync delta inside
  its own covered range is a late-posting charge; the claim was "everything the provider has told us is
  here", not "nothing more will arrive". Coverage from other sources applies to a sync unchanged.

### Soft duplicates

After a batch finalizes, and after each sync writes to its card, `mark_import_suspects` compares every
new row against existing rows from a **different source**: same amount, matching source text, dates
within `CROSS_ACCOUNT_DATE_WINDOW_DAYS`. A match is flagged through the `suspect_duplicate_*` columns,
never blocked.

- **The gate is differing origin**: a different connection, or a different file when neither row came
  from a connection. Landing on different accounts also suffices. One source does not report a charge
  twice, so two rows from one source are a real repeat. A sync card loses its connection when the connection is removed,
  so the rows of a removed connection count as one source per account (`origin_sql`).
- **A hand-entered row has no origin** and never pairs within its own account.
- **Same-batch rows on different accounts are distinct**; the file's account column says so.
- **Text is the union of each row's captured texts** (`source_match_texts`): `merchant_name`,
  `raw_name`, and the descriptive evidence fields. `display_name` is left out, so a rename neither hides
  nor creates a match.
- **Tiers.** Identical text (after the comparison's normalization) is `cross_account`; a character
  similarity at or above `CROSS_ACCOUNT_FUZZY_RATIO` is `cross_account_fuzzy`; at least
  `_WEAK_SHARED_TOKEN_FLOOR` shared distinctive tokens is `cross_account_weak`.
- **When both rows carry precise text** (`raw_name` or a descriptive evidence field), the tier is
  decided on that text and the cleaned payee name alone can reach no higher than weak
  (`row_match_texts`). A chain cleans every branch to one merchant string.
- **A differing explicit check number vetoes a match.**
- **Matching is one-to-one**: each new row takes at most one existing row and each existing row at most
  one new row, strongest text then closest date first. A purchase that repeats every few days would
  otherwise have several new rows claim one existing charge.
- **A row has at most one copy from each other source** (`claimed_origins`), across sweeps as well as
  within one: an existing row already flagged with a copy from the new row's source, open or confirmed,
  is taken. A sync sweeps its card in parts, so without this two of its repeats could claim one existing
  charge in two calls.
- **Skipped**: pairs in `suspect_pair_distinct`, account pairs in `account_pair_distinct`, rows that
  already carry a suspect pointer, and rows the source gave different ids.
- **Never paired** (`_never_duplicates`, in both this sweep and the existing-versus-existing scan):
  - rows on accounts whose effective types cannot name one real account (`account_types_can_match`). A
    same-amount match between a card and a checking or PayPal account is two sides of one movement.
    Deposit-like types (`depository`, `savings`, `p2p`, `paypal`) count as one, because a wallet sits as
    `depository` until it is typed and a savings account can arrive typed `depository`. `other` and a
    missing type match anything.
  - rows linked as a [wallet funding pair](#wallet-funding-pairs).
  - charges of two different [Amazon orders](#amazon-orders): two orders paid, so two payments, however
    the orders were paired with them. Two charges of one order are still compared, since two copies of a
    charge can add up to the order's total and be accepted as its split shipments. Linking a charge clears
    a flag already raised against another order's charge (`clear_flags_between_amazon_orders`), because
    the sweep runs before the order matching.
  - two different Amazon orders, by the order id an orders import keeps in each order's evidence
    (`amazon_order_of_order_row`). One order imported twice is still compared.
  - rows a PayPal source holds different transaction ids for, its own or ones it restated
    (`refuting_ids_by_txn`; see [source_transaction_id](#source_transaction_id)).
- The window is wide because two sources date a charge on different bases; the text comparison is what
  rejects coincidences inside it.

`promote_in_group_suspects_to_confirmed` runs at import finalize, after a sync, and on an account merge.
It confirms exact matches whose two sides share a group (`auto_merge`) or an account
(`auto_cross_source`), so import order and merge order give the same result. An exact match among
repeats of one purchase stays for review (`_ambiguous_among_repeats`): when another row of the same
amount and related text lies in the group within the window, only a same-day pair with no such row on
its date is confirmed, because the date is then the only evidence. A posted suspect of a
pending row is confirmed the other way round: the pending copy is trashed pointing at the posted one,
which takes over the pending row's manual category, name, notes and tags (`carry_user_edits`). A pending
row holding a split or a link stays the survivor, since neither moves. A flag whose target has since
left the ledger is never confirmed, since that would trash the charge's only live copy; it stays for
review.

An account merge also runs `scan_scope_for_cross_account_duplicates` over the group first, because
import-time detection compares only incoming rows against existing ones. A single account is a valid
scope. The canonical row is the reviewed one over a `needs_review` one, then the earliest import, then
the id; a row already carrying a suspect pointer is never canonical.

**A matcher change re-examines stored rows once.** `DUPLICATE_DETECTION_VERSION` is bumped with any
change that could alter a verdict on stored rows. App load compares it with a `db_meta` stamp and runs
the existing-versus-existing scan over every account (`maybe_rescan_for_detection_change`). A missing
stamp reads as "never examined", so **`init_db` stamps a fresh database** (`stamp_detection_version`):
one holds no stored rows, and without it every first app load opened a write transaction to reach that
conclusion. The stamp is the version and not a "done" flag, so a later bump still re-examines
everything; an upgraded database is deliberately left unstamped, because it has rows that predate the
stamp.
`rescan_until_settled` loops to a fixed cap, because each row takes one partner per pass. It is not the
schema version: a threshold change needs no migration. A flag already raised keeps its tier. Before the
scan, `retire_flags_no_longer_raised` clears the unresolved flags the current rules would never raise,
because the scan only adds flags. That includes a second open copy from one source of the same row; the
copy with the strongest text and then the nearest date keeps the flag, and the scan then pairs the others
with their own twins.

### Evidence field roles

Each `import_evidence_json.extra_text_fields` entry is **descriptive** (free text that names the
charge), **categorical** (a small repeated vocabulary, or a structured datum such as a date, a check
number or an opaque id) or **linked** (text copied from another row linked to this one). Only
descriptive fields feed duplicate text matching, through `evidence_field_feeds_text_match`
(`backend/services/import_evidence.py`). Rules with `match_source_text` and the ledger search read all
three.

- Only `categorical` and `linked` are stamped; an unmarked field is descriptive.
- A linked field is not the row's own source text, so it never travels in a duplicate enrichment.
- CSV import infers the role from the column's cardinality across the file.
- `build_sync_evidence` stamps each field by declaration, which leaves `Counterparty` as the only
  sync-captured extra that takes part.

A categorical value two unrelated rows share would otherwise match as identical text, which is the
auto-confirming tier.

### Are these two accounts the same account?

A set of cross-account flags between one pair of accounts is one question. It is asked at mapping time
(the "Possible duplicate account?" chooser, where *Keep separate* passes `distinct_from_account_id`)
and in the duplicate report (`unresolved_account_pairs`, with `can_merge` decided server-side). The
report does not ask it about two accounts already in one group; their flags stay as row-level review.

- **Different accounts** (`record_account_pair_distinct`) clears every unresolved flag between the pair,
  whatever its tier, because the assertion also suppresses future detection.
- **Same account** (a merge) auto-confirms only exact matches. A near-miss inside one account may be two
  real transactions.
- A pair of an account with itself is refused; it would switch detection off for that account.

Assertions are listed and reversible (`GET` / `POST` / `DELETE /accounts/distinct-pairs`). Forgetting
one re-enables checking and does not revisit row decisions.

### Data problems

A source sometimes sends wrong data: an extra copy of a deposit with a garbled amount, a charge dated the
wrong day. A **data problem** tracks such rows until the source is right
(`services/data_problems.py`). `data_problem` is the problem, `data_problem_txn` its transactions, and
`data_problem_mark` what outlives it.

- **Flag, never block or correct.** A garbled copy can look like a genuine charge, so the row stays in the
  ledger and its totals until the user removes it.
- **The source saying it is fixed is not the fix.** Only a check against its data marks a problem fixed.
- **Evidence is the source's own record**, the provider's response or the file's line, never Luma's stored
  row, which could be wrong through a fault of Luma's.

**What is recognized.** A live, posted row is a suspect when another row of the same source, on the same
account and posting date with the same description, has an amount the suspect's whole-number amount could be
a garbling of: the same amount without its cents, or one at least `FAR_TOO_LARGE` times smaller.
Descriptions compare by their words, without month names, numbers and short words, because a copy can carry
its date in front. The row beside it may be in the trash, since the real copy may have been set aside as a
duplicate. New rows from every sync and file import are checked. Rows already held when the feature arrived
are checked once, and only a connection's: a file's look-alikes are nearly all genuine, and years of them at
once would bury the real ones.

**Wrong dates and amounts** are added by hand, with the right value. An extra copy the check misses is added
the same way. A connection's rows can also be named by the provider's id, several at once or none, which
reaches one set aside as a duplicate, in no list to click.

**Status** is `found`, `reported`, `claimed_fixed` (the source says so) or `fixed` (a check says so).

- New suspects join their source's open `found` problem, so several make one report.
- **A report on some of a problem's suspects splits them off** into a problem of their own, with the statement
  lines that state their amounts, because each report has its own ticket, answer and fix. The rest keep the
  original problem. `ticket` is what the source calls the report. `reported_at` is a day alone when the user
  gave it, for a report sent outside Luma.
- A check that finds the data still wrong returns `claimed_fixed` to `reported` and sets `still_wrong_at`,
  which Tasks shows.
- **Closing deletes the problem, its evidence and the report text.** Nothing closes by itself.

**A mark is all that remains.** `settled` (called fine, or closed while still in the ledger) stops a row from
being listed again. `keep_out` is set when a suspect is removed: a sync that receives that row again skips it
(`skipped_bad_copy`) while its amount, posting date and description are unchanged, so emptying the Trash does
not let it back, and a corrected version does come in. Restoring the row from the Trash clears its mark, and
the next check asks again.

**Checking a connection** asks the provider for one account's records over the dates involved, including the
expected ones, through `ProviderAdapter.fetch_records`. It does not depend on the sync's position and changes
nothing in the ledger. The first check stores the original record. It runs after a sync, while the vault is
open, at most once per `CHECK_INTERVAL_HOURS` for a problem, and on request.

| The provider's answer | Result |
| --- | --- |
| sent, same values | `unchanged` |
| sent, with the expected value | `fixed` |
| sent, with other values | `changed` |
| not sent, but an identical record has an id the ledger does not hold | `unchanged`, under the new id |
| not sent, though the listing is whole and another row of that day is | an extra copy is `fixed`; another kind is `gone` |
| anything else | `unknown` |

The other row has to be there for an absence to count, because a provider that stops returning old dates
would otherwise look like one that fixed them.

**A correction reaches the ledger only when asked.** A sync ignores changes to a posted row of a provider
with no change feed, so a checked row whose values moved offers *Update the transaction*, which writes the
provider's values. An amount is refused on a split or reimbursable row, whose parts rest on it.

**A file's problem cannot be checked**, since there is nothing to ask again. It carries the line from the
file, kept when the import finds the row, and is closed by hand. So is one whose connection was removed.

**The account's own statement is the independent proof.** It comes from whoever holds the account: a bank, a
card company, or a payment service such as PayPal. Its text is read in memory, the lines that name an amount in
the problem are offered, and only the lines chosen are kept, never the file.

A problem names transactions by id with no foreign key, because it outlives the row it is about. A `found`
suspect whose row left the ledger without being removed here (an undone import) is dropped.

### external_transaction_id

`txn.external_transaction_id` is the provider's id for a synced row; NULL for file and hand-entered
rows. A sync that re-fetches a row it holds finds it here, which makes an overlapping pull harmless.

A row a sync rejected as a duplicate is not in the ledger to be found, so its record in the duplicate
report carries the id (`services/held_sync_rows.py`), and **a connection holds one record per
transaction**. A sync that receives the row again still judges it, since what it was rejected against may
have gone. Rejected again, it updates that record wherever it is filed, keeps `reviewed_at`, and counts as
already held; accepted, it comes in and the record goes. Import anyway removes every other record of the
transaction it brings in.

The column is `UNIQUE` and the sync lookups query it unscoped, so an id must be unique across the
ledger. Each adapter stores ids under a prefix: `plaid:<id>`, and `simplefin:<account>:<bank id>`
because SimpleFIN ids are unique only within an account. A new adapter namespaces by account if its
provider's guarantee is per account. A regression shows as `added == skipped` with one account empty
(`test_two_accounts_issuing_the_same_transaction_ids_both_import`).

### source_transaction_id

`txn.source_transaction_id` is the id a file source gave a row (`column_map.transaction_id`; a
recognized PayPal file reads `Transaction ID` regardless). It is not unique and is matched only against
the importing source's rows (`import_batch.profile_id`), and against the rows of other origins that source
has restated. The scope is read through the batch, so it follows a file whose batch is assigned to another
source. The mechanism is `services/source_transaction_ids.py`.

- **A row's stored id was issued by the source of the batch it belongs to.** The pending-to-posted
  conversion, which re-homes a row, gives it the incoming id or keeps only an id the same source issued.
- **A row another origin brought in holds the id of a file row rejected as its duplicate.** The file row
  restated that transaction, so the source has named it. The holding is read from the source's duplicate
  records (`restated_source_ids`), not stored on the row, so it keeps the batch-derived scope and goes with
  the record on Undo, Import anyway or a re-judgement. A record holds an id for its match only where it
  names one row plainly (`restated_transaction`): a single-row match, or a coverage reject that pairing
  gave one same-account transaction, not tied or contested and not asking for review unless reviewed. A
  synced wallet row then answers a later file's row that carries its id and none of its wording, as a
  wallet's nameless withdrawal does.
- **Such a row answers only an equal amount, as a restatement.** The source never wrote it, so a
  different amount is a disagreement between sources for the duplicate report.
- **A different id refutes it only for PayPal** (`REFUTES_RESTATED_SOURCE_KINDS`), at import and in both
  sweeps. A PayPal id names one record through every status it passes through, and the records that move
  no money (authorizations and holds, which the payment they become records under its own id) are left out
  at import ([PayPal source recognition](#paypal-source-recognition)). A source not known to keep to both
  could give one transaction a second id on a row the ladder would have recognized, so for it a row of
  another origin is only confirmed by an id.
- **The id rung runs ahead of the ladder.** A row whose id the source already holds is that
  transaction: an equal amount restates (`ignored_count`), a held pending row converts in place, and a
  changed amount corrects the held row in place (`updated_count`).
- **Different ids refute a pairing.** A held row the source gave a different id is withheld from every
  rung, tier and sweep that would name it (`refuted` on `evaluate_duplicate`). A counterpart on another
  account is not refuted; it is a different record.
- **An id-less row takes an id when the ladder pairs it one-to-one with an incoming row of the same
  source.** A row with no id never clears or rewrites one, so files with and without the column can be
  imported in any order.
- The scope is the data source, so files from one provider split across two sources share no ids.
  Assigning one source's batches to the other brings them into one scope.

### Sync state on a connection

- **`transactions_cursor`** is an opaque resume token. A provider with no change feed stores its own
  checkpoint there (SimpleFIN keeps a JSON walk position).
- **`provider_request_budget`** holds what a metered provider has spent, and `provider_request_budget_at`
  when the sync layer last wrote it. It is kept apart from the resume token because the two persist under
  opposite rules: a resume token rolls back with a failed pull, and spending cannot. It is passed to the
  adapter as a mutable record and written back in a `finally`. A "N per day, replenished"
  limit is a refilling bucket, and separate allowances per request shape are metered separately.
- **Each page is applied and committed before the next is fetched**, so no write transaction is held
  across a provider call. **A pull that fails discards everything since its last commit**, in the
  database and in the run's tallies, so a page is applied whole or not at all and its cursor is not
  written. **Removals accumulate and are applied after the drain**, because a
  pending-to-posted pair can straddle a page boundary and every `added` must be applied before any
  `removed`. The provider does not report a removal again once the cursor is past it, so
  **`deferred_removals`** holds the ones received but not yet applied, written with the cursor on each
  page and carried into the next pull if this one fails. **`paging_start_cursor`** is where an unfinished
  run of pages began (`''` for one that began with no cursor), and a run can span syncs. When the
  provider's data changes mid-run (`ProviderFeedChanged`, Plaid's
  `TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION`), the run is fetched again from there, up to
  `_MAX_PAGING_RESTARTS` times, because asking again from the cursor that failed fails again. Pages
  already applied come back as rows already held. Both columns are kept, reset and backed up with the
  cursor.
- **`sync_progress`** is the per-page checkpoint, cleared when the run ends.
- **A pending row converts in place** when it posts, matched on the provider's
  `pending_transaction_id`, so the user's category, name and tags stay. The CSV path does the same on
  account, date and source text, and depends on `ColumnMap` carrying the `pending` column to
  `parse_pending_flag`. A provider with no such pointer and no removals (SimpleFIN) has a pending row
  that vanishes from a complete listing paired with its unambiguous replacement, or else removed
  (`building-a-connector.md` → *Pending rows a source stops sending*).
- **`initial_sync_complete`** records that the historical pull finished. "Nothing more right now" and
  "history is complete" are separate adapter signals (`resume_later`, `backfill_complete`): a metered
  provider can stop mid-backfill, and marking it complete would strand the unfetched history.
- **`full_history`** on a pull, not the depth requested, distinguishes a deepening pull from a routine
  top-up. Only a full-history pull may widen coverage backward or re-walk history.
- **Sync health.** `last_synced_at` is the last successful pull. `last_sync_error` /
  `last_sync_error_at` hold the latest failure and are cleared by a success.
  `consecutive_sync_failures` resets on success. `last_sync_warnings` holds problems reported by a pull
  that succeeded (one bank of several needing re-authentication) and is replaced each pull.
- **`last_sync_outcome` / `last_sync_summary`** are computed at sync time by `sync_outcome` and written
  with the log row from the same facts (`_record_connection_last_sync`). A walk that stopped on the
  request budget is `incomplete`.
- **`last_sync_summary.row_ids`** lists the rows the last pull added or revised, and `cards` the cards
  they landed on. Past `_SCOPED_SYNC_ROW_CAP` the list is dropped whole, since a partial list would
  misstate its extent. `list_connections` publishes a count (`scoped_rows`) and not the ids, because
  that endpoint is polled during a sync. The transactions filter `sync_connection_id` expands the list
  in SQL. A missing summary, list or connection yields zero rows. The set is replaced every pull, and
  cleared with the outcome by anything that removes the connection's synced rows (`forget_synced_state`).

### Three stores describe a sync

Which store a fact belongs in is decided by who may lose it.

- **Connection status**: `connection` and `connection_account`. Durable, and shaped by the provider.
- **Diagnostic history**: `connection_sync_log`. Pruned by age on every write
  (`connections.log_retention_days`, a shared preference) and clearable from the UI, so nothing
  user-facing may derive from it. It rides the data backup and is restored only when the connections
  are replaced (see *A connection is split across the two parts*).
- **The transactions received**: `import_batch`, `import_batch_account`, `import_batch_duplicate` and
  `config_snapshot.import_summary`. These behave like a CSV import card.

The log (`services/connection_log.py`) holds one row per provider operation, named by `event`: `sync`,
`connect`, `reconnect`, `refresh_accounts`, `disconnect`, `reissue`, `revoke`. It records the
provider's answer, not the app's own pre-flight refusals.

- `connection_id` is nullable with no foreign key, because a failed connect has no connection and a
  disconnect's row must outlive the connection it removed.
- A row records what the call did, snapshotting anything the next sync overwrites (the `pool` each
  requested window was charged to, each account's `reached` / `history_complete`), since the live
  columns no longer hold it. What a metered provider has left is not a fact about one call: the
  connection listing reports it (`request_allowance`), read from `provider_request_budget` as of the read.
  The log's `request_allowance` column, which older rows filled, is vestigial.
- `days_requested` is the depth a pull fetched to, so it is null on a cursor provider's routine top-up:
  that pull asks for what changed since the cursor, and the depth it sends sets the window the provider
  maintains. It is also null on a routine pull that reports its `requested_windows`, which say what was
  fetched; SimpleFIN's top-up starts from its last one, not from the depth it is given.
- `update_status` distinguishes `BUDGET_PAUSED` (this client declined to ask) from `RATE_LIMITED` (the
  server refused).
- `warnings` are problems the user can act on and mirror the connection card; `advisories`
  (`{message, count, context}`) are remarks nobody can act on. The message is the aggregation key.
- The cursor is stored as a fingerprint, never whole: a length, a prefix and a short digest for an opaque
  token (the digest because Plaid's tokens share a long prefix), the short scalars for a JSON checkpoint.
- The columns `skipped_no_account` / `skipped_already_held` are vestigial; the buckets live in
  `account_counts` and are summed on read (`_skipped_breakdown`).

**`skipped` on a sync is five separate events**, counted per provider account in `account_counts`:
`skipped_by_choice` (mapped `skip`), `skipped_unknown_account` (no mapping yet), `skipped_already_held`
(the top-up's overlap), `skipped_zero_amount` and `skipped_bad_copy` (*Data problems*). `attention` is raised only for
`skipped_held_by_other_connection`: rows whose card belongs to a different, still-existing connection,
which is what a transaction-id collision looks like. An unmapped account is already reported by the
"N to map" badge. The log names the provider accounts behind a no-destination count, by their current
label where the connection still exists (`account_labels`).

### Sync import cards

A connection's batches have `source_kind = 'connection_sync'`, carry `connection_id`, and store the
connection's `provider` key so a card still names its provider after the connection is removed.

- **A card's title is written once**, as `"<institution> · <Month Year>"` (or `· Initial import`), from
  the connection's institution, else its provider. While the connection has a nickname, the title is
  shown with the nickname in that prefix's place (`card_title`, and `card_title_sql` for queries that
  select it); a title written under an institution the connection no longer has is shown as stored.
- **The first backfill lands on one card** (`resolve_initial_sync_batch`,
  `config_snapshot.initial_backfill`), reused across the polling calls of that pull.
- **After `initial_sync_complete`, rows land on monthly cards** (`resolve_sync_period_batch`,
  `sync_period = 'YYYY-MM'`) keyed on each row's own transaction date, so one fetch may write to
  several cards.
- **A card's date span is not a coverage claim.** Coverage lives on `connection_account`.
- **A row is filed once.** A later revision that moves its date does not move it between cards, so a
  reviewed card's contents do not change underneath the review.
- **A card is created on the first row the pull has something to report**: an inserted row, a
  zero-amount refusal, or a row dropped for lack of a local account. An already-held row creates none.
- **There is no per-card Undo.** The cursor has moved past the rows, so a re-sync would not bring them
  back. `DELETE /connections/{id}/synced-transactions` removes a connection's synced data, deletes its
  cards, and resets `transactions_cursor`, `initial_sync_complete` and coverage. The cards are deleted
  and not left `undone`, because both resolvers key on (connection, period) regardless of status and
  would reuse a tombstone the history filters out.
- **A sync card emptied by another route is deleted** when it recomputes to nothing and holds no
  duplicate report (`refresh_batch_totals`). A CSV card in that state is kept, since it records a file
  the user supplied.

**`import_batch_account` on a sync card:**

- `csv_value` is the provider account label, `"{provider_name} ···{mask}"` (`provider_account_label`),
  not the provider id. The per-account breakdown, the ladder's source-scoped rules, and the
  terminal-window matcher (through `import_evidence_json.account.value`) all key on it.
- A source account whose rows had no local destination gets a row with `was_skipped = 1` and its count,
  the shape CSV writes for an unmapped value. `row_count` is rows seen for the pair.
- On update, `account_id` is COALESCEd, so a later sync's dropped rows cannot erase a recorded
  destination, and `was_skipped` is MINed, so one landed row clears it for good.
- No coverage columns are written.
- A mapped account that received nothing has no row.

**A card's counts stay consistent after rows leave the ledger.** A hard delete of imported rows goes
through `delete_transactions` (`services/import_batch_totals.py`), which decrements the per-account
entry that counted each row (found by the source label in the row's evidence, not its current account)
and re-derives the batch columns and summary figures (`refresh_batch_totals`). An entry is decremented
and never removed, since it carries the coverage claim.

### Coverage has two shapes

- **A file** stores its trusted window and terminal date per source account label on
  `import_batch_account`. The terminal date is the newest date on any dated row in the file, including
  rows the import leaves out (a refused currency, a $0 placeholder, a skipped account): the source reached
  that date whether or not the row is imported.
- **A connection** stores `coverage_start_date` / `coverage_through_date` on `connection_account`. A
  cursor delta is a set of rows, not a date range, so only the chain of cursor plus
  `initial_sync_complete` can carry a claim.

`build_dedupe_context` reads the union of both.

- A range pull (initial backfill, *Fetch more history*) sets or extends `coverage_start_date`; a delta
  advances `coverage_through_date`; a failed sync advances nothing; a cursor reset clears both.
- **The trailing edge moves only to a date that was fetched.** A walking adapter reports how far it
  fetched (`covered_through`, and an account's own `through`), and `coverage_through_date` moves forward
  to that and never back. A sync that paused before fetching the recent window leaves it where it was.
- **A range pull claims what it reached, per account.** The adapter reports `account_coverage`. The
  caller falls back to the requested depth only for an adapter that keeps no per-account coverage (a
  cursor provider). A walking adapter that reports an empty set reached nothing new. An overstated
  claim makes the ladder hard-reject real transactions.
- **A mapped account with no `coverage_start_date` joined after the history was fetched**, and the next
  history pull picks it up. `skip` accounts are excluded.
- **`history_complete`** means the account's history ran out, which coverage cannot say, and only it may
  stop a deeper request. `history_empty_streak` persists the two-empty-windows count across a paused
  walk. Both are per account. A new row starts at `0`.
- **A walking adapter's windows abut**, and only the window holding the pull's newest bound closes at
  the end of the day, since nothing else covers the rest of today.

### The terminal window

Coverage stops short of a source's last date, and the excluded days are reconciled one-to-one (Rule 5)
instead of rejected as covered, because most sources lag what they describe: an aggregator is waiting
on the bank.

- The covered range ends at the last date the source carries that is before
  `terminal_date - (terminal_window_days - 1)`.
- The setting is `csv_import_profile.terminal_window_days` for a file source and
  `connection_account.terminal_window_days` for a connection. The default is
  `DEFAULT_TERMINAL_WINDOW_DAYS`; `1` is the setting for a first-party source with no lag.
- The default is the wide one because the errors are not symmetric: too narrow rejects a real
  transaction, too wide costs one more reconciliation pass that still catches duplicates.
- A stated window below 1 clamps to 1; an absent or unreadable one takes the default.
- An upgraded database keeps `DEFAULT 1` in the column's DDL, so every insert path states the column.
- **A connection's candidate slots are derived from its own claim** (`coverage_through_date` and
  `terminal_window_days`), and are registered before the coverage computation returns for a connection
  whose range lies inside its own lag.
- **A source that does not outrun its own lag covers nothing.** Its rows still reconcile one-to-one.
- **A candidate is the row's own source's when it carries the row's non-empty label, or came from the
  importing data source's earlier file on the receiving account** (`same_source_terminal_candidates`), as
  for Rule 1. An empty label names no source account, so another file without an account column is
  another source, reached only through the account scope and only when the receiving account has history
  there. Read by label alone, every such file on every account was one source, and a same-amount row on
  another account's terminal day was refused.

**A revised amount is a correction** (`match_terminal_amount_revision`). Rule 5 pairs on exact hash,
then on amount; a row whose amount moved matches neither. The `(source, date, descriptor)` group is
reconciled as a set: equal amounts pair off first, and a lone leftover on each side is a revision. The
held row is updated in place (amount and `content_hash`), so the user's edits stay. It is same-source
only, by the reading above, and the row is not re-homed to the correcting batch, so undoing that import leaves the corrected
amount.

**Candidates shown for a coverage reject** (`_display_candidates`) are filtered after the verdict. A
candidate with no textual agreement is kept only while no other candidate has any, and the list is
ordered by tier and then date distance. A candidate carrying the row's own Amazon code (`amazon_charge_codes`)
is shown alone, looked for across the whole date window even when a nearer same-amount row was found, and
settles the row at any date distance. Codes choose among candidates only; a differing code refutes nothing.

Both of the incoming row's dates are tried, and a candidate's day offset is from the nearer. Only the
transaction date's search decides whether the row is rejected.

**Within one report an existing transaction is given to one row** (`services/duplicate_pairing.py`), in a
file's report and a sync card's alike, whenever its rows change. Amazon code first, then wording, then date,
and what a row already names wins a tie. Verdicts do not change.

- `matched.possible` keeps every match a row could have, so the pairing can be worked out again.
- A row left over (`matched.contested`, sub-state `contested`) names the transaction it competes for and
  asks for review, since more rows than transactions can mean a real one was rejected. A wordless guess at a
  transaction another row matched in words names nothing instead.
- A match one day's search would have stopped short of is used only when the nearer one is another row's.
- A match that could equally have gone another way is `tied`, and enrichment leaves it alone.
- A match on another account can explain several rows and takes no part.
- A reviewed row naming one transaction is left as it was reviewed.
- Reports hold no claim for rows pruned from them, so a row whose rival was pruned stays contested.

**Enrichment refuses a row that states a different kind of transaction**
(`import_enrichment._conflicting_kind`): when both sides carry a captured `Type` and the kinds differ,
nothing is folded in.

### One ledger currency

`txn.amount` stores no denomination, so the ledger holds one currency, and which one is a setting:
`ledger_currency` in `import_workflow_state` (shared, because everyone reads the same numbers), read
through `services/ledger_currency.py`.

- **The test is "does this match the ledger".** Nothing outside `ledger_currency.py` compares against
  `DEFAULT_LEDGER_CURRENCY`.
- **Changing it converts nothing.** `PUT /api/currency` answers 409
  (`currency_change_needs_confirmation`) when the ledger holds transactions and the caller has not
  confirmed.
- **Adapters report mismatches at the level the provider states currency.** SimpleFIN states it per
  account, so a mismatched account is dropped whole. Plaid states it per transaction, so rows are
  filtered. Both report `unsupported_currency`, and `currency_scope` tells the sync layer which warning
  is true.
- **`connection_account.provider_currency`** is recorded at connect and refresh, before mapping. NULL
  means not stated and is accepted. An account with a stated other currency is excluded from
  `_build_account_targets`, since a target that can only be discarded would accumulate false coverage.
  The warning is driven by the stored currency.
- **A file states currency through an optional mapped column** (`column_map.currency`). A row naming
  another currency is refused (`kind: "currency"`, `currency_rejected_count`); a blank cell is taken to
  be the ledger's.

### Data sources

- A source's name is unique after trimming and case-folding.
- A source stores a default `use_imported_categories`. Each batch stores the choice that file actually
  used, with any owner or unassigned-account scope, because undo and review need the per-file decision.
- **`header_fingerprint` is the layout of the last file imported through the source.** A file is matched
  to a source by equality on it, so a completed import rewrites it (`run_import_parsed`); only a
  completed import shows the mapping still reads the file. A recognized source (PayPal) is matched on
  its kind and is excluded, since it serves two file shapes.
- The value is `ParsedFile.fingerprint`, with blank header cells dropped, for every caller.
- `column_map` also stores the per-value account map (`account_assignments`, `account_skips`,
  `account_new`), written by `autoSaveProfile` after each import and edited in the data-source editor.
  While the source has an account column, the editor saves only when every listed value is skipped or
  has an account; it never adds a value. A `+New` row's account is created by the save
  (`new_mapped_accounts`, through the import's `create_mapped_new_accounts`) and stored as an
  assignment, so an editor save leaves no pending `account_new`. A name that already exists is
  refused. Without an account column the map is written back as it was read.
- A per-user preference seeds whether new imports use file categories (`all`, `none`, `per_source`). It
  does not override a source's or a batch's setting.

### Categorization at import

Precedence is **mapping → rule → imported label → uncategorized**.

- An explicit per-label mapping from the review screen wins.
- A rule runs before the file's category. When a rule categorizes a row, the file label is not promoted
  into a category for it.
- The imported label is adopted, and its leaf created, only for rows nothing above claimed and only
  when the batch uses imported categories. It is matched against **leaf** categories only.
- A label matching an **inactive** leaf leaves the row uncategorized and creates nothing, which is what
  makes a deletion hold across re-imports. A set-aside label is still used.
- Labels that mean "uncategorized" (`Uncategorized`, `Unassigned` and similar) create no category.
- `imported_category` keeps the raw label on the row whichever category wins.
- A tag-only rule applies its tags and leaves the category to the label.

The same precedence governs the per-batch toggle after import and every later pass, so the order in
which a rule and a file arrived never decides the outcome. The flag is a bootstrap: file categories
fill rows the user's rules have not claimed.

A category created by a trusted batch keeps that batch's id while it is the category's only source, so
undo can remove it.

### Rule suggestions

Suggestions are generated from transactions whose category came from the file
(`category_source = 'import'`), plus manual rows that reinforce a category the file already showed for
that merchant. A category seen only through manual edits originates none.

When one merchant carries different imported categories, the rows form a **conflict set**. Two edits
are available on its rows:

- **Recategorize** (`PATCH /transactions/{id}/imported-category`) keeps `category_source = 'import'` and
  rewrites `imported_category`, so the row keeps feeding suggestions and a trust-flag re-derivation
  does not revert it.
- **Preserve** writes `manual`, and the row leaves the suggestions.

Resolving a conflict set derives each member's disposition from its target category:

| target | result |
| --- | --- |
| the winner's category | reclaimed to `rule` by the accept's scoped preserve-manual apply |
| another leaf, different from the row's imported category | `manual` at that leaf |
| the row's own imported category | left `import` |
| emptied | `cleared` |

With no winner, every member is settled to its target. Rejecting a suggestion
(`settle_rejected_suggestion_rows`) uses the same three outcomes and spares rows already `manual`.
Keeping a row as imported is not an override, so a later rule can still claim it.

**Accepting** applies the rule to the suggestion's own `source_row_ids` with a preserve-manual apply.
The accepted entry stores `rule_id`, `created_rule_id` when the review created the rule, and
`accepted_prior_rows`. Only an accepted entry owns a rule, so moving it to any other status restores
`accepted_prior_rows` and trashes the rule if the review created it.

**Each review action is one transaction across rules, rows and review state**
(`routers/import_export/rule_suggestion_actions.py`), and answers with an undo payload holding the prior
review entries, the first-captured categorization of every row changed, and every rule created, edited
or folded away, snapshotted whole with its recurring series and the transactions removed from it. Undo
trashes a created rule. No route writes review state on its own; `record_rule_suggestion_review` runs
inside an action's transaction.

**A partition record makes an entry own its rows.** Most pending entries are regenerated from live rows
on every read. An entry with a `partition` record owns its `source_row_ids`, which are withheld from
generation while it is pending.

- **refined**: the matched subset of a card whose matcher was edited. A multi-member refined set's
  `conflict_group_id` names the seed suggestion.
- **remainder**: rows split away from another card. `origin_id` names the suggestion whose
  re-refinement or return to pending discards it, and `split_root_id` the card it renders beside.

A backup from before the records existed restores without them, and its pending refinements return to
ordinary generation.

| state | what owns the rows | rule | `source_row_ids` |
| --- | --- | --- | --- |
| pending, generated | nothing; rows stay `import` | none | recomputed every read |
| pending, refined | the stored entry | none | rows the refined matcher matched |
| pending, remainder | the stored entry | none | the leftover of a partial accept or a refinement |
| accepted | the rule | `rule_id` | rows the accept applied to |
| deferred (`skipped`) | unchanged | none | rows at deferral |
| discarded | `import`, `manual` or `cleared` | none | rows settled; `review_action` records the transition |
| trashed | review state only | untouched | kept for restore |

- `review_group_id` groups one merchant's suggestions for display. It is derived on read
  (`_assign_rule_suggestion_review_groups`) and not stored.
- `latest_txn_date` is the newest date among a suggestion's rows. The look-back preference
  (`ui.importRuleSuggestions.lookbackYears`) filters the view only; generation and the substance
  threshold use full history.
- **The owner filter is a lens over one generation.** Suggestions are always generated from every
  owner's rows, because whether a merchant is split by owner is part of each suggestion's id, and the
  stored decisions are keyed by that id. A filtered view shows the selected owner's own suggestions, and
  global ones whose rows include theirs at their whole row count, since accepting a global suggestion
  makes a rule for every owner's rows. Only the unfiltered view writes review state.
- Clearing a settled pile stores its entries as one restorable set. Clear and restore change no rule
  and no transaction.
- **A hard-deleted transaction leaves every review that names it**, in the delete's own transaction
  (`release_rule_suggestion_rows`, called by `delete_transactions`, `undo_batches` and the Amazon order
  removal). An entry left with no rows goes, with its decision: its count, report and undo all read
  those ids. A rule it created stays. Trashing a transaction is not a delete.

### Rejected rows

`import_batch_rejected_row` holds one row per refused line: the row as written plus the date,
description and amount parsed so far. An uploaded file cannot be re-read, so the stored rows are the
only answer to what a file left out.

- Every kind of refusal is recorded, including rows for an account set to Skip. Duplicates are not;
  they have their own table and report.
- The record is capped at `MAX_STORED_REJECTED_ROWS` and filled by `REJECTED_ROW_KIND_PRIORITY`, in
  which a parse failure outranks a skipped account.
- Exact totals stay in `config_snapshot.import_summary`, and the report says when it holds fewer rows.
- A suspected footer is one row naming the range.
- No file path is stored. A watched source's directory belongs to the source, not the batch.

## Watched import folders

A data source may name a directory on the server (`csv_import_profile.watch_dir`); a file of a kind
that source takes appearing there — a CSV, or for the PayPal source also a statement PDF — is imported
unattended. The mechanism is in `routers/import_export/watch.py`.

**`watch_dir` and `watch_enabled` are separate.** A restore from another instance clears the switch and
keeps the path, so the person can see what the folder was. Clearing the path clears the switch.

**`watch_restore_pending` is a question, not a state of the folder.** That restore sets it on every folder
it switched off; it clears when the person uses the path here, clears it, names another folder or switches
watching back on. It drives a Task and the **Use here** / **Clear** answer on each surface listing the
source. Use is refused, leaving the question open, while the folder cannot be listed here, since another
machine's path is likely to name nothing. `watch_notice` carries the restore's sentence for display only;
nothing reads it as the marker.

**The scan never creates or guesses an account**, because an invented account splits a ledger in a way
nothing later reports, while every other mistake is visible on the file's card. A file is parked when

- any non-empty account value is unmapped, or maps to an account that no longer exists
- an account value maps to a closed account and has rows dated after the close (see
  [Closing an account](#closing-an-account))
- the source's map has an `account_new` entry for a value in the file
- the source has no account column and no `account_id`, or would create its single account
- the source's `header_fingerprint` differs from the file's
- the source has no completed batch yet, so every CSV source proves its mapping on one hand import

The interactive flow's fallback to an exact name match is not used here, since nobody is present to
approve it. A blank account cell is not an unmapped account; the import refuses that row and records it.

**A marketplace source** (`source_kind = 'marketplace:amazon'`) watches a folder the same way, and
parks on the same principle with its own list: the file is not an Amazon export, the source names no
Amazon account or one that no longer exists, or any paying card in the file has no funding account
mapped. It does not wait for a hand import: it has no mapping to prove, and the rest is checked on every
file. The last is the counterpart of an unmapped account value —
resolving it wrong moves a charge into the wrong account quietly.

**The PayPal source's statement PDFs** park when the PDF is not a PayPal statement or cannot be read as
one, when no statement for its PayPal account has been imported by hand (that import is what chooses the
account), or when the interactive import would refuse it — the tied account trashed or no longer a PayPal
account. A statement with no activity is done with rather than parked. Its durable record is the
statement's own content hash, which is over what was read rather than the file's bytes, so the purge
re-reads a statement to re-check it.

**`import_watch_file` is a cache**: `(size, mtime)` per file plus the reason a file is waiting, as a
sentence (`reason`) and a code (`reason_code`, the `REASON_*` values in `watch.py`). Tasks groups a
source's waiting files by the code, since one fix usually answers all of them. It is
left out of backups because it describes a filesystem the restoring machine does not have. The durable
record of a file having been taken is `import_batch.file_content_hash` — or, for a marketplace card,
the hashes in its `config_snapshot`.

- A **parked** file is retried on every scan, since its fix happens in the ledger.
- A file whose **import raised** is not retried until it changes or someone opens it by hand, because
  the cause is unknown.
- A file that **could not be opened** is retried on every scan, because fixing its permissions leaves
  its size and mtime unchanged.

**Purging deletes only a file the app can still prove it imported**: a row names it, and its stored
content hash is re-checked against the disk immediately before the delete. The cost of that capability
is in `security-model.md` → *Reading and deleting outside the data directory*.

## Transaction links and Amazon order import

### The link primitive

`txn_link` groups transactions under a `kind`. Each `txn_link_member` row carries a `role`. A link has
an optional `external_ref` (the outside entity it stands for) and a `metadata_json` blob for
kind-specific data.

- **A link is pure association.** Creating or deleting one never changes the linked transactions. The
  feature that owns a kind makes any change and records the prior state in `metadata_json` so it can
  reverse it.
- **A member row cascades with either endpoint; a link row has no foreign key to `txn`.** The owning
  feature and the wipe path delete stale links explicitly.
- Both tables ride the data backup. Writes to `txn_link` bump `recon_epoch`, which invalidates the
  cached reconciliation attention counts.
- `get_link` returns `metadata` already parsed into a dict.

| kind | roles | what the owner changes |
| --- | --- | --- |
| `amazon_order` | `order`, `charge` | the charge moves to the excluded *Amazon Funding* leaf |
| `wallet_funding` | `leg`, `purchase` (or `refund`) | the leg moves to the excluded *Money movement* leaf |
| `wallet_pair` | `wallet`, `counterpart` | one or both rows are excluded (see [Wallet funding pairs](#wallet-funding-pairs)) |
| `wallet_pair_declined`, `wallet_pair_reviewed` | — | nothing; they record a decision |
| `refund` | `payment`, `refund` | the refund takes the payment's category (see [Refunds](#refunds)) |
| `purchase` | `payment` | nothing (see [Multi-payment purchases](#multi-payment-purchases)) |
| `reimbursement` | derived | nothing (see [Reimbursable expenses](#reimbursable-expenses)) |

### Amazon orders

Each order in an orders export becomes **one spending transaction** on a chosen Amazon account: amount
is net cash (`total − refund`), the memo is the order's item list, and the user's rules categorize it.
The matching card charge is moved to the excluded *Amazon Funding* leaf under `Transfers` and joined to
the order by an `amazon_order` link, whose `external_ref` is the order id.

- **The money counts once.** The order counts; its linked charge is excluded. Only a charge linked to
  an imported order is excluded, so Amazon spending with no imported order still counts.
- **An order may link several charges** (split shipments). Each charge's prior categorization is stashed
  in `metadata_json.charge_priors`, keyed by charge id; a singular `charge_prior` is still read.
- **The items file is enrichment, not rows.** Its per-item detail is folded into the order
  transaction's `import_evidence`, once. Amazon's own categories are not used.
- **Items with no imported order are parked** in `amazon_pending_item` (keyed by `order_id`, upserted,
  with `parked_batch_id` naming the import that parked them) and attached when the orders file arrives
  (`_take_parked_items`). A parked row is cleared when its parking import is undone. Attaching marks the
  row with the orders import that took it (`consumed_batch_id`) rather than deleting it, so undoing that
  import returns the items to waiting and importing the orders again re-attaches them. An items-only card
  whose items were all taken by one orders card is folded into it (`_merge_items_card_into_orders`), so
  importing the two files together or apart, in either order, ends in the same card; its parked rows go
  with it, since undoing that card undoes both files. One whose items went to two orders cards stays
  separate, so either can be undone back into it. A partly matched card's "no matching
  order" count is derived from the ledger (`unmatched_parked_order_count`).
- **An order funded only by points or gift-card balance** is recorded in the excluded category, since
  the export gives no cash figure. An order whose card is not tracked counts as the sole record.
- **A blank `payments` field is not points.** The exporter leaves it blank when it could not read the
  payment, so an order with a positive `total` is cash for that total (already net of gift-card balance)
  with no card to search by. Its charge must look like Amazon, as for any order with no instrument:
  `AMZN` or `AMAZON` in the payee, or a name Amazon bills its own services under (`Prime Video`,
  `Kindle`, `Audible`), since those charges never say Amazon. The names are one ordered list of families
  (`AMAZON_PAYEE_FAMILIES`), which also labels each charge on the reconciliation report
  (`payee_family`), a service before the generic Amazon match.
- **Ingestion is keyed on the order id.** A re-imported order that has a link is `already_applied`; an
  items file for an order that already carries item detail is `already_enriched`.
- **Orders and charges converge in either order.** Every CSV import and sync runs
  `link_orders_to_new_charges` over the rows it brought (owed with them, `services/ingest_followups.py`), pairing every unmatched order that expects one of
  their amounts by the balance rule below. It runs before PayPal pairing.
- **Same-amount orders balanced by as many charges pair up** (`_pair_balanced_orders`: after each import
  and Discard over the batch's orders, after each ingest over the ledger's). They are distinct purchases the matcher could not tell apart, and which charge pairs with which
  order does not change the totals. Balance is judged per group of orders that compete for the same charges,
  not per amount across the card, so a surplus months away does not block a clean pair; a surplus inside
  the group is a duplicate and is left for the report. A lone order with one charge is a group of one.
  Groups are judged in the matcher's ±3-day window, then what is left in the 14 days after each order:
  Amazon charges on shipment, so an order held to ship with others is billed days or weeks after it was
  placed, never before. Where both pairings are possible, an order whose name names a charge's payee family
  (`Kindle+;` and a Kindle charge) takes that charge. A pending charge competes but is not linked until it
  posts, so a group holding one waits.
- **The order carries its charges' text** (`services/amazon_order_charges.py`). Each linked charge's names
  and descriptive evidence are copied onto the order as a `Card charge` extra field with the `linked`
  role and the charge's id, so a `match_source_text` rule written for the charge (`Kindle Svcs`, `Prime
  Video`) categorizes the order, which is the row that counts. `refresh_order_from_charges` rebuilds the
  fields from the charges linked now, with the amount, after every change to a link's charges, and re-runs
  the rules over the order when its text changed. An import's own links leave that to the import's
  categorization option; a delete does not re-run them. Migration 90 copied the text onto orders linked
  before it existed.
- **Unlinking is remembered.** `unlink_order_charges` records `declined_charge_ids` on the link, and no
  automatic pass offers those charges to that order again; linking one by hand clears it.
- **Undo restores the charge first.** The charge lives outside the batch, so batch undo and re-import
  replace restore each linked charge's prior and delete the link before deleting the batch's rows. The
  link belongs to the order's import: undoing a card that brought only a linked charge (a sync card)
  detaches that charge and keeps the link.
- **A charge can be added to a matched order** (`add_order_charge`): the part paid with card rewards,
  which the export leaves out of the total and the card records as a charge of its own, paid back by an
  equal credit. It joins as an ordinary `charge`, listed in `metadata_json.added_charge_ids`, and the order's
  amount becomes `order_base_amount` (its amount before the first addition) plus the added charges still
  linked. The credit stays income, so totals do not change; the purchase reads at what it cost.
  `refresh_order_amount` re-derives the stored amount after every change to the link's charges: adding,
  removing, unlinking, undo, and a hard delete. A split order is refused a hand change; a forced one
  clears the split, since its parts must sum to the amount. The reconciliation offers it per
  unaccounted charge (`order_candidates`), and suggests an order when an equal credit on the card shows the
  charge was paid with rewards and exactly one candidate order was placed that day.
- The batch has `source_kind = 'marketplace:amazon'`. `config_snapshot` holds the `import_summary`,
  `amazon_file_hashes`, `amazon_format_notes` (per file, what it was imported without because its AZAD
  release lacked an optional column; carried along when an items card folds into its orders card) and
  `amazon_account_id` — the Amazon account the card imported into, which the
  import history groups a vendor's cards by. It is recorded rather than derived from the card's rows,
  since an items-only card has none; cards predating it were backfilled from their rows (migration v80),
  and one with no rows to read stays unattributed. An upload whose hash matches a **completed** batch's
  file is skipped; an undone batch's files, and files with discarded rows, are not remembered.
- **A card imported from a watched folder names its saved Amazon source** (`profile_id`), which holds the
  account, the categorize toggle, a filename pattern and the folder. A hand import names none: the form
  asks for the account and toggle itself. The source is a `csv_import_profile` row marked
  `marketplace:amazon`; deleting it leaves its cards, which are the provenance of rows still in the
  ledger.

**The funding-source map** (`amazon_funding_map`) says which account an order's paying instrument
charges, because imported ledgers rarely carry card masks.

| row | meaning |
| --- | --- |
| `funding_account_id` set | **mapped**: the charge search is limited to that account |
| `funding_account_id` NULL | **untracked**: not an account the user holds; the order is the sole record |
| no row | **unmapped**: the last-4 disambiguates only among accounts that carry a mask |

`amazon_account_id` NULL is the global default; a value is an override for that Amazon account.
Resolution is override, then global, then last-4, then no match. A `$0` charge never matches, and the
search excludes the target Amazon account.

**The search keeps to the order's owner's cards unless the order names the card.** A charge on an
account whose owner is not compatible with the Amazon account's (`owners_compatible`: the same owner,
either shared, or either unowned) is someone else's purchase. A card the order names, mapped or carrying
a mask equal to the last-4, is searched whoever owns it: an in-store Whole Foods purchase lands on the
Amazon account whose Prime number was given, paid with whoever's card was used, and the order says which. The map rides the data backup; a mapping whose account does
not survive a restore is dropped, not turned into "untracked".

**Reconciliation** (`amazon_reconciliation(batch_id)`) reports per batch:

- **matched**: an order and the charges it excluded
- **duplicate**: an order with two or more same-amount candidate charges **on one effective account**,
  inside the matcher's own window. `mergeable` is set only when no other unmatched order shares the
  amount; otherwise the copies may be distinct purchases (`merge_duplicate_charges` checks the same
  condition). Copies spread across different accounts are never grouped here — they are distinct rows
- **duplicate_review**: the same shape, but the copies appear only in the wider review window, so their
  dates do not corroborate the way an in-window duplicate's do. Kept apart so each copy is looked at
  before a merge or discard
- **matched_review**: an unmatched order whose total is covered by a unique combination of unaccounted
  charges. Accepting links the set; dismissing stores `split_suggestion_dismissed` on the link
- **amazon_unmatched**: an order with no candidate charge. `no_charge_reviewed` on the link acknowledges
  it, and linking a charge clears the flag
- **payment_unmatched**: Amazon-looking charges in the batch's date range that no order links, on the
  cards the batch's orders point at (a matched charge's account, a mapped instrument's) and the mapped
  funding cards its Amazon account's owner may hold: the same owner, or either side shared or unowned.
  The funding map serves every Amazon account, so without the owner scope one person's unmatched charges
  are reported on another's import. `amazon_charge_reviewed` acknowledges one, and linking clears it
- **unaccounted_duplicate**: reverse-scan charges that look like copies of *each other* — same account
  and amount, dates close — with no order accounting for either. Carved out of `payment_unmatched`,
  because this is the double import the general dedupe cannot catch

`reconciliation_attention_count` is the four duplicate and review buckets whole, plus each
unacknowledged row of `amazon_unmatched` and `payment_unmatched`. It is cached as
`import_batch.recon_attention_count` against `recon_epoch`.

### Wallet funding legs

A wallet export (PayPal, Venmo) records one balance-funded purchase as two rows: the payment out and an
equal, opposite, nameless deposit into the balance. `suppress_batch_funding_legs`
(`services/money_movement.py`) pairs them within the batch and moves only the **leg** to the excluded
*Money movement* leaf, linking it to the purchase (`wallet_funding`) with the leg's prior stashed.

- **The structural signal is a nameless credit whose unique same-day equal-and-opposite twin is a named
  debit.** A named credit with no offsetting purchase is left alone, and so is a group with two
  same-amount rows on a side.
- **A captured `Type` corroborates and is not required.** An unrecognized `Type` on a suppressed leg is
  reported as `money_movement_unrecognized_types`.
- **A payment the batch rejected as one existing transaction is still a purchase**, standing for that
  transaction (`restated_transaction`), and the leg is linked to it. A sync that brought the payment first
  leaves the file's leg with no row of its own batch to pair with otherwise. A transaction another leg
  already funds is not offered.
- **A stated reference outranks the structure** (`_referenced_pairs`). A PayPal statement's deposit
  names the payment it paid for through `Ref ID`, so those pairs are taken as stated. Only a deposit
  `Type` can be a payment's leg this way; a refund refers to its payment the same way and is real money
  back.
- **A withdrawal equal and opposite to a refund it names is the refund's leg**, linked with the refund
  in the `refund` role. The refund itself stays paired with its payment.
- `reverse_batch_money_movement_links` runs in batch undo and re-import replace.

### PayPal source recognition

- A PayPal activity CSV is recognized by its header (`sniff_paypal_activity`). A recognized import
  attaches to the single system PayPal data source (`csv_import_profile.source_kind = 'source:paypal'`,
  `account_id` NULL), which cannot be deleted. A hand-made PayPal source is adopted on its next PayPal
  import. The batch is stamped `source:paypal`.
- **A monthly statement (PDF)** imports through the same source: `services/paypal_statement.py` reads it
  into rows under the CSV's column names. Only the document's first statement is read; the second
  repeats the rows that touched the balance.
- **A statement belongs to one PayPal account.** Its header names the PayPal account id; the first
  import ties that id to the chosen account group, and later statements are held to it. The tie is read
  from completed batches' `config_snapshot.statement`, so undoing those imports undoes it.
- **A hold is not imported.** A row whose `Type` is *General Authorization*, *Account Hold for Open
  Authorization* or *Reversal of General Account Hold* (`is_balance_hold_type`) changes no balance, and an
  authorization is reported again under its own id as its status changes while the payment it held for
  is a row under another. It is counted as skipped, like an absorbed conversion row.
- **`Type`, `Item Title` and `Transaction ID` are always captured** (`_forced_evidence_headers`),
  whatever the user's capture choices, because money-movement handling and refund pairing read them.
  `Transaction ID` is declared categorical (`_PAYPAL_FORCED_CATEGORICAL`): a unique value would measure
  as descriptive and feed duplicate matching. A statement declares its `Ref ID`, `Transaction ID`,
  `Type` and funding bank categorical too.
- **A payment PayPal converted the ledger's currency to pay is restated at the converted amount**
  (`services/paypal_conversions.py`). It keeps its name and Transaction ID, and the conversion is captured
  as a categorical `Currency conversion` field ("20.00 GBP = 25.40 USD"). From then on it is an ordinary
  payment: its deposit is its leg and the card charge pairs away. The activity CSV records the conversion
  as two rows at the payment's timestamp, which are absorbed (counted as skipped, not imported); a
  statement prints it on the payment.
- **Only an unambiguous conversion restates.** The foreign side equals the payment's total, the other
  side is in the ledger's currency, and neither carries a fee; in the CSV, the payment is the only one in
  its currency at that timestamp, with one conversion each way. Any other row in another currency is
  refused as before (in a CSV, once its currency column is mapped), and in a statement so is a
  same-currency deposit or withdrawal whose `Ref ID` names one.
- **A refund in another currency converts at its own day's rate**, so it can come back as more or less
  than was paid. It pairs either way ([Refunds](#refunds)), and the difference stays in the payment's
  category.
- **Money-movement `Type`s become rules the user approves.** Each approved type is a
  `match_source_text` rule to the *Money movement* leaf, scoped `account_type = 'paypal'` and
  `is_managed`. `is_money_movement_type` matches by fragment (deposit, withdrawal, currency conversion,
  hold) and only pre-checks the review. The review covers the source's types across all its imports
  (`money_movement_type_proposals_for_profile`), and applying runs `recategorize_all`.

### Wallet funding pairs

A wallet account (type `paypal` or `p2p`, see [Type](#type)) holds the real transaction. What the wallet
took from a card or bank, or sent back, also appears on that other account, and counted in both places
the purchase counts twice, and money received in the wallet and cashed out is received twice. After
every import and sync, `services/wallet_pairs.py` pairs each wallet row with the row on the other side
of the movement and links them (`wallet_pair`).

- **A transfer pair** (money into or out of the wallet) is movement on both sides, so both rows move to
  the *Money movement* leaf.
- **A payment pair** (a wallet payment a card or bank paid directly) counts once. The wallet row records
  what was bought, so the card row is excluded, unless the wallet row is already money movement, in which
  case nothing changes.
- **Money movement is what [Money movement and transfer pairs](#money-movement-and-transfer-pairs)
  defines**: excluded from totals, other than under Reimbursable. A cash-out left in a Reimbursable leaf
  counts the repayment a second time, so it is moved like a counted row.
- **A row the pairing may not move stays where it is**: one already money movement; a split row, whose
  `category_id` is the stashed prior its parts replaced rather than a category it is filed under; and a
  row a reimbursement claims, since the claim counts on its category (`receivable_change_refusal`
  guards every other write the same way). A claimed bank or card row is not offered at all.
- The card row is excluded only because its wallet row is in the ledger. A blanket rule would drop
  spending for anyone not tracking the wallet.
- Changed rows get `category_source = 'enrichment'` and their priors are stashed on the link (`priors`).
- A wallet row with no captured `Type` (a synced account) could be either kind; the candidate's sign
  settles it. A money-in row with no `Type` and no funding leg has no target, because a payment received
  looks the same, so a top-up from a bank into a synced wallet is not paired; its bank row is listed as
  having no wallet record and counts as filed.
- **A funding leg whose purchase is already paired is accounted for.** The purchase is followed to the
  copy it was merged into as a confirmed duplicate, and where that copy is paired with the card or bank
  charge, the charge is the money the leg brought in: the leg is neither offered a counterpart nor listed
  as unmatched. A sync describes a card-funded payment as the payment alone, which pairs with the charge
  directly; the file describes it as the payment and its leg.
- **Pairing clears a duplicate flag between the two rows**, and the duplicate sweeps never pair them
  afterwards ([Soft duplicates](#soft-duplicates)). The post-ingest duplicate sweep runs before this pass,
  so it can flag the wallet row against its own funding leg first.

**A candidate** is a row on an account that is not a wallet whose name, raw text or evidence names the
wallet, with the same amount to the cent, within that module's `PAIR_WINDOW_DAYS`, on an
account whose owner is compatible (same owner, the shared owner, or none). A pending bank or card row is
offered; a pending wallet row waits until it posts, since a payment pair would exclude the card row while
the pending wallet row counts in no total. Split rows and rows an Amazon order, wallet leg or
reimbursement already claims are not offered.
Two copies of one wallet row (a duplicate inside a merged wallet group) both want the same bank row, so
neither pairs by itself; dedupe is the fix.

**Only an unambiguous pairing applies itself**: a row with exactly one candidate no other row wants, or
a cluster of interchangeable rows where every assignment has the same effect. A row with a single
candidate claims it, which can leave another row with one uncontested candidate, so the rounds repeat
until one claims nothing. Two rows cornered on one candidate are a shortage, and both go to the user.

- **Decisions are links.** Unpairing writes `wallet_pair_declined`, so the pass does not repeat the
  pair; acknowledging a row with nothing to pair writes `wallet_pair_reviewed`. As link kinds they
  ride backups, cascade with their rows, and invalidate the attention cache.
- **The pass runs after ingestion, after each pair, unpair or decline** (`pair_after_decision`), **and after
  an account's type, owner or match text changes** (`architecture.md` → *Data flow*: the account edit, the
  money-movement approvals that retype accounts, and an owner's deletion). It never runs from a report
  read. A decision can make another row unambiguous, and which rows may pair is read from the accounts.
- **Reversal restores only what is still the pairing's.** Unpairing, or undoing either row's import
  (`reverse_batch_wallet_pairs`), puts a category back only while the row still holds the category
  and source the pairing set.
- **A pair whose wallet row was hard-deleted is healed at the start of the next pass**: the surviving
  row is restored and the link dropped.
- **A pair holds only on the rows and amounts it was made on.** The link records both rows' amounts
  (`amounts`). The next pass releases a pair either of whose rows is in the trash (a cancelled pending
  charge, a duplicate set aside), or whose amounts differ from those recorded (a charge that settled or
  was revised at another amount), restoring what it changed and recording no decision, so the rows are
  offered again. The recorded amounts are the test, not equality, since a pair the user made may join two
  amounts on purpose. A pair with no amounts recorded (made before they were, or restored from such a
  backup) has its current amounts recorded.
- **A pair holds only while its accounts still allow it**: the wallet row on a wallet account, the
  counterpart on one that is not, and their owners compatible as a candidate's must be. Once an edit breaks
  that, the next pass releases it as an unpairing would, restoring what the pairing changed. Declines and
  reviews are kept, inert until the account is set back. A change of match text releases nothing: it
  decides what is offered, not whether a pair already made stands.
- **Each wallet account has its own review**, since a wallet is one account and may be someone else's:
  Tasks shows one entry per wallet account (`wallet_attention_counts`), and its link opens that account's
  review (`wallet_id`). Only what is shown is narrowed; the analysis always covers every wallet, because
  rows of two wallets can want one bank or card row. Owners keep most rows to one wallet, so a row is
  listed under two only when it is on a shared or ownerless account both could draw on.
- **The review is named for the wallets it covers** (`wallet_names`): one, unless an import or sync
  brought in several.
- **Attention** counts each row with a choice of candidates, each contested bank or card row once, and
  each unreviewed row of the other kinds. It is cached in `db_meta` against `recon_epoch`
  (`services/reconciliation_attention.py`). `card_counts` gives per batch the rows its review lists.

### Refunds

Money back on a purchase offsets what was spent, and does so in the totals only when the refund sits in
the purchase's category. Where a source states which payment a refund returns,
`services/refund_links.py` pairs the two after each import (`refund`, roles `payment` / `refund`).

- **Only a stated reference pairs.** A PayPal statement's `Ref ID` is the payment's `Transaction ID`; a
  CSV refund says the same through the optional `Reference Txn ID` column. The refund must be on the
  same account group, in the other direction, for no more than was paid, unless either row carries a
  `Currency conversion` field: each side then converted at its own rate, and the excess stays in the
  category as a small credit. A refund with no reference is an ordinary transaction. A reversal of a
  payment received pairs the same way.
- **The reference is the qualifying signal; a captured `Type` is only a veto.** Naming the transaction
  returned is the source saying what the row is, and most file sources carry no `Type` column to
  corroborate it with — so a word the PayPal vocabulary does not know ("Return" on a card export), or
  no `Type` at all, still pairs. A `Type` is read only to rule a row out, and only where it names a
  different mechanism: a deposit, withdrawal, currency conversion or hold references its counterpart in
  the same field and belongs to [wallet funding legs](#wallet-funding-legs), not here
  (`states_money_movement`).
- **The payment is looked up by the id under either name it is stored under.** A mapped
  `transaction_id` column lands in [`source_transaction_id`](#source_transaction_id); a source that
  force-captures the header (PayPal) also leaves `Transaction ID` among the evidence fields. A stated
  reference names the id without saying which, so both are indexed and the evidence value wins a
  collision.
- The pair may cross imports and arrive in either order.
- **The refund follows the payment's category.** It takes the category with `category_source = 'refund'`
  and `trg_refund_follows_payment` moves it whenever the payment's `category_id` changes. It is a
  trigger because a category is written from many places. While the payment is split the trigger does
  nothing, since a split payment's `category_id` is the stashed prior.
- **A refund categorized by hand is linked and not moved.** What the pairing changed is stashed as
  `refund_prior` and restored on undo only while the refund is still following.
- The list feed carries `refund_link` per row (`refund_map_for`). A category write answers with
  `followed_ids`, the refunds that moved with it (`ui-patterns.md` → *Transaction lists*).

A refund is not a [reimbursable expense](#reimbursable-expenses): nothing is owed back.

## Backups

A backup is always everything, in two parts, and the restore chooses which to put back. The **data** part
is the financial data and holds no secret. The **accounts** part is the identities, the perimeter, the
backup keys, and the data-source credentials as ciphertext with the vault slots that open them
(`services/accounts_backup.py`). The data part is the same layout the financial-data backup always had,
with the accounts members beside its sections.

A file's `kind` says what it holds: `full` for a backup written now, `data` for one from before the
accounts part, and `credentials` for the standalone credentials backup that preceded it. It is declared in
`meta.json` and, for an encrypted archive, in `manifest.json` outside the ciphertext, with
`credentials_included` and `exported_at`, so the restore can offer its choices and say how old the file is
before a private key is produced. A file
without the field is identified by the sections it carries. A standalone credentials file restores
through its own endpoint, which refuses every other kind by name, as the archive restore refuses it.

Secrets stay in the data database as ciphertext and keys stay in the control database. That separation
is why a leaked database does not leak tokens, and why the credentials and the vault have to travel as
one part: either half alone restores and never syncs.

### The data backup

It covers the whole data database, so a restore reproduces the working app and not only the ledger:
every table, the user's decisions and preferences included, plus each document file. The exceptions
are listed with their reasons in `backend/tests/test_backup_restore.py`: `EXCLUDED_TABLES` (among them
`connection_sync_log`, `import_watch_file`, the `document_fts` index, the wallet-mention tables, `db_meta`, and the credential
tables that ride the other backup) and `EXCLUDED_COLUMNS`.
`test_backup_carries_every_column_of_every_table` compares each section's columns with the live table,
because an omitted column restores at its default, which for `txn.trashed_at` would bring every trashed
row back.

- **Layout.** `meta.json` (the header and a sha256 per member) and one NDJSON member per section,
  `sections/<name>.ndjson`, a row per line. Document files are `documents/<id>` members, stored
  uncompressed. The line-per-row layout is what lets both directions stream; neither may hold the
  archive in memory.
- **The export builds in a staging file beside the database**, not the system temp directory, which is
  RAM-backed on many Linux installs. The file is unnamed, so an interrupted export leaves nothing.
- **Integrity.** Restore recomputes every member digest before anything destructive. Older single-JSON
  payloads and the standalone credentials backup carry `content_sha256` over the canonical payload. Both are
  optional and detect accidental corruption only; authenticity is the encrypted backup's AES-GCM tag.
- **An encrypted restore decrypts `payload.bin` to a staging file and checks the tag before opening
  it.** The envelope's `manifest.json` carries `format: "luma-encrypted-backup"`.
- **Restore is destructive and is one transaction**, so a failed restore leaves the target untouched.
  It runs with `PRAGMA defer_foreign_keys = ON`, inserting rows as they stream and repairing references
  in SQL before commit. `restored_counts` is counted from the tables afterwards.
- **Referential repair has three outcomes.** An optional reference is nulled. A row meaningless without
  its reference (a rule with no category) is dropped. A reference where NULL is a different, legitimate
  state is dropped too: an Amazon funding mapping with no account means "untracked", which a lost
  account should not become.

### Two version axes

- **`version`** is the payload format, set by `BACKUP_PAYLOAD_VERSION`. Restore accepts the versions in
  `RESTORABLE_PAYLOAD_VERSIONS` (`routers/import_export/backup.py`) and rejects any other.
- **`schema_version`** is the migration level (`db_meta.version`) the data conformed to.

Restore inserts only the payload columns the live table still has (`_insert_section` intersects with
`PRAGMA table_info`). A column the schema has since added takes its default; one since dropped is
skipped. Likewise a section: restore reads only the sections `BACKUP_SECTIONS` lists, so an older
backup's retired section is ignored (`merchant_renames`, whose table v84 dropped).

- **A renamed column is translated explicitly**, since drop-and-default would lose its value. A
  version-7 account's `plaid_account_id` / `plaid_item_id` become `external_account_id` and a resolved
  `connection_id` plus `provider` (`_reconcile_restored_account_links`), and a pre-9 transaction's
  `plaid_transaction_id` becomes `external_transaction_id` (`_legacy_transaction_transform`). Without
  the second, the next sync would re-add every restored row.
- **After the insert, restore replays the data-init half of every migration newer than the backup**
  (`run_post_restore_data_init`), so derived columns the backup predates are recomputed. See
  [Schema evolution](#schema-evolution).
- **A backup with a newer `schema_version` than this build is refused** (`newer_schema`), because its
  newer columns would be dropped.

### The compatibility guard

The payload is stamped with the source database's `instance_id` and `access_mode`. Three conditions are
checked independently, and any of them answers `409 restore_incompatible` naming the reasons that
fired, with `force` the only way past:

- `different_system` — the target holds data and the backup is another instance's. **This is the one an
  empty target suppresses**: there is nothing to overwrite, so a fresh install takes any backup
- `mode_mismatch` — the backup was made in the other access mode (`auth` vs `local`)
- `newer_schema` — the backup's `schema_version` is past this build's, which is the one direction that
  loses data, since restore drops columns this schema does not know

So "the target is empty" is not on its own a pass: a first install restoring an `auth`-mode backup's
financial data into a `local`-mode instance is refused, and so is any downgrade. A restore that applies
the accounts part skips `mode_mismatch`, since the file's sign-in setting comes with it. A restore of the
accounts part alone is checked by none of the three: each is a question about the ledger, and the
confirmation before it names what it replaces.

**Every restore of the financial data gives the system a new `instance_id`** (`new_db_instance_id`). A
restore moves the system back in time or brings it from elsewhere, so whatever backups preceded it, here
or on the system the file came from, are no longer this system's own: restoring one of them, the same
file included, asks the `different_system` question. Whether the backup was this system's own is decided
before the wipe, for the backup history and the watched folders. The id also namespaces browser-local UI
caches, which a restore therefore starts afresh.

**A restore leaves the workspace id alone.** It lives in `db_meta` beside `instance_id` and is not
exported. It records which control database the ledger belongs to (`architecture.md` → *The two
databases, and what separates them*), and restoring data does not change that.

### The backup history

`backup_history` (`services/backup_history.py`) holds a row per backup made, written when the file is
complete on the server: when, by whom (a name, since the row can outlive the people of the system it came
from), the filename (the one chosen in the browser's save picker where it has one, else the suggested one), the keys an encrypted file was sealed to, whether the credentials were
included, and the archive's size divided into ledger, accounts part and documents. The documents share is
the signal that documents are becoming the bulk of a backup
([`backlog/document-incremental-backups.md`](backlog/document-incremental-backups.md)).

- **It rides the data backup, and the restore decides whose history survives.** Restoring this system's
  own backup keeps the live history, which already holds every row the file's copy does and every backup
  made since; the table is outside the wipe for that reason. Any other restore takes the file's history and
  adds a row for the file itself (`restored_at` set), since a backup never holds its own row; its sizes are
  read from the archive and its maker from `meta.json`'s `made_by`.
- **Retention is a count**, a ledger setting in the shared preference scope: the newest rows outside the
  trash are kept however old, since backups are made by hand and an age would keep a handful of rows for
  one system and hundreds for another. A trashed row takes no place in the count and goes once it is older
  than the oldest row kept.
- **`database_check` is how the check of both databases came out as the backup was made**: `passed`,
  `failed`, or NULL where it was not run (a row older than the check, and the row a restore adds for its
  file). A failed check never stops a backup, since a copy of a failing database is worth more than none,
  so this is what keeps such a file from later being trusted as a good one (`operations.md` → *Checking
  the databases*).
- **A row can be wrong, so it can be corrected or trashed.** It is written before the file is saved. With a
  save picker (Chromium, in a secure context) the file is chosen first and the page writes it, so a cancel
  makes no backup and a failed write trashes the row (`X-Backup-Id` names it); otherwise the backup is a
  download and nothing reports whether the save happened or what name it used. `filename` is editable, and
  `deleted_at` is the history's trash (Settings → Trash, for an administrator). Trashing a row withdraws the
  `credentials_export` row made with the same file (*The accounts part* below), which shares its id
  as `backup_id`, and restoring it puts that row back.

### A connection is split across the two parts

The credential (`credential` / `credential_enc`) rides the accounts part. The data part's
`connections` section carries the rest: that the connection exists, its sync-health fields,
`transactions_cursor` with `initial_sync_complete` and `deferred_removals`, and the request budget. The resume point belongs with
the data because it is a claim about data held, written with the rows it describes.

**A restore of both the data and the credentials replaces the connections** (`_restore_connections`
with `replace`). Both halves of every row are then the backup's, so the table is emptied and the backup's
connections go in for the credentials to be written onto. A connection the backup does not name is removed
as a disconnect without revoking removes it (`remove_connection`, logged with reason `restored`), and
the restore result names it (`removed_connections`). The sync log goes with the connections: this
system's is emptied and the backup's put back, keeping only the disconnect rows the restore itself wrote.
A restore that reconciles leaves this system's log as it was, since its connections are still its own.

**Otherwise `connection` is not wiped**, because the half the restore leaves alone sits on the same
row. A data restore without the credentials reconciles:

- **A connection in both** (same id, or the same provider handle under another id) takes the backup's
  state and keeps its credential.
- **One only in the backup** is created without a credential, so its accounts, mappings and cards have
  a parent. A later restore of the accounts part fills it in.
- **Any row the restore leaves without a credential is flagged `reauth_required`**, as a vault reset
  flags it, because the backup's flag described a connection that still had one.
- **One only on the install** keeps its credential and returns to its never-synced state
  (`forget_synced_state`): its synced rows and `connection_account` rows went with the old ledger, so its
  resume point, last-sync record and `last_synced_at` would describe rows that are gone. *Refresh accounts* rebuilds the
  account list; Tasks reports the state (`connections_without_accounts`).

The backup's resume point is reset, not restored, when the backup is older than
`RESTORED_CURSOR_MAX_AGE_DAYS` or undated, or when the live row's handle has changed.
`sync_started_at` and `sync_progress` stay with the target, since they describe a running process, and a
data restore is refused while a sync is running. **The request budget kept is whichever copy was written
last** (`provider_request_budget_at`), because the spending belongs to the credential and the current
copy is on whichever system used it most recently. Two systems syncing one credential in the same few hours
would together have spent more than either copy says; that costs at most a refused request, which a
metered adapter recovers from (`building-a-connector.md` → *Request budgets and pausing*).

**Restoring credentials writes them onto the rows; it does not replace rows**
(`accounts_backup.write_credentials`). It matches by id, then by provider handle, writes the credential
and handle, and inserts only a connection the install never had. A connection the file does not hold keeps
its row, loses its credential and is flagged `reauth_required`. `connection_account` cascades from
`connection`, so replacing rows would erase the mappings. The two parts can be restored in either order.

**A connection may hold no credential.** A vault reset clears credentials and keeps the rows, because
the mappings, coverage and cards hang off `connection_id`. `crypto_service.connection_has_credential`
asks without decrypting, and `decrypt_connection_credential` raises `MissingCredential`. A disconnect
then removes the row locally and reports `revoked: false`; re-authorize and refresh-accounts refuse. A
sync of everything or of one provider leaves it out, since it is already flagged and could only fail
again; a sync naming it records that refusal and flags `reauth_required`.

### The accounts part

Members `accounts/<rows>.ndjson` for `users`, `recovery_codes`, `passkeys`, `settings` and `backup_keys`,
and `accounts/credentials.json` (absent when the credentials were left out), all digested in `meta.json`,
which also records `accounts_version`.

- **Identities are the control database's people and how they sign in**: `user_account`,
  `user_recovery_code` and `app_passkey`, every column but `tenant_id`, plus the perimeter's two settings,
  `auth_enabled` and `password_policy` (`control_database.IDENTITY_TABLES`, `PERIMETER_SETTING_KEYS`).
  Everything else in that database describes the machine and stays; `test_accounts_backup.py` lists each
  table left out with its reason.
- **The backup keys** are the data database's `backup_recipient` rows.
- **The credentials are copied as stored**: `connection.credential_enc` and `provider_config.secret_enc`,
  with every vault member's slots (`crypto_service.export_vault_slots`) in a `vault_slots` list, each
  under its own `user_id`. Which go in is `accounts_backup._carried_slots`: every recovery code and
  passkey, and every passphrase in an encrypted backup. An unencrypted backup leaves out a passphrase not
  judged under the current rule or failing it (`crypto_service.passphrase_export_shortfall`). A recovery slot
  carries `issued_at`; a passkey slot its `credential_id`, `prf_salt`, `label`, and `rp_id`, the host name
  it was registered under (files written before carry `site`, a salted digest of it, which matches a name
  but cannot be read back). Each carries its strength verdict and the basis it was taken under, so it comes
  back judged.
- **Export needs no unlocked vault**, since it copies wrapped material, and the person taking it needs no
  vault access. When there is ciphertext but no slot to carry, the credentials are **left out** and the
  rest of the backup written: `vault_access_required` when nobody can open the vault,
  `no_strong_unlock` when an unencrypted backup has left out every way in. `GET /backup/status` says
  which before the file is made, for both kinds of backup, and lists the passphrases an unencrypted
  backup leaves out. `meta.json` records `credentials_included`. The reasoning is in `security-model.md` → *Secrets in backup and export*.
- **Restore replaces.** The credentials are written back verbatim, then `replace_identities` makes the
  control database's people, slots and perimeter exactly the file's in one transaction and ends every
  sign-in session. A part without the credentials — left out of the file, withheld for a retired key, or
  declined at restore (`include_credentials`) — leaves the vault and the credentials here as they are,
  less the slots of the people it removes; if that leaves nobody able to open the vault, the credentials
  are cleared as a vault reset clears them (`crypto_service.clear_stored_secrets`). A person in both keeps their row, so the id this machine's records hang off survives;
  a person the file does not name is deleted. The slots are adopted under their own `user_id` and `id`,
  which their AAD binds them to, so the vault opens again for each member with a slot in the file, with
  the secrets in force at export. The per-person preferences in the data part are keyed by the same ids,
  so a full restore reattaches them.
- **A passkey registered under a name this install is never opened at is not adopted**, a vault slot or
  an `app_passkey` row alike, since it could never work here. The names are `served_host` plus the
  restoring page's own (`transport.passkey_host_names`). Unless `leave_passkeys_elsewhere` is given the
  restore is refused first with `passkeys_elsewhere`, naming each such passkey, its `purpose` (`vault` or
  `sign-in`) and where it works, the members it leaves with no way into the vault, and this install's
  names; the result repeats the list. A sign-in passkey strands nobody, since every account keeps its
  password. An adopted passkey keeps its name, and one whose file records none keeps `rp_id` empty until
  it next answers.
- **A file that turns sign-in on needs an administrator of it** (`check_restoring_admin`): the username
  and password of an active admin with a password, checked against the file's own hash before anything is
  touched. Refused as `admin_password_required` or `incorrect_admin_password`, with the file's admin
  names.
- **The data database is written first, then the control database.** No transaction spans them. An
  interruption between leaves credentials under the backup's key beside the old vault, and restoring the
  same file again completes it, since every step is a replacement.
- **`credentials_export`** (control database) holds one row per backup and member whose passphrase it
  carried (`user_id`): a timestamp and `wrapped_dek_fingerprint`, a digest of that passphrase slot's
  wrapping. A member whose passphrase was left out gets no row, even when their recovery code or a passkey
  went in. On a keypair slot it covers
  `wrapped_private_key`, the field a passphrase change alters; a KDF upgrade at unlock alters it too and
  moves the rows with it, since the same passphrase still opens those files. The passphrase-change
  dialog uses it to name the backups that would put the old passphrase back. It is in the control
  database so it survives a data restore, and a restore of the accounts part keeps the rows of everyone it
  keeps. Each row also records what else of that member's opens the file (their recovery code by issue
  time, their passkeys by credential id) and `seal_digest`, the key it is under. `backup_id` names the file's
  `backup_history` row, and `withdrawn_at` is set while that row is in the trash; every reader skips a
  withdrawn row. The reset dialog lists the newest
  backup per passphrase from these (`crypto_service.credentials_backups_by_passphrase`), and the backup
  task compares the newest with the vault now (`routers/tasks.py` → `_backup_due_task`).
- **`retired_vault_key`** (control database) records each seal of a key a reset or a rotation retired,
  with the reason: a reset's `lost` or `compromised`, a rotation's `replaced` (to end someone's access) or
  `routine` (`crypto_service.ROTATION_REASONS`). Removing the last member resets the vault and retires its
  key as `lost` (`crypto_service.remove_vault_member`). Credentials under a key retired as `compromised` or
  `replaced` are not restored from a standalone credentials file (`credentials_retired`). An archive's
  accounts part asks: unless `restore_retired_credentials` is given, the restore is refused with
  `credentials_retired` and the retirement's reason and date before anything changes; false withholds them
  (`credentials_withheld`, the rest of the part restoring as a file without credentials does), and true, with
  `retired_credentials_confirm` the typed `RESTORE ANYWAY` (refused as `confirmation_required` otherwise),
  restores them and deletes their seals' records, since the key is this vault's again. A key retired as
  `lost` or `routine` was not taken from anyone, so its backups stay the way back. The table
  survives an accounts restore, which is exactly what it has to outlive.
- **`served_host`** (control database) holds each host name a page of this install was opened under by a
  session past the perimeter, where a passkey could run (`transport.note_served_host`). It may name a host
  nobody uses, since the `Host` header is the client's; the most that does is keep a file's passkey for it.
  It is not in the backup and survives a restore: it describes this machine.

### The standalone credentials backup

The file the accounts part replaced: `kind: credentials`, the same `connections`, `provider_configs` and
`vault_slots` as one JSON payload (`RESTORABLE_CREDENTIALS_VERSIONS`; v3 and v4 carried a single slot as
`vault`, v1 and v2 plaintext). It is no longer written. It carries no identities, so its slots may belong
to no one here and are never adopted; it restores into whatever vault the install has.

- **It asks for a secret only when the file's ciphertext is not already valid under the live workspace
  key.** It is valid when one of the file's slots seals the key this install holds now
  (`exported_slots_hold_live_dek`, comparing the seal, which rotation changes and a passphrase change
  does not), or, with the vault unlocked, when one of its secrets opens with the live key. Rows then go
  back verbatim.
- **Otherwise it needs one of the exporter's secrets** — a passphrase, a recovery code, or a passkey's
  PRF output with its credential id (`deks_from_exported_slot`, whose AAD is the slot's own `user_id` and
  `id`) — and the local vault unlocked. Each secret is re-sealed under this workspace's key. The refusal
  that asks (`backup_secret_required`) lists the `unlock_options` the file carries, offering a passkey
  only when the request's RP id matches its `site`.

### Backup recipients

- `POST /import-export/backup/keypair` generates a keypair and stores nothing. The private key is
  returned once; the caller submits the public half to `/backup/recipients` after the user has saved
  it, so no recipient exists whose private key was never kept.
- Keys must be at least 2048 bits.
- Recipient names are unique after trimming and case-folding.
- `enabled` is eligibility. An encrypted export with no list seals to every enabled recipient;
  `?recipients=` narrows it, and an unknown or disabled id is an error, since a file sealed to fewer
  keys than asked for fails only at restore.
- The UI says "backup key"; the code, API and file format say "recipient", because `manifest.json`
  writes `recipient_id` into every encrypted backup.
- The list rides the accounts part, not the data part: it decides who can read a backup, which is the
  perimeter's concern rather than the ledger's.

### Preferences

`ui_preference(scope_id, pref_key, pref_value)` lives in the data database, so a data backup carries
it. `scope_id` is the user id in auth mode or the local preference profile id. The control database
keeps identity, secrets and the profile definitions. `/preferences` (`services/preferences.py`) is the
one facade.

**The dividing line is per-person chrome versus shared data state.** `ui_preference` holds what may
differ per person: columns, collapse and sort state, which dashboard view they prefer. State that
describes the shared data lives in `import_workflow_state`, the workspace-wide store, because every
user reads the same data and a restore into another profile would orphan a per-user copy. Examples of
shared state: the category workspace draft (`system_category_workspace_draft`) and the ledger currency.
Saved tag reports (`ui.dashboard.tagReports`) and saved filters (`ui.filterBar.savedFilters`) are per
user: they are each person's own views of the data, not part of it.

**How dates and numbers are written is per person; the currency is not.** The currency says what the
stored numbers mean, so it is shared (*One ledger currency*). The date order (`ui.format.dateOrder`) and
the number format (`ui.format.number`) say how one person writes them, so two people can read the same
ledger as `1 Feb` and `Feb 1`. The frontend applies both to its shared formatters before anything
renders (`lib/displayFormat.js`). The backend reads the same two keys to read the ledger's search box
(`services/input_format.py`): a typed `01/02/2026` or `1.234` means something different in each format.
They are read from the store and not sent with a request, so the list, the CSV export and a bulk action
over everything matching all read a search the same way. A `2026-02-01` date is read the same in every
order.

**A preference about how the app fits the screen is also per kind of screen**, because a layout that fits
a desktop does not fit a tablet: column order and widths, the display size, a pane's width or whether it
is collapsed, a splitter's position, a floating panel's place and size. Each is saved under
`<key>@<device>`, where the device is the primary pointer and
the screen size, shorter side first, plus the orientation on a touch screen (`@mouse-1080x1920`,
`@touch-810x1080-portrait`). It is the screen and not the window, so resizing a window keeps its layout.
Each save also writes the plain `<key>`, the latest layout from any device, which a screen with no layout
of its own starts from (`useDeviceLayoutPreference`). **A preference about the device's hardware** (the
top margin, for a band the screen draws over the app without reporting it) is saved under
`<key>@<device>` too, but never starts from another device's value (`useDevicePreference`): what one
screen's hardware needs is wrong on the next. A touch screen with no value for its orientation starts from
the one set for the other orientation instead. Every other preference is shared across devices,
and a page left open picks up another device's change on its next catch-up (`architecture.md` → *Data flow*).

**A restore keeps preferences only for the users who exist once it is done**: the backup's users when its
accounts part is restored, this install's users when only the data is. Preferences are keyed by user id
alone, so a row for anyone else could never be read. Each remaining user takes their settings from the
backup where it has some and keeps their own where it has none, and the ledger-wide scope always comes from
the backup (`_restore_preferences`).

**Deleting a user deletes their preferences.** Startup also deletes any left for someone who is no longer
a user (`forget_departed_users`), which catches those an older version kept and an interrupted deletion.

A restore clears everyone's remembered page (`ui.startupRoute`), so each person's next sign-in lands on
the dashboard (`preferences.forget_startup_routes`). Otherwise the person restoring would return to the
restore page, and everyone else to the page they had open when the backup was taken.

Ledger-level settings the user chooses, such as the reimbursement reminder default and the sync-log
retention, sit in a reserved shared scope of `ui_preference` and not in `db_meta`, which backups leave
out.

## Schema evolution

A fresh database is created in the current schema by `init_db` and stamped `CURRENT_VERSION`. An
existing one is advanced by `run_migrations`, which applies each registered `@migration(version)` newer
than `db_meta.version`, in order. `backend/db/migrations.py` is the record of what each migration does. A
database from before the rebrand has no upgrade path; it comes across by backup and restore.

**The two paths share no code.** A column added to `init_db` without a migration, or the reverse, leaves
new and upgraded databases with different schemas, and only users with older databases hit the bug.
`test_schema_paths_agree.py` upgrades a v17 database through `init_db` and compares every table, column,
foreign key, index and trigger against a fresh one. The differences that are known and harmless are listed
in that test, each with its reason.

**v17 is the oldest database the chain supports upgrading.** v8 to v16 upgrade too, but nothing keeps them
working. v1–v5 do not: v5 adds a column that the table already has, and v6's data step reads rule columns
that a later migration adds. The upgrade runs in one transaction, so a failure leaves the database at its
old version, unchanged.

**`init_db` runs its CREATE script before the migrations.** A table that an old database lacks is therefore
created in today's shape, and a migration that adds a column to it finds the column already there. Such
a migration checks for the column first (v22, v24).

**A migration has two halves, schema and data-init.** A migration that derives a field from existing
rows puts the derivation in a named function, calls it, and registers it in `POST_RESTORE_DATA_INIT`
keyed by version. A restore loads rows into the current schema, so it runs the registered steps in
`(backup_schema_version, CURRENT_VERSION]` in ascending order
(`run_post_restore_data_init`). Each step runs once, on data that predates it, because some are
destructive when repeated. A backup with no `schema_version` is treated as version 1.

When the schema changes:

- update `init_db` so a fresh database is created in the new shape
- register a `@migration(N)` that brings an existing database to that shape, and bump `CURRENT_VERSION`
  to `N`
- if the migration derives data, extract and register the step as above
- a migration that changes what an existing database holds (a rename with data, a backfill, a dropped
  constraint) gets an upgrade test from a hand-built database at the version before it
  (`test_migrations_after_v25.py`). A fresh install proves nothing about an upgrade
- a data step checks that the tables and columns it touches exist and returns quietly otherwise,
  because the per-migration tests build a minimal old schema and run the whole chain against it
- an index or trigger that references a migration-added column or table is created after the
  fresh/migrate branch in `init_db`, not in the baseline script, where the column does not exist yet on
  an older database (`idx_txn_needs_review`, `_create_recon_epoch_triggers`)
- every insert path states a column whose default a migration changed, since SQLite cannot change a
  column default on an existing database

## Reporting assumptions

- income groups match money-in transactions and expense groups money-out
- a branch may still hold the other sign: an expense category holds refunds, an income category holds
  reversals. Summaries include every matching transaction
- `exclude_from_totals` is honored by every cross-cutting summary and chart. **A scope the user named
  explicitly is the exception**: a drill into one group or category shows that group's own activity
  unfiltered, so `/summary/by-category-in-group` applies no exclusion and the trend endpoints apply it
  only when no `category_id` or `group_id` scopes them. A group or category include chip names a scope the same way,
  so its rows count in every summary even when it is excluded: `group: Transfers` reports the transfers.
  Tag, account and payee chips select rows without naming what they are filed under, so they do not.
  `append_totals_exclusion` is the one implementation, shared by every summary and the list feed's
  `view` drill so the two still agree. Asking for an excluded category's figures is not the same as
  asking for a total
- pending rows are left out of totals
- **A group's total equals the sum of its category slices.** It holds because a leaf's type always
  matches its group's. No single bucket looks wrong when it breaks, which is why it is tested
  (`backend/tests/test_report_sign_filters.py`). Every category write enforces it, and a restore —
  which inserts verbatim — has it re-asserted by the registered data step that also repairs a database
  that already drifted (see [Schema evolution](#schema-evolution))
- **Every category rollup counts allocations, not transactions.** A split transaction contributes one
  row per `txn_split` part, with that part's category and amount. A new aggregation gets this by
  selecting from `txn_effective_sql` and loses it by selecting from `txn` (see
  [Transaction splits](#transaction-splits))

### Totals come from the server

A total or breakdown is aggregated server-side, never by summing a fetched page, because the
`/transactions` list is paginated and a client sum undercounts past the page size. A client gets a
total from one of:

- a `/summary/*` endpoint, which returns a total and count per bucket
- `range.total` / `range.count` from the monthly-trend aggregation (`computeDetailRange`)
- the list response's `total` (count) and `sum_amount` (signed net over the whole filtered set)

`/transactions` returns a default page; a scoped list that can exceed it paginates
(`usePagedTransactions`). `limit=0` means "every matching row" and is for scopes known to be bounded.

### One aggregation sign

Every reporting bucket carries the **signed net**, through `_summary_signed_total_sql`: income-type
buckets negate so income reads positive, and reverses (a refund in an expense bucket, a return in an
income bucket) stay negative. A bucket whose refunds outweigh its spend is negative and reduces the
period total. A total under `ABS` would show a net refund as spending and make the pies disagree with
the trend.

Charts that cannot draw a negative magnitude floor the geometry at zero on the client. Every displayed
number keeps the signed value.

**Which side a bucket is on is inherited.** A leaf usually carries no `category_type`, so "is this
income" is `COALESCE(leaf, parent)` at the category level and `COALESCE(parent, leaf)` at the group
level, where the bucket is the group. Selection and signing are separate expressions and both must
resolve the type the same way.

### Averages

An average per unit — month, quarter or year — divides by **elapsed days**, not by the number of
buckets drawn, and is
withheld where the window does not cover one whole unit. Buckets are uneven, a partial bucket at either
end is not a whole one, and `txn.date` has no finer grain than a day.

- The span is the first and last transaction in the window, inclusive, which is why
  `/summary/monthly-trend`, `/summary/monthly-cash-flow` and `/summary/monthly-by-group` return
  `first_date` / `last_date`.
- `frontend/src/lib/periodAverage.js` is the one implementation. It returns null when the window is too
  short, and the caller hides the figure and any reference line.
- Same-span mode on the single-period trend keeps the mean of its buckets, because those buckets are
  the same window repeated across years and are equal by construction.

The **trend span** (`frontend/src/lib/trendSpan.js`, `ui.dashboard.trendSpan`) limits how far back
the dashboard's multi-period charts reach. It is one setting, so the charts agree on what an average
covers, and it is what bases an average on a recent stretch rather than on all the data. It is a limit
and never a second period: the page sets where each chart ends (the single-period trend at the
selected period, or the data's last month with none picked; the Trends report's annual chart at the
year that report shows; the cash-flow yearly trend at the data's last month), and N years is counted
back from there in whole buckets of the grain drawn. A selection longer than the span is drawn whole.

### Cash flow

Cash flow is a frame over the same population: all transactions, minus `exclude_from_totals`, netted.

- **`exclude_from_totals` is the whole exclusion mechanism.** Excluded from spending means excluded
  from cash flow. An inflow that funds spending is categorized somewhere counted and reads as income; a
  transfer to savings is categorized somewhere excluded and drops out. A second exclusion axis would
  drift against the first.
- **A credit-card payment** sits under `Transfers` and is excluded, while the card's purchases count at
  their own dates.
- **A bucket's side is the sign of its own net**, not its `category_type`. A bucket can change sides
  between periods, so colour, order and identity are not keyed to the side.
- **The atom is a category's net for the period.** A period's inflow is the sum of the categories that
  net money in. A gross reading by row sign nets to the same figure with larger magnitudes on both
  sides and does not reconcile with the diagram.
- **A rolling window is calendar months**, so a ledger that skips a month still spans the labelled
  period. A ledger shorter than the window starts where its data starts.
- **A tag report has no cash-flow reading.** A signature bucket mixes categories of both directions and
  has no `category_type`.

## Transaction splits

A purchase that spans categories is **one ledger row with a set of allocations** (`txn_split`). There
are no child transactions, so nothing can count twice and editing, undo and import handle one row.

Enforced on save in `services/txn_splits.py`, since no SQLite constraint expresses a cross-row sum:

- the parts sum to the transaction's amount, to the cent
- every part shares the transaction's sign, because `_summary_signed_total_sql` needs a bucket's type
  to be constant
- a part names a leaf
- at least two parts; one part is a category assignment
- several parts may name the same category. A split records the items a payment covered, and two items
  can classify alike. Every summary therefore counts `DISTINCT` transactions

A part's optional **`label`** is free text naming what it covers, defaulted from an imported order's
item description. No report reads it. It is shown under the merchant name on a part row and is read by
the ledger's plain search (`matched_split_label`). The stored value is capped.

- **`txn.category_id` is kept while a row is split**, as the prior that un-splitting restores.
  **`txn.is_split`** marks the row. Because the column is the prior and not the categorization,
  anything asking what a category holds has to read the allocations (see
  [Categories](#lifecycle-flags) on removing one).
- **`txn_effective_sql` is the expansion seam.** It left-joins `txn` to its allocations and substitutes
  the part's `category_id` and `amount` where one matched, so every filter, sign expression and
  exclusion written against `t.category_id` / `t.amount` applies per allocation. The substitution keys
  on whether a part row matched, so a part whose category was deleted stays uncategorized. It is a left
  join because a union reads `txn` twice on every summary, split or not.
- **`split_part_id`** is the allocation that matched, NULL where none did. Under expansion `t.id` does
  not identify a row, since two parts may share a category and an amount, so windowed lists key on the
  part id. An expanded row also carries the transaction's `is_split` with the part's amount;
  `split_part_id IS NOT NULL` is the test for "this row is one allocation" (`lib/splitRows.js`).
- **Expansion is chosen by what a query is for.** Summaries and trends always expand. The list expands
  only when a category-shaped facet scopes it — a category or group filter, included or excluded, or
  any of the `spending` / `income` / `cash_flow` views, since each of those resolves through the
  category — so a drill-down's rows sum to the total it came from. Dedupe, rule matching, recurring
  detection and import read plain `txn`.
- **A filter on the category column reads the row source it runs on.** Expanded, a part row carries its
  own category; on plain `txn` a split's `category_id` is the prior, so there a split is *Uncategorized*
  when a part has no category and *Excluded from totals* (the row's ⊘) when a part is filed where totals
  leave it out (`Attribute.unexpanded_sql`). The Uncategorized task count reads the same predicate.
- **The CSV export follows the list.** Unscoped, a split exports once at its full amount with Category
  and Group reading `--split--`, since `category_id` on a split is the stashed prior and an empty cell
  would read as uncategorized.
- The list feed carries `split_parts` and `split_part_count` for rows flagged `is_split`.
- **A part is shown in the transaction's direction**: surfaces multiply by `transactionDirection`, since
  the ledger displays stored amounts negated.
- **Tags resolve per part.** A direct tag applies to the whole transaction; an inherited tag follows
  each part's category. In the tag-signature report a split can contribute to two buckets.
- **Pre-fill from an order's items**: an item with no list price becomes a zero part for the user to
  fill, and pre-fill is refused when net cash or the list prices sum to zero.

Which paths may overwrite a split is in
[How an existing transaction's category can change](#how-an-existing-transactions-category-can-change).
Neighbouring mechanisms are told apart in [`mechanism-index.md`](mechanism-index.md).

## Attached documents

A **document** (`document`) is paperwork attached to a transaction. The row is the record; the bytes
are a file under `documents/` beside the data database. The noun is "document" because "attachment"
already means a tag attachment in this codebase.

- **A document may be stored before its transaction exists**: `txn_id` is NULL, and attaching sets it.
  One table serves both states, so upload, extraction, viewing and backup are the same and attaching
  never touches a file.
- **Nothing cascades a stored document away.** Every wipe of the ledger names `document` explicitly.
- **Detaching** returns a document to the stored set. **Deleting** removes the row and then the file.
  Moving a document directly between transactions is refused.
- **A document outlives every removal of its transaction but the purge.** Undoing or replacing an
  import, removing a connection's synced transactions and deleting an account with its transactions
  return its documents to the stored set first (`return_documents_to_stored`), folding into an identical
  stored copy, so a re-import can have them attached again. A returned document keeps its `created_at`,
  the date it was added, so it sorts among the stored set by that and not by when it came back. Only
  purging the trash, deleting the document or wiping the ledger deletes one.
- **Arriving where an identical file already is keeps the one already there.** The duplicate check on
  upload applies to the stored set as its own scope.
- **Several documents may hang off one transaction.**
- **A name can be changed.** It is display and download text; the file is keyed by id.

Storage:

- **Files on disk, not blobs**, so backup and restore copy them between disk and zip member with a
  fixed buffer.
- **The directory is derived from the data database's path**, not `DATA_DIR`, so a `DB_PATH` override
  keeps documents beside the ledger that references them.
- **The file is written first and the row second.** A crash leaves a file with no row, which a sweep
  reclaims, and never a row with no file. Each file is written to a temporary name and `os.replace()`d,
  so a file present under its real name is complete.
- **`sha256` and `byte_size` describe the stored bytes.** The digest lets a restore tell a complete file
  from a torn one, extends the backup's integrity check to the files, and is the key for the duplicate
  check.
- **Removal is derived.** Whatever destroys documents deletes rows (or lets the cascade) and then sweeps
  files no row references. Incremental callers spare recently written files, since a file is
  unreferenced between its write and its row commit.
- **Documents follow their transaction through the trash**: hidden with it, restored with it, and
  deleted when it is purged. A stored document has no trash.
- **They ride the data backup**: rows in the `documents` section, each file as `documents/<id>`. Their
  digests are not repeated in `meta.json`.
- **Drift resolves toward keeping the ledger.** An export whose file is missing writes the row without
  its member. A file that is there but cannot be opened is not drift but a setup mistake (an owner left
  over from another user), so the export refuses and names it, as the database check does, and serving it answers with the reason
  instead of a 200 that drops partway. A restore reports a document it could not write or that failed its digest, deletes a
  corrupt file, and continues.

Content:

- **Accepted kinds**: files, photographs, pasted text, pasted HTML, and a saved email (`.eml`), which is
  converted at ingest to its HTML or plain part with the subject as the filename. `message/rfc822` is
  never a stored type.
- **A formatted paste is stored as `text/html`** when it contains markup, so a receipt's table layout
  is kept, including any edits made in the preview — unless it is converted to plain text, which stores
  `text/plain`. An edited paste is stored as the preview's sanitized markup, not the clipboard's.
- **Every document is served with `Content-Security-Policy: sandbox; default-src 'none'`**, so stored
  HTML runs no script and fetches nothing. The attach preview rebuilds the same policy on the client
  (`lib/pastedHtmlPreview.js`).
- **An oversized photograph is downscaled once at ingest and the original is not kept.** PDFs pass
  through byte for byte. `MAX_DOCUMENT_BYTES` caps a file.
- **Editing a `text/plain` document replaces it** (`replace_document_text`): a new file is written, the
  old row deleted and the new one inserted in one transaction, and the old file removed afterwards.
  The file cannot be rewritten in place because `sha256` must describe the bytes on disk. The filename
  and `created_at` carry over; **the id changes**, so every holder of the id swaps it.

Text and search:

- **`document.text`** holds text obtained from the document. NULL means none was obtained, which is
  distinct from empty.
- **`text_source`** records how it was obtained, because the sources differ in reliability: `verbatim`
  (pasted text, exactly as written, never to be replaced by an extraction), `html_text` (markup with
  tags removed), or a PDF's own text layer. A PDF yielding only stray characters is recorded as having
  no text.
- **`document_fts`** is an FTS5 index over `document.text`, maintained by triggers, because rows leave
  by `ON DELETE CASCADE` and arrive by restore, where no application code runs. It is derived, is not
  backed up, and is rebuilt when created.
- A stored document's text is indexed but found from the ledger only once it is attached.
- The list feed projects `matched_document` on rows whose match came from a document, and
  `matched_hidden_text` on rows matched through raw or captured text, only when the filter has such a
  component. A row marked for hidden text or a split label also carries `matched_search_text`, the text
  searched for, and each matching document entry carries `match_excerpt`, the passage as `{text, hit}`
  segments from FTS5 `snippet()`, so the hover explaining the match can highlight it.

## Multi-payment purchases

A deposit and a final payment are several real movements that buy one thing. A **purchase**
(`txn_link` `kind='purchase'`, `services/purchase_links.py`) groups them.

**Nothing is excluded, restated or netted.** Every payment is real money on its own date, so the totals
are already right and the link adds only the relationship. No report reads it.

- Members carry role `payment`. One role serves every member, since the dates already say which
  payment came first.
- `external_ref` is an invoice or order number. `metadata_json` holds `label` and `expected_total`.
- **`expected_total` is stored signed**, in the ledger's convention. The UI derives the sign from the
  payments (`lib/purchaseLinks.js` → `signedExpectedTotal`).
- **`unaccounted` is `expected_total − linked_total`.** It may be a payment not made or one not linked.
  It is NULL when no expected total was stated, which is different from zero.

Enforced in the service:

- **A transaction belongs to at most one purchase**, or one payment would count whole into two totals.
  Dividing one payment is a [split](#transaction-splits).
- **At least two payments.** Removing one that would leave fewer deletes the link.
- **Signs are not constrained.** A refund against the purchase is part of what it cost.
- **Totals count live payments.** A trashed payment stays listed and is not counted, and a trashed row
  cannot be added.

**`trg_purchase_link_prune`** drops a purchase link when its last member row goes, because a link has
no foreign key to `txn` and transactions are hard-deleted from several places. Its `WHEN` clause is
limited to `kind='purchase'`, since other kinds run multi-step reversals.

## Reimbursable expenses

Money that leaves as an expense and comes back later. Both movements are recorded correctly; the
problem is that the netting crosses a period boundary, so one month overstates spending and a later one
shows an inflow that is not income.

### The holding category

The reimbursable portion of the expense is allocated, through `txn_split`, to a leaf under the seeded,
excluded **`Reimbursable`** group, and the repayment is filed in the same group. Each period then
reports correctly on its own, and **the outstanding balance is the group's sum**, with nothing paired.
Nothing is assumed about a repayment that may never arrive.

- **The group's identity is `system_key = 'reimbursable'`.** The empty-category sweep skips keyed rows,
  and a receivable category is empty exactly when nothing is outstanding.
- **Leaves are the user's**, added to the group on the Categories page like any other, and **any active
  leaf in the group is a receivable** — the feature keys on the group, never on one blessed leaf
  (`reimbursable_leaf_ids`). A leaf is named for what the money is for, so it stays true after
  repayment.
- **The group cannot be deleted, moved, or have `exclude_from_totals` changed.** A moved group becomes a
  leaf, which no lookup finds, and clearing the exclusion restores the overstatement. Renaming and
  re-sorting are allowed.
- **A leaf holding claimed money stays in the group.** Moving or deleting it is refused while any
  reimbursement, completed ones included, claims money in it. A delete whose replacement is another
  Reimbursable leaf is allowed.
- **A completed pair stays where it is.** It is `+n` and `−n` in one excluded group and nets to zero.

### Reimbursement records

A record is a `txn_link` with `kind='reimbursement'` (`services/reimbursements.py`). `external_ref` is
the counterparty. `metadata_json` holds the per-transaction **claims**, an optional reminder date, and
once finished the **completion record**.

- **A claim is how much of one transaction's receivable belongs to this record.** A row may appear in
  as many records as it has receivable to divide: one charge split between two people is two debts.
- **Claims are amounts, not split-part ids.** `save_split` deletes and reinserts parts on every edit,
  so part ids are not stable. A part's label is kept as display provenance. When settling draws from a
  row with several shares, which allocation shrinks is taken in order.
- **A transaction's claims across all records may not exceed its receivable.** The remainder is
  **unclaimed**. Each claim is non-zero and has the sign of the row's receivable. A transaction
  allocating nothing to the group cannot join.
- **The receivable cannot be moved out from under a standing claim.** It is decided by the row's
  category or its allocations, so recategorizing, re-splitting or un-splitting the row would otherwise
  leave the claims behind: a record claiming more than its row holds reports a residual nobody owes, and
  a row left with nothing in the group drops out of the outstanding report while its record stays live,
  so the headline reads as nothing owed. `receivable_change_refusal` asks what the edit would *leave*
  and refuses only what would not cover the claims — raising a receivable, or lowering it to a figure
  that still covers them, is an ordinary correction, and moving the money between two receivable leaves
  changes nothing. It guards the single category edit, the uncategorize, the split save and the
  un-split; the bulk category edit declines those rows and counts them (`skipped_claimed`), since the
  user selected a set and the rest of it is still correct to act on; both counts are kept out of
  `updated_count` and named in the notice, so the total is what changed and the difference is
  accounted for. Detaching the claim is the way through, which is what the refusal names.
- **One claim per transaction per record**, keyed by transaction id. Attaching again replaces it, so
  choosing several portions means one claim for their sum.
- **Roles are derived from the claim's sign**: positive is an `expense`, negative a `repayment`.
- **The expected total is not stored.** It is the sum of the expense claims.
- **Tracking is optional.** The outstanding total is the open records' residuals plus the unclaimed
  money in the group. A record adds a counterparty and the pairing that settling needs.
- **Moving a claim between records releases and re-attaches in one transaction, in that order**, since
  the invariant counts claims across every record.
- **The FilterBar marks entries; it never removes them.** `GET /reimbursements/outstanding` takes the
  ledger's date, facet and amount filters and reads them through the list feed's own filter
  (`transaction_ids_matching`). A record is tested against its expense members, or its repayments when it
  has no expense, because that is whose debt it is; a loose row is tested itself. The total stays the
  group's whole balance. The report narrows only the Expected side, so a repayment outside the filters
  can still be paired.

### Settling and completing

A repayment rarely equals the expense. Repaid short leaves a real cost, repaid over a real gain, and a
short repayment cannot be told from an unpaid one by amount, so settling is an explicit act.

- **A positive residual settles on an expense.** The shortfall is money spent, and this restates the
  original period.
- **A negative residual settles on the repayment**, in the period the surplus arrived. This is legal at
  any size, since every part of an inbound repayment has the same sign, so no mixed-sign split is
  needed.
- **Settling is per record**, because moving a residual means rewriting a named transaction's
  allocations.
- **Settling draws against this record's claim**, and the claim is reduced with the allocation, so
  another record's portion of the same row is not consumed.
- **`complete`** marks the record finished. It moves a residual where there is one and requires a
  destination category for it. No path closes a record leaving money in the holding group, which keeps
  the group's balance meaning "still owed".
- **The completion record stashes the target's prior allocations, category and provenance**, and
  `reopen` restores from it. It does not recompute an inverse, because the destination may have been
  edited since.
- **A record with only repayments is a credit**, named as such in summary text. It completes like a
  surplus.

### Reminders

- **The reminder date lives on the record**, since one charge split between two people is two debts
  with two dates. Unclaimed money follows only the household default.
- **Three states**: absent follows the default, empty is switched off, a date is chosen.
- **The default is ledger-level**, in a reserved shared scope of `ui_preference`. Zero disables it.
- **The clock runs from the oldest expense's transaction date**, so recording a debt late or receiving a
  part payment does not postpone it.
- **Only money still owed is due.** A surplus, an unmatched credit and a completed record raise nothing.
- **The signal is grouped by the owner of the expense side**, and only where the household has more
  than one personal owner.

## Open

Decisions still owed, each naming the backlog item that will settle it. See `AGENTS.md` → *Obstacles
and owed decisions*.

- **Incremental backups for attached documents**, once documents are the bulk of a backup.
  → [`backlog/document-incremental-backups.md`](backlog/document-incremental-backups.md)
- **`cash_date`, a second date for cash-basis timing.** What decides it is the drill-through question:
  an attributed node lists purchases dated outside the displayed period.
  → [`backlog/cash-basis-reporting.md`](backlog/cash-basis-reporting.md)
- **Document text beyond a PDF's text layer**: OCR, and itemized lines from a document. OCR is also the
  precondition for suggesting multi-payment purchases.
  → [`backlog/document-extraction.md`](backlog/document-extraction.md)
- **A data source's account map cannot be viewed or edited.** It is stored in the source's `column_map`
  as a side effect of importing, and a watched folder depends on it. Removing an account rewrites it.
  No backlog item; this section owns it.
- **Marketplace enrichment remainder**: AZAD ingestion ergonomics, re-deriving enrichment from stored
  raw values, the column-centric mapping rework, and hand-mapping an AZAD layout Luma cannot read.
  → [`backlog/amazon-paypal-improvements.md`](backlog/amazon-paypal-improvements.md)
- **Recurring detection**: the pool-load cost of a scoped scan, and showing a transfer pair that is not
  a series.
  → [`backlog/recurring-detection.md`](backlog/recurring-detection.md)
- **Dedupe follow-ups**, including the prefix-stripping item and a duplicate-resolution history.
  → [`backlog/duplicate-detection-improvements.md`](backlog/duplicate-detection-improvements.md)
- **An online merchant categorizer**, ending in the existing rule store.
  → [`backlog/online-categorizer.md`](backlog/online-categorizer.md)
- **The invariants a semantic database checker would assert.**
  → [`backlog/data-consistency-checker.md`](backlog/data-consistency-checker.md)
