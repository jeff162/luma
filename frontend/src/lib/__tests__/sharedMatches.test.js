// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { describe, expect, it } from 'vitest'
import { groupSharedMatches } from '../sharedMatches.js'

const row = (number, rival) => ({
  kind: 'hard_reject', incoming: { row_number: number }, matched: rival ? { contested: { row: rival } } : {},
})
const numbers = list => [...list].map(entry => entry.incoming.row_number)

describe('groupSharedMatches', () => {
  it('moves the row with the match up to the first row left over, and shows the match once', () => {
    const { entries, repeats } = groupSharedMatches([row(5, 2), row(1), row(2), row(7, 2)])
    expect(numbers(entries)).toEqual([2, 5, 7, 1])
    expect(numbers(repeats)).toEqual([5, 7])
  })

  it('shows the match on the first row left over when the row that has it is filtered out', () => {
    const { entries, repeats } = groupSharedMatches([row(5, 2), row(1), row(7, 2)])
    expect(numbers(entries)).toEqual([5, 7, 1])
    expect(numbers(repeats)).toEqual([7])
  })
})
