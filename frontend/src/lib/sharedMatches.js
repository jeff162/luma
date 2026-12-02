// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// A duplicate report names an existing transaction once. A row left over when its match went to another row
// (`matched.contested.row`) is moved under that row, and shows no match of its own there.

const rivalOf = entry => entry.matched?.contested?.row ?? null

// The entries with each left-over row moved beneath the row that has its match, at the place of whichever
// came first, and the set of entries whose match the row above already shows.
export function groupSharedMatches(entries) {
  const groups = new Map()
  for (const entry of entries) {
    const rival = rivalOf(entry)
    if (rival != null) groups.set(rival, [...(groups.get(rival) || []), entry])
  }
  const repeats = new Set()
  if (groups.size === 0) return { entries, repeats }
  const holders = new Map(entries
    .filter(entry => entry.kind === 'hard_reject' && rivalOf(entry) == null)
    .map(entry => [entry.incoming?.row_number, entry]))
  const placed = new Set()
  const ordered = []
  for (const entry of entries) {
    if (placed.has(entry)) continue
    const key = rivalOf(entry) ?? (entry.kind === 'hard_reject' ? entry.incoming?.row_number : null)
    const leftOver = key == null ? undefined : groups.get(key)
    const members = leftOver ? [holders.get(key), ...leftOver].filter(Boolean) : [entry]
    members.forEach((member, index) => {
      placed.add(member)
      ordered.push(member)
      if (index > 0) repeats.add(member)
    })
  }
  return { entries: ordered, repeats }
}
