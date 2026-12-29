# Splits, reimbursements and purchases that stay correct when a transaction changes

## What it is

A split has to add up to its transaction, and a reimbursement has to claim money that is still there. Both are
checked when they are saved, but some later changes to the transaction go around the check. The outstanding total
can then be wrong, or a split can be lost, with nothing on screen saying so.

**Where it stands:** started. An amount revised by a sync, an import or an Amazon order is handled, and so are
any write of a category, reopening a reimbursement and writing one off in full. A transaction replaced or removed as a duplicate hands over its split, claims and
documents, but not its purchase or refund link. The rest is not built, and no decisions are owed.
The rules are in [`../data-model.md`](../data-model.md) → *Multi-payment purchases* and *Reimbursable expenses*, marked where the code falls short.

**Done when:**

- the outstanding total equals the Reimbursable group's balance in every case below
- no purchase is left with one payment
- the copy kept from a duplicate takes the removed one's place in its purchase and its refund link

## What goes wrong today

Reproduced on a scratch ledger:

- **Trashing a repayment after its record is completed** leaves the expense in the group, and `outstanding` skips
  completed records.
- **Emptying a purchase's payment from the Trash** leaves a purchase of one. `trg_purchase_link_prune` acts only
  when the last member goes.
- **Removing a duplicate that is a purchase's payment** leaves the removed copy in the purchase. The kept copy is
  in no purchase, and the purchase's total leaves the payment out.
- **Removing a duplicate that a refund is linked to** leaves the link on the removed copy, so the kept copy shows no
  refund. The next import that adds transactions drops the link and pairs the refund with the kept copy only if
  that copy has the transaction ID the refund names. Otherwise the refund goes back to the category it had before,
  and no longer offsets the purchase.
