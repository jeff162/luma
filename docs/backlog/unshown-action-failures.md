# Every failed action says so

## What it is

When something the user does fails on the server (a refusal or a 500), the user is told, where they will
see it. Today many actions fail with nothing on screen: the button stops spinning, a dialog closes, or
worse, the row keeps showing a change that was never saved. The rule is already written down
(`ui-patterns.md` → *Loading and feedback*, "A result goes where it is guaranteed to be seen"); the code
does not keep it in the places below.

**Where it stands:** started. The shared controls are done; the per-page items are left.

**Done when:**

- Each item below is fixed: a failure the user would not expect raises an `AppNoticeDialog`; a refusal
  they can fix shows beside the control, or in a dialog's `error`.
- An optimistic change that fails is put back, so no row shows a value that was not saved.
- A guard catches a new instance, or the reason no guard is possible is recorded here.

## Why it happens

- The API layer (`trackedFetch` in `frontend/src/lib/api.js`) reports only that the backend has
  stopped. Any other failed request reaches the user only if the call site catches it, and there is no
  `unhandledrejection` listener.
- Several shared controls call their handler without catching, so a handler that throws fails silently:
  `AppConfirmDialog`'s `onConfirm`, `TransientTextInput`'s `onCommit`, `UndoToast`'s `onUndo`, and the
  Accounts page's `PillSelect` `onChange`.
- A global `unhandledrejection` notice would catch what is missed, but it cannot put a refusal beside its
  control, so at most it is a backstop.

## Per page

Unless noted, the fix is a page-level `AppNoticeDialog` holding `{ title, description }`.

**Categories** (`pages/Categories.jsx`; the page's `moveNotice` notice can be widened to cover these):

- Delete from the row or context menu (`handleDelete`): nothing happens.
- Delete-with-replacement dialog (`confirmDeleteDialog`): stays open with no reason; use its `error`.
- Exclude-from-totals checkbox (`handleExcludeChange`): nothing said.
- Removing a category tag with its × (`handleToggleCategoryTag`): optimistic, reverted by the reload, no
  reason. The tag picker beside it already shows the reason.
- Recover, Delete permanently, Empty cleanup (`handleReactivate`, `handleHardDelete`, `runEmptyCleanup`).
- Alphabetize (`alphabetize`): can leave the order half written; route it through `runMove`.
- Inline add form (`submitInlineForm`): form stays open with no reason; show it beside the form.
- Undo toasts after a move or bulk delete (`undoBulkMove`, `undoBulkDelete`): toast gone, nothing undone.
- Bulk delete (`bulkDeleteEmptySelected`): stops quietly partway; use `Promise.allSettled` with
  `summarizeBulkOutcome`.

**Accounts** (`pages/Accounts.jsx`; `showAsyncNotice` / `onError` already exist):

- New-account row (`DraftAccountRow` → `createAccount`): form stays filled with no reason; beside the row.
- Type and owner pills (`changeType`, `changeOwner`) and inline owner rename (`OwnersPanel` `commitEdit`).

**Recurring** (`pages/Recurring.jsx`):

- Card actions (`handleAction`): confirm, Not recurring, end, restore, cadence, rename.
- Delete series (`deleteSeries`): the confirm closes and the card stays.
- Finding actions (`dismissSignal`, `excludeSignalCharge`, `undoExcludeCharge`, `restoreSignal`) and the
  confirm-undo toast.
- Transfer pair answers (`answerTransfer`) and Scan (`scan`).
- Add-series dialog (`create`): use its `error`.
- Add back to series (`addBackToSeries`): optimistic with `.catch(() => {})`; the row looks restored but
  is not.
- Opening a transaction from a transfer row (`openTxnById`): quiet catch on a click.

**Rules** (`pages/Rules.jsx`):

- Rule delete, from the row's Del and from `RuleDeleteButton` (`handleDelete`).
- Clicking a rule's match count (`RuleRow` `openReport`): `.catch(() => null)`, the report never opens.

**Tasks** (`pages/Tasks.jsx`): Dismiss, Mute, Restore and the undo toast.

**Preference profiles** (`App.jsx`): rename from the chooser and the nav (`handleRenameLocalProfile`),
delete (`handleDeleteLocalProfile`, whose confirm closes first). The chooser has an `error` prop
(`localProfileError`); the nav rename takes a notice.

**Import and export:**

- Undo-import dialog (`useBatchUndo.jsx` `confirmUndo`): closes first, the import stays.
- Import detail storage (`ImportDetailStorageDialog.jsx`): `askToClear` swallows the preview failure;
  `confirmClear` does not catch. Use the dialog's `error`.
- Watched folders (`WatchedFoldersPanel.jsx`): Import (`openInImportFlow`) unhandled, Dismiss quiet.
  "Check now" swallows on purpose, but a refused request never reaches the status it relies on.
- Delete Amazon source (`AmazonSourcesSection.jsx`): quiet; the source stays.
- Imported-category workspace delete (`CategoryImportWorkspace.jsx` `handleDeleteImportedChild`,
  `finishDeleteImportedChild`).

**Elsewhere:**

- Saved filters (`FilterBar.jsx`): applying one can do nothing; "Replace with current" and Delete are
  quiet, so the list snaps back with no reason.
- Lock vault (`VaultGateContext.jsx` `lockVault`): quiet; the vault stays unlocked and nothing says so.
  A security control, so first among these.
- Balance discrepancy dismiss and "Disable reconciliation check" (`BalanceDiscrepancies.jsx`), and
  history-flag dismiss (`useHistoryFlagRemedies.jsx`): quiet.
- Link marker on a ledger row (`TransactionRow.jsx` `openLinkedTransaction`): the click does nothing.
- Dashboard group drill (`Dashboard.jsx` `drillToCategories`, `cmpDrillToCategories`): the click does
  nothing.

## Quiet catches left as they are

Background or best-effort work, where saying nothing is right: preference saves (sort, look-back, column
layout, collapsed filters), cache warming, `markTasksVisited`, error-log acknowledge, client failure
logging, the Plaid error report, list reloads after a successful write, the auto-scan on page entry, and
the backup-history cleanup inside a path that already reports.

Borderline, to decide: the welcome screen's hints and update-check choices (`App.jsx`, saved with
`.catch(() => {})`), and the profile bookkeeping after an import (`ImportExport.jsx` `autoSaveProfile`,
`setBatchProfile`).

## A guard

Open. A lint rule could flag a `try` with `finally` and no `catch` around an `await`, and an empty
`.catch` on a write, with an allowlist for the best-effort cases above. A handler passed to a shared
control that never catches is harder to catch statically; the alternative is for those controls to catch
and report themselves.

## Related, outside this item

Loads with no failure handling, which break "A failed load says so" instead: `Tasks.jsx` (the task
list), `Rules.jsx` (the rule list), `FilterBar.jsx` (accounts, owners, attributes), `Transactions.jsx`
(filter attributes), `ImportExport.jsx` (batches, profiles), `AccountDetail.jsx` (balance checks) and
`RuleActionModal.jsx` (its data on open).
