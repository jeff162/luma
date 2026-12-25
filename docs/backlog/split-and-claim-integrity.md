# Splits, reimbursements and purchases that stay correct when a transaction changes

## What it is

A split has to add up to its transaction, and a reimbursement has to claim money that is still there. Both are
checked when they are saved, but some later changes to the transaction go around the check. The outstanding total
can then be wrong, or a split can be lost, with nothing on screen saying so.

**Where it stands:** accepted, not started. The rules are in [`../data-model.md`](../data-model.md) →
*Transaction splits*, *Multi-payment purchases* and *Reimbursable expenses*, marked where the code falls short.

**Done when:**

- no category or amount change leaves a claim larger than the Reimbursable money its transaction holds
- a split's parts add up after a sync or an import revises the amount, and the row is marked as needing review
- the outstanding total equals the Reimbursable group's balance in every case below
- replacing a transaction with its duplicate keeps the split, the claims and the attached documents
- no purchase is left with one payment
- a reimbursement written off in full still lists its transaction and shows its marker on the row
- reopening a reimbursement never fails without an explanation, and never discards a later edit
- a test fails when a new write of a transaction's category or amount is not covered

## What goes wrong today

Reproduced on a scratch ledger:

- **Rules move claimed money out of Reimbursable.** *Run categorization* does when a rule set the category, and a
  rule applied with hand edits overridden does whatever set it. `link_held_rows.py` does not cover
  reimbursements.
- **A revised amount is written without a check** (`_refresh_provider_fields` in `routers/sync.py`), so the parts no
  longer add up, or a claim is larger than the charge.
- **Replacing a duplicate** (`resolve_suspect`, action `replace`) gives the surviving row the category from before
  the split, as a manual one. The split and the claims stay on the trashed row.
- **Any confirmed duplicate leaves its documents behind**, whether the user or an account merge confirmed it.
  `carry_user_edits` moves the category, name, notes and tags. The documents stay on the row that was removed,
  where nothing shows them, and are deleted if it is purged.
- **Trashing a repayment after its record is completed** leaves the expense in the group, and `outstanding` skips
  completed records.
- **Emptying a purchase's payment from the Trash** leaves a purchase of one. `trg_purchase_link_prune` acts only
  when the last member goes.
- **Reopening** raises an unhandled `SplitValidationError` when a category in the saved split was deleted, and
  overwrites a split edited since completion.
- **Writing off a whole claim** stores it as zero, and `_read_claims` drops zero claims, so the record lists no
  transactions.

Seen in the code, not run:

- the other amount writes: `_advance_pending` in `routers/sync.py`, and `_apply_id_match`, `_settle_pending` and
  `_apply_revision` in `routers/import_export/core.py`
- other category writes with no claim check: `set_imported_category`, an import's category assignments, and a
  refund taking its payment's category
- `refresh_order_amount` clears an Amazon order's split when a charge added to the order is deleted for good

## When a source revises the amount

The new amount is taken, since a sync cannot refuse it. The difference goes to the largest part outside
Reimbursable, and the row is marked as needing review.

**To settle when this is built:** what happens when no part can take the difference, because every part is
Reimbursable or the largest is smaller than the reduction.

- *One claim on the whole row:* the claim follows the new amount.
- *Anything else:* remove the categorization and tell the user. Marking the row as needing review may not be
  enough here, since it does not say what was removed.
