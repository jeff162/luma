// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { describe, expect, it } from 'vitest'
import { taskNavPath } from '../navTaskAttention.js'

const NAV = ['/', '/transactions', '/accounts', '/help']

describe('taskNavPath', () => {
  it('matches a link by its path, ignoring the query', () => {
    expect(taskNavPath('/accounts?tab=connections', NAV)).toBe('/accounts')
  })
  it('matches a page under a nav path', () => {
    expect(taskNavPath('/help/running-a-server', NAV)).toBe('/help')
  })
  it('does not let the dashboard claim every link, nor a path that only shares a prefix', () => {
    expect(taskNavPath('/rules?findings=conflicts', NAV)).toBeNull()
    expect(taskNavPath('/transactions-old', NAV)).toBeNull()
    expect(taskNavPath('/', NAV)).toBe('/')
  })
})
