import { describe, expect, it } from 'vitest'
import { ownerDeletionLines, ruleOwnerChoices } from '../owners.js'

const OWNERS = [{ id: 's', name: 'Shared', is_shared: 1 }, { id: 'a', name: 'Alice' }, { id: 'b', name: 'Bob' }]

describe('ruleOwnerChoices', () => {
  it('leaves Shared out, except on a rule already limited to it', () => {
    expect(ruleOwnerChoices(OWNERS, 'a').map(o => o.id)).toEqual(['a', 'b'])
    expect(ruleOwnerChoices(OWNERS, 's').map(o => o.id)).toEqual(['s', 'a', 'b'])
  })
})

describe('ownerDeletionLines', () => {
  const none = { accounts: 0, rules: 0, trashed_rules: 0, recurring_series: 0, shared: null }

  it('says nothing about rules when there are none', () => {
    expect(ownerDeletionLines('Alice', { ...none, accounts: 1 })).toEqual(['1 account assigned to Alice will have no owner.'])
  })

  it('reports the rules, those in the trash, and what Shared loses with it', () => {
    expect(ownerDeletionLines('Alice', {
      ...none, rules: 3, trashed_rules: 1, recurring_series: 1, shared: { ...none, accounts: 2 },
    })).toEqual([
      '3 rules limited to Alice (1 in the trash) will be permanently deleted.',
      "1 recurring series from Alice's rules will be deleted.",
      '2 accounts assigned to Shared will have no owner.',
      'Transactions keep the categories they have now.',
    ])
  })
})
