// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState } from 'react'
import { api } from '../../lib/api.js'
import { reportedDay } from '../../lib/dataProblems.js'
import { localIsoDate } from '../../lib/utils.js'
import { AppDialog, Button, FormLabel, Input, getFormControlStyle, BusyLabel } from '../ui.jsx'
import TransactionChoice from './TransactionChoice.jsx'

/*
 * A report that was sent: its ticket, day and text. For a problem not yet marked reported it records one sent
 * outside Luma, about the transactions ticked. Otherwise it corrects what is recorded, and the status stays.
 */
export default function SentReportDialog({ problem, onSaved, onClose }) {
  const recorded = !!problem.reported_at
  const choosing = !recorded && problem.transactions.length > 1
  const today = localIsoDate()
  const firstDay = recorded ? reportedDay(problem.reported_at) : today
  const [chosen, setChosen] = useState(() => new Set(choosing ? [] : problem.transactions.map(e => e.id)))
  const [ticket, setTicket] = useState(problem.ticket || '')
  const [day, setDay] = useState(firstDay)
  const [text, setText] = useState(problem.report_text || '')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState(null)

  async function save() {
    setSaving(true)
    setError(null)
    const details = { text, ticket: ticket.trim() || null }
    try {
      onSaved(recorded
        // An unchanged day is left out, so the recorded time of day is kept.
        ? await api.editDataProblemReport(problem.id, { ...details, reported_on: day === firstDay ? null : day })
        : await api.setDataProblemStatus(problem.id, {
          ...details, status: 'reported', reported_on: day, entry_ids: [...chosen],
        }))
    } catch (e) {
      setError(e?.message || 'The report could not be saved.')
      setSaving(false)
    }
  }

  return (
    <AppDialog
      title={recorded ? 'Report details' : 'Already reported'}
      description={choosing
        ? 'For a report sent outside Luma. The transactions it covered are followed as a problem of their own, and the rest stay unreported.'
        : recorded ? null : 'For a report sent outside Luma.'}
      width="min(680px, 100%)"
      onClose={onClose}
      error={error}
      actions={
        <>
          <Button variant="secondary" onClick={onClose} disabled={saving}>Cancel</Button>
          <Button onClick={save} disabled={saving || !day || chosen.size === 0}><BusyLabel busy={saving} busyLabel="Saving…">{recorded ? 'Save' : 'Mark as reported'}</BusyLabel></Button>
        </>
      }
    >
      <div style={{ display: 'grid', gap: 14 }}>
        {choosing ? <TransactionChoice transactions={problem.transactions} chosen={chosen} onChange={setChosen} /> : null}
        <div style={{ display: 'flex', gap: 14, flexWrap: 'wrap' }}>
          <div style={{ flex: '1 1 240px' }}>
            <FormLabel htmlFor="data-problem-ticket">Ticket number</FormLabel>
            <Input id="data-problem-ticket" value={ticket} onChange={setTicket} maxLength={200} style={{ width: '100%' }} />
          </div>
          <div>
            <FormLabel htmlFor="data-problem-sent-on">Date sent</FormLabel>
            <input id="data-problem-sent-on" type="date" value={day} max={today} onChange={e => setDay(e.target.value)} style={getFormControlStyle()} />
          </div>
        </div>
        <div>
          <FormLabel htmlFor="data-problem-sent-text">Report text</FormLabel>
          <textarea
            id="data-problem-sent-text"
            value={text}
            onChange={e => setText(e.target.value)}
            spellCheck={false}
            rows={10}
            style={{ ...getFormControlStyle(), cursor: 'text', width: '100%', boxSizing: 'border-box', resize: 'vertical', fontFamily: 'monospace', fontSize: 12, lineHeight: 1.5 }}
          />
        </div>
      </div>
    </AppDialog>
  )
}
