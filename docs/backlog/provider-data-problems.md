# Data problems: what is left to recognize

Data problems are built: garbled copies are found, wrong dates and amounts are added by hand, and each is
reported and checked against the provider until it is right (`data-model.md` → *Data problems*). These were
left out.

- **Adding several from a selection.** Several can be added at once by the provider's ids, but the row menu and
  the detail panel add one at a time. Bulk edit could offer it for the selected rows, but each wrong date or
  amount needs its own right value, so it fits only extra transactions as it stands.
- **Dates out of order.** For repeat charges of one amount at one merchant, a charge order that contradicts
  the posting order suggests swapped dates. It misses a date that is wrong without changing the order, and
  two charges can genuinely post out of order, so it would be a hint and never a Task.
- **A transaction that never arrived.** There is no provider id to check for, so it needs its own matching by
  account, amount and date.
