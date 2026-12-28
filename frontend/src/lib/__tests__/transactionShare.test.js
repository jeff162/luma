// @vitest-environment jsdom

// What a copied or shared transaction says about its categories. A split row's own `category_name` is the
// category it carried *before* it was split — kept only so un-splitting can restore it — so printing that
// names a category the transaction is no longer in, in text that leaves the app for an email or a note.

import { describe, expect, it } from 'vitest'
import {
  TRANSACTION_SHARE_COLUMNS, buildListShareHtml, buildListShareText, buildSingleShareHtml, getTransactionShareFields,
} from '../transactionShare.js'

const categoryOf = txn => TRANSACTION_SHARE_COLUMNS.find(col => col.key === 'category').get(txn)

const SPLIT = {
  id: 't1',
  date: '2026-04-10',
  amount: 100,
  merchant_name: 'Fixture Store',
  category_name: 'Groceries',   // the retained pre-split category
  is_split: true,
  split_part_id: null,
  split_parts: [
    { category_name: 'Groceries', amount: 60 },
    { category_name: 'Hardware', amount: 40 },
  ],
}

describe('the category a copied transaction reports', () => {
  it('names every category a split touched, not the one it carried before', () => {
    expect(categoryOf(SPLIT)).toBe('Groceries / Hardware')
  })

  it('reads the same in the single-transaction copy', () => {
    const fields = getTransactionShareFields(SPLIT)
    expect(fields.find(field => field.label === 'Category').value).toBe('Groceries / Hardware')
  })

  it('leaves an ordinary transaction exactly as it was', () => {
    expect(categoryOf({ ...SPLIT, is_split: false, split_parts: [] })).toBe('Groceries')
    expect(categoryOf({ id: 't2', amount: 5 })).toBe('Uncategorized')
  })

  it('reports a part row as the part it is', () => {
    // A category-scoped list returns one allocation, which has a category of its own.
    expect(categoryOf({ ...SPLIT, split_part_id: 'p2', category_name: 'Hardware' })).toBe('Hardware')
  })
})

describe('the plain-text list copy pasted into a spreadsheet', () => {
  it('keeps text that opens a formula as text, and a negative amount as a number', () => {
    const [, row] = buildListShareText([{ id: 't3', date: '2026-01-02', merchant_name: '=HYPERLINK("x")', amount: 17.99 }])
      .split('\n')
    expect(row).toContain(`"'=HYPERLINK(""x"")"`)
    expect(row).toMatch(/,-\$17\.99$/)
  })
})

describe('the formatted copy pasted into a spreadsheet', () => {
  const TXN = { id: 't4', date: '2026-01-02', merchant_name: '=HYPERLINK("x")', notes: '+1 due', amount: 17.99 }
  const cells = html => {
    const holder = document.createElement('div')
    holder.innerHTML = html
    return [...holder.querySelectorAll('td')].map(cell => cell.textContent)
  }

  it('guards the text cells of a list and leaves its amounts as numbers', () => {
    const row = cells(buildListShareHtml([TXN]))
    expect(row).toContain(`'=HYPERLINK("x")`)
    expect(row.at(-1)).toMatch(/^-/)
  })

  it('guards the values of a single transaction the same way', () => {
    const values = cells(buildSingleShareHtml(TXN))
    expect(values).toContain(`'=HYPERLINK("x")`)
    expect(values).toContain(`'+1 due`)
    expect(values[values.indexOf('Amount') + 1]).toMatch(/^-/)
  })
})
