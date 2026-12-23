// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// Reads Administration -> Error log (`components/administration/ErrorLogSection.jsx`). Apart from the section because the
// page owns the section's title, and the refresh sits beside the title of what it reloads.

import { useCallback, useEffect, useState } from 'react'
import { api } from './api.js'

// `enabled` is whether the section is open: it reads each time the section opens.
export function useErrorLog(enabled) {
  const [log, setLog] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const result = await api.getErrorLog()
      setLog(result)
      setError('')
      // Having been shown is what acknowledging means, so it is done here rather than on a button. Through the
      // count read with these entries, not the latest: an error logged since stays unseen.
      // eslint-disable-next-line luma/no-silent-write-failure -- the entries stay counted as unseen until the next visit
      if (result?.unacknowledged > 0) api.acknowledgeErrorLog(result.recorded).catch(() => { })
    } catch (err) {
      setError(err?.message || 'The error log could not be read.')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (enabled) load()
  }, [enabled, load])

  return { log, error, loading, load }
}
