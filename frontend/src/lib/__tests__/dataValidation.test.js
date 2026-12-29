import { expect, it } from 'vitest'
import { matchAccounts, pairKey, recordingOf, splitPairs, withPostingDate } from '../dataValidation.js'

const accounts = [
  { id: 'chk', name: 'Everyday' }, { id: 'chk-fed', name: 'Everyday feed', parent_account_id: 'chk' }, { id: 'cash', name: 'Harbor Cash' },
]
const checkable = [{ id: 'chk', name: 'Everyday', source_names: ['CHECKING (4455)'] }]
const match = (values, profile = null) => matchAccounts(values, { profile, accounts, checkable })

it('takes a saved assignment to the account group it belongs to', () => {
  expect(match(['Main'], { column_map: { account_assignments: { Main: 'chk-fed' } } })).toEqual({ Main: 'chk' })
})

it('matches a full account number to the last digits the provider gives', () => {
  expect(match(['000998874455'])).toEqual({ '000998874455': 'chk' })
})

it('leaves out an account no connection feeds, and a value it cannot place', () => {
  expect(match(['Harbor Cash', 'Elsewhere'])).toEqual({})
})

it('compares both dates of a file that has a posting date, whichever one an import takes', () => {
  const file = (...headers) => ({ headers, rows: [Object.fromEntries(headers.map(header => [header, '03/05/2026']))] })
  const both = { date: 'Transaction Date', posted_date: 'Post Date' }
  expect(withPostingDate({ date: 'Post Date' }, file('Transaction Date', 'Post Date'))).toEqual(both)
  expect(withPostingDate({ date: 'Transaction Date' }, file('Transaction Date', 'Post Date'))).toEqual(both)
  expect(withPostingDate({ date: 'Posting Date' }, file('Posting Date', 'Amount'))).toEqual({ date: 'Posting Date' })
  expect(withPostingDate({ date: 'Date' }, { headers: ['Date', 'Posted'], rows: [{ Date: '03/05/2026', Posted: 'yes' }] })).toEqual({ date: 'Date' })
})

it('puts a separated pair back on each side, except a side outside the days compared', () => {
  const pair = { in_luma: { txn_id: 't', date: '2026-03-05', judged: true }, in_file: { row: 4, date: '2026-03-07', judged: false } }
  const account = { wrong_amounts: [pair], extra: [], missing: [] }
  expect(splitPairs(account, [])).toBe(account)
  expect(splitPairs(account, [pairKey(pair)])).toMatchObject({ wrong_amounts: [], extra: [pair.in_luma], missing: [] })
})

it('records once what two files show, quoting the account holder’s own', () => {
  const missing = (row, description) => ({ row, date: '2026-03-05', amount: 6, description, record: {} })
  const file = (fromHolder, ...rows) => ({
    fromHolder, service: 'Budget Friend', ticks: {}, apart: [],
    report: { accounts: [{ account_id: 'chk', extra: [{ txn_id: 't', can_report: true }], missing: rows, wrong_amounts: [], exchanged: [] }] },
  })
  const recorded = recordingOf([file(false, missing(1, 'Ride'), missing(2, 'Ride')), file(true, missing(9, 'RIDE 77'))])
  expect(recorded.map(one => [one.kind, one.description, one.service])).toEqual([
    ['extra', undefined, undefined], ['missing', 'RIDE 77', null], ['missing', 'Ride', 'Budget Friend'],
  ])
})
