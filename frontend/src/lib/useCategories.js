// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// The active categories, flat (`GET /categories/flat`), shared by every picker and page that shows them.
// How it is cached and kept current is `lib/referenceLists.js`.

import { api } from './api.js'
import { createReferenceList } from './referenceLists.js'

const categoryList = createReferenceList(() => api.getCategories())

// Refetch now and resolve with the new list, for a flow that goes on to use it straight away (a category
// it just created, an import that made some), rather than waiting for the server's epoch to be read.
export const reloadCategories = categoryList.reload

// Resolve with the list, fetching it only if nothing holds it yet.
export const loadCategories = categoryList.ensure

// Merge a just-created category so open pickers show it at once.
export const addCategoryToCache = categoryList.add

// The shared category list (empty until the first load resolves) and a `loading` flag for that load.
export function useCategories() {
  const { rows, loading } = categoryList.use()
  return { categories: rows, loading, addCategory: addCategoryToCache, reload: reloadCategories }
}
