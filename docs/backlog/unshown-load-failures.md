# Lists that show nothing when they fail to load

## What it is

When a list or a dialog's data fails to load, it says so and offers Retry, as `ui-patterns.md` →
*Loading and feedback* asks ("A failed load says so and offers Retry"). In the places below a failed load
shows an empty list, which reads as "there are none", or a spinner that never ends.

**Where it stands:** ready to build.

**Done when:**

- Each place below shows a failed load with Retry (`useViewLoad`, `LoadFailed`), or, where the load fills a
  control rather than a view, says so in that control.

## The places

- `Tasks.jsx`: the task list.
- `Rules.jsx`: the rule list.
- `Recurring.jsx`: the series list, the resolved findings and the add-series search.
- `ImportExport.jsx`: the import history and the data sources.
- `AccountDetail.jsx`: the balance checks.
- `Transactions.jsx`: the filter attributes.
- `FilterBar.jsx`: the accounts, owners and attributes it offers. The failure lands inside a control, not a
  view, so `LoadFailed` may not fit.
- `RuleActionModal.jsx`: its data on open. The dialog's `error` is the pinned place for it.
