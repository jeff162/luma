// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { api } from '../../lib/api.js'
import { describeDiscrepancy } from '../../lib/balanceTotals.js'
import { Button, IconButton, LinkButton } from '../ui.jsx'

/*
 * The places an account's stated balances stopped reconciling with its transactions, wherever an account's
 * figures are shown: the account's page, the Accounts page's balance column and the Balances table. Each
 * line has its own × to dismiss it. Disabling the check applies to the whole account, so it is offered once,
 * below them: it is for a source that sends only some of an account's transactions, so the difference will
 * never close, and the account's ⋯ menu turns it back on. `onChanged` re-reads whatever shows them.
 * `onOpen`, where given, makes each line show the transactions that can explain it.
 */
export default function BalanceDiscrepancies({ accountId, discrepancies, onChanged, onOpen = null }) {
  if (!discrepancies?.length) return null
  return (
    <>
      {discrepancies.map(item => (
        <div key={item.since} style={{ display: 'flex', alignItems: 'flex-start', gap: 8 }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            {onOpen ? (
              <LinkButton onClick={() => onOpen(item)} style={{ textAlign: 'left' }}>
                {describeDiscrepancy(item)}
              </LinkButton>
            ) : describeDiscrepancy(item)}
          </div>
          <IconButton
            size="compact"
            aria-label="Dismiss"
            onClick={() => api.dismissBalanceDiscrepancy(accountId, item.since).then(onChanged).catch(() => { })}
          >
            ×
          </IconButton>
        </div>
      ))}
      <div>
        <Button
          variant="secondary"
          size="compact"
          onClick={() => api.updateAccount(accountId, { skip_balance_reconcile: true }).then(onChanged).catch(() => { })}
        >
          Disable reconciliation check for this account
        </Button>
      </div>
    </>
  )
}
