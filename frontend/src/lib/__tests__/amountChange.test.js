import { describe, expect, it } from 'vitest'
import { reimbursementAmountChange, transactionAmountChange } from '../amountChange.js'

describe('transactionAmountChange', () => {
  const removed = {
    from: 100, outcome: 'split_removed',
    parts: [{ category: 'Groceries', amount: 60, label: 'Weekly shop' }, { category: null, amount: 40, label: null }],
    claims: [{ counterparty: 'Dana', amount: 40 }],
  }

  it('lists every part and claim a removed split held', () => {
    const { lines } = transactionAmountChange({ needs_review: 1, amount_change: removed })
    expect(lines).toHaveLength(3)
    expect(lines[0]).toMatch(/Groceries.*Weekly shop.*60\.00/)
    expect(lines[2]).toMatch(/Dana.*40\.00/)
  })

  it('says nothing once the row is reviewed', () => {
    expect(transactionAmountChange({ needs_review: 0, amount_change: removed })).toBeNull()
    expect(transactionAmountChange({ needs_review: 1, amount_change: null })).toBeNull()
  })
})

describe('reimbursementAmountChange', () => {
  it('names the transaction and the claim it lost', () => {
    const line = reimbursementAmountChange({ payee: 'Concert Tickets', from: 500, released: 375, reopened: false })
    expect(line).toMatch(/Concert Tickets.*500\.00.*375\.00/)
    expect(line).not.toMatch(/reopened/)
  })
})
