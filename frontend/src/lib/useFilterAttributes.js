// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useCallback } from 'react'
import { api } from './api.js'
import { useViewLoad } from './useViewLoad.js'

const NO_ATTRIBUTES = []

// The attribute vocabulary the filters offer, fetched from the backend so no control keeps its own copy
// of the keys or labels (`services/transaction_attributes.py`).
export function useFilterAttributes(view) {
  const load = useCallback(() => api.getFilterAttributes(), [])
  const { data, error, reload } = useViewLoad(load, { view })
  return { attributes: data || NO_ATTRIBUTES, loadFailed: !!error && !data, retry: reload }
}
