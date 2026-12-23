// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useEffect, useState } from 'react'
import { AppNoticeDialog } from './ui.jsx'
import { backendHasStopped, noteRequestFailure } from '../lib/backendLiveness'

/*
 * The backstop for a failure nothing caught (`unhandledrejection`). A surface that reports its own
 * failure puts it beside the control or in its dialog; this only keeps one it missed from passing in
 * silence, so it can say that something failed but not what to do about it.
 *
 * Left to their own signals: a cancelled request, a 401 (the session-lost signal re-runs sign-in), and a
 * request that never reached a server, which the liveness watch settles; the notice shows only if the
 * backend turns out to still be there. One notice at a time, since one failed reload can fail several
 * requests at once.
 */
export default function UncaughtFailureNotice() {
  const [message, setMessage] = useState(null)

  useEffect(() => {
    let active = true
    async function onUnhandledRejection(event) {
      const reason = event.reason
      if (reason?.name === 'AbortError' || reason?.status === 401) return
      await noteRequestFailure(reason)
      if (!active || backendHasStopped()) return
      setMessage(current => current ?? (reason?.message || 'An action did not finish.'))
    }
    window.addEventListener('unhandledrejection', onUnhandledRejection)
    return () => {
      active = false
      window.removeEventListener('unhandledrejection', onUnhandledRejection)
    }
  }, [])

  if (message == null) return null
  return <AppNoticeDialog title="Something went wrong" description={message} onClose={() => setMessage(null)} />
}
