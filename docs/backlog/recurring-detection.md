# Recurring page: unscheduled transfers, and speed

## What it is

Two independent items for the Recurring page:

- **Transfers between the user's own accounts that happen on no schedule are shown nowhere.** Luma
  recognizes them (paying a card whenever it has a balance, an occasional savings sweep) but only
  scheduled ones appear, on the Recurring page.
- **Speed.** Every transaction edit re-checks recurring series, and that check reads the whole window,
  so edits get slower as the ledger grows. Not noticeable yet.

**Where it stands:** neither started; both need decisions.

The subsystem as built is in [`../data-model.md`](../data-model.md) → *Recurring series* and
`architecture.md` → *Recurring series*; the first item is recorded there as an obstacle. The
detector's tuning constants are at the top of `services/recurring_detection.py`, with their reasons
beside them.

## A paired movement that is not a series is shown nowhere

`pair_money_movements` identifies every two-legged movement in the ledger, but only the groups that
settle into a rhythm become something the user can see. The rest are correctly withheld from payee
matching, and then displayed by nothing.

On the reference ledger, about a third of the pairs fall here: card payments made whenever the card
carries a balance, occasional savings sweeps, P2P wallet withdrawals. Each is a real, ongoing
relationship between two of the user's own accounts, and the rhythm test is right to decline it, since
inventing a cadence for it would be wrong. What is missing is anywhere for a movement to appear other than the
Recurring page.

**The obstacle: pairing is derived, never stored.** It is recomputed on each scan inside
`services/transfer_pairs.py`, so nothing else (the ledger, the transaction detail, dedupe, a report) can
ask whether a row is half of a transfer.

**`mechanism-index.md` argues against storing it**, under *A recurring movement's two legs vs.
`txn_link`*: a link "would store what the rows already say". That holds for the pairs a movement series
owns, since the series is the record. It does not cover the pairs no series owns. Revisit that entry with
the split in mind rather than re-deriving the whole argument, and change it if the answer changes.

Two shapes, neither designed:

- **A second consumer of the existing derivation.** Cheapest, stores nothing, consistent by
  construction. Enough for a read-only "money moved between these accounts" view and for marking a
  paired row in the ledger. It cannot answer anywhere the pool is not loaded.
- **A stored `txn_link` kind.** Survives outside a scan, reaches every surface, and is the only shape that
  lets a user *correct* a pairing. Costs a migration, upkeep at every write site, and a reconciliation
  story for when the derivation and the stored link disagree.

Not urgent: nothing is wrong in the data, and the withholding already stops the visible symptom.

## A scoped scan reads the whole window to find its payees

A scan follows every write that changes what detection reads (`owe_recurring_rescan`;
`data-model.md` → *When a scan runs*), in the request after the write commits, so its cost grows with the
activity in the window rather than with the edit. A scoped scan (`payee_keys`) still reads and normalizes every
money-movement row in the window: transfer pairing needs all of them, and a payee's rows cannot be
selected in SQL because the key is derived in Python from the row's names.

On a copy of a real ledger (about 22,000 transactions, 6,600 in the window), a scoped scan for one payee
takes about 70 ms and a full scan about 180 ms. With ten times the history and the same window, they take
80 ms and 190 ms. Reading and normalizing the window is roughly half the
scoped cost; re-pairing the money movements once per transfer series is most of the rest.

**The fix is storing the key.** `payee_key` on `txn`, with an index, turns the payee read into a lookup.
It needs:

- a column, a backfill, and a migration to recompute it whenever `_normalize_payee` or
  `resolve_txn_name` changes;
- **one writer and a guard**: every write of `merchant_name`, `display_name` or `raw_name` goes through a
  helper that also writes the key, with a test that fails on any other. Some writes build their `SET`
  list dynamically, so the guard is harder to make exact than the trash and account-group ones.

**When to do it:** once the normalizer looks settled enough that recomputing the key will be rare, or
when edit latency becomes noticeable (a scoped scan nearer 150 ms, on a ledger with roughly three times
today's window).
