// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback, useState } from 'react'
import { api, saveBlob } from '../../lib/api.js'
import { useVaultGateContext } from '../../contexts/VaultGateContext.jsx'
import {
  kindTitle, lacksEvidence, ledgerStatusOf, problemFilename, reportBlocked, reportedDay, resultText, statusOf,
} from '../../lib/dataProblems.js'
import { formatTransactionAmount, getTransactionAmountColor } from '../../lib/moneyDisplay.js'
import { txnMutations } from '../../lib/txnMutations.js'
import { useViewLoad } from '../../lib/useViewLoad.js'
import { formatDate, formatTimestamp, localIsoDate } from '../../lib/utils.js'
import FeatureExplainer from '../../help/FeatureExplainer.jsx'
import FloatingDialog from '../FloatingDialog.jsx'
import { AppDialog, Button, EmptyState, LinkButton, LoadFailed, RefreshButton, Spinner, Tooltip } from '../ui.jsx'
import ChooseReportedDialog from './ChooseReportedDialog.jsx'
import ProblemReportDialog from './ProblemReportDialog.jsx'
import ReportDataProblemDialog from './ReportDataProblemDialog.jsx'
import SentReportDialog from './SentReportDialog.jsx'
import StatementEvidenceDialog from './StatementEvidenceDialog.jsx'

const TONE_COLORS = { warning: 'var(--warning)', success: 'var(--success)', muted: 'var(--muted)' }

const ROW_GRID = {
  display: 'grid', gridTemplateColumns: '84px 92px minmax(0, 1fr) auto', columnGap: 10, alignItems: 'baseline',
}

function StatusChip({ about, status: { label, tone }, on = null }) {
  const color = TONE_COLORS[tone]
  return (
    <span style={{
      padding: '1px 8px', borderRadius: 999, fontSize: 12, color, whiteSpace: 'nowrap',
      background: `color-mix(in srgb, ${color} 14%, var(--surface2))`,
    }}>{about}: {label.toLowerCase()}{on ? ` ${formatDate(on)}` : ''}</span>
  )
}

function ValueRow({ label, values }) {
  return (
    <div style={ROW_GRID}>
      <span style={{ color: 'var(--muted)', fontSize: 12 }}>{label}</span>
      <span style={{ whiteSpace: 'nowrap' }}>{values.date ? formatDate(values.date) : ''}</span>
      <span style={{ overflowWrap: 'anywhere' }}>{values.description}</span>
      <span style={{ fontVariantNumeric: 'tabular-nums', whiteSpace: 'nowrap', color: values.amount == null ? undefined : getTransactionAmountColor(values.amount) }}>
        {values.amount == null ? '' : formatTransactionAmount(values.amount)}
      </span>
    </div>
  )
}

const BALANCE_TEXT = {
  explains: 'Without the extra transactions here, the account reconciles with its stated balances.',
  reduces: 'Without the extra transactions here, the account is closer to its stated balances.',
}

function RecordView({ title, record }) {
  return (
    <div style={{ display: 'grid', gap: 4, minWidth: 0 }}>
      <div style={{ fontSize: 12, color: 'var(--muted)' }}>{title}</div>
      <pre className="ui-selectable" style={{
        margin: 0, padding: 10, borderRadius: 8, border: '1px solid var(--border)', background: 'var(--surface)',
        fontSize: 11.5, lineHeight: 1.5, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere',
      }}>{JSON.stringify(record, null, 2)}</pre>
    </div>
  )
}

// One wrong transaction: as it was received, beside what is right, then what the last check said and what
// can be done about it.
function ProblemTransaction({ problem, entry, busy, onRemove, onDismiss, onCorrect, onUpdate, onAdd, onDropAdded }) {
  const missing = problem.kind === 'missing'
  const [showData, setShowData] = useState(false)
  const result = resultText(problem.kind, entry)
  const sentDiffers = entry.sent && ['changed', 'fixed'].includes(entry.result)
  const ledgerNote = entry.ledger === 'live' && ['wrong_date', 'wrong_amount'].includes(problem.kind)
    ? (entry.ledger_right ? 'Corrected in the ledger' : null)
    : (missing ? { live: 'Added to the ledger by hand' } : { trash: 'Removed from the ledger', gone: 'Not in the ledger' })[entry.ledger]
  return (
    <div style={{ display: 'grid', gap: 4, borderTop: '1px solid var(--border)', paddingTop: 10 }}>
      <ValueRow label={{ extra: 'Extra', missing: 'Missing' }[problem.kind] || 'Received'} values={entry} />
      {entry.beside ? <ValueRow label="Real" values={entry.beside} /> : null}
      {entry.expected_date ? <ValueRow label="Correct" values={{ date: entry.expected_date }} /> : null}
      {entry.expected_amount != null ? <ValueRow label="Correct" values={{ amount: entry.expected_amount }} /> : null}
      {sentDiffers ? <ValueRow label="Now sent" values={entry.sent} /> : null}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 12px', fontSize: 12, color: 'var(--muted)' }}>
        {[entry.account_name, ledgerNote, result].filter(Boolean).map(text => <span key={text}>{text}</span>)}
      </div>
      {entry.in_ledger_twice ? (
        <div style={{ color: 'var(--warning)' }}>The source has now sent this, so the ledger has it twice.</div>
      ) : null}
      {entry.balance ? <div style={{ fontSize: 12, color: 'var(--muted)' }}>{BALANCE_TEXT[entry.balance]}</div> : null}
      {entry.correct_blocked ? <div style={{ color: 'var(--warning)' }}>{entry.correct_blocked}</div> : null}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center', marginTop: 2 }}>
        {entry.can_correct && !entry.correct_blocked ? (
          <Button size="compact" variant="secondary" disabled={busy} onClick={onCorrect}
            title="Gives the transaction the correct value">Correct in ledger</Button>
        ) : null}
        {entry.can_update ? (
          <Button size="compact" variant="secondary" disabled={busy} onClick={onUpdate}
            title="Writes the source’s values onto the transaction">Use the values now sent</Button>
        ) : null}
        {problem.kind === 'extra' && entry.ledger === 'live' ? (
          <Button size="compact" variant="secondary" disabled={busy} onClick={onRemove}
            title="Moves it to the Trash, and later syncs leave it out">Remove from ledger</Button>
        ) : null}
        {entry.can_add ? (
          <Button size="compact" variant="secondary" disabled={busy} onClick={onAdd}
            title="Enters it by hand, until the source sends it">Add to ledger</Button>
        ) : null}
        {entry.in_ledger_twice ? (
          <Button size="compact" variant="secondary" disabled={busy} onClick={onDropAdded}
            title="Moves the one added by hand to the Trash. Its category, notes and tags go to the one sent">Keep the one sent</Button>
        ) : null}
        {/* Once the ledger is right, what is left is the source, and Close ends that. */}
        {!entry.ledger_right && (missing ? entry.result : problem.status) !== 'fixed' ? (
          <Button size="compact" variant="secondary" disabled={busy} onClick={onDismiss}
            title={missing
              ? 'Takes it off this list. The ledger does not change, and data validation does not raise it again'
              : 'Takes it off this list. It stays in the ledger and is not listed again'}>Dismiss</Button>
        ) : null}
        {entry.has_record ? (
          <LinkButton onClick={() => setShowData(v => !v)} style={{ fontSize: 12 }}>
            {showData ? 'Hide the original data' : 'Show the original data'}
          </LinkButton>
        ) : null}
      </div>
      {showData ? (
        <div style={{ display: 'grid', gap: 8, gridTemplateColumns: entry.beside?.has_record ? 'repeat(auto-fit, minmax(240px, 1fr))' : '1fr' }}>
          <RecordView title={{ extra: 'Extra', missing: entry.other_side ? 'The other side of the transfer' : 'In the file' }[problem.kind] || 'As first received'} record={entry.record} />
          {entry.beside?.has_record ? <RecordView title="Real" record={entry.beside.record} /> : null}
        </div>
      ) : null}
    </div>
  )
}

function ProblemCard({ problem, busy, on }) {
  const history = [
    ['Listed', problem.created_at], ['Reported', problem.reported_at],
    ['Said to be fixed', problem.claimed_fixed_at], ['Last checked', problem.last_checked_at],
  ].filter(([, at]) => at)
  const name = `${kindTitle(problem.kind)} from ${problem.source_name || 'an unknown source'}`
  const blocked = reportBlocked(problem)
  const covered = problem.transactions.filter(entry => entry.statement).length
  return (
    <section aria-label={problem.ticket ? `${name}, ticket ${problem.ticket}` : name} style={{
      display: 'grid', gap: 10, border: '1px solid var(--border)', borderRadius: 10, padding: 14,
      background: 'var(--surface2)', fontSize: 13,
    }}>
      <div style={{ display: 'grid', gap: 4 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <span style={{ fontWeight: 600, fontSize: 14 }}>{kindTitle(problem.kind)}</span>
          <StatusChip about="Ledger" status={ledgerStatusOf(problem)} />
          <StatusChip about={problem.source_name || 'Unknown source'} status={statusOf(problem)}
            on={problem.status === 'reported' && problem.reported_at ? reportedDay(problem.reported_at) : null} />
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '2px 14px', fontSize: 12, color: 'var(--muted)' }}>
          {problem.ticket ? <span className="ui-selectable" style={{ overflowWrap: 'anywhere' }}>Ticket {problem.ticket}</span> : null}
          {history.map(([label, at]) => <span key={label}>{label} {at.length === 10 ? formatDate(at) : formatTimestamp(at)}</span>)}
        </div>
        {problem.still_wrong_at ? (
          <div style={{ color: 'var(--warning)' }}>Said to be fixed, but the source still sends the wrong data.</div>
        ) : null}
        {problem.can_check ? null : (
          <div style={{ fontSize: 12, color: 'var(--muted)' }}>
            {problem.from_connection
              ? 'There is no connection left to check, so this is closed by hand.'
              : 'A file cannot be checked again, so this is closed by hand.'}
          </div>
        )}
      </div>
      {problem.transactions.map(entry => (
        <ProblemTransaction key={entry.id} problem={problem} entry={entry} busy={busy}
          onRemove={() => on.remove(problem, entry)} onDismiss={() => on.dismiss(problem, entry)} onUpdate={() => on.update(problem, entry)}
          onCorrect={() => on.correct(problem, entry)}
          onAdd={() => on.add(problem, entry)} onDropAdded={() => on.dropAdded(problem, entry)} />
      ))}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, borderTop: '1px solid var(--border)', paddingTop: 10 }}>
        {problem.can_check ? (
          <Button size="compact" variant="secondary" disabled={busy} onClick={() => on.check(problem)}>
            {lacksEvidence(problem) ? 'Get the provider’s data' : 'Check now'}
          </Button>
        ) : null}
        <Button size="compact" variant="secondary" disabled={busy} onClick={() => on.statement(problem)}>
          {covered ? `Statement (${covered} of ${problem.transactions.length})…` : 'Statement…'}
        </Button>
        <Tooltip content={blocked} describeTrigger>
          <Button size="compact" variant="secondary" disabled={busy || !!blocked} onClick={() => on.report(problem)}>Generate problem report…</Button>
        </Tooltip>
        <Button size="compact" variant="secondary" disabled={busy} onClick={() => on.sentReport(problem)}>
          {problem.reported_at ? 'Report details…' : 'Already reported…'}
        </Button>
        {problem.status === 'reported' ? (
          <Button size="compact" variant="secondary" disabled={busy} onClick={() => on.claimedFixed(problem)}
            title="The source says it is fixed. The next check confirms or contradicts it">Said to be fixed</Button>
        ) : null}
        <Button size="compact" variant="secondary" disabled={busy} style={{ marginLeft: 'auto' }} onClick={() => on.close(problem)}>Close…</Button>
      </div>
    </section>
  )
}

function CloseProblemDialog({ problem, onClosed, onCancel }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [saved, setSaved] = useState(false)
  const missing = problem.kind === 'missing'
  const added = missing && problem.transactions.some(entry => entry.ledger === 'live' && entry.result !== 'fixed')

  async function run(action) {
    setBusy(true)
    setError(null)
    try {
      await action()
    } catch (e) {
      setError(e?.message || 'That did not work.')
    } finally {
      setBusy(false)
    }
  }

  const download = () => run(async () => {
    const { text } = await api.getDataProblemSummary(problem.id)
    saveBlob(new Blob([text], { type: 'text/plain' }), problemFilename('data-problem-summary', problem, localIsoDate()))
    setSaved(true)
  })

  return (
    <AppDialog
      title="Close this data problem?"
      description={`Its data, statement lines and report are deleted. The ledger does not change, and the same transactions are not listed again.`}
      onClose={onCancel}
      error={error}
      status={saved ? 'The summary was downloaded.' : null}
      actions={
        <>
          <Button variant="secondary" onClick={onCancel} disabled={busy}>Cancel</Button>
          <Button variant="secondary" onClick={download} disabled={busy}>Download a summary</Button>
          <Button variant="danger" onClick={() => run(async () => onClosed(await api.closeDataProblem(problem.id)))} disabled={busy}>Close the problem</Button>
        </>
      }
    >
      {added ? (
        <div style={{ color: 'var(--warning)', fontSize: 13 }}>
          A transaction added by hand has not been sent by the source yet. If it is sent after this is closed, the
          ledger will have it twice.
        </div>
      ) : null}
    </AppDialog>
  )
}

/*
 * Wrong data from connections and files, followed until the source is right (`docs/data-model.md` → *Data
 * problems*). Opened from the Import page and from Tasks. One list rather than one per connection, because a
 * file source and a removed connection have no card to hang theirs on.
 */
export default function DataProblemsDialog({ onClose }) {
  const { withVaultOpen } = useVaultGateContext()
  const [problems, setProblems] = useState(null)
  const load = useCallback(async () => { setProblems((await api.getDataProblems()).problems) }, [])
  const { error: loadError, busy: loading, reload } = useViewLoad(load, { view: 'Data problems' })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [status, setStatus] = useState(null)
  // The dialog open over the list: { type: 'add' | 'choose' | 'report' | 'sent' | 'statement' |
  // 'close', problem, text, entryIds }.
  const [open, setOpen] = useState(null)

  // Run one action and take the list it answers with. `done` is what to say once it has landed.
  async function act(request, done = null) {
    setBusy(true)
    setError(null)
    setStatus(null)
    try {
      const result = await request()
      if (result?.problems) setProblems(result.problems)
      setStatus(typeof done === 'function' ? done(result) : done)
    } catch (e) {
      setError(e?.message || 'That did not work.')
    } finally {
      setBusy(false)
    }
  }

  // A child dialog's own request succeeded: take its list and close it.
  const settle = message => result => {
    setProblems(result.problems)
    setOpen(null)
    setError(null)
    setStatus(message)
  }

  async function writeReport(problem, entryIds) {
    const { text } = await api.getDataProblemReport(problem.id, entryIds)
    setOpen({ type: 'report', problem, text, entryIds })
  }

  const on = {
    remove: (p, e) => act(() => txnMutations.removeDataProblemRow(p.id, e.id), 'Moved to the Trash. Later syncs leave it out.'),
    dismiss: (p, e) => act(() => api.callDataProblemFine(p.id, e.id),
      p.kind === 'missing' ? 'Taken off the list, and not raised again.' : 'It stays in the ledger and is not listed again.'),
    correct: (p, e) => act(() => txnMutations.correctDataProblemRow(p.id, e.id), 'Corrected in the ledger.'),
    add: (p, e) => act(() => txnMutations.addMissingTransaction(p.id, e.id), 'Added to the ledger.'),
    dropAdded: (p, e) => act(() => txnMutations.dropAddedCopy(p.id, e.id), 'The one added by hand is in the Trash.'),
    update: (p, e) => act(() => txnMutations.updateDataProblemRow(p.id, e.id), 'The transaction now has the source’s values.'),
    claimedFixed: p => act(() => api.setDataProblemStatus(p.id, { status: 'claimed_fixed' }),
      'The next check confirms or contradicts it.'),
    check: p => act(() => withVaultOpen(() => api.checkDataProblem(p.id)), result => {
      const now = result.problems.find(other => other.id === p.id)
      if (!now) return null
      if (now.status === 'fixed') return 'The source now sends the correct data.'
      return now.transactions.every(e => e.result === 'unknown')
        ? 'The provider’s answer did not cover these transactions, so nothing could be concluded.'
        : 'Checked. The result is shown with each transaction.'
    }),
    report: p => (p.transactions.length > 1
      ? setOpen({ type: 'choose', problem: p })
      : act(() => writeReport(p, p.transactions.map(e => e.id)))),
    sentReport: p => setOpen({ type: 'sent', problem: p }),
    statement: p => setOpen({ type: 'statement', problem: p }),
    close: p => setOpen({ type: 'close', problem: p }),
  }

  return (
    <>
      <FloatingDialog
        panelKey="ui.dataProblems.panel"
        title="Data problems"
        help={<FeatureExplainer topic="data-problems" placement="bottom-left" />}
        refresh={<RefreshButton onRefresh={reload} loading={loading} />}
        description="Transactions a connection or file sent wrong or left out. Resolve each in the ledger, and report it to the source."
        onClose={onClose}
        width={760}
        height={620}
        error={error}
        status={status}
        actions={
          <>
            <Button variant="secondary" onClick={() => setOpen({ type: 'add' })}>Add by id…</Button>
            <Button variant="secondary" onClick={onClose}>Close</Button>
          </>
        }
      >
        {problems === null
          ? (loadError ? <LoadFailed what="Data problems" onRetry={reload} /> : loading ? <Spinner /> : null)
          : problems.length === 0
            ? <EmptyState message="No data problems." />
            : problems.map(problem => <ProblemCard key={problem.id} problem={problem} busy={busy} on={on} />)}
      </FloatingDialog>
      {open?.type === 'add' ? (
        <ReportDataProblemDialog onListed={settle('Added.')} onClose={() => setOpen(null)} />
      ) : null}
      {open?.type === 'choose' ? (
        <ChooseReportedDialog problem={open.problem} onChosen={ids => writeReport(open.problem, ids)} onClose={() => setOpen(null)} />
      ) : null}
      {open?.type === 'sent' ? (
        <SentReportDialog problem={open.problem}
          onSaved={settle(open.problem.reported_at ? 'Saved.' : 'Marked as reported.')} onClose={() => setOpen(null)} />
      ) : null}
      {open?.type === 'report' ? (
        <ProblemReportDialog problem={open.problem} entryIds={open.entryIds} initialText={open.text} onReported={settle('Marked as reported.')} onClose={() => setOpen(null)} />
      ) : null}
      {open?.type === 'statement' ? (
        <StatementEvidenceDialog problem={problems.find(p => p.id === open.problem.id) || open.problem}
          onChanged={result => setProblems(result.problems)} onClose={() => setOpen(null)} />
      ) : null}
      {open?.type === 'close' ? (
        <CloseProblemDialog problem={open.problem} onClosed={settle('Closed.')} onCancel={() => setOpen(null)} />
      ) : null}
    </>
  )
}
