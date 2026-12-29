// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// Wording and choices for data problems (`docs/data-model.md` → *Data problems*). The server holds the rules.

import { formatMoneyMagnitude } from './moneyDisplay.js'
import { formatDate, localIsoDate } from './utils.js'

export const DATA_PROBLEMS_ROUTE = '/import-export?problems=1'

// The kinds chosen for a transaction the source sent. A missing one is found by data validation instead.
export const PROBLEM_KINDS = [
  { value: 'extra', label: 'Extra transaction', title: 'Extra transactions' },
  { value: 'wrong_date', label: 'Wrong date', title: 'Wrong dates' },
  { value: 'wrong_amount', label: 'Wrong amount', title: 'Wrong amounts' },
]

const STATUSES = {
  found: { label: 'Not reported', tone: 'warning' },
  reported: { label: 'Reported', tone: 'muted' },
  claimed_fixed: { label: 'Said to be fixed', tone: 'muted' },
  fixed: { label: 'Fixed', tone: 'success' },
}

export function kindTitle(kind) {
  if (kind === 'missing') return 'Missing transactions'
  return PROBLEM_KINDS.find(k => k.value === kind)?.title || 'Wrong data'
}

// Where the source stands: whether it was told, and what came of it.
export function statusOf(problem) {
  return STATUSES[problem.status] || { label: problem.status, tone: 'muted' }
}

const LEDGER_DONE = { extra: 'removed', missing: 'added', wrong_date: 'corrected', wrong_amount: 'corrected' }

// Where the ledger stands, which does not wait for the source.
export function ledgerStatusOf(problem) {
  const left = problem.transactions.filter(entry => !entry.ledger_right).length
  return left ? { label: `${left} to resolve`, tone: 'warning' } : { label: LEDGER_DONE[problem.kind] || 'right', tone: 'success' }
}

// What the last check said about one transaction, or null before any check.
export function resultText(kind, entry) {
  if (kind === 'missing') return { fixed: 'Now sent', unchanged: 'Still not sent', unknown: 'Could not be checked' }[entry.result] || null
  switch (entry.result) {
    case 'fixed': return kind === 'extra' ? 'No longer sent' : 'Now sent correctly'
    case 'unchanged': return kind === 'extra' ? 'Still sent' : 'Still sent with the wrong value'
    case 'changed': return 'Now sent with other values'
    case 'gone': return 'No longer sent, and no corrected one was found'
    case 'unknown': return 'Could not be checked'
    default: return null
  }
}

// Whether the provider's own data is still missing for something a report has to quote.
export function lacksEvidence(problem) {
  return problem.transactions.some(entry => !entry.has_record)
}

// Why there can be no report yet, or null when there can. One transaction with its data is enough, since a
// report can cover some of them.
export function reportBlocked(problem) {
  if (problem.transactions.some(entry => entry.has_record)) return null
  if (problem.can_check) return 'The report quotes the provider’s own data. Get it first.'
  return problem.from_connection
    ? 'The provider’s data was never received, and there is no connection left to ask.'
    : 'The line from the file was not kept, so there is nothing to quote.'
}

// The local day a report was sent. The server holds a timestamp, or the day alone where the user gave it.
export function reportedDay(at) {
  return at.length === 10 ? at : localIsoDate(new Date(at))
}

// What the account's own statement makes of one transaction.
export function statementText(kind, entry) {
  switch (entry.statement?.verdict) {
    case 'wrong': return {
      tone: 'success',
      text: { extra: absentText(entry), wrong_date: 'The statement has the correct date', wrong_amount: 'The statement has the correct amount', missing: 'On the statement' }[kind],
    }
    case 'as_sent': return {
      tone: 'warning',
      text: {
        extra: 'The statement contains a matching transaction, so this may be genuine',
        wrong_date: 'The statement has the same date as the source, so this may not be wrong',
        wrong_amount: 'The statement has the same amount as the source, so this may not be wrong',
      }[kind],
    }
    default: return { tone: null, text: 'Needs evidence' }
  }
}

// An extra copy differs from the real transaction by as little as its cents, so both amounts are named.
function absentText(entry) {
  const absent = `No ${formatMoneyMagnitude(entry.amount)} on the statement`
  const real = entry.beside && entry.statement.sides?.find(side => side.line && side.sent?.id === entry.beside.txn_id)
  return real ? `${absent}, only the ${formatMoneyMagnitude(real.sent.amount)} matching the other transaction` : absent
}

// The day an extra transaction was sent for, or both where it was charged and posted on different ones.
export function daysOf(entry) {
  return [...new Set([entry.date, entry.posted_date || entry.date])].sort().map(formatDate).join(' and ')
}

// The accounts and days no statement covers yet, `[{ account, days }]`.
export function statementsNeeded(problem) {
  const byAccount = new Map()
  for (const entry of problem.transactions) {
    if (entry.statement) continue
    const account = entry.account_name || 'Unknown account'
    byAccount.set(account, (byAccount.get(account) || new Set()).add(entry.date))
  }
  return [...byAccount].map(([account, days]) => ({ account, days: [...days].sort() }))
}

export function problemFilename(prefix, problem, today) {
  const source = String(problem.source_name || 'source').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-|-$/g, '')
  return `${prefix}-${source}-${today}.txt`
}
