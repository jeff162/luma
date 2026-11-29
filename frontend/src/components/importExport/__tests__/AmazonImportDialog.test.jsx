// @vitest-environment jsdom

// The Amazon import form's account pickers, which offer accounts the way the other import pickers do
// (`selectableAccountOptions`). Account names here are invented.

import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

const api = vi.hoisted(() => ({
  getAccounts: vi.fn(),
  getCategories: vi.fn(),
  getAmazonFundingCategory: vi.fn(),
  getAmazonProfiles: vi.fn(),
  scanAmazonFiles: vi.fn(),
}))
vi.mock('../../../lib/api.js', () => ({ api }))
vi.mock('../../../lib/UserPreferencesContext.jsx', async (importOriginal) => {
  const { useState } = await import('react')
  return { ...(await importOriginal()), useUserPreference: (_key, initial) => useState(initial) }
})

const { AmazonImportDialog } = await import('../AmazonImportDialog.jsx')
const { AppSessionProvider } = await import('../../../lib/AppSessionContext.jsx')

const CARD = { id: 'card', name: 'Rewards Card', display_name: 'Rewards Card', type: 'credit' }
const MEMBER = { id: 'card-member', name: 'CREDIT CARD', display_name: 'Rewards Card', type: 'credit',
  parent_account_id: 'card' }
const CHECKING = { id: 'checking', name: 'Everyday Checking', display_name: 'Everyday Checking', type: 'depository' }

function renderWithCard(instrument) {
  api.getAccounts.mockResolvedValue([CARD, CHECKING, MEMBER])
  api.getCategories.mockResolvedValue([])
  api.getAmazonFundingCategory.mockResolvedValue(null)
  api.scanAmazonFiles.mockResolvedValue({ instruments: [{ last4: '4417', network: 'Visa', ...instrument }] })
  render(
    <AppSessionProvider value={{ canAdminister: true }}>
      <AmazonImportDialog files={[new File(['x'], 'orders.csv')]} onClose={() => { }} onImported={() => { }} />
    </AppSessionProvider>,
  )
}

async function offered(pickerName) {
  await userEvent.click(await screen.findByRole('combobox', { name: pickerName }))
  return screen.getAllByRole('option').map(option => option.textContent)
}
const offeredAccounts = () => offered('Account for Visa ···4417')

afterEach(() => {
  cleanup()
  for (const fn of Object.values(api)) fn.mockReset()
})

describe('AmazonImportDialog payment cards', () => {
  it('offers each account once, leaving merged members out', async () => {
    renderWithCard({ state: 'unmapped' })
    expect(await offeredAccounts()).toEqual([
      '— Select —', 'Rewards Card', 'Everyday Checking', 'Untracked — not my account', '＋ New account…',
    ])
  })

  it('keeps the member a card is already mapped to, labelled with its group', async () => {
    renderWithCard({ state: 'mapped', funding_account_id: 'card-member' })
    expect(await offeredAccounts()).toContain('CREDIT CARD — in Rewards Card')
  })
})

describe('AmazonImportDialog account picker', () => {
  it('offers a merged Amazon account once', async () => {
    const orders = { id: 'orders', name: 'Amazon household', display_name: 'Amazon household', type: 'amazon' }
    const ordersMember = { id: 'orders-member', name: 'Amazon old', display_name: 'Amazon household',
      type: 'amazon', parent_account_id: 'orders' }
    api.getAccounts.mockResolvedValue([orders, ordersMember])
    api.getCategories.mockResolvedValue([])
    api.getAmazonFundingCategory.mockResolvedValue(null)
    api.scanAmazonFiles.mockResolvedValue({ instruments: [] })
    render(
      <AppSessionProvider value={{ canAdminister: true }}>
        <AmazonImportDialog files={[new File(['x'], 'orders.csv')]} onClose={() => { }} onImported={() => { }} />
      </AppSessionProvider>,
    )
    await screen.findByText('Select an account…')
    expect(await offered('Import into account'))
      .toEqual(['Select an account…', 'Amazon household', '＋ New Amazon account…'])
  })
})
