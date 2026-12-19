// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState } from 'react'
import { api } from '../../lib/api.js'
import { likelyLines } from '../../lib/dataProblems.js'
import { formatMoneyMagnitude } from '../../lib/moneyDisplay.js'
import { useBusyIndicator } from '../../lib/useBusyIndicator.js'
import DropZone from '../DropZone.jsx'
import { AppDialog, Button, LinkButton } from '../ui.jsx'

/*
 * Lines of the account's own statement, as independent proof in a report. The server reads the file, offers
 * the lines that state an amount in the problem, and keeps only the ones ticked here; the file is not stored.
 */
export default function StatementEvidenceDialog({ problem, onSaved, onClose }) {
  const kept = problem.statement
  const [read, setRead] = useState(kept ? { filename: kept.filename, lines: kept.lines, missing: [] } : null)
  const [chosen, setChosen] = useState(() => new Set(kept ? kept.lines.map((_, index) => index) : []))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const showReading = useBusyIndicator(busy)

  async function readFile([file]) {
    setBusy(true)
    setError(null)
    try {
      const result = await api.readDataProblemStatement(problem.id, file)
      setRead(result)
      setChosen(likelyLines(result.lines, problem))
    } catch (e) {
      setError(e?.message || 'The statement could not be read.')
    } finally {
      setBusy(false)
    }
  }

  async function save() {
    setBusy(true)
    setError(null)
    try {
      onSaved(await api.keepDataProblemStatement(problem.id, {
        filename: read.filename, lines: read.lines.filter((_, index) => chosen.has(index)),
      }))
    } catch (e) {
      setError(e?.message || 'The lines could not be saved.')
      setBusy(false)
    }
  }

  function toggle(index) {
    setChosen(prev => {
      const next = new Set(prev)
      if (!next.delete(index)) next.add(index)
      return next
    })
  }

  return (
    <AppDialog
      title="Statement evidence"
      description="A statement from the bank, card company or payment service that holds the account shows what the source should have sent. Only the lines chosen here are kept, not the file."
      width="min(720px, 100%)"
      onClose={onClose}
      error={error}
      actions={
        <>
          <Button variant="secondary" onClick={onClose} disabled={busy}>Cancel</Button>
          {read ? <Button onClick={save} disabled={busy || (!kept && chosen.size === 0)}>Use in the report</Button> : null}
        </>
      }
    >
      {!read ? (
        <DropZone onFiles={readFile} pickerId="statement-evidence" accept=".pdf,.csv,.txt,.ofx,.qfx" disabled={busy}>
          {showReading ? 'Reading…' : 'Choose or drop a statement (PDF, CSV, OFX or text)'}
        </DropZone>
      ) : (
        <div style={{ display: 'grid', gap: 10, fontSize: 13 }}>
          <div style={{ display: 'flex', gap: 10, alignItems: 'baseline', flexWrap: 'wrap' }}>
            <span style={{ fontWeight: 600, overflowWrap: 'anywhere' }}>{read.filename}</span>
            <LinkButton onClick={() => { setRead(null); setChosen(new Set()) }} disabled={busy}>Choose another</LinkButton>
          </div>
          {read.lines.length === 0 ? <div>No line in it states an amount from this problem.</div> : (
            <div style={{ display: 'grid', gap: 4 }}>
              {read.lines.map((line, index) => (
                <label key={index} style={{ display: 'flex', gap: 8, alignItems: 'baseline', cursor: 'pointer' }}>
                  <input type="checkbox" checked={chosen.has(index)} onChange={() => toggle(index)} />
                  <span style={{ color: 'var(--muted)', whiteSpace: 'nowrap', fontSize: 12 }}>page {line.page}</span>
                  <span style={{ fontFamily: 'monospace', fontSize: 12, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{line.text}</span>
                </label>
              ))}
            </div>
          )}
          {read.missing.length > 0 && read.lines.length > 0 ? (
            <div style={{ color: 'var(--muted)' }}>
              No line states {read.missing.map(amount => formatMoneyMagnitude(amount)).join(' or ')}.
            </div>
          ) : null}
        </div>
      )}
    </AppDialog>
  )
}
