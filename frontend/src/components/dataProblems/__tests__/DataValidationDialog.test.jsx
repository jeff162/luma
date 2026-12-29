// @vitest-environment jsdom

// Every file is asked who it is from, and anything else only where it could not be worked out. What is found is
// ticked and recorded; the ledger is never touched here.

import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import DataValidationDialog from '../DataValidationDialog.jsx'
import { api } from '../../../lib/api.js'

vi.mock('../../../lib/UserPreferencesContext.jsx', async (importOriginal) => {
  const { useState } = await import('react')
  return { ...(await importOriginal()), useUserPreference: (_key, initial) => useState(initial), useDeviceLayoutPreference: (_key, initial) => useState(initial) }
})
vi.mock('../../../help/FeatureExplainer.jsx', () => ({ default: () => null }))
vi.mock('../../../lib/api.js', () => ({
  api: Object.fromEntries(['getValidationAccounts', 'getAccounts', 'getImportProfiles', 'previewCsv', 'checkFile', 'logClientLoadFailure', 'reportDataProblems']
    .map(name => [name, vi.fn()])),
}))

const CHECKING = { id: 'chk', name: 'Everyday', source_names: ['EVERYDAY CHECKING (4455)'], since: '2026-03-02', through: '2026-03-20' }
const PREVIEW = {
  headers: ['Date', 'Description', 'Amount'], header_fingerprint: 'f', suggested_profile_id: null, column_distinct_values: {},
  rows: [
    { Date: '03/02/2026', Description: 'HARBOR GROCERY', Amount: '-10.25' },
    { Date: '03/15/2026', Description: 'PAYROLL', Amount: '500.00' },
  ],
}
const PROFILE = {
  id: 'src', date_format: '%m/%d/%Y', amount_convention: 'single_signed', decimal_separator: 'point', skip_rows: 0,
  account_id: 'chk', column_map: { date: 'Date', description: 'Description', amount: 'Amount' },
}
const REPORT = {
  account_id: 'chk', account_name: 'Everyday', since: '2026-03-02', through: '2026-03-20', from: '2026-03-02', to: '2026-03-20',
  too_recent: 0, matched: 12, reversed: false, doubtful: false, recorded: 0, evidence_for: 0, missing: [], trashed: [], extra: [], wrong_amounts: [], exchanged: [],
}
const row = over => ({ date: '2026-03-05', amount: 42, description: 'SHOP', judged: true, fine: false, ...over })

const openProblems = vi.fn()

async function add({ preview = {}, profiles = [], report = {}, unreadable = 0 } = {}) {
  api.getValidationAccounts.mockResolvedValue({ accounts: [CHECKING] })
  api.getAccounts.mockResolvedValue([{ id: 'chk', name: 'Everyday' }, { id: 'cash', name: 'Cash' }])
  api.getImportProfiles.mockResolvedValue(profiles)
  api.previewCsv.mockResolvedValue({ ...PREVIEW, ...preview })
  api.checkFile.mockResolvedValue({ accounts: [{ ...REPORT, ...report }], unreadable })
  render(<DataValidationDialog onClose={vi.fn()} onOpenProblems={openProblems} />)
  await screen.findByText('Choose or drop CSV files')
  await userEvent.upload(document.querySelector('input[type=file]'), new File(['x'], 'bank.csv', { type: 'text/csv' }))
  return within(await screen.findByRole('region', { name: 'bank.csv' }))
}

beforeEach(() => { for (const fn of Object.values(api)) fn.mockReset(); api.logClientLoadFailure.mockResolvedValue({}) })
afterEach(cleanup)

// Add a file from a saved source and check it as the account holder's own.
async function checked(report, more = {}) {
  const card = await add({ preview: { suggested_profile_id: 'src' }, profiles: [PROFILE], report, ...more })
  await userEvent.click(await card.findByRole('button', { name: 'The bank or card company' }))
  await userEvent.click(card.getByRole('button', { name: 'Check' }))
  await card.findByText(/ matched\.$/)
  return card
}
const box = (card, name) => card.getByRole('checkbox', { name })

const EXTRA = row({ txn_id: 't1', description: 'PHANTOM', can_report: true })
const MISSING = row({ row: 4, description: 'TRANSFER', record: { Amount: '42' } })
const PAIR = {
  in_luma: row({ txn_id: 't5', amount: 4500, description: 'HARDWARE', can_report: true }),
  in_file: row({ row: 6, amount: 45, description: 'HARDWARE 114', record: { Amount: '45' } }), fine: false,
}

it('asks only who the file is from when the rest could be worked out', async () => {
  const card = await add({ preview: { suggested_profile_id: 'src' }, profiles: [{ ...PROFILE, name: 'Budget Friend' }] })
  const check = await card.findByRole('button', { name: 'Check' })
  expect(check.disabled).toBe(true)
  expect(card.queryByText('Date format')).toBeNull()
  await userEvent.click(card.getByRole('button', { name: 'Another service' }))
  expect(card.getByLabelText('Name of the service').value).toBe('Budget Friend')
  await userEvent.click(check)
  await card.findByText('No problems detected')
  expect(api.checkFile.mock.calls[0][1]).toMatchObject({ accounts: { '': 'chk' }, amount_convention: 'single_signed', from_holder: false })
})

it('asks which account a file is for where it cannot tell', async () => {
  const card = await add()
  await userEvent.click(await card.findByRole('button', { name: 'The bank or card company' }))
  const check = card.getByRole('button', { name: 'Check' })
  expect(check.disabled).toBe(true)
  await userEvent.click(card.getByRole('combobox', { name: 'Account' }))
  await userEvent.click(await screen.findByRole('option', { name: /Everyday/ }))
  await userEvent.click(check)
  await waitFor(() => expect(api.checkFile.mock.calls[0][1]).toMatchObject({ accounts: { '': 'chk' }, from_holder: true }))
})

it('records what is ticked, with a guess left unticked, then compares the file again', async () => {
  const card = await checked({ extra: [EXTRA], missing: [MISSING], wrong_amounts: [PAIR] })
  expect(card.getByText('3 problems detected')).toBeTruthy()
  expect(box(card, /PHANTOM/).checked).toBe(true)
  expect(box(card, /HARDWARE/).checked).toBe(false)
  await userEvent.click(box(card, /PHANTOM/))
  await userEvent.click(box(card, /HARDWARE/))
  api.checkFile.mockResolvedValue({ accounts: [{ ...REPORT, recorded: 2, evidence_for: 2, extra: [EXTRA] }], unreadable: 0 })
  expect(screen.queryByRole('button', { name: 'Open problem list' })).toBeNull()
  await userEvent.click(screen.getByRole('button', { name: 'Add 2 to list of problems' }))
  expect(api.reportDataProblems).toHaveBeenCalledWith([
    { kind: 'missing', account_id: 'chk', date: '2026-03-05', amount: 42, description: 'TRANSFER', record: { Amount: '42' }, from_holder: true, service: null },
    { kind: 'wrong_amount', txn_id: 't5', expected_amount: 45 },
  ])
  await screen.findByText('2 added to the list of problems.')
  await card.findByText('1 problem detected')
  expect(screen.getByRole('button', { name: 'Open problem list' })).toBeTruthy()
  expect(card.getByText(/^This file contains evidence for all 2/).textContent).toBe('This file contains evidence for all 2 existing problems.')
  expect(box(card, /PHANTOM/).checked).toBe(false)
  await userEvent.click(card.getByRole('button', { name: 'existing problems' }))
  expect(openProblems).toHaveBeenCalled()
})

it('separates a pair that is not one transaction', async () => {
  const card = await checked({ wrong_amounts: [PAIR] })
  await userEvent.click(card.getByRole('button', { name: 'Not the same transaction' }))
  expect(within(card.getByRole('group', { name: 'Missing from Luma' })).getByText('HARDWARE 114')).toBeTruthy()
  expect(within(card.getByRole('group', { name: 'Not in the file' })).getByText('HARDWARE')).toBeTruthy()
  expect(card.getByText('2 problems detected')).toBeTruthy()
})

it('ticks nothing when most of the file does not match', async () => {
  const card = await checked({ matched: 0, doubtful: true, missing: [MISSING] })
  expect(card.getByText(/may be for a different account/)).toBeTruthy()
  expect(box(card, /TRANSFER/).checked).toBe(false)
})

it('keeps what was called fine out of the way, and what no source sent out of the record', async () => {
  const card = await checked({
    extra: [{ ...EXTRA, fine: true }, row({ txn_id: 't3', description: 'TYPED', can_report: false })],
    trashed: [row({ row: 5, txn_id: 't2', description: 'BINNED', as_duplicate: true })], too_recent: 2,
  }, { unreadable: 1 })
  expect(card.queryByText('PHANTOM')).toBeNull()
  expect(card.getByText('1 problem detected')).toBeTruthy()
  expect(card.queryByRole('checkbox')).toBeNull()
  expect(card.getByText('Set aside as a duplicate')).toBeTruthy()
  expect(card.getByText(/1 row could not be read/)).toBeTruthy()
  expect(card.getByText(/2 transactions after/)).toBeTruthy()
  await userEvent.click(card.getByRole('button', { name: 'Show' }))
  expect(box(card, /PHANTOM/).checked).toBe(false)
})

it.each([
  ['The bank or card company', 1, 1, 'This file contains evidence for the existing problem.'],
  ['The bank or card company', 7, 5, 'This file contains evidence for 5 of the 7 existing problems.'],
  ['The bank or card company', 7, 0, null],
  ['Another service', 7, 0, '7 existing problems.'],
])('says what a file from %s shows of %i existing problems: %i', async (from, recorded, covered, text) => {
  const card = await add({ preview: { suggested_profile_id: 'src' }, profiles: [PROFILE], report: { recorded, evidence_for: covered } })
  await userEvent.click(await card.findByRole('button', { name: from }))
  await userEvent.click(card.getByRole('button', { name: 'Check' }))
  await card.findByText('No new problems detected')
  const link = card.queryByRole('button', { name: /^existing problem/ })
  expect(link && link.parentElement.textContent).toBe(text)
})
