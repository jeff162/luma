// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { formatTransactionAmount } from '../../lib/moneyDisplay.js'
import { formatDate } from '../../lib/utils.js'

// Which of a problem's transactions a report covers. `unavailable(entry)` is why one cannot be ticked, or null.
export default function TransactionChoice({ transactions, chosen, onChange, unavailable = () => null }) {
  function toggle(id) {
    const next = new Set(chosen)
    if (!next.delete(id)) next.add(id)
    onChange(next)
  }
  return (
    <div role="group" aria-label="Transactions in the report" style={{ display: 'grid', gap: 6, fontSize: 13 }}>
      {transactions.map(entry => {
        const reason = unavailable(entry)
        return (
          <label key={entry.id} style={{ display: 'flex', gap: 8, alignItems: 'baseline', cursor: reason ? 'default' : 'pointer' }}>
            <input type="checkbox" checked={chosen.has(entry.id)} disabled={!!reason} onChange={() => toggle(entry.id)} />
            <span style={{ whiteSpace: 'nowrap' }}>{formatDate(entry.date)}</span>
            <span style={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>
              {entry.description}
              {reason ? <span style={{ color: 'var(--muted)', fontSize: 12 }}> · {reason}</span> : null}
            </span>
            <span style={{ whiteSpace: 'nowrap', fontVariantNumeric: 'tabular-nums' }}>{formatTransactionAmount(entry.amount)}</span>
          </label>
        )
      })}
    </div>
  )
}
