// @vitest-environment jsdom

// The picker remembers, inside an `AccountPickerRecall`, the last account chosen and opens an empty picker
// on it without choosing it. Account names are invented.

import { afterEach, describe, expect, it, vi } from 'vitest'
import { useState } from 'react'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import AccountPicker, { AccountPickerRecall } from '../AccountPicker.jsx'

afterEach(cleanup)

const ACCOUNTS = [
  { id: 'a', name: 'Alder Checking' },
  { id: 'b', name: 'Birch Rewards' },
  { id: 'c', name: 'Cedar Savings' },
]

function Row({ name, onSelect = () => {} }) {
  const [value, setValue] = useState('')
  return (
    <AccountPicker
      aria-label={name}
      value={value}
      options={ACCOUNTS}
      onSelectAccount={account => { setValue(account.id); onSelect(account.id) }}
    />
  )
}

function highlighted(pickerName) {
  const id = screen.getByRole('combobox', { name: pickerName }).getAttribute('aria-activedescendant')
  return id ? document.getElementById(id) : null
}

describe('AccountPicker recall', () => {
  it('opens an empty picker on the last account chosen, without choosing it', async () => {
    const onSecond = vi.fn()
    render(<AccountPickerRecall><Row name="first" /><Row name="second" onSelect={onSecond} /></AccountPickerRecall>)

    await userEvent.click(screen.getByRole('combobox', { name: 'first' }))
    await userEvent.click(screen.getByRole('option', { name: 'Birch Rewards' }))
    await userEvent.click(screen.getByRole('combobox', { name: 'second' }))

    expect(highlighted('second').textContent).toBe('Birch Rewards')
    expect(highlighted('second').getAttribute('aria-selected')).toBe('false')
    expect(onSecond).not.toHaveBeenCalled()

    await userEvent.keyboard('{Enter}')
    expect(onSecond).toHaveBeenCalledWith('b')
  })

  it('opens at the top outside a recall', async () => {
    render(<><Row name="first" /><Row name="second" /></>)

    await userEvent.click(screen.getByRole('combobox', { name: 'first' }))
    await userEvent.click(screen.getByRole('option', { name: 'Birch Rewards' }))
    await userEvent.click(screen.getByRole('combobox', { name: 'second' }))

    expect(highlighted('second')).toBeNull()
  })
})
