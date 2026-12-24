// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// What a category deletion affects, in words, for the dialogs that confirm one. Rules are named beside the
// transactions because deleting a category without a replacement deletes the rules that assign it.

const plural = (count, noun) => `${count} ${noun}${count === 1 ? '' : 's'}`

/** "3 transactions and 1 rule" from a delete preview or usage summary, or '' when nothing uses it. */
export function describeCategoryUse(usage) {
  const parts = []
  if (usage?.txn_count) parts.push(plural(usage.txn_count, 'transaction'))
  if (usage?.rule_count) parts.push(plural(usage.rule_count, 'rule'))
  return parts.join(' and ')
}
