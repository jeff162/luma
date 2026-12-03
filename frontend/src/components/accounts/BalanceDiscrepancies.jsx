// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { api } from '../../lib/api.js'
import { describeDiscrepancy } from '../../lib/balanceTotals.js'
import { LinkButton } from '../ui.jsx'

/*
 * The places an account's stated balances stopped reconciling with its transactions, each with its own
 * Dismiss, wherever an account's figures are shown: the account's page, the Accounts page's balance column
 * and the Balances table. "Don't check" is for a source that sends only some of an account's transactions,
 * so the difference will never close; the account's ⋯ menu turns it back on. `onChanged` re-reads whatever
 * shows them. `onOpen`, where given, makes each line open the month it began in.
 */
export default function BalanceDiscrepancies({ accountId, discrepancies, onChanged, onOpen = null }) {
  if (!discrepancies?.length) return null
  return discrepancies.map(item => (
    <div key={item.since}>
      {onOpen ? (
        <LinkButton onClick={() => onOpen(item)} style={{ textAlign: 'left' }}>{describeDiscrepancy(item)}</LinkButton>
      ) : describeDiscrepancy(item)}
      <div style={{ marginTop: 2, display: 'inline-flex', flexWrap: 'wrap', gap: 12 }}>
        <LinkButton onClick={() => api.dismissBalanceDiscrepancy(accountId, item.since).then(onChanged).catch(() => { })}>
          Dismiss
        </LinkButton>
        <LinkButton onClick={() => api.updateAccount(accountId, { skip_balance_reconcile: true }).then(onChanged).catch(() => { })}>
          Don&apos;t check this account
        </LinkButton>
      </div>
    </div>
  ))
}
