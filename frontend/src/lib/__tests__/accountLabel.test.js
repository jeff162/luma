import { describe, expect, it } from 'vitest'
import { accountLabel } from '../accountLabel.js'

describe('accountLabel', () => {
  it('names an account by the name the Accounts page shows, never with its mask', () => {
    expect(accountLabel({ name: 'Harborline Checking', mask: '6120' })).toBe('Harborline Checking')
    // A merged member carries its group's display name, which is the name everywhere outside that page.
    expect(accountLabel({ name: 'CREDIT CARD', display_name: 'Rewards Card (...2741)', mask: '2741' }))
      .toBe('Rewards Card (...2741)')
  })
})
