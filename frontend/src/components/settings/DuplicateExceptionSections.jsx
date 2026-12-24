// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { api } from '../../lib/api.js'
import { Button, BusyLabel } from '../ui.jsx'
import { SettingsListFrame, SettingsListRow, SettingsListSection } from './SettingsListSection.jsx'
import { useSettingsList } from '../../lib/useSettingsList.js'
import { formatCurrency, formatDate } from '../../lib/utils.js'
import { notifyAccountsChanged } from '../../App.jsx'
import { accountLabel } from '../../lib/accountLabel.js'

/*
 * Transaction pairs the user judged "not the same charge" by clicking Keep on a flagged duplicate.
 *
 * Here for the same reason its account-level neighbour below is: the judgement is durable, it suppresses
 * detection for that pair from then on, and it can only have been made in passing — so it has to be
 * inspectable somewhere. The toast on Keep is the immediate escape hatch; this is the one for a decision
 * regretted later.
 *
 * Reopening is not destructive: it lifts the judgement *and* restores the finding, so the pair returns to
 * the duplicate report exactly as it was rather than waiting for some later scan to notice it again.
 */
const loadDismissedPairs = async () => (await api.getDismissedDuplicatePairs()).pairs || []

export function DismissedDuplicatePairsSection() {
  const list = useSettingsList(loadDismissedPairs)

  const side = (name, date, amount, account) => (
    <div style={{ fontSize: 13, minWidth: 0 }}>
      <span style={{ fontWeight: 600 }}>{name || 'Transaction'}</span>
      <span style={{ color: 'var(--muted)' }}>
        {' · '}{formatDate(String(date || '').slice(0, 10))}
        {' · '}{formatCurrency(amount)}
        {account ? ` · ${account}` : ''}
      </span>
    </div>
  )

  return (
    <SettingsListSection
      list={list}
      description={'Pairs you have said are two different charges rather than one recorded twice. Neither a later '
        + 'import nor a re-scan flags them again. Reopening one brings the finding back so it can be decided '
        + 'differently.'}
      emptyMessage="No duplicate pairs have been dismissed."
    >
      <SettingsListFrame>
        {list.items.map((pair, index) => {
          const key = `${pair.txn_id_low}:${pair.txn_id_high}`
          return (
            <SettingsListRow key={key} first={index === 0}>
              <div style={{ minWidth: 0 }}>
                {side(pair.low_name, pair.low_date, pair.low_amount, pair.low_account)}
                {side(pair.high_name, pair.high_date, pair.high_amount, pair.high_account)}
                <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
                  Dismissed {formatDate(String(pair.asserted_at || '').slice(0, 10)) || 'recently'}
                  {pair.flagged_txn_id ? '' : ' · reopening can only lift the judgement, not restore the finding'}
                </div>
              </div>
              <Button
                variant="secondary"
                disabled={list.busy}
                onClick={() => list.act(key, async () => { await api.reopenDuplicatePairs([[pair.txn_id_low, pair.txn_id_high]]) }, 'Failed to reopen the pair')}
              >
                <BusyLabel busy={list.working === key} busyLabel="Reopening…">Reopen</BusyLabel>
              </Button>
            </SettingsListRow>
          )
        })}
      </SettingsListFrame>
    </SettingsListSection>
  )
}


const loadDistinctAccountPairs = async () => (await api.getDistinctAccountPairs()).pairs || []

export function DistinctAccountPairsSection() {
  /*
   * The "these two accounts are different physical accounts" assertions, and the one place they can be
   * seen and undone.
   *
   * Each one permanently switches off cross-account duplicate detection between its pair, so it is
   * exactly the kind of durable, invisible decision that has to be inspectable. It was not: the
   * assertion could only be made as a side effect of clicking Keep on a flagged transaction, and these
   * endpoints existed with no screen calling them — so a user could suppress detection between two
   * accounts without knowing they had, and had no way to look or reverse it.
   *
   * Forgetting one is deliberately not destructive: it only re-enables checking. Rows the user already
   * resolved individually stay resolved; what comes back is future detection, plus any match the
   * assertion had been suppressing.
   */
  const list = useSettingsList(loadDistinctAccountPairs)

  function forget(pair, key) {
    return list.act(key, async () => {
      await api.forgetDistinctAccountPair(pair.account_id_low, pair.account_id_high)
      notifyAccountsChanged()
    }, 'Failed to forget the assertion')
  }

  const label = (name, displayName) => accountLabel({ name, display_name: displayName }) || 'Account'

  return (
    <SettingsListSection
      list={list}
      description={'Pairs you have said are different real-world accounts. Imports stop checking for duplicate '
        + 'transactions between them. Forgetting a pair turns that checking back on — it does not undo '
        + 'decisions already made about individual transactions.'}
      emptyMessage="No account pairs have been marked as distinct."
    >
      <SettingsListFrame>
        {list.items.map((pair, index) => {
          const key = `${pair.account_id_low}:${pair.account_id_high}`
          return (
            <SettingsListRow key={key} first={index === 0}>
              <div style={{ minWidth: 0 }}>
                <div style={{ fontSize: 14, fontWeight: 600 }}>
                  {label(pair.account_low_name, pair.account_low_display_name)}
                  <span style={{ color: 'var(--muted)', fontWeight: 400 }}> and </span>
                  {label(pair.account_high_name, pair.account_high_display_name)}
                </div>
                <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
                  Marked distinct {formatDate(String(pair.asserted_at || '').slice(0, 10)) || 'recently'}.
                </div>
              </div>
              <Button variant="secondary" disabled={list.busy} onClick={() => forget(pair, key)}>
                <BusyLabel busy={list.working === key} busyLabel="Forgetting…">Forget</BusyLabel>
              </Button>
            </SettingsListRow>
          )
        })}
      </SettingsListFrame>
    </SettingsListSection>
  )
}
