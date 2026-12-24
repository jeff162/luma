// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import React, { useCallback, useState } from 'react'
import { api } from '../../lib/api.js'
import { AppDialog, Button, Spinner, BusyLabel } from '../ui.jsx'
import { EditedTransactionsWarning } from '../EditedTransactionsWarning.jsx'

// The shared "undo an import batch" flow: a confirm dialog that first surfaces any transactions the user
// manually edited after import (so undo never silently deletes edited work), then deletes the batch —
// `force` skipping the edited-rows guard. Extracted from the Import tab so the marketplace import tabs
// reuse the exact same behavior. The host passes `onAfterUndo(batch)` for its own post-undo cleanup +
// refetch (the delete itself and the dialog live here).
export function useBatchUndo(onAfterUndo) {
  const [undoTarget, setUndoTarget] = useState(null)
  const [undoEdited, setUndoEdited] = useState([])
  const [undoLoading, setUndoLoading] = useState(false)
  const [undoSaving, setUndoSaving] = useState(false)
  const [undoError, setUndoError] = useState('')

  const openUndo = useCallback(async (batch) => {
    if (!batch?.id) return
    setUndoTarget(batch)
    setUndoError('')
    setUndoLoading(true)
    setUndoEdited(await api.getBatchEdited(batch.id).catch(() => []))
    setUndoLoading(false)
  }, [])

  const cancel = useCallback(() => {
    if (undoSaving) return
    setUndoTarget(null)
    setUndoEdited([])
  }, [undoSaving])

  // The dialog stays open until the undo is done, so a refusal is shown in it and the import is still
  // there to cancel. A 409 means rows were edited that the warning did not list (it failed to load, or
  // they were edited since), so the list is fetched again and the dialog offers "Delete all anyway".
  const confirmUndo = useCallback(async (force) => {
    const batch = undoTarget
    if (!batch?.id) return
    setUndoSaving(true)
    setUndoError('')
    try {
      await api.undoBatch(batch.id, force)
    } catch (err) {
      setUndoError(err?.message || 'The import could not be undone.')
      if (err?.status === 409) setUndoEdited(await api.getBatchEdited(batch.id).catch(() => []))
      return
    } finally {
      setUndoSaving(false)
    }
    setUndoTarget(null)
    setUndoEdited([])
    // The undo is done; a reload that fails afterwards is not reported as the undo failing.
    await Promise.resolve(onAfterUndo?.(batch)).catch(() => {})
  }, [undoTarget, onAfterUndo])

  const netCount = undoTarget
    ? (undoTarget.row_count - (undoTarget.skipped_count || 0) - (undoTarget.deduped_count || 0))
    : 0

  const undoNode = undoTarget ? (
    <AppDialog
      title={`Undo import: ${undoTarget.filename}`}
      description={`This will permanently delete ${netCount} transactions.`}
      onClose={cancel}
      width={480}
      error={undoError}
      actions={(
        <>
          <Button variant="secondary" onClick={cancel} disabled={undoSaving}>Cancel</Button>
          {undoLoading ? null : undoEdited.length > 0 ? (
            <Button variant="danger" onClick={() => confirmUndo(true)} disabled={undoSaving}>
              <BusyLabel busy={undoSaving} busyLabel="Deleting…">Delete all anyway</BusyLabel>
            </Button>
          ) : (
            <Button variant="danger" onClick={() => confirmUndo(false)} disabled={undoSaving}>
              <BusyLabel busy={undoSaving} busyLabel="Deleting…">{`Delete ${netCount} transactions`}</BusyLabel>
            </Button>
          )}
        </>
      )}
    >
      {undoLoading ? <Spinner /> : undoEdited.length > 0 ? <EditedTransactionsWarning rows={undoEdited} /> : null}
    </AppDialog>
  ) : null

  return { openUndo, undoNode }
}
