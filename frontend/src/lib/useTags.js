// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// The tag list the pickers share (the transaction editor, bulk edit, the rule editor, the filter bar, …).
// How it is cached and kept current is `lib/referenceLists.js`.

import { api } from './api.js'
import { createReferenceList } from './referenceLists.js'

const tagList = createReferenceList(() => api.getTags())

// Merge a just-created tag so open pickers show it at once.
export const addTagToCache = tagList.add

// The shared tag list (empty until the first load resolves), a `loading` flag for that load, and `addTag`
// to fold in an inline-created tag.
export function useTags() {
  const { rows, loading } = tagList.use()
  return { tags: rows, loading, addTag: addTagToCache, reload: tagList.reload }
}
