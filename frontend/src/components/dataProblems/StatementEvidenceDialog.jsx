// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState } from 'react'
import { api } from '../../lib/api.js'
import { statementText, statementsNeeded } from '../../lib/dataProblems.js'
import { formatTransactionAmount, getTransactionAmountColor } from '../../lib/moneyDisplay.js'
import { formatDate } from '../../lib/utils.js'
import DropZone from '../DropZone.jsx'
import { AppDialog, Button, BusyLabel } from '../ui.jsx'

const TONE_COLORS = { success: 'var(--success)', warning: 'var(--warning)' }

/*
 * What the account's own statements say about each transaction in a problem, and which transactions still
 * need one. Each file is read as it is added and what it shows is kept, so there is nothing to choose or
 * save: the question here is only whether the statements so far cover every case in the report.
 */
export default function StatementEvidenceDialog({ problem, onChanged, onClose }) {
  const [read, setRead] = useState([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  const total = problem.transactions.length
  const needed = statementsNeeded(problem)
  const covered = problem.transactions.filter(entry => entry.statement).length

  async function run(action) {
    setBusy(true)
    setError(null)
    try {
      await action()
    } catch (e) {
      setError(e?.message || 'The statement could not be read.')
    } finally {
      setBusy(false)
    }
  }

  const readFiles = picked => run(async () => {
    for (const file of picked) {
      const result = await api.readDataProblemStatement(problem.id, file)
      onChanged(result)
      setRead(prev => [...prev.filter(other => other.name !== file.name), { name: file.name, covered: result.covered }])
    }
  })

  const clear = () => run(async () => {
    onChanged(await api.clearDataProblemStatements(problem.id))
    setRead([])
  })

  return (
    <AppDialog
      title="Statement evidence"
      description="A statement from the bank, card company or payment service that holds the account shows what the source should have sent. The lines that show it go in the report, and the file is not kept."
      width="min(860px, 100%)"
      onClose={onClose}
      error={error}
      actions={
        <>
          {covered > 0 ? <Button variant="secondary" onClick={clear} disabled={busy}>Clear</Button> : null}
          <Button onClick={onClose} disabled={busy}>Done</Button>
        </>
      }
    >
      <div style={{ display: 'grid', gap: 14, fontSize: 13 }}>
        <div role="status" style={{ display: 'grid', gap: 4 }}>
          <div style={{ fontWeight: 600, color: needed.length ? undefined : 'var(--success)' }}>
            {needed.length ? `${covered} of ${total} covered by a statement` : 'Every transaction is covered by a statement'}
          </div>
          {needed.length ? <div>Statements still needed:</div> : null}
          {needed.map(({ account, days }) => (
            <div key={account} style={{ paddingLeft: 12 }}>{account}: {days.map(formatDate).join('; ')}</div>
          ))}
        </div>
        {needed.length || read.length ? (
          <DropZone onFiles={readFiles} pickerId="statement-evidence" accept=".pdf,.csv,.txt,.ofx,.qfx" multiple disabled={busy} padding="18px 16px">
            <BusyLabel busy={busy} busyLabel="Reading…">Choose or drop statements (PDF, CSV, OFX or text)</BusyLabel>
          </DropZone>
        ) : null}
        {read.length ? (
          <div style={{ display: 'grid', gap: 2, color: 'var(--muted)', overflowWrap: 'anywhere' }}>
            {read.map(file => (
              <div key={file.name}>{file.name}: {file.covered ? `covers ${file.covered}` : 'covers none of these transactions'}</div>
            ))}
          </div>
        ) : null}
        {problem.transactions.map(entry => <TransactionVerdict key={entry.id} kind={problem.kind} entry={entry} />)}
      </div>
    </AppDialog>
  )
}

// One transaction as it was sent, what the statement makes of it, and the lines that show it.
function TransactionVerdict({ kind, entry }) {
  const { text, tone } = statementText(kind, entry)
  const lines = entry.statement?.lines || []
  return (
    <section aria-label={`${entry.description} ${formatDate(entry.date)}`}
      style={{ display: 'grid', gap: 6, borderTop: '1px solid var(--border)', paddingTop: 10 }}>
      <div style={{ display: 'flex', gap: 12, alignItems: 'baseline' }}>
        <span style={{ whiteSpace: 'nowrap' }}>{formatDate(entry.date)}</span>
        <span style={{ flex: 1, fontWeight: 600, overflowWrap: 'anywhere' }}>{entry.description}</span>
        <span style={{ fontVariantNumeric: 'tabular-nums', whiteSpace: 'nowrap', color: getTransactionAmountColor(entry.amount) }}>
          {formatTransactionAmount(entry.amount)}
        </span>
      </div>
      <div style={{ display: 'flex', gap: 12, alignItems: 'baseline' }}>
        <span style={{ flex: 1, color: TONE_COLORS[tone] }}>{text}</span>
        <span style={{ color: 'var(--muted)', fontSize: 12 }}>{entry.account_name}</span>
      </div>
      {lines.length ? (
        <div style={{ display: 'grid', gap: 4, paddingLeft: 12 }}>
          <div style={{ color: 'var(--muted)', fontSize: 12 }}>The statement shows</div>
          {lines.map((line, index) => (
            <div key={index} className="ui-selectable" title={line.page ? `Page ${line.page}` : undefined}
              style={{ fontFamily: 'monospace', fontSize: 12, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{line.text}</div>
          ))}
        </div>
      ) : null}
    </section>
  )
}
