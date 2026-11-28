// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// An account as the app names it outside the Accounts page: the name shown there, which for a merged
// account is its group's. The mask is never appended (`docs/data-model.md` → *Names and labels*).
export function accountLabel(account) {
  return String(account?.display_name || account?.name || '').trim()
}
