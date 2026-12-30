// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api } from '../../lib/api.js'
import { DATA_PROBLEMS_ROUTE, PROBLEM_KINDS } from '../../lib/dataProblems.js'
import { formatAmountInput } from '../../lib/displayFormat.js'
import { DIRECTIONS, signedAmount } from '../../lib/manualTransaction.js'
import { formatTransactionAmount } from '../../lib/moneyDisplay.js'
import { formatDate } from '../../lib/utils.js'
import { getTxnMerchantLabel } from '../TransactionRow.jsx'
import { AppDialog, Button, FormLabel, Input, SegmentedToggle, getFormControlStyle, BusyLabel } from '../ui.jsx'

const ID_LINES = {
  extra: { label: 'The provider’s transaction ids, one a line', example: 'TRN-1234' },
  wrong_date: { label: 'One a line: the provider’s transaction id, then the correct date', example: 'TRN-1234 2026-03-04' },
  wrong_amount: { label: 'One a line: the provider’s transaction id, then the correct amount without a sign', example: 'TRN-1234 42.17' },
}

/*
 * Listing a transaction as wrong data from its source: what is wrong, and the right value where there is
 * one. With `txn` it is about that row; without, it takes the provider's ids, one a line, for several at
 * once or for one set aside as a duplicate, which has no row to start from. `onListed` receives the server's answer and closes the
 * dialog's job for a host already showing the list; without it the dialog says where the problem went.
 */
export default function ReportDataProblemDialog({ txn = null, onListed, onClose }) {
  const navigate = useNavigate()
  const [kind, setKind] = useState('extra')
  const [ids, setIds] = useState('')
  const [rightDate, setRightDate] = useState(txn?.date || '')
  const [direction, setDirection] = useState(txn && txn.amount < 0 ? 'in' : 'out')
  const [magnitude, setMagnitude] = useState(txn ? formatAmountInput(Math.abs(txn.amount), { cents: true }) : '')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState(null)
  const [listed, setListed] = useState(false)

  const amount = signedAmount(magnitude, direction)
  const ready = txn
    ? (kind !== 'wrong_date' || rightDate) && (kind !== 'wrong_amount' || amount !== null)
    : !!ids.trim()

  async function submit() {
    if (!ready || saving) return
    setSaving(true)
    setError(null)
    try {
      const result = !txn ? await api.reportDataProblemsById({ kind, text: ids }) : await api.reportDataProblem({
        kind,
        txn_id: txn.id,
        expected_date: kind === 'wrong_date' ? rightDate : null,
        expected_amount: kind === 'wrong_amount' ? amount : null,
      })
      if (onListed) onListed(result)
      else setListed(true)
    } catch (e) {
      setError(e?.message || 'The problem could not be added.')
    } finally {
      setSaving(false)
    }
  }

  if (listed) {
    return (
      <AppDialog
        title="Data problem added"
        description="It is listed in Data problems, on the Import page, with the report for the source."
        onClose={onClose}
        actions={
          <>
            <Button variant="secondary" onClick={onClose}>Close</Button>
            <Button onClick={() => { onClose(); navigate(DATA_PROBLEMS_ROUTE) }}>Open Data problems</Button>
          </>
        }
      />
    )
  }

  return (
    <AppDialog
      title={txn ? 'Report a data problem' : 'Add by id'}
      description={txn
        ? `${getTxnMerchantLabel(txn)}, ${formatDate(txn.date)}, ${formatTransactionAmount(txn.amount)}`
        : 'For several transactions at once, or one that is not in the ledger, such as one set aside as a duplicate.'}
      onClose={onClose}
      error={error}
      actions={
        <>
          <Button variant="secondary" onClick={onClose} disabled={saving}>Cancel</Button>
          <Button onClick={submit} disabled={!ready || saving}><BusyLabel busy={saving} busyLabel="Adding…">Add</BusyLabel></Button>
        </>
      }
    >
      <div style={{ display: 'grid', gap: 14 }}>
        <div style={{ justifySelf: 'start' }}>
          <SegmentedToggle value={kind} onChange={setKind} options={PROBLEM_KINDS.map(({ value, label }) => ({ value, label }))} ariaLabel="What is wrong" />
        </div>
        {txn ? null : (
          <div>
            <FormLabel htmlFor="data-problem-ids">{ID_LINES[kind].label}</FormLabel>
            <textarea
              id="data-problem-ids"
              value={ids}
              onChange={e => setIds(e.target.value)}
              placeholder={ID_LINES[kind].example}
              spellCheck={false}
              rows={6}
              style={{ ...getFormControlStyle(), cursor: 'text', width: '100%', boxSizing: 'border-box', resize: 'vertical', fontFamily: 'monospace', fontSize: 12, lineHeight: 1.5 }}
            />
          </div>
        )}
        {txn && kind === 'wrong_date' ? (
          <div>
            <FormLabel htmlFor="data-problem-date">Correct date</FormLabel>
            <input id="data-problem-date" type="date" value={rightDate} onChange={e => setRightDate(e.target.value)} style={getFormControlStyle()} />
          </div>
        ) : null}
        {txn && kind === 'wrong_amount' ? (
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <SegmentedToggle value={direction} onChange={setDirection} options={DIRECTIONS} ariaLabel="Direction" />
            <Input value={magnitude} onChange={setMagnitude} inputMode="decimal" aria-label="Correct amount" style={{ width: 120, textAlign: 'right' }} />
            <span style={{ fontSize: 12.5, color: 'var(--muted)' }}>
              {amount === null ? 'Enter the correct amount' : `Correct amount: ${formatTransactionAmount(amount)}`}
            </span>
          </div>
        ) : null}
        <div style={{ fontSize: 12, color: 'var(--muted)', lineHeight: 1.5 }}>Nothing in the ledger changes.</div>
      </div>
    </AppDialog>
  )
}
