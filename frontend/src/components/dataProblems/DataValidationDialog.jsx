// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback, useMemo, useRef, useState } from 'react'
import { api } from '../../lib/api.js'
import {
  AMOUNT_FIELDS, accountValues, matchAccounts, pairKey, problemsIn, readable, recordingOf, settingsComplete, startingSettings,
  validationRequest,
} from '../../lib/dataValidation.js'
import { PICKER_IDS } from '../../lib/filePicker.js'
import { AMOUNT_CONVENTIONS, DATE_FORMATS, DECIMAL_SEPARATORS } from '../../lib/importExport/constants.js'
import { formatTransactionAmount, getTransactionAmountColor } from '../../lib/moneyDisplay.js'
import { useViewLoad } from '../../lib/useViewLoad.js'
import { formatDate } from '../../lib/utils.js'
import FeatureExplainer from '../../help/FeatureExplainer.jsx'
import AccountPicker, { AccountPickerRecall } from '../AccountPicker.jsx'
import DropZone from '../DropZone.jsx'
import FloatingDialog from '../FloatingDialog.jsx'
import ImportColumnSelect from '../ImportColumnSelect.jsx'
import ImportMappingFieldGrid from '../ImportMappingFieldGrid.jsx'
import {
  BusyLabel, Button, EmptyState, FormLabel, InsetPanel, Input, LinkButton, LoadFailed, SegmentedToggle, Select, Spinner,
} from '../ui.jsx'

const plural = (count, noun) => `${count.toLocaleString()} ${noun}${count === 1 ? '' : 's'}`

/*
 * Files compared with what connections delivered (`docs/data-model.md` → *Data validation*). It finds problems and
 * records them; Data problems is where they are resolved, so nothing here touches the ledger. The files are not
 * imported or kept, so the reports last as long as the dialog.
 */
export default function DataValidationDialog({ onClose, onOpenProblems }) {
  const [context, setContext] = useState(null)
  const load = useCallback(async () => {
    const [{ accounts: checkable }, accounts, profiles] = await Promise.all([
      api.getValidationAccounts(), api.getAccounts(), api.getImportProfiles(),
    ])
    setContext({ checkable, accounts, profiles })
  }, [])
  const { error: loadError, reload } = useViewLoad(load, { view: 'Data validation' })
  const [files, setFiles] = useState([])
  const [busy, setBusy] = useState(false)
  const [outcome, setOutcome] = useState({})
  const [added, setAdded] = useState(false)
  const nextId = useRef(1)

  const change = (id, values) => setFiles(prev => prev.map(entry => (entry.id === id ? { ...entry, ...values } : entry)))

  async function check(id, file, settings) {
    change(id, { checking: true, error: null })
    setOutcome({})
    try {
      change(id, { report: await api.checkFile(file, validationRequest(settings)), checked: settings, editing: false, ticks: {}, apart: [] })
    } catch (e) {
      change(id, { error: e?.message || 'The file could not be checked.', editing: true })
    } finally {
      change(id, { checking: false })
    }
  }

  const checked = files.filter(entry => entry.report && !entry.editing)
  const recording = recordingOf(checked.map(({ report, ticks, apart, checked: { from, service } }) => (
    { report, ticks, apart, fromHolder: from === 'holder', service })))

  // Record what is ticked, then compare every file again, which also keeps each one as evidence for what is new.
  async function record() {
    setBusy(true)
    setOutcome({})
    try {
      await api.reportDataProblems(recording)
      setAdded(true)
      setOutcome({ status: `${recording.length.toLocaleString()} added to the list of problems.` })
      await Promise.all(files.filter(entry => entry.report).map(async entry => {
        change(entry.id, { report: await api.checkFile(entry.file, validationRequest(entry.checked)) })
      }))
    } catch (e) {
      setOutcome({ error: e?.message || 'That did not work.' })
    } finally {
      setBusy(false)
    }
  }

  async function addFiles(picked) {
    setBusy(true)
    setOutcome({})
    for (const file of picked) {
      const id = nextId.current++
      const entry = { id, file, preview: null, settings: null, report: null, editing: false, error: null, checking: false, checked: null, apart: [], ticks: {} }
      try {
        entry.preview = await api.previewCsv(file)
        entry.settings = startingSettings(entry.preview, context)
        entry.editing = true
      } catch (e) {
        entry.error = e?.message || 'The file could not be read.'
      }
      setFiles(prev => [...prev, entry])
    }
    setBusy(false)
  }

  let body = null
  if (!context) body = loadError ? <LoadFailed what="Accounts" onRetry={reload} /> : <Spinner />
  else if (!context.checkable.length) body = <EmptyState message="No synced transactions yet." />
  else {
    body = (
      <AccountPickerRecall>
        <DropZone onFiles={addFiles} pickerId={PICKER_IDS.dataValidation} accept=".csv" multiple disabled={busy} padding="18px 16px">
          <BusyLabel busy={busy} busyLabel="Reading…">Choose or drop CSV files</BusyLabel>
        </DropZone>
        {files.map(entry => (
          <CheckedFile key={entry.id} entry={entry} context={context} busy={busy} onOpenProblems={onOpenProblems}
            onSettings={settings => change(entry.id, { settings })}
            onEditing={editing => change(entry.id, { editing })}
            onCheck={() => check(entry.id, entry.file, entry.settings)}
            onSplit={pair => change(entry.id, { apart: [...entry.apart, pairKey(pair)] })}
            onTick={(key, on) => change(entry.id, { ticks: { ...entry.ticks, [key]: on } })}
            onRemove={() => setFiles(prev => prev.filter(other => other.id !== entry.id))} />
        ))}
      </AccountPickerRecall>
    )
  }

  return (
    <FloatingDialog
      panelKey="ui.dataValidation.panel"
      title="Data validation"
      help={<FeatureExplainer topic="data-validation" placement="bottom-left" />}
      description="Compares synced transactions with files from the bank or another service. The files are not imported."
      onClose={onClose}
      width={760}
      height={620}
      {...outcome}
      actions={
        <>
          {checked.some(entry => entry.report.accounts.some(account => problemsIn(account, entry).some(problem => problem.recordable))) ? (
            <Button onClick={record} disabled={busy || !recording.length}>
              {recording.length ? `Add ${recording.length.toLocaleString()} to list of problems` : 'Add to list of problems'}
            </Button>
          ) : null}
          {added ? <Button variant="secondary" onClick={onOpenProblems}>Open problem list</Button> : null}
          <Button variant="secondary" onClick={onClose}>Close</Button>
        </>
      }
    >
      {body}
    </FloatingDialog>
  )
}

function CheckedFile({ entry, context, busy, onOpenProblems, onSettings, onEditing, onCheck, onSplit, onTick, onRemove }) {
  const { file, settings, report, editing, error, checking } = entry
  return (
    <InsetPanel as="section" aria-label={file.name} style={{ display: 'grid', gap: 12, fontSize: 13 }}>
      <div style={{ display: 'flex', gap: 12, alignItems: 'baseline' }}>
        <span style={{ flex: 1, fontWeight: 600, overflowWrap: 'anywhere' }}>{file.name}</span>
        {settings && report ? (
          <LinkButton onClick={() => onEditing(!editing)}>{editing ? 'Hide settings' : 'Settings'}</LinkButton>
        ) : null}
        <LinkButton onClick={onRemove} aria-label={`Remove ${file.name}`}>Remove</LinkButton>
      </div>
      {error ? <div role="alert" style={{ color: 'var(--danger)' }}>{error}</div> : null}
      {editing && settings ? (
        <FileSettings entry={entry} context={context} onSettings={onSettings} onCheck={onCheck} />
      ) : null}
      {checking ? <Spinner label="Checking…" /> : null}
      {report && !editing && !checking ? <FileReport entry={entry} busy={busy} onSplit={onSplit} onTick={onTick} onOpenProblems={onOpenProblems} /> : null}
    </InsetPanel>
  )
}

const ORIGINS = [
  { value: 'holder', label: 'The bank or card company' },
  { value: 'service', label: 'Another service' },
]

// Whose file it is, and how to read it. The second part stays out of the way when it could be worked out.
function FileSettings({ entry: { file, preview, settings, report, checking }, context, onSettings, onCheck }) {
  const [showAll, setShowAll] = useState(() => Boolean(report) || !readable(settings))
  const { columnMap, amountConvention, accounts } = settings
  const values = accountValues(preview, settings)
  const accountsById = useMemo(() => new Map(context.checkable.map(account => [account.id, account])), [context.checkable])
  const set = values => onSettings({ ...settings, ...values })
  const setColumn = (field, value) => {
    const next = { ...settings, columnMap: { ...columnMap, [field]: value } }
    if (field === 'account') next.accounts = matchAccounts(accountValues(preview, next), context)
    onSettings(next)
  }
  const column = (field, label, required = true) => (
    <ImportColumnSelect key={field} label={label} headers={preview.headers} value={columnMap[field] || ''}
      onChange={value => setColumn(field, value)} required={required} />
  )
  return (
    <div style={{ display: 'grid', gap: 14 }}>
      <div style={{ display: 'grid', gap: 8, justifyItems: 'start' }}>
        <div style={{ fontWeight: 600 }}>File source?</div>
        <SegmentedToggle size="compact" ariaLabel={`Who ${file.name} is from`} value={settings.from} options={ORIGINS} onChange={from => set({ from })} />
        {settings.from === 'service' ? (
          <FormLabel>
            Name of the service
            <Input value={settings.service} onChange={service => set({ service })} maxLength={100} style={{ width: 260 }} />
          </FormLabel>
        ) : null}
        <div style={{ color: 'var(--muted)', fontSize: 12 }}>
          Data from the account provider is proof of what happened while data from an aggregator can have errors of its own.
        </div>
      </div>
      {showAll ? <>
        <div style={{ display: 'grid', gap: 8 }}>
          <div style={{ fontWeight: 600 }}>{columnMap.account ? 'Accounts' : 'Account'}</div>
          {values.map(value => (
            <div key={value} style={{ display: 'flex', gap: 12, alignItems: 'center' }}>
              {value ? <span style={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>{value}</span> : null}
              <AccountPicker value={accounts[value] || ''} options={context.checkable} accountsById={accountsById} width={260}
                placeholder={columnMap.account ? 'Not checked' : '— Select —'}
                aria-label={value ? `Account for ${value}` : 'Account'}
                onSelectAccount={account => set({ accounts: { ...accounts, [value]: account.id } })}
                onClear={() => set({ accounts: { ...accounts, [value]: '' } })} />
            </div>
          ))}
          <div style={{ color: 'var(--muted)', fontSize: 12 }}>Only accounts synced through a connection are listed.</div>
        </div>
        <ImportMappingFieldGrid title="Columns" marginBottom={0}>
          {column('date', 'Date')}
          {column('posted_date', 'Posting date', false)}
          {column('description', 'Description')}
          {AMOUNT_FIELDS[amountConvention].map(([field, label]) => column(field, label))}
          {column('account', 'Account', false)}
        </ImportMappingFieldGrid>
        <ImportMappingFieldGrid title="Format" marginBottom={0}>
          <Choice label="Date format" value={settings.dateFormat} options={DATE_FORMATS} onChange={dateFormat => set({ dateFormat })} />
          <Choice label="Amounts" value={amountConvention} options={AMOUNT_CONVENTIONS} onChange={next => set({ amountConvention: next })} />
          <Choice label="Decimal separator" value={settings.decimalSeparator} options={DECIMAL_SEPARATORS} onChange={decimalSeparator => set({ decimalSeparator })} />
        </ImportMappingFieldGrid>
      </> : null}
      <div style={{ display: 'flex', gap: 12, alignItems: 'center' }}>
        <Button onClick={onCheck} disabled={checking || !settingsComplete(settings)}>Check</Button>
        {showAll ? null : <LinkButton onClick={() => setShowAll(true)}>Show mapping</LinkButton>}
      </div>
    </div>
  )
}

function Choice({ label, value, options, onChange }) {
  return (
    <FormLabel>
      {label}
      <Select value={value} options={options} onChange={onChange} style={{ width: '100%' }} />
    </FormLabel>
  )
}

function FileReport({ entry, ...rest }) {
  const { accounts, unreadable } = entry.report
  return (
    <>
      {unreadable ? (
        <div style={{ color: 'var(--warning)' }}>{plural(unreadable, 'row')} could not be read and {unreadable === 1 ? 'was' : 'were'} left out.</div>
      ) : null}
      {accounts.length ? accounts.map(account => <AccountReport key={account.account_id} account={account} entry={entry} {...rest} />)
        : <div>No transactions for the chosen accounts.</div>}
    </>
  )
}

const HEADINGS = {
  extra: 'Not in the file', missing: 'Missing from Luma', wrong_amounts: 'Possibly the wrong amount', exchanged: 'Dates exchanged',
}
const VIEWS = { extra: SingleRow, missing: SingleRow, wrong_amounts: AmountPair, exchanged: ExchangedDates }

function AccountReport({ account, entry, busy, onSplit, onTick, onOpenProblems }) {
  const [showFine, setShowFine] = useState(false)
  const { matched, trashed } = account
  const all = problemsIn(account, entry)
  const open = all.filter(problem => !problem.fine)
  const fine = all.length - open.length
  const shown = showFine ? all : open
  const compared = matched + all.filter(problem => ['missing', 'wrong_amounts'].includes(problem.kind)).length + trashed.length
  return (
    <section aria-label={account.account_name} style={{ display: 'grid', gap: 10, borderTop: '1px solid var(--border)', paddingTop: 10 }}>
      <div style={{ display: 'flex', gap: 12, alignItems: 'baseline' }}>
        <span style={{ flex: 1, fontWeight: 600, overflowWrap: 'anywhere' }}>{account.account_name}</span>
        {account.from ? <Muted>{formatDate(account.from)} – {formatDate(account.to)}</Muted> : null}
      </div>
      {account.from ? (
        <div style={{ display: 'grid', gap: 2 }}>
          <div style={{ fontWeight: 600, color: open.length ? 'var(--warning)' : 'var(--success)' }}>
            {open.length ? `${plural(open.length, 'problem')} detected` : `No ${account.recorded ? 'new ' : ''}problems detected`}
          </div>
          <div>{plural(matched, 'transaction')} matched.</div>
          {account.doubtful ? (
            <div style={{ color: 'var(--warning)' }}>
              Only {matched} of the file&rsquo;s {plural(compared, 'transaction')} match. It may be for a different account.
            </div>
          ) : null}
          <ExistingProblems recorded={account.recorded} covered={account.evidence_for} fromService={entry.checked.from === 'service'} onOpen={onOpenProblems} />
          {fine ? (
            <div style={{ color: 'var(--muted)' }}>
              {plural(fine, 'difference')} dismissed before. <LinkButton onClick={() => setShowFine(v => !v)}>{showFine ? 'Hide' : 'Show'}</LinkButton>
            </div>
          ) : null}
          {account.reversed ? <Muted>This file writes money out as positive amounts.</Muted> : null}
        </div>
      ) : <div>Nothing to compare. The connection can be checked from {formatDate(account.since)} to {formatDate(account.through)}.</div>}
      {shown.some(problem => problem.recordable) ? (
        <div style={{ ...TICKED_GRID, color: 'var(--muted)', fontSize: 12 }}><span /><span style={{ textAlign: 'center' }}>Add to list</span></div>
      ) : null}
      {Object.entries(HEADINGS).map(([kind, title]) => {
        const View = VIEWS[kind]
        const group = shown.filter(problem => problem.kind === kind)
        return (
          <Group key={kind} title={title} count={group.length}>
            {group.map(problem => (
              <div key={problem.key} style={TICKED_GRID}>
                <View item={problem.item} busy={busy} onSplit={onSplit} />
                {problem.recordable ? (
                  <input type="checkbox" checked={problem.ticked} disabled={busy} aria-label={`Add to list: ${describe(problem)}`}
                    onChange={event => onTick(`${account.account_id}:${problem.key}`, event.target.checked)}
                    style={{ justifySelf: 'center', margin: '3px 0 0' }} />
                ) : null}
              </div>
            ))}
          </Group>
        )
      })}
      <Group title="In the file, but in Luma&rsquo;s Trash" count={trashed.length}>
        {trashed.map(row => <div key={row.row} style={TICKED_GRID}><Row row={row} note={row.as_duplicate ? 'Set aside as a duplicate' : ''} /></div>)}
      </Group>
      {account.too_recent ? (
        <Muted>
          {plural(account.too_recent, 'transaction')} after {formatDate(account.through)} not compared, because the connection may still deliver {account.too_recent === 1 ? 'it' : 'them'}.
        </Muted>
      ) : null}
    </section>
  )
}

// The problems already recorded for the account and days compared. A file from another service is never evidence, so
// only their number is given. The account holder's own file that covers none of them says nothing.
function ExistingProblems({ recorded, covered, fromService, onOpen }) {
  const link = text => <LinkButton onClick={onOpen}>{text}</LinkButton>
  const problems = `existing problem${recorded === 1 ? '' : 's'}`
  if (fromService) return recorded ? <div>{recorded} {link(problems)}.</div> : null
  if (!covered) return null
  const which = recorded === 1 ? 'the' : covered === recorded ? `all ${recorded}` : `${covered} of the ${recorded}`
  return <div>This file contains evidence for {which} {link(problems)}.</div>
}

// The transactions, with room beside them for the box that records them.
const TICKED_GRID = { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) 116px', columnGap: 12, alignItems: 'start' }

function describe({ kind, item }) {
  const row = kind === 'wrong_amounts' ? item.in_luma : kind === 'exchanged' ? item.transactions[0] : item
  return `${row.description}, ${formatDate(row.date)}`
}

function SingleRow({ item }) {
  return <Row row={item} note={item.can_report === false ? 'Not from a connection or saved source' : ''} />
}

function AmountPair({ item, busy, onSplit }) {
  return (
    <div style={{ display: 'grid', gap: 4 }}>
      <Row row={item.in_luma} note="In Luma" />
      <Row row={item.in_file} note="In the file" />
      <Under>
        <LinkButton onClick={() => onSplit(item)} disabled={busy} style={{ fontSize: 12 }}
          title="Shows them as two separate problems">Not the same transaction</LinkButton>
      </Under>
    </div>
  )
}

function ExchangedDates({ item }) {
  return (
    <div style={{ display: 'grid', gap: 4 }}>
      {item.transactions.map(txn => (
        <div key={txn.txn_id} style={{ display: 'grid' }}>
          <Row row={txn} note={txn.in_problems ? 'In Data problems' : ''} />
          <Under><Muted>Posted {formatDate(txn.posted_date)}. Charged {formatDate(txn.date)} in Luma, {formatDate(txn.expected_date)} in the file.</Muted></Under>
        </div>
      ))}
    </div>
  )
}

const Muted = ({ children }) => <span style={{ color: 'var(--muted)', fontSize: 12 }}>{children}</span>

// What belongs to the row above, in line with its description.
const Under = ({ children }) => <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, paddingLeft: 108 }}>{children}</div>

function Group({ title, count, children }) {
  if (!count) return null
  return (
    <div role="group" aria-label={title} style={{ display: 'grid', gap: 4 }}>
      <Muted>{title} ({count})</Muted>
      {children}
    </div>
  )
}

function Row({ row, note = '' }) {
  return (
    <div className="ui-selectable" style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 12px', alignItems: 'baseline' }}>
      <span style={{ whiteSpace: 'nowrap', minWidth: 96 }}>{formatDate(row.date)}</span>
      <span style={{ flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>{row.description}</span>
      {note ? <Muted>{note}</Muted> : null}
      <span style={{ fontVariantNumeric: 'tabular-nums', whiteSpace: 'nowrap', color: getTransactionAmountColor(row.amount) }}>
        {formatTransactionAmount(row.amount)}
      </span>
    </div>
  )
}
