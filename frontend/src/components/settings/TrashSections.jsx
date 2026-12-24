// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback, useState } from 'react'
import { api } from '../../lib/api.js'
import { txnMutations } from '../../lib/txnMutations.js'
import { Button, BusyLabel } from '../ui.jsx'
import { SettingsListFrame, SettingsListRow, SettingsListSection } from './SettingsListSection.jsx'
import { LIST_EMPTYING, useSettingsList } from '../../lib/useSettingsList.js'
import { RuleMatcherText } from '../RuleSummary.jsx'
import { BackupHistoryEntry } from '../administration/BackupHistoryList.jsx'
import { formatDate, formatTimestamp } from '../../lib/utils.js'
import { formatCount } from '../../lib/displayFormat.js'
import { formatSignedMoneyAmount, getTransactionDisplayAmount } from '../../lib/moneyDisplay.js'

// Whether a trashed transaction was removed by import reconciliation (an Amazon merge or per-copy
// discard) rather than deleted directly by the user — the discriminator between the two
// transaction-trash sections below. Module-level so the filter identities are stable.
const isReconRemoval = (item) =>
  item.dedupe_resolved_by === 'amazon_merge' || item.dedupe_resolved_by === 'amazon_discard'
const isDirectDelete = (item) => !isReconRemoval(item)

// Timeframe options for the Empty-trash chooser. Values match backend/routers/transactions.py
// `_TRASH_OLDER_THAN`; the cutoff is measured on `trashed_at` (age in the trash). `all` empties the
// whole section — the button's long-standing meaning — and `ago` is the human phrase for the confirm copy.
const TRASH_TIMEFRAMES = [
  { value: 'all', label: 'Everything', ago: null },
  { value: '1m', label: 'Older than 1 month', ago: '1 month' },
  { value: '3m', label: 'Older than 3 months', ago: '3 months' },
  { value: '6m', label: 'Older than 6 months', ago: '6 months' },
  { value: '1y', label: 'Older than 1 year', ago: '1 year' },
]

// The "how much to erase" radio group shown inside the Empty-trash confirm dialog. Defaults to
// Everything; narrower picks purge only rows trashed at least that long ago.
function TrashTimeframeChooser({ value, onChange, disabled, name }) {
  return (
    <div role="radiogroup" aria-label="How much to erase" style={{ display: 'grid', gap: 6, marginTop: 6 }}>
      {TRASH_TIMEFRAMES.map(tf => {
        const selected = value === tf.value
        return (
          <label
            key={tf.value}
            style={{
              display: 'flex', alignItems: 'center', gap: 10, padding: '8px 12px',
              border: `1px solid ${selected ? 'var(--accent)' : 'var(--border)'}`, borderRadius: 10,
              cursor: disabled ? 'default' : 'pointer', fontSize: 14,
              background: selected ? 'color-mix(in srgb, var(--accent) 10%, transparent)' : 'var(--surface2)',
            }}
          >
            <input type="radio" name={name} value={tf.value} checked={selected} disabled={disabled}
              onChange={() => onChange(tf.value)} />
            {tf.label}
          </label>
        )
      })}
    </div>
  )
}

// Confirm-dialog body for emptying a transaction-trash section: an extent line reflecting the chosen
// timeframe, then the section-specific `note` (its sibling-protection + irreversibility caveats).
// `noun` names the section's rows ("deleted transaction", "removed duplicate copy").
function trashEmptyDescription(timeframe, noun, note) {
  const tf = TRASH_TIMEFRAMES.find(t => t.value === timeframe) || TRASH_TIMEFRAMES[0]
  const extent = tf.ago
    ? `This permanently removes every ${noun} trashed more than ${tf.ago} ago.`
    : `This permanently removes every ${noun} listed here.`
  return `${extent} ${note}`
}


// Load / restore / empty for the two transaction-trash sections. `filter` selects the section's slice of the
// trash; `scope` keeps its Empty button from deleting the other section's rows. `onChanged` reports a
// restore or an emptying to the page, which shows each section's count.
function useTrashedTransactions(filter, scope, onChanged) {
  const load = useCallback(async () => {
    const rows = await api.getTrashedTransactions(scope)
    return (Array.isArray(rows) ? rows : []).filter(filter)
  }, [filter, scope])
  const list = useSettingsList(load)
  const [timeframe, setTimeframe] = useState('all')
  const restore = txnId => list.act(txnId, async () => {
    await txnMutations.restoreTransaction(txnId)
    onChanged?.()
  }, 'Failed to restore transaction')
  const empty = () => list.act(LIST_EMPTYING, async () => {
    await api.emptyTransactionTrash(scope, timeframe)
    onChanged?.()
  }, 'Failed to empty trash')
  return { list, timeframe, setTimeframe, restore, empty }
}

// The Empty trash action of a transaction-trash section, with the chooser of how much to erase. The
// chooser starts back at Everything each time, so a narrow pick from a previous empty does not carry over.
function emptyTransactionTrash(t, { title, noun, note, name }) {
  return {
    label: 'Empty trash',
    busyLabel: 'Emptying…',
    confirm: {
      title,
      description: trashEmptyDescription(t.timeframe, noun, note),
      confirmLabel: 'Empty trash',
      body: <TrashTimeframeChooser name={name} value={t.timeframe} onChange={t.setTimeframe} />,
    },
    onOpen: () => t.setTimeframe('all'),
    onConfirm: t.empty,
  }
}

// Why a sync trashed a row (`rejection_reason = 'provider_removed'`), so it does not read as a row the
// user deleted. Pending is the common case; a posted row is withdrawn only by a provider that reports
// removals (Plaid).
function bankDroppedReason(item) {
  if (item.rejection_reason !== 'provider_removed') return null
  return item.is_pending
    ? {
        label: 'Pending, dropped by the bank',
        title: 'The bank stopped listing this pending transaction. Usually a hold released or reversed, or a charge that posted at a different amount. Restore it if it should still be in the ledger.',
      }
    : {
        label: 'Withdrawn by the bank',
        title: 'The bank removed this transaction after it posted. Restore it if it should still be in the ledger.',
      }
}

// One trashed transaction, shared by both sections (they differ only in list structure around it).
function TrashedTxnRow({ item, first = false, list, onRestore }) {
  const merchant = item.display_name || item.merchant_name || item.raw_name || '—'
  const account = item.account_display_name || item.account_name || '—'
  const amount = Number(item.amount) || 0
  const dropped = bankDroppedReason(item)
  return (
    <SettingsListRow first={first} columns="minmax(0, 1fr) auto auto">
      <div style={{ minWidth: 0 }}>
        <div style={{ fontSize: 14, fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {merchant}
        </div>
        <div style={{ marginTop: 2, fontSize: 12, color: 'var(--muted)', lineHeight: 1.5 }}>
          {formatDate(item.date)} · {account}{item.category_name ? ` · ${item.category_name}` : ''} · Trashed {formatTimestamp(item.trashed_at) || 'recently'}
          {dropped ? <> · <span title={dropped.title}>{dropped.label}</span></> : null}
        </div>
      </div>
      <div style={{ fontSize: 13, fontWeight: 600, color: amount < 0 ? 'var(--success)' : 'var(--text)', whiteSpace: 'nowrap' }}>
        {formatSignedMoneyAmount(getTransactionDisplayAmount(amount), { positiveSign: 'plus', negativeSign: 'none' })}
      </div>
      <Button onClick={() => onRestore(item.id)} disabled={list.busy}>
        <BusyLabel busy={list.working === item.id} busyLabel="Restoring…">Restore</BusyLabel>
      </Button>
    </SettingsListRow>
  )
}

// The section lists a page of the most recent; `count` is the whole bucket, so a longer one says the
// list is not all of it.
function ListedOfCount({ listed, count }) {
  if (!(count > listed)) return null
  return (
    <div style={{ fontSize: 12, color: 'var(--muted)' }}>
      Showing the {formatCount(listed)} most recently trashed of {formatCount(count)}.
    </div>
  )
}

export function TransactionsTrashSection({ count, onChanged }) {
  // Transactions deleted directly (the transactions page, detail panels, bulk edit) — the import
  // source isn't meaningful for these, so it's a flat list. Duplicate copies removed by import
  // reconciliation live in the sibling DuplicateTransactionsTrashSection. Restoration just clears
  // the `trashed_at` flag; emptying drops this section's records permanently.
  const t = useTrashedTransactions(isDirectDelete, 'deleted', onChanged)
  return (
    <SettingsListSection
      list={t.list}
      description="Deleted transactions, and pending ones the bank dropped, stay here until restored or the trash is emptied."
      emptyMessage="No transactions in trash."
      action={emptyTransactionTrash(t, {
        title: 'Empty transaction trash?',
        noun: 'deleted transaction',
        note: 'Removed duplicates have their own section and are not touched. Restored history will not be recoverable afterward.',
        name: 'empty-deleted-trash',
      })}
      footer={<ListedOfCount listed={t.list.items.length} count={count} />}
    >
      <SettingsListFrame>
        {t.list.items.map((item, index) => (
          <TrashedTxnRow key={item.id} item={item} first={index === 0} list={t.list} onRestore={t.restore} />
        ))}
      </SettingsListFrame>
    </SettingsListSection>
  )
}

export function DuplicateTransactionsTrashSection({ count, onChanged }) {
  // Duplicate charge copies removed by import reconciliation (Merge → keep one / per-copy Discard),
  // organized by the file each copy came from — that provenance is the whole reason these sit apart
  // from ordinary deletes. Groups collapse for scanning; a lone file starts open. Restore brings a
  // copy back, and the reconciliation report simply re-derives its grouping.
  const t = useTrashedTransactions(isReconRemoval, 'duplicates', onChanged)
  const [openGroups, setOpenGroups] = useState(null)   // null = default (a lone group starts open)

  const groups = []
  const byFile = new Map()
  for (const item of t.list.items) {   // items arrive most-recently-trashed first; rows keep that order
    const label = item.source_filename || 'Unknown file'
    if (!byFile.has(label)) { byFile.set(label, []); groups.push(label) }
    byFile.get(label).push(item)
  }
  const effectiveOpen = openGroups ?? new Set(groups.length === 1 ? groups : [])
  const toggleGroup = (label) => {
    const next = new Set(effectiveOpen)
    if (next.has(label)) next.delete(label)
    else next.add(label)
    setOpenGroups(next)
  }

  return (
    <SettingsListSection
      list={t.list}
      description={'Duplicate charge copies removed on the Amazon reconciliation report (Merge → keep one, or a '
        + 'per-copy Discard), grouped by the file they were imported from. Restore brings a copy back.'}
      emptyMessage="No removed duplicates in trash."
      action={emptyTransactionTrash(t, {
        title: 'Empty removed-duplicates trash?',
        noun: 'removed duplicate copy',
        note: 'Deleted transactions have their own section and are not touched. The record of what was merged or discarded goes with them.',
        name: 'empty-duplicates-trash',
      })}
      footer={<ListedOfCount listed={t.list.items.length} count={count} />}
    >
      {groups.map(label => {
        const open = effectiveOpen.has(label)
        const rows = byFile.get(label)
        return (
          <SettingsListFrame key={label}>
            <button
              type="button"
              onClick={() => toggleGroup(label)}
              style={{ width: '100%', display: 'flex', alignItems: 'center', gap: 8, padding: '9px 14px', background: 'var(--surface)', border: 'none', cursor: 'pointer', color: 'var(--text)', fontSize: 12.5, textAlign: 'left' }}
            >
              <span style={{ color: 'var(--muted)' }}>{open ? '▾' : '▸'}</span>
              <span style={{ fontWeight: 600 }}>{label}</span>
              <span style={{ color: 'var(--muted)', fontWeight: 400 }}>({rows.length})</span>
            </button>
            {open ? rows.map(item => (
              <TrashedTxnRow key={item.id} item={item} list={t.list} onRestore={t.restore} />
            )) : null}
          </SettingsListFrame>
        )
      })}
    </SettingsListSection>
  )
}

const loadRuleTrash = () => api.getRuleTrash()

export function RulesTrashSection({ onChanged }) {
  // Trashed categorization rules (from the Rules page delete / stale-rule cleanup). Restore brings a rule
  // back to active (refused if an active rule now shares its matcher); purge removes it for good.
  const list = useSettingsList(loadRuleTrash)
  const run = (key, call, failure) => list.act(key, async () => { await call(); onChanged?.() }, failure)

  return (
    <SettingsListSection
      list={list}
      description="Rules removed from the Rules page (or by the stale-rule cleanup) can be restored here, or removed for good."
      emptyMessage="No trashed rules."
      action={{
        label: 'Empty rules trash',
        busyLabel: 'Emptying…',
        confirm: {
          title: 'Empty rules trash?',
          description: 'This permanently deletes every trashed rule. Their past categorizations stay as they are; the rules themselves can’t be restored afterward.',
          confirmLabel: 'Empty rules trash',
        },
        onConfirm: () => run(LIST_EMPTYING, () => api.purgeAllTrashedRules(), 'Failed to empty rules trash'),
      }}
    >
      <SettingsListFrame>
        {list.items.map((rule, index) => (
          <SettingsListRow key={rule.id} first={index === 0}>
            <div style={{ minWidth: 0, fontSize: 13, display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '2px 6px' }}>
              <RuleMatcherText rule={rule} />
              {rule.category_name ? <span style={{ color: 'var(--muted)' }}>→ {rule.category_name}</span> : null}
            </div>
            <div style={{ display: 'flex', gap: 6, flexShrink: 0 }}>
              <Button variant="secondary" onClick={() => run(rule.id, () => api.restoreRule(rule.id), 'Failed to restore rule')} disabled={list.busy}>
                Restore
              </Button>
              <Button variant="secondary" tone="danger" onClick={() => run(rule.id, () => api.purgeRule(rule.id), 'Failed to remove rule')} disabled={list.busy}>
                Remove
              </Button>
            </div>
          </SettingsListRow>
        ))}
      </SettingsListFrame>
    </SettingsListSection>
  )
}

const loadBackupHistoryTrash = async () => (await api.getBackupHistoryTrash()).backups || []

export function BackupHistoryTrashSection({ onChanged }) {
  // Backup history entries moved to the trash from Settings → Backup / Restore, for a backup that
  // was not kept. Restore puts one back in the history; emptying removes them for good. Both answer
  // with the trash as it is afterwards.
  const list = useSettingsList(loadBackupHistoryTrash)
  const run = (key, call, failure) => list.act(key, async () => {
    const next = (await call()).backups || []
    onChanged?.()
    return next
  }, failure)

  return (
    <SettingsListSection
      list={list}
      description="Backup history entries removed on the Backup / Restore page can be restored here."
      emptyMessage="No trashed backup history entries."
      action={{
        label: 'Empty backup history trash',
        busyLabel: 'Emptying…',
        confirm: {
          title: 'Empty backup history trash?',
          description: 'This permanently deletes every trashed backup history entry. The backup files themselves are not affected.',
          confirmLabel: 'Empty backup history trash',
        },
        onConfirm: () => run(LIST_EMPTYING, () => api.emptyBackupHistoryTrash(), 'Failed to empty the backup history trash'),
      }}
    >
      <SettingsListFrame style={{ padding: '0 14px', background: 'var(--surface2)' }}>
        {list.items.map((row, index) => (
          <BackupHistoryEntry
            key={row.id}
            row={row}
            first={index === 0}
            actions={(
              <Button
                onClick={() => run(row.id, () => api.restoreBackupHistoryEntry(row.id), 'Failed to restore the backup history entry')}
                disabled={list.busy}
              >
                <BusyLabel busy={list.working === row.id} busyLabel="Restoring…">Restore</BusyLabel>
              </Button>
            )}
          />
        ))}
      </SettingsListFrame>
    </SettingsListSection>
  )
}
