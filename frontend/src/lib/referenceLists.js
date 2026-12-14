// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

/*
 * Shared caches of the whole-list reference data the pickers need: the categories (`useCategories`) and
 * the tags (`useTags`).
 *
 * - **One fetch, shared.** Each list is fetched once for every surface that shows it, and each mounted
 *   consumer is told when it changes, so every open picker updates together.
 * - **Stale when the server says so.** A list changes from places no picker sees: an import adding the
 *   categories its file carried, the excluded categories made on first use, another device. So nothing
 *   here keeps a list of who edits what. The server moves `reference_epoch` on any write to the tables
 *   these lists are read from (`db/epochs.py`), and the ledger-epoch read reports it after each burst of
 *   this page's own writes and on its return (`lib/ledgerEpoch.js`). When it moves, every list is fetched
 *   again if something shows it, and otherwise on its next use.
 * - **A create shows at once.** An inline "+ New" adds what it made (`add`), so the picker it was made
 *   from shows it before the epoch has been read.
 *
 * Not for per-row use: a component rendered once per ledger row would subscribe thousands of listeners.
 */

import { useEffect, useState } from 'react'

const lists = new Set()
let knownEpoch = null

export function createReferenceList(fetchList) {
  let cache = null      // null = not loaded, or stale with nobody showing it
  let inflight = null   // the newest fetch, which an unforced load joins
  let generation = 0    // so a fetch overtaken by a newer one never lands
  const listeners = new Set()

  function emit() {
    for (const listener of listeners) listener(cache)
  }

  // Resolves with the list. A forced load always asks again, since it follows a change a fetch already
  // running may have been answered before.
  function load(force = false) {
    if (!force) {
      if (inflight) return inflight
      if (cache !== null) return Promise.resolve(cache)
    }
    const mine = ++generation
    inflight = fetchList()
      .then(rows => (Array.isArray(rows) ? rows : []), () => cache ?? [])
      .then(rows => {
        if (mine !== generation) return inflight || cache
        cache = rows
        inflight = null
        emit()
        return rows
      })
    return inflight
  }

  const list = {
    reload: () => load(true),
    // The list, fetched only if nothing holds it yet: for a flow that has to have it before going on.
    ensure: () => load(),
    stale() {
      if (listeners.size) load(true)
      else cache = null
    },
    // Nothing to merge into before the first load, which will include it.
    add(item) {
      if (!item?.id || cache === null) return
      if (!cache.some(existing => existing.id === item.id)) {
        cache = [...cache, item]
        emit()
      }
    },
    // The list for a mounted consumer: the cached rows (empty until the first load), and `loading` while
    // that first load runs.
    use() {
      const [rows, setRows] = useState(cache || [])
      const [loading, setLoading] = useState(cache === null)
      useEffect(() => {
        const listener = next => { setRows(next || []); setLoading(false) }
        listeners.add(listener)
        if (cache !== null) listener(cache)
        else load()
        return () => { listeners.delete(listener) }
      }, [])
      return { rows, loading }
    },
  }
  lists.add(list)
  return list
}

// Called with each `reference_epoch` the server reports. The first only learns the value: the lists were
// fetched just now, by whatever is showing them.
export function noteReferenceEpoch(epoch) {
  if (epoch == null) return
  if (knownEpoch !== null && epoch !== knownEpoch) {
    for (const list of lists) list.stale()
  }
  knownEpoch = epoch
}
