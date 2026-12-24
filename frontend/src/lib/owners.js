// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

/** The built-in Shared owner, as against a person. */
export function isSharedOwner(owner) {
  return !!owner?.is_shared || (owner?.name || '').trim().toLowerCase() === 'shared'
}

/**
 * The owners a rule can be limited to: people, not Shared, which reads as "everyone" and would match only
 * the accounts Shared holds. `currentId` is the owner the rule already has, so one limited to Shared before
 * this still shows it.
 */
export function ruleOwnerChoices(owners, currentId) {
  return owners.filter(owner => !isSharedOwner(owner) || owner.id === currentId)
}

const count = (n, one, many) => `${n} ${n === 1 ? one : many}`

function releasedLines(ownerName, held) {
  const lines = []
  if (held.accounts) lines.push(`${count(held.accounts, 'account', 'accounts')} assigned to ${ownerName} will have no owner.`)
  if (held.rules) {
    const trashed = held.trashed_rules ? ` (${held.trashed_rules} in the trash)` : ''
    lines.push(`${count(held.rules, 'rule', 'rules')} limited to ${ownerName}${trashed} will be permanently deleted.`)
  }
  if (held.recurring_series) {
    lines.push(`${held.recurring_series} recurring series from ${ownerName}'s rules will be deleted.`)
  }
  return lines
}

/** What deleting an owner does, one fact per line, from the server's preview. `preview.shared` is set when
 * too few owners would remain for Shared to mean anything, which releases what it holds as well. */
export function ownerDeletionLines(ownerName, preview) {
  const lines = [...releasedLines(ownerName, preview), ...(preview.shared ? releasedLines('Shared', preview.shared) : [])]
  if (preview.rules || preview.shared?.rules) lines.push('Transactions keep the categories they have now.')
  return lines
}
