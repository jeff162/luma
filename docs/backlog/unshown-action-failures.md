# Every failed action says so

## What it is

When something the user does fails on the server (a refusal or a 500), the user is told, where they will
see it. Today many actions fail with nothing on screen: the button stops spinning, a dialog closes, or
worse, the row keeps showing a change that was never saved. The rule is already written down
(`ui-patterns.md` → *Loading and feedback*, "A result goes where it is guaranteed to be seen"); the code
does not keep it in the places below.

**Where it stands:** started. The shared controls, the Categories page and the Recurring page are done; the
other per-page items are left.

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
`pages/Categories.jsx` is the worked example (`runAction`, `reportFailure`, `refreshAfterWrite`):

- The reload after a write is caught separately, so a failed reload is not reported as the write failing.
- A failed action also reloads, because one that saves several rows can fail with some of them written.
- `AppConfirmDialog` takes an `error`, for a confirm that stays open on failure.
- Before sending a bulk's requests in parallel, check that the endpoint does not read, change and write back
  shared data; if it does, send them one at a time and still collect every outcome.

**Accounts** (`pages/Accounts.jsx`; `showAsyncNotice` / `onError` already exist):

- New-account row (`DraftAccountRow` → `createAccount`): form stays filled with no reason; beside the row.
- Type and owner pills (`changeType`, `changeOwner`) and inline owner rename (`OwnersPanel` `commitEdit`).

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
- Watched folders (`WatchedFoldersPanel.jsx`): Import (`openInImportFlow`) unhandled. "Check now"
  swallows on purpose, but a refused request never reaches the status it relies on.
- Imported-category workspace delete (`CategoryImportWorkspace.jsx` `handleDeleteImportedChild`,
  `finishDeleteImportedChild`).

**Elsewhere:**

- Link marker on a ledger row (`TransactionRow.jsx` `openLinkedTransaction`): the click does nothing.
- Dashboard group drill (`Dashboard.jsx` `drillToCategories`, `cmpDrillToCategories`): the click does
  nothing.

## Quiet catches left as they are

Background or best-effort work, where saying nothing is right: preference saves (sort, look-back, column
layout, collapsed filters), cache warming, `markTasksVisited`, error-log acknowledge, client failure
logging, the welcome screen's hints and update-check choices (`App.jsx`; stopping setup over them would be
worse), the Plaid error report, locking the vault (the server locks it minutes later regardless), list reloads after a successful write, the auto-scan on page entry, and
the backup-history cleanup inside a path that already reports.

## A guard

A lint rule, added once the items above are fixed: it flags a `try` with `finally` and no `catch` around
an `await`, and an empty `.catch` on a write, with an allowlist for the best-effort cases above. A handler
passed to a shared control that never catches is harder to catch statically; the alternative is for those
controls to catch and report themselves.

## Related, outside this item

Loads with no failure handling, which break "A failed load says so" instead: `Tasks.jsx` (the task
list), `Rules.jsx` (the rule list), `Recurring.jsx` (the series list, the resolved findings and the
add-series search), `FilterBar.jsx` (accounts, owners, attributes), `Transactions.jsx`
(filter attributes), `ImportExport.jsx` (batches, profiles), `AccountDetail.jsx` (balance checks) and
`RuleActionModal.jsx` (its data on open).
