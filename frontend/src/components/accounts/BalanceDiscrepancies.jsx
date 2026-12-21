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
 * `onError(title, error)` reports a write that failed: it is raised by the caller, because these lines often
 * sit in a tooltip that closes as the pointer leaves it. `onOpen`, where given, makes each line show the
 * transactions that can explain it.
 */
export default function BalanceDiscrepancies({ accountId, discrepancies, onChanged, onError, onOpen = null }) {
  if (!discrepancies?.length) return null
  async function act(write, failureTitle) {
    try {
      await write()
    } catch (error) {
      onError(failureTitle, error)
      return
    }
    onChanged()
  }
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
            onClick={() => act(() => api.dismissBalanceDiscrepancy(accountId, item.since), 'Could not dismiss the difference')}
          >
            ×
          </IconButton>
        </div>
      ))}
      <div>
        <Button
          variant="secondary"
          size="compact"
          onClick={() => act(
            () => api.updateAccount(accountId, { skip_balance_reconcile: true }),
            'Could not disable the reconciliation check',
          )}
        >
          Disable reconciliation check for this account
        </Button>
      </div>
    </>
  )
}
