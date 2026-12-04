// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState, useEffect, useCallback, useMemo, useRef } from 'react'
import { api } from '../lib/api.js'
import { makeRowReconciler, applyCategoryChange } from '../lib/txnMutations.js'
import { BALANCE_WARNING_COLOR, formatSignedMoneyAmount } from '../lib/moneyDisplay.js'
import { formatDate, formatDateRange } from '../lib/utils.js'
import { describeDiscrepancyBalances, describeHistoryFlag } from '../lib/balanceTotals.js'
import { useHistoryFlagRemedies } from './accounts/useHistoryFlagRemedies.jsx'
import BalanceDiscrepancies from './accounts/BalanceDiscrepancies.jsx'
import BalanceTotalsStartDialog from './accounts/BalanceTotalsStartDialog.jsx'
import { unusualBalanceColor } from '../lib/accountTypes.js'
import { Spinner, LinkButton } from './ui.jsx'
import TransactionListTable from './TransactionListTable.jsx'
import { transactionTableWidth } from '../lib/transactionTableColumns.js'
import { visibleColumns } from '../lib/columnVisibility.js'
import TransactionDetail from './TransactionDetail.jsx'
import TransactionListToolbar from './TransactionListToolbar.jsx'
import CategoryDetail from './CategoryDetail.jsx'
import { useBulkTransactionEditing, BulkEditChrome } from '../lib/useBulkTransactionEditing.jsx'
import { useTransactionTableLayout } from '../lib/transactionTablePreferences.js'
import { useUnifiedDuplicatesViewer } from '../contexts/UnifiedDuplicatesViewerContext.jsx'
import {
  DETAIL_LIST_MAX_HEIGHT,
  getDetailMonthSectionHeight,
  DetailPanelShell,
  detailPanelWidthForTable,
  DetailTrendChart,
  DetailRangeControl,
  computeDetailRange,
  detailRangeStableKey,
  detailRangeActiveMonth,
  useDetailPanelChrome,
  usePagedTransactions,
  usePanelReveal,
} from './detailShared.jsx'

const ACCOUNT_DETAIL_TABLE_PREF_KEY = 'ui.accountDetail.transactions.columns'
// The attribute key (`services/transaction_attributes.py`) for rows filed where totals leave them out.
const EXCLUDED_FROM_TOTALS_ATTRIBUTE = 'excluded-from-totals'

function countLabel(count) {
  return `${count} transaction${count === 1 ? '' : 's'}`
}

export default function AccountDetail({ account, categories = [], onClose, onAccountChanged = null, forceFloating = false, stackIndex = 0, initialPosition = null, isTopmost = true, dateStart = null, dateEnd = null }) {
  /*
   * This panel is mostly a thin account-specific wrapper around the shared detail-sheet chrome:
   * the chart picks the month, and the month list stays locally editable so inline category changes
   * feel immediate without disturbing the selected slice of history.
   */
  const [trend, setTrend] = useState([])
  const [selectedMonth, setSelectedMonth] = useState(null)
  const [trendLoading, setTrendLoading] = useState(true)
  // A merged account's report covers its whole group as one account. The list offers a Source account
  // column there, so a row can still be traced to the member it was imported on.
  const [isMerged, setIsMerged] = useState(false)
  // The panel's body reflows as its opening fetches land (the monthly trend fills the chart and reveals the
  // month section; the accounts fetch may add the Source account column; the balance fetch may add the
  // Balance and Posted columns). Rather than let the user watch it grow and reposition, it's held invisible
  // until all three first fetches are in and the panel's geometry has gone quiet (see usePanelReveal), then
  // fades in fully formed.
  const [accountsSettled, setAccountsSettled] = useState(false)
  const [balanceSettled, setBalanceSettled] = useState(false)
  // The group's balance today and where its stated balances disagree with its transactions. The list's
  // Balance column runs back from today's balance, so it appears only once there is one.
  const [balanceInfo, setBalanceInfo] = useState(null)
  const [balanceNonce, setBalanceNonce] = useState(0)
  useEffect(() => {
    let cancelled = false
    api.getBalanceChecks(account.id)
      .then(result => { if (!cancelled) setBalanceInfo(result) })
      .catch(() => { if (!cancelled) setBalanceInfo(null) })
      .finally(() => { if (!cancelled) setBalanceSettled(true) })
    return () => { cancelled = true }
  }, [account.id, balanceNonce])
  const balance = balanceInfo?.balance || null
  const discrepancies = balanceInfo?.discrepancies || []

  useEffect(() => {
    let cancelled = false
    api.getAccounts({ include_children: true }).then(rows => {
      if (cancelled) return
      setAccountsSettled(true)
      setIsMerged((rows || []).some(r => r.parent_account_id === account.id))
    }).catch(() => { if (!cancelled) { setAccountsSettled(true); setIsMerged(false) } })
    return () => { cancelled = true }
  }, [account.id])

  // The list defaults to the selected month but can widen to that bar's year or the whole charted span
  // (DetailRangeControl); `range` derives the fetch window + count/total and `rangeKey` keeps the fetch
  // stable so re-clicking a bar inside the same window doesn't reload identical rows.
  const [rangeMode, setRangeMode] = useState('month')
  // A balance discrepancy's line narrows the list to the dates that can hold the transaction behind it
  // (`rows_from`..`rows_to`, from the server, which knows the lag allowed). Picking a bar or a range shows
  // that window instead.
  const [stretch, setStretch] = useState(null)
  const rangeKey = stretch ? `stretch:${stretch.rows_from}:${stretch.rows_to}` : detailRangeStableKey(rangeMode, selectedMonth)
  const range = useMemo(
    () => (stretch
      ? {
        params: { date_start: stretch.rows_from, date_end: stretch.rows_to },
        label: formatDateRange(stretch.rows_from, stretch.rows_to),
        total: null,
      }
      : computeDetailRange(rangeMode, selectedMonth, trend)),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- rangeKey subsumes selectedMonth and stretch; recomputing on every anchor click would refetch identical rows in year/all-time mode
    [rangeMode, rangeKey, trend],
  )
  const anchorReady = stretch || (rangeMode === 'all' ? trend.length > 0 : !!selectedMonth)
  const windowKey = `${account.id}|${stretch ? 'stretch' : rangeMode}|${rangeKey}`
  // The footer's "excluded from total" link narrows the list to those rows. The narrowing remembers the
  // window it was chosen in, so picking another month or range shows that window whole again rather than
  // a filter the user may no longer have in mind.
  const [excludedOnlyWindow, setExcludedOnlyWindow] = useState(null)
  const excludedOnly = excludedOnlyWindow === windowKey
  const activeKey = anchorReady ? `acct:${windowKey}|${excludedOnly ? 'excluded' : 'all'}` : null
  // The window + account. `listParams` adds any narrowing to the excluded rows: it is what the list
  // fetches, what "select all matching" resolves, and what a download of the list exports.
  const windowParams = useMemo(() => ({
    ...range.params,
    account_ids: String(account.id),
  }), [account.id, range])
  const listParams = useMemo(() => (
    excludedOnly ? { ...windowParams, attribute_ids: EXCLUDED_FROM_TOTALS_ATTRIBUTE } : windowParams
  ), [windowParams, excludedOnly])
  // The running balance rides the page fetch only: it is not a filter, so it stays out of what a download
  // or "select all matching" reads.
  const loadPage = useCallback((offset, limit, sort) => (
    api.getTransactions({
      ...listParams, limit, offset, sort_by: sort.key, sort_dir: sort.dir,
      running_balance_account_id: String(account.id),
    })
  ), [listParams, account.id])
  const {
    rows: monthTxns,
    setRows: setMonthTxns,
    loading: txnLoading,
    reload,
    reloading,
    paging,
    total: txnTotal,
    sortState,
    onSort,
    copy,
  } = usePagedTransactions({ activeKey, loadPage, exportParams: listParams, sortPreferenceKey: 'ui.accountDetail.transactions.sort' })
  // The row's merchant ↗ opens the payee detail as a child panel (so it surfaces the per-transaction
  // origin/source info). It is hosted here rather than by the page, so it stacks via the shared panel
  // registry and closes with this account panel; edits made inside it reconcile back into the month list.
  const [payeeDetail, setPayeeDetail] = useState(null)
  const [categoryDetail, setCategoryDetail] = useState(null)
  // The table offers the column choice for the Posted column: a connected card's bank lists rows by
  // posting date, and sorting by it makes the running balance count in that order too. It is offered only
  // where some row posted on another day than its date, since elsewhere it would repeat the Date column.
  const [columnConfig, setColumnConfig] = useTransactionTableLayout({
    preferenceKey: ACCOUNT_DETAIL_TABLE_PREF_KEY,
    showAccount: false,
    showSourceAccount: isMerged,
    showRunningBalance: !!balance,
    showPostedDate: !!balanceInfo?.posted_dates_differ,
  })
  const displayName = account.name

  // Explains an account with little/no visible activity: how many of its imported rows were skipped or
  // removed as duplicates of transactions already present elsewhere, with a deep-link into the duplicate
  // report scoped to just this account's rows (which can be scattered across the report otherwise).
  const duplicatesViewer = useUnifiedDuplicatesViewer()
  const [duplicateSummary, setDuplicateSummary] = useState(null)
  useEffect(() => {
    let cancelled = false
    api.getAccountDuplicateSummary(account.id)
      .then(result => { if (!cancelled) setDuplicateSummary(result) })
      .catch(() => { if (!cancelled) setDuplicateSummary(null) })
    return () => { cancelled = true }
  }, [account.id])

  function openDuplicatesForAccount() {
    if (!duplicateSummary?.primary_batch_id) return
    duplicatesViewer.open({
      batchId: duplicateSummary.primary_batch_id,
      title: duplicateSummary.primary_batch_filename || displayName,
      accountFilter: { id: account.id, name: displayName },
    })
  }

  function saveCategory(txnId, catId, catObj) {
    const cat = catObj || categories.find(c => c.id === catId)
    applyCategoryChange(txnId, cat, (patch, id) => setMonthTxns(prev => prev.map(t => (
      t.id === id ? { ...t, ...patch } : t
    ))))
  }

  useEffect(() => {
    let cancelled = false
    setTrendLoading(true)
    // Caller owns the date scope (Dashboard/Transactions pass the global filter; the Accounts page passes
    // nothing → full account history). Account scope already defaults to full history when unfiltered.
    // Use the cash-flow view (no category-type filter), not 'spending': an account's activity is ALL its
    // money movement, including income/payments and transactions in not-yet-typed imported categories.
    // A 'spending' trend would hide both, falsely reporting "no activity" for, e.g., an account whose
    // imported rows all sit in type-less categories under Unassigned.
    api.getMonthlyTrend(60, undefined, String(account.id), dateStart || undefined, dateEnd || undefined, undefined, 'cash_flow').then(rows => {
      if (cancelled) return
      setTrend(rows)
      setTrendLoading(false)
      if (rows.length > 0) setSelectedMonth(rows[rows.length - 1].month)
    }).catch(() => {
      if (cancelled) return
      // Clear rather than keep: this effect re-runs when the account changes, so a failure that left the
      // previous series up would label one account's history with another's name. An empty chart is the
      // honest answer, and a spinner that never stops is the one thing it must not be.
      setTrend([])
      setTrendLoading(false)
    })
    return () => { cancelled = true }
  }, [account.id, dateStart, dateEnd])


  // Reserve the full 7-row list height for year/all-time (their lists scroll at DETAIL_LIST_MAX_HEIGHT
  // regardless of any one month's count); month mode sizes to its busiest bar.
  const monthSectionHeight = getDetailMonthSectionHeight(rangeMode === 'month' ? trend : [{ count: 999 }])

  // How many of the window's rows sit outside the total, counted by the server over the whole window rather
  // than from the pages loaded so far. It follows the rows: a category change can move a row in or out.
  const [excludedCount, setExcludedCount] = useState(0)
  useEffect(() => {
    if (!activeKey) { setExcludedCount(0); return undefined }
    let cancelled = false
    api.getTransactions({ ...windowParams, attribute_ids: EXCLUDED_FROM_TOTALS_ATTRIBUTE, limit: 1 })
      .then(result => { if (!cancelled) setExcludedCount(Number(result?.total) || 0) })
      .catch(() => { if (!cancelled) setExcludedCount(0) })
    return () => { cancelled = true }
  }, [activeKey, windowParams, monthTxns])

  // Bulk edit over the list's rows. The filter mirrors the list fetch so "select all matching" resolves
  // the whole window (or its excluded rows) even when the list is paged.
  const bulk = useBulkTransactionEditing({
    rows: monthTxns,
    setRows: setMonthTxns,
    total: txnTotal || monthTxns.length,
    filterParams: listParams,
    categories,
  })
  // Opens wide enough for its whole table and follows the columns as they change (`fitWidth`); its own
  // geometry is not remembered, though its columns and sort are.
  const { pos, size, panelRef, onDragStart, onResizeStart } = useDetailPanelChrome(onClose, {
    forceFloating, stackIndex, initialPosition,
    fitWidth: detailPanelWidthForTable(
      transactionTableWidth(visibleColumns(columnConfig), { bulkActive: bulk.bulkMode }),
    ),
  })
  const revealed = usePanelReveal(panelRef, accountsSettled && balanceSettled && !trendLoading)

  // A change made here to the account's balance or its checks (a dismissal, the reconciliation check, a
  // history-flag remedy, where totals count it from, or a row that moves the balance) is re-read here and
  // reported through `onAccountChanged`, so the page that opened the panel re-reads its own figures. Held in
  // a ref so a host's unstable callback does not churn the remedies built on `reloadBalance`.
  const onAccountChangedRef = useRef(onAccountChanged)
  useEffect(() => { onAccountChangedRef.current = onAccountChanged }, [onAccountChanged])
  const reloadBalance = useCallback(() => {
    setBalanceNonce(n => n + 1)
    onAccountChangedRef.current?.()
  }, [])

  // A change to the rows moves every balance after it, so the balances are re-read with the list.
  function refresh() {
    reload()
    reloadBalance()
  }

  const { actionsFor: historyFlagActions, dialogs: historyFlagDialogs } = useHistoryFlagRemedies(reloadBalance)
  const [startDialogOpen, setStartDialogOpen] = useState(false)
  const balanceTotalsAccount = {
    id: balanceInfo?.root_id || account.id, type: balanceInfo?.account_type,
    balanceTotalsFrom: balanceInfo?.balance_totals_from,
  }

  const header = (
    <>
      <div style={{ fontSize: 17, fontWeight: 600 }}>{displayName}</div>
      {balance ? (
        <div style={{ fontSize: 13, marginTop: 2, fontVariantNumeric: 'tabular-nums' }}>
          Balance{' '}
          <span style={{ color: unusualBalanceColor(balanceInfo.account_type, balance.amount) || undefined }}>
            {formatSignedMoneyAmount(balance.amount)}
          </span>
          <span style={{ color: balance.stale ? BALANCE_WARNING_COLOR : 'var(--muted)' }}>
            {' · '}{formatDate(balance.as_of_date)}{balance.source === 'manual' ? ' (m)' : ''}
          </span>
        </div>
      ) : null}
      {balanceInfo?.history_flag ? (
        <div role="note" style={{ fontSize: 12, marginTop: 4, maxWidth: 560 }}>
          <span aria-hidden="true" style={{ color: BALANCE_WARNING_COLOR, marginRight: 4 }}>⚠</span>
          {describeHistoryFlag(balanceInfo.history_flag)}
          <div style={{ marginTop: 2 }}>{historyFlagActions(balanceTotalsAccount, balanceInfo.history_flag)}</div>
        </div>
      ) : null}
      {balanceInfo?.balance_totals_from ? (
        <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
          Balance totals count it from {formatDate(balanceInfo.balance_totals_from)}{' '}
          <LinkButton onClick={() => setStartDialogOpen(true)} style={{ fontSize: 12 }}>Change</LinkButton>
        </div>
      ) : null}
      <div style={{ fontSize: 13, color: 'var(--muted)', marginTop: 2 }}>
        Account activity history
        {/* Label the actual window the chart shows (its month span), not the global filter. */}
        {trend.length > 0
          ? ` · ${trend[0].month}${trend[trend.length - 1].month !== trend[0].month ? ` – ${trend[trend.length - 1].month}` : ''}`
          : (trendLoading ? '' : ' · no activity')}
      </div>
    </>
  )

  return (
    <>
      <DetailPanelShell
        pos={pos}
        size={size}
        revealed={revealed}
        panelRef={panelRef}
        onDragStart={onDragStart}
        onResizeStart={onResizeStart}
        onClose={onClose}
        header={header}
        isTopmost={isTopmost}
      >
        <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 12 }}>
          Monthly activity — {displayName}
        </div>

        {duplicateSummary?.skipped_count > 0 && (
          <div style={{
            marginBottom: 12, padding: '10px 12px', borderRadius: 8,
            border: '1px solid var(--border)',
            background: 'color-mix(in srgb, var(--accent) 7%, var(--surface2))',
            fontSize: 12, color: 'var(--text)', lineHeight: 1.5,
          }}>
            <strong>{duplicateSummary.skipped_count}</strong> imported transaction{duplicateSummary.skipped_count === 1 ? ' was' : 's were'} skipped as duplicates of transactions already present
            {duplicateSummary.matched_accounts.length > 0 ? <> on <strong>{duplicateSummary.matched_accounts.join(', ')}</strong></> : null}
            {duplicateSummary.matched_sources.length > 0 ? ` (from ${duplicateSummary.matched_sources.join(', ')})` : ''}
            {'. '}
            {duplicateSummary.primary_batch_id ? (
              <LinkButton onClick={openDuplicatesForAccount} style={{ fontSize: 12, textDecoration: 'underline' }}>
                View in duplicate report
              </LinkButton>
            ) : null}
          </div>
        )}

        {discrepancies.length > 0 && (
          <div style={{
            marginBottom: 12, padding: '10px 12px', borderRadius: 8,
            border: '1px solid var(--border)', background: 'var(--surface2)', fontSize: 12, lineHeight: 1.5,
          }}>
            <div style={{ fontWeight: 600, marginBottom: 4 }}>
              <span style={{ color: BALANCE_WARNING_COLOR, marginRight: 4 }}>⚠</span>
              Balance does not reconcile with the transactions
            </div>
            <div style={{ display: 'grid', gap: 6 }}>
              <BalanceDiscrepancies
                accountId={balanceInfo.root_id || account.id}
                discrepancies={discrepancies}
                onChanged={reloadBalance}
                onOpen={item => { setRangeMode('month'); setSelectedMonth(item.since.slice(0, 7)); setStretch(item) }}
              />
            </div>
          </div>
        )}

        {trendLoading && trend.length === 0 ? <Spinner /> : trend.length === 0 ? (
          <div style={{ fontSize: 13, color: 'var(--muted)', padding: '16px 0' }}>
            No history found for this account.
          </div>
        ) : (
          <DetailTrendChart
            trend={trend}
            selectedMonth={selectedMonth}
            onSelectMonth={month => { setStretch(null); setSelectedMonth(month) }}
            isMonthActive={stretch
              ? month => month >= stretch.rows_from.slice(0, 7) && month <= stretch.rows_to.slice(0, 7)
              : detailRangeActiveMonth(rangeMode, selectedMonth)}
          />
        )}

        {anchorReady && (
          <div style={{ marginTop: 24, minHeight: monthSectionHeight }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', marginBottom: 12 }}>
              <div style={{ fontSize: 13, fontWeight: 600 }}>
                {range.label} · {displayName}
              </div>
              <DetailRangeControl mode={stretch ? null : rangeMode} onChange={mode => { setStretch(null); setRangeMode(mode) }} />
            </div>
            {stretch ? (
              <div role="note" style={{ fontSize: 12, lineHeight: 1.5, marginBottom: 12 }}>
                {describeDiscrepancyBalances(stretch).map(line => <div key={line}>{line}</div>)}
              </div>
            ) : null}

            {txnLoading && monthTxns.length === 0 ? <Spinner /> : monthTxns.length === 0 ? (
              <div style={{ fontSize: 13, color: 'var(--muted)' }}>No transactions found.</div>
            ) : (
              <div>
                <TransactionListToolbar rows={monthTxns} copy={copy} title={`${range.label} · ${displayName}`} bulk={bulk} onRefresh={refresh} refreshing={reloading} />
                <BulkEditChrome controller={bulk} />
                <TransactionListTable
                  rows={monthTxns}
                  categories={categories}
                  {...bulk.tableProps}
                  onCategorySave={saveCategory}
                  onCategoryOpenDetail={setCategoryDetail}
                  onTransactionOpenDetail={setPayeeDetail}
                  onTrashed={txnId => {
                    setPayeeDetail(prev => (prev && prev.id === txnId ? null : prev))
                    if (balance) refresh()
                  }}
                  onRowsChange={setMonthTxns}
                  showAccount={false}
                  showSourceAccount={isMerged}
                  showRunningBalance={!!balance}
                  showPostedDate
                  balanceAccountType={balanceInfo?.account_type}
                  markExcludedFromTotals
                  columnConfig={columnConfig}
                  onColumnConfigChange={setColumnConfig}
                  offerColumnChoice
                  maxHeight={DETAIL_LIST_MAX_HEIGHT}
                  paging={paging}
                  sortState={sortState}
                  onSort={onSort}
                />
                <div style={{
                  padding: '8px 14px', fontSize: 13, fontWeight: 600,
                  textAlign: 'right', borderTop: '1px solid var(--border)',
                  background: 'var(--surface2)',
                  borderLeft: '1px solid var(--border)',
                  borderRight: '1px solid var(--border)',
                  borderBottom: '1px solid var(--border)',
                  borderBottomLeftRadius: 8,
                  borderBottomRightRadius: 8,
                }}>
                  {excludedOnly ? (
                    <>
                      Showing {txnTotal} excluded from total ·{' '}
                      <LinkButton onClick={() => setExcludedOnlyWindow(null)} style={{ fontSize: 13 }}>Show all</LinkButton>
                    </>
                  ) : (
                    <>
                      {countLabel(txnTotal)}
                      {excludedCount > 0 ? (
                        <>
                          {', '}
                          <LinkButton onClick={() => setExcludedOnlyWindow(windowKey)} style={{ fontSize: 13 }}>
                            {excludedCount} excluded from total
                          </LinkButton>
                        </>
                      ) : null}
                      {/* Cash-flow-signed net (positive = money in), from the monthly trend that draws the
                            chart above, so excluded rows are left out of both. A discrepancy's dates do not
                            follow the months, so they have no total. */}
                      {range.total == null ? null : <>, total {formatSignedMoneyAmount(range.total)}</>}
                    </>
                  )}
                </div>
              </div>
            )}
          </div>
        )}
      </DetailPanelShell>
      {historyFlagDialogs}
      {startDialogOpen ? (
        <BalanceTotalsStartDialog
          accountId={balanceTotalsAccount.id}
          current={balanceInfo?.balance_totals_from || null}
          onClose={() => setStartDialogOpen(false)}
          onSaved={reloadBalance}
        />
      ) : null}
      {payeeDetail && (
        <TransactionDetail
          txn={payeeDetail}
          categories={categories}
          onClose={() => setPayeeDetail(null)}
          onReconcile={(txnId, patch) => {
            makeRowReconciler(setMonthTxns)(txnId, patch)
            // A row removed, or its amount, date or pending state changed, moves the balances after it.
            if (balance && (patch === null || ['amount', 'date', 'is_pending'].some(key => key in patch))) refresh()
          }}
          forceFloating
          stackIndex={stackIndex + 1}
          dateStart={dateStart}
          dateEnd={dateEnd}
        />
      )}
      {categoryDetail && (
        <CategoryDetail
          category={categoryDetail}
          categories={categories}
          onClose={() => setCategoryDetail(null)}
          forceFloating
          stackIndex={stackIndex + 1}
          dateStart={dateStart}
          dateEnd={dateEnd}
        />
      )}
    </>
  )
}
