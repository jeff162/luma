// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api } from '../../lib/api.js'
import { DATA_PROBLEMS_ROUTE, statusOf } from '../../lib/dataProblems.js'
import { useViewLoad } from '../../lib/useViewLoad.js'
import { LinkButton } from '../ui.jsx'
import ReportDataProblemDialog from './ReportDataProblemDialog.jsx'

// A transaction's data problem, as a link to the list, or the link that reports one. `txn` is the whole
// transaction, never a split part.
export default function TransactionProblemLine({ txn }) {
  const navigate = useNavigate()
  const [reporting, setReporting] = useState(false)
  const load = useCallback(async () => ({ txnId: txn.id, problem: (await api.getTransactionDataProblem(txn.id)).problem }), [txn.id])
  const { data, error, reload } = useViewLoad(load, { view: 'Transaction data problem' })
  useEffect(() => {
    window.addEventListener('luma:data-mutated', reload)
    return () => window.removeEventListener('luma:data-mutated', reload)
  }, [reload])

  const known = data?.txnId === txn.id
  const problem = known ? data.problem : null
  // The line holds its place until the answer arrives, so the panel does not grow. Where none arrives,
  // reporting is still offered, and the server refuses a second report of the same transaction.
  const style = { fontSize: 12, justifySelf: 'start', textAlign: 'left', visibility: known || error ? 'visible' : 'hidden' }
  return (
    <>
      {problem ? (
        <LinkButton onClick={() => navigate(DATA_PROBLEMS_ROUTE)} style={style}>
          {`Data problem: ${statusOf(problem).label.toLowerCase()}${problem.ticket ? `, ticket ${problem.ticket}` : ''}`}
        </LinkButton>
      ) : (
        <LinkButton onClick={() => setReporting(true)} style={style}>Report a data problem…</LinkButton>
      )}
      {reporting ? <ReportDataProblemDialog txn={txn} onClose={() => setReporting(false)} /> : null}
    </>
  )
}
