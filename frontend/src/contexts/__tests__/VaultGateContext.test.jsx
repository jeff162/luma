// @vitest-environment jsdom

// The server drops the vault's key after a few idle minutes, so the session's cached "unlocked" is usually
// out of date. What is pinned here is that an action neither trusts it nor is lost to it.

import { useState } from 'react'
import { describe, it, expect, afterEach, vi } from 'vitest'
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'

const getAuthStatus = vi.fn()
vi.mock('../../lib/api.js', () => ({ api: { getAuthStatus: (...a) => getAuthStatus(...a) } }))

const { VaultGateProvider, useVaultGateContext } = await import('../VaultGateContext.jsx')
const { AppSessionProvider } = await import('../../lib/AppSessionContext.jsx')

const OPEN = { id: 'u1', vault_configured: true, vault_unlocked: true }
const SHUT = { ...OPEN, vault_unlocked: false }

function mount(user = OPEN) {
  function Host({ children }) {
    const [currentUser, setCurrentUser] = useState(user)
    return (
      <AppSessionProvider value={{ currentUser, setCurrentUser }}>
        <VaultGateProvider>{children}</VaultGateProvider>
      </AppSessionProvider>
    )
  }
  return renderHook(() => useVaultGateContext(), { wrapper: Host }).result
}

afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('ensureVault', () => {
  it('prompts when the server has locked a vault this page still believes is open', async () => {
    getAuthStatus.mockResolvedValue({ user: SHUT })
    const gate = mount()
    let opened
    act(() => { gate.current.ensureVault().then(v => { opened = v }) })
    await waitFor(() => expect(gate.current.mode).toBe('unlock'))
    expect(opened).toBeUndefined()
    await act(async () => { gate.current.closeVault(true) })
    expect(opened).toBe(true)
  })

  it('lets the action through without a prompt while the vault really is open', async () => {
    getAuthStatus.mockResolvedValue({ user: OPEN })
    const gate = mount()
    await act(async () => { expect(await gate.current.ensureVault()).toBe(true) })
    expect(gate.current.mode).toBe(null)
  })
})

describe('withVaultOpen', () => {
  const locked = Object.assign(new Error('locked'), { status: 423 })

  it('sends the same request again once the vault is opened', async () => {
    const gate = mount()
    const request = vi.fn().mockRejectedValueOnce(locked).mockResolvedValueOnce('stored')
    const beforePrompt = vi.fn()
    let result
    act(() => { gate.current.withVaultOpen(request, beforePrompt).then(v => { result = v }) })
    await waitFor(() => expect(gate.current.mode).toBe('unlock'))
    expect(beforePrompt).toHaveBeenCalledTimes(1)
    await act(async () => { gate.current.closeVault(true) })
    await waitFor(() => expect(result).toBe('stored'))
    expect(request).toHaveBeenCalledTimes(2)
  })

  it('passes on any other failure, and a declined prompt, without repeating the request', async () => {
    const gate = mount()
    const broken = vi.fn().mockRejectedValue(new Error('provider down'))
    await expect(gate.current.withVaultOpen(broken)).rejects.toThrow('provider down')
    expect(broken).toHaveBeenCalledTimes(1)

    const refused = vi.fn().mockRejectedValue(locked)
    let error
    act(() => { gate.current.withVaultOpen(refused).catch(e => { error = e }) })
    await waitFor(() => expect(gate.current.mode).toBe('unlock'))
    await act(async () => { gate.current.closeVault(false) })
    expect(error).toBe(locked)
    expect(refused).toHaveBeenCalledTimes(1)
  })
})
