// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { formatMoneyMagnitude } from './moneyDisplay.js'

/*
 * What to tell the user after a source changed a transaction's amount and its split or reimbursement claims
 * no longer fit (docs/data-model.md -> When a source revises the amount).
 *
 * The new amount is left out: it can move again before anyone looks, and it is already on screen.
 */

// The notice on the transaction: `{ text, lines }`, or null where there is nothing to say.
export function transactionAmountChange(txn) {
  const change = txn?.needs_review ? txn.amount_change : null
  if (!change) return null
  const was = formatMoneyMagnitude(change.from)
  const claims = (change.claims || []).map(claim => (
    `${claim.counterparty || 'An unnamed reimbursement'} claimed ${formatMoneyMagnitude(claim.amount)}`
  ))
  switch (change.outcome) {
    case 'unallocated':
      return { text: `The amount was ${was} when this was split. The difference is uncategorized.`, lines: [] }
    case 'split_removed':
      return {
        text: `The amount was ${was} when this was split. The split no longer fit and was removed. It held:`,
        lines: [
          ...(change.parts || []).map(part => (
            [part.category || 'Uncategorized', part.label, formatMoneyMagnitude(part.amount)].filter(Boolean).join(' · ')
          )),
          ...claims,
        ],
      }
    case 'claims_released':
      return { text: `The amount was ${was}. What reimbursements claimed no longer fit and was removed:`, lines: claims }
    case 'record_reopened':
      return { text: `The amount was ${was} when its reimbursement was completed. The reimbursement was reopened.`, lines: [] }
    default:
      return null
  }
}

// One line on the reimbursement for each of its transactions this happened to.
export function reimbursementAmountChange(change) {
  const was = `${change.payee || 'A transaction'} was ${formatMoneyMagnitude(change.from)}`
  const reopened = 'This reimbursement was reopened, and what completing it moved stays where it is.'
  if (change.released != null) {
    const removed = `${was}. Its amount changed, and the ${formatMoneyMagnitude(change.released)} claimed here no longer fit and was removed.`
    return change.reopened ? `${removed} ${reopened}` : removed
  }
  return `${was} when this was completed. ${reopened}`
}
