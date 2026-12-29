# Splits, reimbursements and purchases that stay correct when a transaction changes

## What it is

A split has to add up to its transaction, and a reimbursement has to claim money that is still there. Both are
checked when they are saved, but some later changes to the transaction go around the check. The outstanding total
can then be wrong, or a split can be lost, with nothing on screen saying so.

**Where it stands:** started. An amount revised by a sync, an import or an Amazon order is handled, and so are a
transaction replaced or removed as a duplicate and any write of a category. The rest is not built, and no
decisions are owed. The rules are in [`../data-model.md`](../data-model.md) → *Multi-payment purchases* and
*Reimbursable expenses*, marked where the code falls short.

**Done when:**

- the outstanding total equals the Reimbursable group's balance in every case below
- no purchase is left with one payment
- a reimbursement written off in full still lists its transaction and shows its marker on the row
- reopening a reimbursement never fails without an explanation, and never discards a later edit

## What goes wrong today

Reproduced on a scratch ledger:

- **Trashing a repayment after its record is completed** leaves the expense in the group, and `outstanding` skips
  completed records.
- **Emptying a purchase's payment from the Trash** leaves a purchase of one. `trg_purchase_link_prune` acts only
  when the last member goes.
- **Reopening** is refused, with no way forward, when a category in the saved split was deleted, and overwrites a
  split edited since completion. After the amount has changed, it can also put back a claim larger than the
  transaction.
- **Writing off a whole claim** stores it as zero, and `_read_claims` drops zero claims, so the record lists no
  transactions.
