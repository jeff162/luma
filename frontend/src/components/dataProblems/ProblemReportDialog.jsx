// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState } from 'react'
import { api, saveBlob } from '../../lib/api.js'
import { problemFilename } from '../../lib/dataProblems.js'
import { useFlash } from '../../lib/useFlash.js'
import { localIsoDate } from '../../lib/utils.js'
import { Button, getFormControlStyle, BusyLabel } from '../ui.jsx'
import FloatingDialog from '../FloatingDialog.jsx'

// The text of a report to a source, edited before it is sent. Luma does not send it; *Mark as reported*
// keeps the text as edited, so there is a record of what the source was told. `entryIds` are the transactions
// it covers.
export default function ProblemReportDialog({ problem, entryIds, initialText, onReported, onClose }) {
  const [text, setText] = useState(initialText)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState(null)
  const [copied, flashCopied] = useFlash()

  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      flashCopied(true)
    } catch {
      setError('The report could not be copied. Select the text and copy it, or download it.')
    }
  }

  async function markReported() {
    setSaving(true)
    setError(null)
    try {
      onReported(await api.setDataProblemStatus(problem.id, { status: 'reported', text, entry_ids: entryIds }))
    } catch (e) {
      setError(e?.message || 'The problem could not be marked as reported.')
      setSaving(false)
    }
  }

  return (
    <FloatingDialog
      panelKey="ui.dataProblemReport.panel"
      title={`Report to ${problem.source_name || 'the source'}`}
      description="Luma does not send it. Edit it here, then copy or download it."
      onClose={onClose}
      width={720}
      height={600}
      stackIndex={1}
      error={error}
      bodyStyle={{ height: '100%', boxSizing: 'border-box', alignContent: 'stretch' }}
      actions={
        <>
          <Button variant="secondary" onClick={copy}>{copied ? 'Copied' : 'Copy'}</Button>
          <Button
            variant="secondary"
            onClick={() => saveBlob(new Blob([text], { type: 'text/plain' }), problemFilename('data-problem-report', problem, localIsoDate()))}
          >Download</Button>
          <Button onClick={markReported} disabled={saving}><BusyLabel busy={saving} busyLabel="Saving…">Mark as reported</BusyLabel></Button>
        </>
      }
    >
      <textarea
        value={text}
        onChange={e => setText(e.target.value)}
        aria-label="Report text"
        spellCheck={false}
        style={{ ...getFormControlStyle(), cursor: 'text', width: '100%', height: '100%', minHeight: 240, boxSizing: 'border-box', resize: 'none', fontFamily: 'monospace', fontSize: 12, lineHeight: 1.5 }}
      />
    </FloatingDialog>
  )
}
