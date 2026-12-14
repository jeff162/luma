// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback, useEffect, useState } from 'react'

/*
 * The list behind a `SettingsListSection`: loaded on mount, with each action run under one working key
 * and one error. An action returns the list it leaves, or nothing to have the list reloaded. While any
 * action runs every other waits, the section-wide one included, so two writes never race over one list.
 */

// The working key of the section-wide action, so a row's key can never be mistaken for it.
export const LIST_EMPTYING = Symbol('emptying')

export function useSettingsList(load) {
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)
  const [working, setWorking] = useState(null)
  const [error, setError] = useState('')

  const reload = useCallback(async () => {
    setLoading(true)
    try {
      setItems(await load())
      setError('')
    } catch (err) {
      setError(err.message || 'Failed to load the list')
    } finally {
      setLoading(false)
    }
  }, [load])

  useEffect(() => { reload() }, [reload])

  async function act(key, run, failure) {
    setWorking(key)
    setError('')
    try {
      const next = await run()
      if (next === undefined) await reload()
      else setItems(next)
    } catch (err) {
      setError(err.message || failure)
    } finally {
      setWorking(null)
    }
  }

  return { items, loading, error, working, busy: working !== null, act }
}

