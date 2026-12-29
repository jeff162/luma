// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// Wording and choices for data problems (`docs/data-model.md` → *Data problems*). The server holds the rules.

import { localIsoDate } from './utils.js'

export const DATA_PROBLEMS_ROUTE = '/import-export?problems=1'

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
  return PROBLEM_KINDS.find(k => k.value === kind)?.title || 'Wrong data'
}

export function statusOf(problem) {
  return STATUSES[problem.status] || { label: problem.status, tone: 'muted' }
}

// What the last check said about one transaction, or null before any check.
export function resultText(kind, entry) {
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
      text: { extra: 'Not on the statement', wrong_date: 'The statement has the right date', wrong_amount: 'The statement has the right amount' }[kind],
    }
    case 'as_sent': return {
      tone: 'warning',
      text: kind === 'extra' ? 'The statement has a transaction like this, so it may be genuine' : 'The statement has it as it was sent',
    }
    default: return { tone: null, text: 'No statement yet' }
  }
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
