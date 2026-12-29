// @vitest-environment jsdom
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react'
import BalanceDiscrepancies from '../BalanceDiscrepancies.jsx'
import { api } from '../../../lib/api.js'

const ITEM = {
  since: '2026-03-16', amount: 200, since_balance: 1200, agreed_on: '2026-03-14', agreed_balance: 1000,
  rows_from: '2026-03-12', rows_to: '2026-03-18',
}
const MISSING = {
  kind: 'missing', txn_id: 't1', date: '2026-03-15', amount: -200, account_name: 'Harborline Checking', listed: false, can_list: true,
}

let onChanged, onError
const show = likely => render(
  <BalanceDiscrepancies accountId="sav" discrepancies={[{ ...ITEM, likely }]} onChanged={onChanged} onError={onError} />)

describe('the likely cause of a balance discrepancy', () => {
  beforeEach(() => { onChanged = vi.fn(); onError = vi.fn() })
  afterEach(() => { cleanup(); vi.restoreAllMocks() })

  it('names the missing side of a transfer and adds it', async () => {
    const list = vi.spyOn(api, 'listBalanceDiscrepancyProblem').mockResolvedValue({ ok: true })
    show(MISSING)
    expect(screen.getByText(/Likely missing: the other side of the .* transfer from Harborline Checking/)).toBeTruthy()
    expect(screen.queryByText(/may be missing or recorded twice/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Add to list of problems' }))
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
    expect(list).toHaveBeenCalledWith('sav', '2026-03-16')
  })

  it('reports a failure to the caller', async () => {
    vi.spyOn(api, 'listBalanceDiscrepancyProblem').mockRejectedValue(new Error('no'))
    show(MISSING)
    fireEvent.click(screen.getByRole('button', { name: 'Add to list of problems' }))
    await waitFor(() => expect(onError).toHaveBeenCalled())
    expect(onChanged).not.toHaveBeenCalled()
  })

  it('says when an extra one is already listed, and offers nothing', () => {
    show({ kind: 'extra', txn_id: 't2', date: '2026-03-15', amount: -200, listed: true, can_list: false })
    expect(screen.getByText(/Likely extra: .*200\.00 \(in the list of problems\)/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Add to list of problems' })).toBeNull()
  })

  it('shows only the difference when nothing explains it', () => {
    show(null)
    expect(screen.getByText(/may be missing or recorded twice/)).toBeTruthy()
    expect(screen.queryByText(/Likely/)).toBeNull()
  })
})
