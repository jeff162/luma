// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback, useEffect, useRef, useState } from 'react'
import { useBusyIndicator } from './useBusyIndicator.js'
import { runVaultPasskeySetPassphrase, runVaultPasskeyUnlock } from './vaultPasskey.js'

// The "Unlock with a passkey" control, everywhere it appears.
//
// The hook owns the busy flag, the sequencing and the label; the host renders its own `<Button>`. A hook
// rather than a component because the host also disables its **passphrase** control while a ceremony runs,
// since two stacked asks for one thing is the confusion this exists to prevent, and so needs `busy` in hand.

export const VAULT_PASSKEY_LABEL = 'Unlock with a passkey'
export const VAULT_PASSKEY_WAITING_LABEL = 'Waiting for passkey…'

// `getNewPassphrase` turns the control into the *other* passkey ceremony: one that ends by writing a new
// passphrase instead of by unlocking. It is a getter rather than a value because the hook's `unlock` is a
// stable callback — reading a captured passphrase would hand the server whatever was typed on the render
// that created it. Same busy flag, same refusal handling, same one-ceremony-at-a-time guard, because
// what differs is only which request the ceremony ends in.
export function useVaultPasskeyUnlock({ onUnlocked, onRefused, getNewPassphrase, label }) {
  const [busy, setBusy] = useState(false)
  // The in-flight test is a ref, not the state above. State does not change until a re-render, so two
  // presses landing in one tick would both read `false` and both start a ceremony — the very case this
  // exists for. A ref is set the instant the first press is handled. The state is what the *render*
  // needs (a label, a disabled attribute); this is what the *guard* needs, and they are not the same
  // question.
  const busyRef = useRef(false)
  // Mirrored so `unlock` can be a stable reference while still calling the current handlers — the same
  // pattern `useVaultGate` uses. Without it every render rebuilds `unlock`, which is harmless today and
  // a trap for the first caller who puts it in a dependency array or hands it to a memoized child.
  const handlersRef = useRef({ onUnlocked, onRefused, getNewPassphrase })
  useEffect(() => {
    handlersRef.current = { onUnlocked, onRefused, getNewPassphrase }
  }, [onUnlocked, onRefused, getNewPassphrase])

  const unlock = useCallback(async () => {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    try {
      const forPassphrase = handlersRef.current.getNewPassphrase
      const result = forPassphrase
        ? await runVaultPasskeySetPassphrase(forPassphrase())
        : await runVaultPasskeyUnlock()
      if (!result.ok) {
        // A dismissed prompt reports nothing — the user closed it on purpose — and so does a duplicate
        // press, which `runVaultPasskeyUnlock` refuses with an empty message. Both are answered by
        // leaving the surface exactly as it was.
        if (result.message) handlersRef.current.onRefused?.(result.message)
        return
      }
      await handlersRef.current.onUnlocked?.(result.user)
    } catch (e) {
      handlersRef.current.onRefused?.(e?.message || 'The vault opened, but this screen could not refresh.')
    } finally {
      // Cleared on every path, success included. The host normally responds by taking this surface away
      // — the dialog closes — so on the happy path this lands in the same
      // React 18 batch as that change and is never seen. What it buys is the path where the host does
      // *not* go away: a refresh that fails, or a vault that reports itself still locked. A control left
      // reading "Waiting for passkey…" over a ceremony that ended is unrecoverable without a reload,
      // which is a worse failure than a flicker that does not occur.
      busyRef.current = false
      setBusy(false)
    }
  }, [])

  // The label is gated like every busy label (`BusyLabel`); `busy` itself is the raw flag, for disabling.
  const showWaiting = useBusyIndicator(busy)
  return { busy, unlock, label: showWaiting ? VAULT_PASSKEY_WAITING_LABEL : (label || VAULT_PASSKEY_LABEL) }
}
