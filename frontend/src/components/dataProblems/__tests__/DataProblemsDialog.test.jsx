// @vitest-environment jsdom

// What the Data problems dialog offers for each state of a problem, and what it sends: the server holds the
// rules, so these are about the user never being offered an action that cannot work, or missing one that can.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import DataProblemsDialog from '../DataProblemsDialog.jsx'
import ReportDataProblemDialog from '../ReportDataProblemDialog.jsx'
import TransactionProblemLine from '../TransactionProblemLine.jsx'
import { api } from '../../../lib/api.js'

vi.mock('../../../lib/UserPreferencesContext.jsx', async (importOriginal) => {
  const { useState } = await import('react')
  return { ...(await importOriginal()), useUserPreference: (_key, initial) => useState(initial), useDeviceLayoutPreference: (_key, initial) => useState(initial) }
})
vi.mock('../../../help/FeatureExplainer.jsx', () => ({ default: () => null }))
vi.mock('../../../contexts/VaultGateContext.jsx', () => ({ useVaultGateContext: () => ({ withVaultOpen: request => request() }) }))
const removeRow = vi.hoisted(() => vi.fn())
vi.mock('../../../lib/api.js', () => ({
  saveBlob: vi.fn(),
  api: Object.fromEntries([
    'getDataProblems', 'reportDataProblem', 'checkDataProblem', 'callDataProblemFine',
    'updateDataProblemRow', 'getDataProblemReport', 'getDataProblemSummary', 'setDataProblemStatus',
    'readDataProblemStatement', 'clearDataProblemStatements', 'closeDataProblem', 'logClientLoadFailure', 'reportDataProblemsById', 'editDataProblemReport', 'getTransactionDataProblem',
    'addMissingTransaction', 'dropAddedCopy', 'correctDataProblemRow',
  ].map(name => [name, vi.fn()]).concat([['removeDataProblemRow', removeRow]])),
}))

const ENTRY = {
  id: 'e1', txn_id: 't1', external_transaction_id: 'x:bad', date: '2026-03-04', posted_date: '2026-03-04',
  amount: 42, description: 'HARBOR GROCERY', account_name: 'Checking', expected_date: null, expected_amount: null,
  result: 'unchanged', ledger: 'live', has_record: true, record: { id: 'bad' }, sent: null, can_update: false,
  ledger_right: false, can_correct: false, correct_blocked: null,
  balance: null, beside: null, statement: null,
}
const problem = (over = {}, entry = {}) => ({
  id: 'p1', kind: 'extra', status: 'found', provider: 'simplefin', source_name: 'Harborline Bank',
  created_at: '2026-03-05T10:00:00.000Z', reported_at: null, claimed_fixed_at: null, last_checked_at: null,
  still_wrong_at: null, report_text: null, from_connection: true, can_check: true,
  transactions: [{ ...ENTRY, ...entry }], ...over,
})

async function show(...problems) {
  api.getDataProblems.mockResolvedValue({ problems })
  render(<MemoryRouter><DataProblemsDialog onClose={vi.fn()} /></MemoryRouter>)
  await screen.findByText(problems.length ? /Harborline Bank/ : 'No data problems.')
}
const button = name => screen.queryByRole('button', { name })

beforeEach(() => { for (const fn of Object.values(api)) fn.mockReset(); api.logClientLoadFailure.mockResolvedValue({}) })
afterEach(cleanup)

describe('DataProblemsDialog', () => {
  it('asks for the evidence before it will write a report', async () => {
    await show(problem({}, { has_record: false, record: null, result: null }))
    expect(button('Generate problem report…').disabled).toBe(true)
    api.checkDataProblem.mockResolvedValue({ problems: [problem()] })
    await userEvent.click(button('Get the provider’s data'))
    await waitFor(() => expect(button('Check now')).toBeTruthy())
    expect(button('Generate problem report…').disabled).toBe(false)
  })

  it('never offers to check a file, and says it is closed by hand', async () => {
    await show(problem({ from_connection: false, can_check: false }))
    expect(button('Check now')).toBeNull()
    expect(screen.getByText(/closed by hand/)).toBeTruthy()
  })

  it('offers the correction only where the server says there is one, and removal only for a live extra copy', async () => {
    await show(problem({ kind: 'wrong_date', status: 'fixed' }, { result: 'fixed', can_correct: true, sent: { date: '2026-03-06', amount: 42 } }))
    expect(button('Correct in ledger')).toBeTruthy()
    expect(button('Remove from ledger')).toBeNull()
    cleanup()
    await show(problem({}, { ledger: 'trash' }))
    expect(button('Remove from ledger')).toBeNull()
    expect(screen.getByText('Removed from the ledger')).toBeTruthy()
  })

  it('offers a missing transaction for the ledger, and one copy to drop once the source has sent it too', async () => {
    const missing = { txn_id: null, ledger: 'gone', external_transaction_id: null, result: 'unchanged', can_add: true, in_ledger_twice: false }
    await show(problem({ kind: 'missing' }, missing))
    expect(screen.getByText('Still not sent')).toBeTruthy()
    expect(button('Dismiss')).toBeTruthy()
    expect(button('Keep the one sent')).toBeNull()
    const twice = problem({ kind: 'missing', status: 'fixed' }, { ...missing, ledger: 'live', result: 'fixed', can_add: false, in_ledger_twice: true })
    api.addMissingTransaction.mockResolvedValue({ problems: [twice] })
    await userEvent.click(button('Add to ledger'))
    await screen.findByText(/the ledger has it twice/)
    expect(button('Add to ledger')).toBeNull()
    api.dropAddedCopy.mockResolvedValue({ problems: [] })
    await userEvent.click(button('Keep the one sent'))
    expect(api.dropAddedCopy).toHaveBeenCalledWith('p1', 'e1')
  })

  it('shows the ledger and the source apart, and corrects the ledger while the source is still wrong', async () => {
    const wrong = (over, entry) => problem({ kind: 'wrong_amount', status: 'reported', reported_at: '2026-03-05', ...over }, { expected_amount: 42.17, can_correct: true, ...entry })
    await show(wrong())
    expect(screen.getByText('Ledger: 1 to resolve')).toBeTruthy()
    expect(screen.getByText('Harborline Bank: reported Mar 5, 2026')).toBeTruthy()
    api.correctDataProblemRow.mockResolvedValue({ problems: [wrong({}, { can_correct: false, ledger_right: true })] })
    await userEvent.click(button('Correct in ledger'))
    await screen.findByText('Ledger: corrected')
    expect(api.correctDataProblemRow).toHaveBeenCalledWith('p1', 'e1')
    expect(button('Correct in ledger')).toBeNull()
  })

  it('offers to dismiss a missing transaction only until it is in the ledger', async () => {
    const missing = { result: 'unchanged', can_add: true, ledger: 'gone' }
    await show(problem({ kind: 'missing' }, missing))
    api.addMissingTransaction.mockResolvedValue({
      problems: [problem({ kind: 'missing' }, { ...missing, can_add: false, ledger: 'live', ledger_right: true })] })
    await userEvent.click(button('Add to ledger'))
    await screen.findByText('Added to the ledger by hand')
    expect(button('Dismiss')).toBeNull()
    expect(button('Close…')).toBeTruthy()
  })

  it('says why an amount cannot be corrected instead of offering it', async () => {
    await show(problem({ kind: 'wrong_amount' }, { expected_amount: 42.17, can_correct: true, correct_blocked: 'It is split.' }))
    expect(screen.getByText('It is split.')).toBeTruthy()
    expect(button('Correct in ledger')).toBeNull()
  })

  it('removes through the mutation layer, so figures elsewhere follow', async () => {
    const changed = vi.fn()
    window.addEventListener('luma:transactions-changed', changed)
    await show(problem())
    removeRow.mockResolvedValue({ problems: [problem({}, { ledger: 'trash' })] })
    await userEvent.click(button('Remove from ledger'))
    await screen.findByText(/Later syncs leave it out/)
    window.removeEventListener('luma:transactions-changed', changed)
    expect(removeRow).toHaveBeenCalledWith('p1', 'e1')
    expect(changed).toHaveBeenCalled()
  })

  it('says which accounts and days still need a statement, until every one is covered', async () => {
    const savings = { ...ENTRY, id: 'e2', date: '2026-03-09', description: 'QUIET TEA', account_name: 'Savings' }
    const verdict = { verdict: 'wrong', lines: [{ page: null, text: '03/04 HARBOR GROCERY 42.17' }] }
    const covering = (...ids) => problem({
      transactions: [ENTRY, savings].map(e => (ids.includes(e.id) ? { ...e, statement: verdict } : e)),
    })
    await show(covering())
    await userEvent.click(button('Statement…'))
    api.readDataProblemStatement
      .mockResolvedValueOnce({ covered: 1, problems: [covering('e1')] })
      .mockResolvedValueOnce({ covered: 0, problems: [covering('e1')] })
      .mockResolvedValueOnce({ covered: 1, problems: [covering('e1', 'e2')] })
    const add = (...names) =>
      userEvent.upload(document.querySelector('input[type=file]'), names.map(name => new File(['x'], name)))
    await add('checking.csv', 'other.csv')
    expect(await screen.findByText(/^Savings: Mar 9, 2026$/)).toBeTruthy()
    expect(screen.queryByText(/^Checking: /)).toBeNull()
    expect(screen.getByText('other.csv: covers none of these transactions')).toBeTruthy()
    const grocery = within(screen.getByRole('region', { name: /^HARBOR GROCERY/ }))
    expect(grocery.getByText('No $42.00 on the statement')).toBeTruthy()
    await add('savings.csv')
    expect(await screen.findByText('All of the issues have supporting evidence')).toBeTruthy()
    await userEvent.click(button('Done'))
    expect(button('Statement (2 of 2)…')).toBeTruthy()
  })

  it('sets the day as it was sent beside the statement, with the extra one unmatched', async () => {
    const sent = (id, amount, date = '2026-03-04') => ({ id, amount, date, description: id })
    await show(problem({}, {
      beside: { ...ENTRY, id: 'b1', txn_id: 'real', amount: 42.17 },
      statement: {
        verdict: 'wrong', lines: [{ page: null, text: '03/04 HARBOR GROCERY 42.17' }],
        sides: [
          { sent: sent('real', 42.17), line: '03/04 HARBOR GROCERY 42.17' },
          { sent: sent('fuel', 18.35, '2026-03-05'), line: '03/04 CORNER FUEL 18.35' },
          { sent: null, line: '03/04 BANK FEE 3.00' },
          { sent: sent('t1', 42), line: null },
        ],
      },
    }))
    await userEvent.click(button('Statement (1 of 1)…'))
    expect(screen.getByText('No $42.00 on the statement, only the $42.17 matching the other transaction')).toBeTruthy()
    const table = within(screen.getByRole('table', { name: 'Everything for Mar 4, 2026' }))
    expect(table.getByText('SimpleFIN sent')).toBeTruthy()
    const rows = table.getAllByRole('row').slice(1).map(row => row.textContent)
    expect(rows[1]).toContain('(Mar 5, 2026)')
    expect(rows[2]).toBe('No match03/04 BANK FEE 3.00')
    expect(rows[3]).toMatch(/^t1.*Missing from the statement$/)
  })

  it('saves the report as it was edited', async () => {
    await show(problem())
    api.getDataProblemReport.mockResolvedValue({ text: 'Draft' })
    await userEvent.click(button('Generate problem report…'))
    await userEvent.type(await screen.findByLabelText('Report text'), ' edited')
    api.setDataProblemStatus.mockResolvedValue({ problems: [problem({ status: 'reported' })] })
    await userEvent.click(button('Mark as reported'))
    expect(api.setDataProblemStatus).toHaveBeenCalledWith('p1', { status: 'reported', text: 'Draft edited', entry_ids: ['e1'] })
    await waitFor(() => expect(button('Said to be fixed')).toBeTruthy())
  })

  it('reports only the chosen transactions, and cannot choose one without its original data', async () => {
    const entries = [ENTRY, { ...ENTRY, id: 'e2', description: 'CORNER FUEL' }, { ...ENTRY, id: 'e3', description: 'QUIET TEA', has_record: false }]
    await show(problem({ transactions: entries }))
    await userEvent.click(button('Generate problem report…'))
    expect(screen.getByRole('checkbox', { name: /QUIET TEA/ }).disabled).toBe(true)
    await userEvent.click(screen.getByRole('checkbox', { name: /CORNER FUEL/ }))
    api.getDataProblemReport.mockResolvedValue({ text: 'Draft' })
    await userEvent.click(button('Write the report'))
    expect(api.getDataProblemReport).toHaveBeenCalledWith('p1', ['e1'])
    await screen.findByLabelText('Report text')
    api.setDataProblemStatus.mockResolvedValue({ problems: [problem()] })
    await userEvent.click(button('Mark as reported'))
    expect(api.setDataProblemStatus.mock.calls[0][1].entry_ids).toEqual(['e1'])
  })

  it('records a report sent elsewhere without needing the original data, for transactions ticked by hand', async () => {
    const bare = { ...ENTRY, has_record: false }
    await show(problem({ transactions: [bare, { ...bare, id: 'e2', description: 'CORNER FUEL' }] }))
    await userEvent.click(button('Already reported…'))
    expect(button('Mark as reported').disabled).toBe(true)
    await userEvent.click(screen.getByRole('checkbox', { name: /CORNER FUEL/ }))
    await userEvent.type(screen.getByLabelText('Ticket number'), 'T-100')
    fireEvent.change(screen.getByLabelText('Date sent'), { target: { value: '2026-03-04' } })
    api.setDataProblemStatus.mockResolvedValue({ problems: [problem({ status: 'reported', ticket: 'T-100', reported_at: '2026-03-04' })] })
    await userEvent.click(button('Mark as reported'))
    expect(api.setDataProblemStatus).toHaveBeenCalledWith('p1', {
      status: 'reported', text: '', ticket: 'T-100', reported_on: '2026-03-04', entry_ids: ['e2'],
    })
    await screen.findByText('Ticket T-100')
  })

  it('adds a ticket to a sent report without touching the time it was sent', async () => {
    await show(problem({ status: 'reported', reported_at: '2026-03-05T10:00:00.000Z', report_text: 'As sent' }))
    await userEvent.click(button('Report details…'))
    await userEvent.type(screen.getByLabelText('Ticket number'), 'T-7')
    api.editDataProblemReport.mockResolvedValue({ problems: [problem()] })
    await userEvent.click(button('Save'))
    expect(api.editDataProblemReport).toHaveBeenCalledWith('p1', { text: 'As sent', ticket: 'T-7', reported_on: null })
  })

  it('adds several by id', async () => {
    await show()
    await userEvent.click(button('Add by id…'))
    await userEvent.click(button('Wrong date'))
    await userEvent.type(screen.getByLabelText(/then the correct date/), 'a 2026-03-04{enter}b 2026-03-05')
    api.reportDataProblemsById.mockResolvedValue({ problems: [problem({ kind: 'wrong_date' })] })
    await userEvent.click(button('Add'))
    expect(api.reportDataProblemsById).toHaveBeenCalledWith({ kind: 'wrong_date', text: 'a 2026-03-04\nb 2026-03-05' })
    await screen.findByText('Added.')
  })

  it('closes only after confirming', async () => {
    await show(problem())
    await userEvent.click(button('Close…'))
    expect(api.closeDataProblem).not.toHaveBeenCalled()
    api.closeDataProblem.mockResolvedValue({ problems: [] })
    await userEvent.click(button('Close the problem'))
    await screen.findByText('No data problems.')
  })
})

describe('TransactionProblemLine', () => {
  it('offers a report until the transaction is listed, then says where its problem stands', async () => {
    api.getTransactionDataProblem.mockResolvedValue({ problem: null })
    render(<MemoryRouter><TransactionProblemLine txn={{ id: 't1' }} /></MemoryRouter>)
    await screen.findByRole('button', { name: 'Report a data problem…' })
    api.getTransactionDataProblem.mockResolvedValue({ problem: { status: 'reported', ticket: 'T-100' } })
    window.dispatchEvent(new CustomEvent('luma:data-mutated'))
    await screen.findByRole('button', { name: 'Data problem: reported, ticket T-100' })
    expect(button('Report a data problem…')).toBeNull()
  })
})

describe('ReportDataProblemDialog', () => {
  it('sends a wrong amount with the sign the ledger stores', async () => {
    api.reportDataProblem.mockResolvedValue({ problems: [] })
    render(<MemoryRouter><ReportDataProblemDialog txn={{ id: 't1', date: '2026-03-04', amount: -420, merchant_name: 'Payroll' }} onClose={vi.fn()} /></MemoryRouter>)
    await userEvent.click(button('Wrong amount'))
    const group = screen.getByRole('group', { name: 'Direction' })
    expect(within(group).getByRole('button', { name: 'Received' }).getAttribute('aria-pressed')).toBe('true')
    await userEvent.clear(screen.getByLabelText('Correct amount'))
    await userEvent.type(screen.getByLabelText('Correct amount'), '42.17')
    await userEvent.click(button('Add'))
    expect(api.reportDataProblem.mock.calls[0][0]).toMatchObject({ kind: 'wrong_amount', txn_id: 't1', expected_amount: -42.17 })
    await screen.findByText('Data problem added')
  })
})
