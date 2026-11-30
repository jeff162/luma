// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// The data behind the nav pane's Tasks count and attention dots; see `components/NavTaskAttention.jsx`.
//
// **Narrowed by the owner lens as chosen, on every page.** The count previews the Tasks page, which the lens
// narrows, so it counts what that page will list; reading the route-gated lens instead would make the number
// change as the user moves between scoped and unscoped pages (`docs/data-model.md` → *Owner lens*).
//
// Two refresh triggers, by design:
//   * `luma:data-mutated` — same-session immediacy: any successful mutation anywhere emits this from the api
//     layer (see `signalDataMutated` in api.js), so no call site has to remember to refresh the count.
//     `BackgroundCatchUp` emits it too, for what changed while the page was out of view.
//   * the route — navigation backstop: re-fetch on every route change to pick up changes this session
//     didn't make (another tab, a background sync).

import { useEffect, useMemo, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { api } from './api.js'
import { useOwnerLens } from './OwnerLensContext.jsx'

// Ascending urgency, so `worstSeverity` can pick the worst pending task. Mirrors the colors in
// `components/NavTaskAttention.jsx`.
const SEVERITY_ORDER = ['info', 'warning']

function worstSeverity(tasks) {
  let best = null
  let bestRank = -1
  for (const task of tasks || []) {
    const rank = SEVERITY_ORDER.indexOf(task?.severity)
    if (rank > bestRank) { bestRank = rank; best = task?.severity || null }
  }
  return best
}

// The nav path a task's link opens, or null when none of `navPaths` holds it. A link matches its own path
// and anything under it, except `/`, which would otherwise match every link.
export function taskNavPath(link, navPaths) {
  if (typeof link !== 'string' || !link.startsWith('/')) return null
  const pathname = link.split(/[?#]/, 1)[0]
  return navPaths.find(to => (to === '/' ? pathname === '/' : pathname === to || pathname.startsWith(`${to}/`))) ?? null
}

// The shown tasks, as the count for the Tasks link and the worst severity per nav path that has any.
export function useNavTaskAttention(navPaths) {
  const { pathname } = useLocation()
  const { choiceParams } = useOwnerLens()
  const [tasks, setTasks] = useState([])

  useEffect(() => {
    let cancelled = false
    const load = () => api.getTasks(choiceParams)
      .then(r => { if (!cancelled) setTasks(r?.tasks || []) })
      .catch(() => { })
    load()
    window.addEventListener('luma:data-mutated', load)
    return () => { cancelled = true; window.removeEventListener('luma:data-mutated', load) }
  }, [choiceParams, pathname])

  return useMemo(() => {
    const byPath = new Map()
    for (const task of tasks) {
      const to = taskNavPath(task?.link, navPaths)
      if (to) byPath.set(to, [...(byPath.get(to) || []), task])
    }
    const pageSeverity = new Map([...byPath].map(([to, pageTasks]) => [to, worstSeverity(pageTasks) || 'info']))
    return { count: tasks.length, severity: worstSeverity(tasks), pageSeverity }
  }, [tasks, navPaths])
}
