// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState } from 'react'
import { AppDialog, Button } from '../ui.jsx'
import TransactionChoice from './TransactionChoice.jsx'

// Which transactions go in a report, asked first because the text is written from them. `onChosen(ids)`
// writes it and rejects when it cannot.
export default function ChooseReportedDialog({ problem, onChosen, onClose }) {
  const [chosen, setChosen] = useState(() => new Set(problem.transactions.filter(e => e.has_record).map(e => e.id)))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  async function next() {
    setBusy(true)
    setError(null)
    try {
      await onChosen([...chosen])
    } catch (e) {
      setError(e?.message || 'The report could not be written.')
      setBusy(false)
    }
  }

  return (
    <AppDialog
      title="What to report"
      description="Once reported, these are followed as a problem of their own. The rest stay as they are."
      width="min(620px, 100%)"
      onClose={onClose}
      error={error}
      actions={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button onClick={next} disabled={busy || chosen.size === 0}>Write the report</Button>
        </>
      }
    >
      <TransactionChoice transactions={problem.transactions} chosen={chosen} onChange={setChosen}
        unavailable={entry => (entry.has_record ? null : 'no original data')} />
    </AppDialog>
  )
}
