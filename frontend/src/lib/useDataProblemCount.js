// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback, useEffect } from 'react'
import { api } from './api.js'
import { useViewLoad } from './useViewLoad.js'

// How many transactions the open data problems list, for the button that opens them, or null until known. Refetched on
// `luma:data-mutated`, since a sync or an import can list one and a transaction's own menu can add one.
export function useDataProblemCount() {
  const load = useCallback(async () => (await api.getDataProblemCount()).open, [])
  const { data, reload } = useViewLoad(load, { view: 'Data problem count' })
  useEffect(() => {
    window.addEventListener('luma:data-mutated', reload)
    return () => window.removeEventListener('luma:data-mutated', reload)
  }, [reload])
  return data ?? null
}
