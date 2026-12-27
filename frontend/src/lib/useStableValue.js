// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useRef } from 'react'

// A value rebuilt on every render, returned with an identity that changes only when its content does. For a
// reader that treats a new reference as a change: a dependency array, or a chart, which redraws for one.
// Content is compared as JSON, which suits the small plain values this is for; a function, a Date or a NaN
// inside one is not told apart.
export function useStableValue(value) {
  const serialized = JSON.stringify(value) ?? 'undefined'
  const ref = useRef({ serialized, value })
  if (ref.current.serialized !== serialized) {
    ref.current = { serialized, value }
  }
  return ref.current.value
}
