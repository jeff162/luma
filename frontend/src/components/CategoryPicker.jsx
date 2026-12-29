// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { api } from '../lib/api.js'
import { Badge, Button, CategoryMarker, SectionEyebrow, getFormControlStyle, SegmentedToggle, BusyLabel } from './ui.jsx'
import { useDismissibleLayer } from '../lib/uiInteractions.js'
import { useAnchoredPopup } from '../lib/anchoredPopup.js'
import { toCssPx } from '../lib/displaySize.js'
import TransientTextInput from './TransientTextInput.jsx'

// How many entries show between the selected category and the field's end of the list when it opens.
const ENTRIES_TOWARD_FIELD = 4

/*
 * CategoryPicker is a hybrid search-and-create control: it preserves group context while searching,
 * biases matches toward the currently selected group, and can branch directly into creating a missing
 * category or group so recategorization never dead-ends on "no results".
 */

const SUBSTRING_RANK = 2

// Where a row starts within the panel's scrolled content.
function getRowTop(panel, row) {
  const offset = row.getBoundingClientRect().top - panel.getBoundingClientRect().top
  return toCssPx(offset) - panel.clientTop + panel.scrollTop
}

// How well a name matches a lowercased query: 0 starts with it, 1 a word starts with it, SUBSTRING_RANK
// contains it, null no match.
function getNameMatchRank(name, query) {
  const normalizedName = String(name || '').toLowerCase()
  if (normalizedName.startsWith(query)) return 0
  if (normalizedName.split(/[\s/&-]+/).some(part => part.startsWith(query))) return 1
  if (normalizedName.includes(query)) return SUBSTRING_RANK
  return null
}

function renderHighlightedCategoryName(name, query) {
  if (!query) return name

  const label = String(name || '')
  const normalizedLabel = label.toLowerCase()
  const normalizedQuery = String(query || '').toLowerCase()
  if (!normalizedQuery) return label

  const parts = []
  let searchFrom = 0
  let key = 0

  while (searchFrom < label.length) {
    const matchIndex = normalizedLabel.indexOf(normalizedQuery, searchFrom)
    if (matchIndex === -1) {
      parts.push(label.slice(searchFrom))
      break
    }

    if (matchIndex > searchFrom) {
      parts.push(label.slice(searchFrom, matchIndex))
    }

    parts.push(
      <span
        key={`match-${key}`}
        style={{
          background: 'color-mix(in srgb, var(--accent) 16%, var(--surface2))',
          boxShadow: 'inset 0 0 0 1px color-mix(in srgb, var(--accent) 36%, transparent)',
          borderRadius: 4,
          padding: '0 2px',
          fontWeight: 600,
        }}
      >
        {label.slice(matchIndex, matchIndex + normalizedQuery.length)}
      </span>,
    )

    searchFrom = matchIndex + normalizedQuery.length
    key += 1
  }

  return parts
}

function NewCategoryForm({ groups, mode, defaultGroupId, defaultName = '', onSave, onCreateGroup, onCancel }) {
  const fieldIdBase = useId()
  const [name, setName] = useState(defaultName)
  const [groupId, setGroupId] = useState(defaultGroupId ?? '')
  const [newGroupName, setNewGroupName] = useState('')
  const [categoryType, setCategoryType] = useState('expense')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const inputRef = useRef(null)
  const groupNameInputRef = useRef(null)
  const creatingNewGroup = mode === 'leaf' && groupId === '__new_group__'
  const canChooseGroup = mode === 'leaf' && groups.length > 1

  useEffect(() => {
    if (creatingNewGroup) {
      groupNameInputRef.current?.focus()
      groupNameInputRef.current?.setSelectionRange(
        groupNameInputRef.current.value.length,
        groupNameInputRef.current.value.length,
      )
      return
    }
    inputRef.current?.focus()
    inputRef.current?.setSelectionRange(
      inputRef.current.value.length,
      inputRef.current.value.length,
    )
  }, [creatingNewGroup])

  useEffect(() => {
    setError('')
  }, [creatingNewGroup, categoryType, groupId, mode])

  async function handleSave() {
    if (mode === 'leaf' && !groupId) return
    if (creatingNewGroup && !newGroupName.trim()) return
    if (!creatingNewGroup && !name.trim()) return
    setSaving(true)
    setError('')
    try {
      if (mode === 'group') {
        const created = await api.createCategory({ name: name.trim(), parent_id: null, category_type: categoryType })
        await onSave(created)
        return
      }

      if (creatingNewGroup) {
        const createdGroup = await api.createCategory({
          name: newGroupName.trim(),
          parent_id: null,
          category_type: categoryType,
        })
        if (name.trim()) {
          const createdCategory = await api.createCategory({
            name: name.trim(),
            parent_id: createdGroup.id,
          })
          await onSave(createdCategory, createdGroup)
        } else {
          await onCreateGroup?.(createdGroup)
        }
        return
      }

      const created = await api.createCategory({ name: name.trim(), parent_id: groupId })
      await onSave(created)
    } catch (err) {
      setError(err?.message || 'Could not create that category')
    } finally {
      setSaving(false)
    }
  }

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }} onMouseDown={e => e.stopPropagation()}>
      {canChooseGroup ? (
        creatingNewGroup ? (
          <>
            <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
              <TransientTextInput
                ref={groupNameInputRef}
                id={`${fieldIdBase}-new-group`}
                name="category-picker-new-group-name"
                aria-label="New group name"
                value={newGroupName}
                onChange={nextValue => {
                  if (error) setError('')
                  setNewGroupName(nextValue)
                }}
                onCommit={handleSave}
                onCancel={onCancel}
                restoreOnEscape
                onBlurCommit={false}
                placeholder="New group name..."
                style={{ flex: 1, ...getFormControlStyle({ size: 'md' }) }}
              />
              <button
                type="button"
                onClick={() => setGroupId('')}
                title="Choose an existing group instead"
                style={{
                  flexShrink: 0,
                  ...getFormControlStyle({ size: 'md', clickable: true }),
                  color: 'var(--muted)',
                  padding: '6px 9px',
                  fontSize: 11,
                  lineHeight: 1,
                }}
              >
                ▾
              </button>
            </div>
            <SegmentedToggle
              size="compact"
              ariaLabel="Category type"
              value={categoryType}
              onChange={setCategoryType}
              options={[{ value: 'expense', label: 'Expense' }, { value: 'income', label: 'Income' }]}
            />
          </>
        ) : (
          <select
            name="category-picker-group"
            aria-label="Choose category group"
            value={groupId}
            onChange={e => setGroupId(e.target.value)}
            style={{ ...getFormControlStyle({ size: 'sm', clickable: true }) }}
          >
            <option value="">Group name...</option>
            {groups.map(g => <option key={g.id} value={g.id}>{g.category_type === 'income' ? 'Income' : 'Expense'} • {g.name}</option>)}
            <option value="__new_group__">New group...</option>
          </select>
        )
      ) : null}
      {mode === 'group' && (
        <select
          name="category-picker-type"
          aria-label="Choose category type"
          value={categoryType}
          onChange={e => setCategoryType(e.target.value)}
          style={{ ...getFormControlStyle({ size: 'sm', clickable: true }) }}
        >
          <option value="expense">Expense</option>
          <option value="income">Income</option>
        </select>
      )}
      {!creatingNewGroup ? (
        <TransientTextInput
          ref={inputRef}
          id={`${fieldIdBase}-name`}
          name="category-picker-new-name"
          aria-label={mode === 'group' ? 'New group name' : 'New category name'}
          autoComplete="off"
          value={name}
          onChange={nextValue => {
            if (error) setError('')
            setName(nextValue)
          }}
          onCommit={handleSave}
          onCancel={onCancel}
          restoreOnEscape
          onBlurCommit={false}
          placeholder={mode === 'group' ? 'Group name…' : 'Category name…'}
          style={{ ...getFormControlStyle({ size: 'md' }) }}
        />
      ) : null}
      {error ? (
        <div style={{ fontSize: 12, color: 'var(--danger)', lineHeight: 1.3 }}>
          {error}
        </div>
      ) : null}
      <div style={{ display: 'flex', gap: 6 }}>
        <Button
          onClick={handleSave}
          disabled={saving || (!creatingNewGroup && !name.trim()) || (creatingNewGroup && !newGroupName.trim())}
          style={{ flex: 1, justifyContent: 'center' }}
        >
          <BusyLabel busy={saving} busyLabel="Saving…">Create</BusyLabel>
        </Button>
        <Button variant="secondary" onClick={onCancel}>Cancel</Button>
      </div>
    </div>
  )
}

export default function CategoryPicker({
  value,
  categories,
  onChange,
  onCategoryCreated,
  onAddCategory,
  placeholder = 'Type to search categories…',
  emptyBadgeLabel = 'Choose category',
  initialQuery = '',
  openToken = 0,
  showSelectedBadge = false,
  compact = false,
  // When set, a "Uncategorized" row appears at the top of the open list *while a category is assigned*,
  // emitting onChange(null) so callers that support an unassigned state can clear back to it. Off by
  // default: callers whose value can't be null (or means something else, e.g. bulk-set) shouldn't show it.
  clearable = false,
  style,
  onOpenChange,
  // The dropdown is portaled to <body>; raise this above any modal it's used inside (AppDialog is 1200).
  panelZIndex = 1100,
}) {
  const pickerId = useId()
  const [open, setOpen] = useState(false)
  const [creating, setCreating] = useState(null)
  const [query, setQuery] = useState(initialQuery || '')
  const [cursor, setCursor] = useState(0)
  const ref = useRef(null)
  const inputRef = useRef(null)
  const panelRef = useRef(null)
  const triggerButtonRef = useRef(null)
  const toggleButtonRef = useRef(null)
  const querySnapshotRef = useRef(initialQuery || '')
  // Whether the user has steered the highlight since opening — typed a search or moved it with the
  // arrows. Only then does tabbing out accept it: a picker opened and tabbed straight through must not
  // pick whatever happens to sit at the top.
  const steeredRef = useRef(false)
  // Whether the unsearched list has been placed on the current category since it was last shown.
  const placedRef = useRef(false)
  // Whether the highlight last moved by an arrow key, which is when the list follows it.
  const steppedRef = useRef(false)
  const hasReportedInitialOpenStateRef = useRef(false)
  const groups = categories.filter(c => !c.parent_id)
  const leaves = categories.filter(c => c.parent_id)
  const selected = categories.find(c => c.id === value)
  const selectedGroupId = selected?.parent_id ?? null
  const trimmedQuery = query.trim().toLowerCase()
  // A group whose name matches the search brings in all of its categories, so a set of categories can
  // be found by its group without repeating the group's name in each. Group names match only at the
  // start of the name or of a word: there are few groups, and a mid-word match on an early letter or two
  // would expand nearly all of them.
  const matchedGroupRanks = useMemo(() => {
    const ranks = new Map()
    if (!trimmedQuery) return ranks
    for (const group of groups) {
      const rank = getNameMatchRank(group.name, trimmedQuery)
      if (rank != null && rank < SUBSTRING_RANK) ranks.set(group.id, rank)
    }
    return ranks
  }, [groups, trimmedQuery])
  const matchingItems = useMemo(() => {
    if (!trimmedQuery) return []

    return leaves
      .map(category => {
        const ownRank = getNameMatchRank(category.name, trimmedQuery)
        return {
          category,
          direct: ownRank != null,
          rank: ownRank ?? matchedGroupRanks.get(category.parent_id) ?? null,
          inSelectedGroup: selectedGroupId != null && category.parent_id === selectedGroupId,
        }
      })
      .filter(item => item.rank != null)
      // A category matched by its own name stays ahead of one shown only because its group matched, so
      // the best direct match is still the first row Enter or Tab would pick.
      .sort((a, b) => {
        if (a.direct !== b.direct) return a.direct ? -1 : 1
        if (a.rank !== b.rank) return a.rank - b.rank
        if (a.inSelectedGroup !== b.inSelectedGroup) return a.inSelectedGroup ? -1 : 1
        return String(a.category.name || '').localeCompare(String(b.category.name || ''), undefined, { sensitivity: 'base' })
      })
  }, [leaves, trimmedQuery, selectedGroupId, matchedGroupRanks])
  const displayGroups = useMemo(() => {
    // Even in search mode, keep matches grouped under their parents so the user can judge context and create in the right place.
    if (!trimmedQuery) {
      return groups.map(group => ({
        group,
        categories: leaves.filter(category => category.parent_id === group.id),
      }))
    }

    const groupEntries = new Map()
    for (const item of matchingItems) {
      const existing = groupEntries.get(item.category.parent_id) ?? {
        categories: [],
        hasDirect: false,
        bestRank: item.rank,
      }
      existing.categories.push(item.category)
      existing.hasDirect ||= item.direct
      existing.bestRank = Math.min(existing.bestRank, item.rank)
      groupEntries.set(item.category.parent_id, existing)
    }

    return groups
      .map(group => {
        const entry = groupEntries.get(group.id)
        return entry ? { group, ...entry, groupMatched: matchedGroupRanks.has(group.id) } : null
      })
      .filter(Boolean)
      .sort((a, b) => {
        if (a.hasDirect !== b.hasDirect) return a.hasDirect ? -1 : 1
        const aInSelectedGroup = selectedGroupId != null && a.group.id === selectedGroupId
        const bInSelectedGroup = selectedGroupId != null && b.group.id === selectedGroupId
        if (aInSelectedGroup !== bInSelectedGroup) return aInSelectedGroup ? -1 : 1
        if (a.bestRank !== b.bestRank) return a.bestRank - b.bestRank
        return String(a.group.name || '').localeCompare(String(b.group.name || ''), undefined, { sensitivity: 'base' })
      })
  }, [groups, leaves, matchingItems, matchedGroupRanks, selectedGroupId, trimmedQuery])
  const displayedCategories = useMemo(
    () => displayGroups.flatMap(entry => entry.categories),
    [displayGroups],
  )
  const displayedIndexById = useMemo(
    () => new Map(displayedCategories.map((category, index) => [category.id, index])),
    [displayedCategories],
  )

  useEffect(() => {
    setCursor(0)
  }, [query])

  useEffect(() => {
    if (!open || !panelRef.current) return
    if (!trimmedQuery) return
    panelRef.current.scrollTop = 0
  }, [open, trimmedQuery])

  // Showing the unsearched list, on opening or when a search is cleared: put the highlight on the current
  // category and scroll the list so it sits a few entries from the field's end of the list (the top when
  // the list opened below the field, the bottom when it opened above), so the current choice is visibly
  // selected with the categories around it. This happens once per showing; after that the scroll position
  // and the highlight are the user's, and a re-render must not take them back. Only the list scrolls:
  // `scrollIntoView` would also scroll the page, which with an on-screen keyboard fights the page keeping
  // the focused field in view, and the screen jumps.
  useEffect(() => {
    if (!open || trimmedQuery) {
      placedRef.current = false
      return
    }
    if (placedRef.current || displayedIndexById.size === 0) return
    setCursor(displayedIndexById.get(value) ?? 0)
    const timer = setTimeout(() => {
      placedRef.current = true
      const panel = panelRef.current
      const row = panel?.querySelector('[data-picker-row-selected="true"]')
      if (!row || !ref.current) return
      const rowTop = getRowTop(panel, row)
      const margin = ENTRIES_TOWARD_FIELD * row.offsetHeight
      const opensAbove = panel.getBoundingClientRect().bottom <= ref.current.getBoundingClientRect().top + 1
      panel.scrollTop = Math.max(0, opensAbove
        ? rowTop + row.offsetHeight + margin - panel.clientHeight
        : rowTop - margin)
    }, 0)
    return () => clearTimeout(timer)
  }, [open, trimmedQuery, value, displayedIndexById])

  // Arrow keys bring the highlighted entry into view. The mouse only highlights what is already under it,
  // so it never moves the list.
  useLayoutEffect(() => {
    if (!steppedRef.current) return
    steppedRef.current = false
    const panel = panelRef.current
    const row = panel?.querySelector('[data-picker-row-active="true"]')
    if (!row) return
    const top = getRowTop(panel, row)
    const bottom = top + row.offsetHeight
    if (cursor === 0) panel.scrollTop = 0
    else if (top < panel.scrollTop) panel.scrollTop = top
    else if (bottom > panel.scrollTop + panel.clientHeight) panel.scrollTop = bottom - panel.clientHeight
  }, [cursor])

  useEffect(() => {
    setQuery(initialQuery || '')
  }, [initialQuery])

  useEffect(() => {
    if (!openToken) return
    setCreating(null)
    setOpen(true)
    setQuery(initialQuery || '')
    setTimeout(() => inputRef.current?.focus(), 0)
  }, [openToken, initialQuery])

  useEffect(() => {
    if (!open) setCreating(null)
  }, [open])

  useEffect(() => {
    if (!hasReportedInitialOpenStateRef.current) {
      hasReportedInitialOpenStateRef.current = true
      return
    }
    onOpenChange?.(open)
  }, [open, onOpenChange])

  function openPicker(nextQuery = query) {
    querySnapshotRef.current = query
    steeredRef.current = nextQuery !== query
    setCreating(null)
    setOpen(true)
    if (nextQuery !== query) {
      setQuery(nextQuery)
    }
    setTimeout(() => {
      const input = inputRef.current
      if (!input) return
      input.focus()
      // Caret at the end, so a search begun from a typed key continues after it rather than before.
      input.setSelectionRange(input.value.length, input.value.length)
    }, 0)
  }

  function closePicker({ restoreQuery = true, focusTarget = 'trigger' } = {}) {
    steeredRef.current = false
    // Half-typed searches are transient; closing without a pick should restore the last committed label/query.
    if (restoreQuery) {
      setQuery(querySnapshotRef.current)
    }
    setOpen(false)
    setCreating(null)
    if (focusTarget) {
      setTimeout(() => {
        if (focusTarget === 'toggle') toggleButtonRef.current?.focus()
        else triggerButtonRef.current?.focus()
      }, 0)
    }
  }

  // The panel portals to document.body and is kept against the field by the browser (useAnchoredPopup).
  const { popupStyle: panelPlacementStyle, contentRef: panelContentRef } = useAnchoredPopup({
    open,
    anchorRef: ref,
    anchorWidth: 'exact',
    minWidth: compact ? 280 : 340,
  })

  useDismissibleLayer({
    open,
    onClose: () => closePicker({ focusTarget: null }),
    refs: [ref, panelRef],
  })

  async function handleCreated(created, createdGroup = null) {
    if (createdGroup) onAddCategory?.(createdGroup)
    onAddCategory?.(created)
    await onCategoryCreated?.(created)
    onChange(created.id)
    setQuery(showSelectedBadge ? '' : created.name)
    setCreating(null)
    setOpen(false)
  }

  async function handleGroupCreated(created) {
    onAddCategory?.(created)
    await onCategoryCreated?.(created)
    setQuery('')
    setCreating({ type: 'leaf', groupId: created.id })
    setOpen(true)
  }

  function pick(cat) {
    steeredRef.current = false
    onChange(cat.id)
    setQuery(showSelectedBadge ? '' : cat.name)
    setOpen(false)
    setCreating(null)
  }

  function clearSelection() {
    onChange(null)
    setQuery('')
    setOpen(false)
    setCreating(null)
  }

  function stepCursor(step) {
    steeredRef.current = true
    const next = Math.min(Math.max(cursor + step, 0), displayedCategories.length - 1)
    if (next === cursor) return
    steppedRef.current = true
    setCursor(next)
  }

  function handleKeyDown(e) {
    e.stopPropagation()
    if (!open && (e.key === 'ArrowDown' || e.key === 'Enter')) {
      e.preventDefault()
      openPicker()
      return
    }
    if (e.key === 'Escape') {
      e.preventDefault()
      closePicker()
      return
    }
    if (creating || !open) return
    if (e.key === 'Enter' && query.trim() && displayedCategories.length === 0) {
      e.preventDefault()
      setCreating({ type: 'leaf', groupId: null, defaultName: query.trim() })
      return
    }
    if (displayedCategories.length === 0) return
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      stepCursor(1)
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      stepCursor(-1)
    } else if (e.key === 'Enter') {
      e.preventDefault()
      pick(displayedCategories[cursor])
    }
  }

  // Tabbing out of an open search accepts the highlighted entry, as Enter does, and focus carries on to
  // wherever Tab sent it. Judged on blur rather than on the Tab key, so the browser keeps choosing the
  // next field in both directions. Clicking away is not this path: the outside mousedown closes the
  // picker first (clearing the steer), so an abandoned search still cancels. A blur with no destination
  // (the window losing focus, the field unmounting) is not leaving the picker, and one into the picker's
  // own panel or controls is still inside it.
  function handleSearchBlur(e) {
    const next = e.relatedTarget
    if (!next || ref.current?.contains(next) || panelRef.current?.contains(next)) return
    if (creating) return
    const highlighted = steeredRef.current ? displayedCategories[cursor] : null
    if (highlighted) pick(highlighted)
    else closePicker({ focusTarget: null })
  }

  const closedAsBadge = showSelectedBadge && !open
  const closedEmptyPillStyle = {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 4,
    borderRadius: 99,
    padding: '2px 8px',
    fontSize: 12,
    fontWeight: 500,
    whiteSpace: 'nowrap',
    border: '1px solid var(--border)',
    background: 'var(--surface2)',
    color: 'var(--muted)',
  }
  const openPillChrome = showSelectedBadge
    ? {
        background: 'var(--surface2)',
        border: '1px solid var(--accent)',
        borderRadius: 99,
        padding: '2px 8px',
        minHeight: 'auto',
      }
    : {
        background: 'var(--surface)',
        border: open ? '1px solid var(--accent)' : '1px solid var(--border)',
        borderRadius: 8,
        padding: '6px 10px',
        minHeight: 38,
      }

  return (
    <div ref={ref} style={{ position: 'relative', flex: 1, ...style }}>
      <div style={{
        background: closedAsBadge ? 'transparent' : openPillChrome.background,
        color: 'var(--text)',
        border: closedAsBadge ? 'none' : openPillChrome.border,
        borderRadius: closedAsBadge ? 0 : openPillChrome.borderRadius,
        padding: closedAsBadge ? 0 : openPillChrome.padding,
        fontSize: 13,
        display: 'flex',
        alignItems: 'center',
        gap: closedAsBadge ? 4 : 6,
        minHeight: closedAsBadge ? 'auto' : openPillChrome.minHeight,
      }}>
        {open ? (
          <input
            ref={inputRef}
            id={`${pickerId}-search`}
            name="category-picker-search"
            aria-label="Search categories"
            autoComplete="off"
            value={query}
            onFocus={() => {
              if (!open) openPicker()
            }}
            onChange={e => { steeredRef.current = true; setQuery(e.target.value); setOpen(true); setCreating(null) }}
            onKeyDown={handleKeyDown}
            onBlur={handleSearchBlur}
            onMouseDown={e => e.stopPropagation()}
            placeholder={selected ? selected.name : placeholder}
            style={{ flex: 1, background: 'none', color: 'var(--text)', border: 'none', outline: 'none', fontSize: 13, minWidth: 0, lineHeight: 1.2, padding: 0 }}
          />
        ) : (
          <button
            ref={triggerButtonRef}
            type="button"
            onClick={() => {
              openPicker()
            }}
            // Tabbing in lands here, on a button, which ignores typed characters; so a printable key
            // opens the search with that character as its start, and typing carries on in the field.
            // Modified keys are left to their shortcuts, and named keys (Tab, Escape, arrows) to their
            // usual jobs.
            onKeyDown={e => {
              if (e.key.length !== 1 || e.key === ' ' || e.ctrlKey || e.metaKey || e.altKey) return
              e.preventDefault()
              openPicker(e.key)
            }}
            style={{
              flex: 1,
              minWidth: 0,
              background: 'none',
              border: 'none',
              padding: 0,
              textAlign: 'left',
              color: 'var(--text)',
              cursor: 'pointer',
            }}
          >
            {selected && showSelectedBadge ? (
              <Badge label={selected.name} toneKey={selected.id || selected.name} />
            ) : (
              selected ? (
                <span style={{ color: 'var(--text)', fontSize: 13, display: 'block', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {selected.name}
                </span>
              ) : showSelectedBadge ? (
                <span style={closedEmptyPillStyle}>
                  <CategoryMarker kind="category" />
                  {emptyBadgeLabel}
                </span>
              ) : (
                <span style={{ color: 'var(--muted)', fontSize: 13, display: 'block', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {placeholder}
                </span>
              )
            )}
          </button>
        )}
        <button
          ref={toggleButtonRef}
          type="button"
          // Out of the Tab order: a mouse convenience, since the keyboard opens the picker from the
          // trigger and closes it with Escape. As a stop it would cost a Tab per picker and catch the
          // Tab that leaves the search.
          tabIndex={-1}
          onClick={() => {
            if (open) closePicker({ focusTarget: 'toggle' })
            else openPicker()
          }}
          style={{ background: 'none', border: 'none', color: 'var(--muted)', cursor: 'pointer', fontSize: 11, padding: '0 2px', lineHeight: 1 }}
          title="Browse categories"
        >
          {open ? '▴' : '▾'}
        </button>
      </div>
      {open && createPortal(
        <div
          ref={panelRef}
          style={{
            ...panelPlacementStyle,
            zIndex: panelZIndex,
            background: 'var(--surface)',
            border: '1px solid var(--border)',
            borderRadius: 8,
            boxShadow: '0 8px 24px rgba(0,0,0,0.25)',
          }}
        >
          <div ref={panelContentRef}>
            {creating === 'group' ? (
              <div style={{ padding: 8 }}>
                <NewCategoryForm groups={groups} mode="group" defaultGroupId={null} onSave={handleGroupCreated} onCancel={() => setCreating(null)} />
              </div>
            ) : creating?.type === 'leaf' && creating.groupId == null ? (
              <div style={{ padding: 8 }}>
                <NewCategoryForm
                  groups={groups}
                  mode="leaf"
                  defaultGroupId={null}
                  defaultName={creating.defaultName ?? query.trim()}
                  onSave={handleCreated}
                  onCreateGroup={createdGroup => {
                    onAddCategory?.(createdGroup)
                    setQuery('')
                    setCreating({ type: 'leaf', groupId: createdGroup.id, defaultName: creating.defaultName ?? query.trim() })
                    setOpen(true)
                  }}
                  onCancel={() => setCreating(null)}
                />
              </div>
            ) : (
              <>
                {clearable && value && !trimmedQuery ? (
                  <>
                    <div
                      onMouseDown={e => { e.preventDefault(); clearSelection() }}
                      style={{ padding: '6px 10px', fontSize: 13, color: 'var(--muted)', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 6 }}
                    >
                      <span style={{ fontSize: 12, opacity: 0.75 }} aria-hidden>⊘</span>
                      <span style={{ fontStyle: 'italic' }}>Uncategorized</span>
                    </div>
                    <div style={{ borderTop: '1px solid var(--border)', margin: '2px 0' }} />
                  </>
                ) : null}
                {displayGroups.map(({ group, categories: groupCategories, groupMatched }) => {
                  const creatingHere = creating?.type === 'leaf' && creating.groupId === group.id
                  return (
                    <div key={group.id}>
                      <SectionEyebrow style={{ padding: '5px 10px 1px', display: 'flex', alignItems: 'center', gap: 7 }}>
                        <CategoryMarker kind="group" />
                        <span>{groupMatched ? renderHighlightedCategoryName(group.name, trimmedQuery) : group.name}</span>
                      </SectionEyebrow>
                      {groupCategories.map(c => {
                        const active = displayedIndexById.get(c.id) === cursor
                        const selectedRow = value === c.id
                        // Unsearched, the accent marks the current category and the highlight is
                        // plainer, so the two stay distinct when they are on different rows.
                        const accented = trimmedQuery ? active : selectedRow
                        const background = accented
                          ? 'color-mix(in srgb, var(--accent) 12%, var(--surface2))'
                          : active ? 'var(--surface2)' : 'transparent'
                        return (
                          <div
                            key={c.id}
                            data-picker-row-active={active ? 'true' : 'false'}
                            data-picker-row-selected={selectedRow ? 'true' : 'false'}
                            onMouseDown={e => { e.preventDefault(); pick(c) }}
                            // Not `onMouseEnter`: that also fires when the list scrolls beneath a still
                            // pointer, which would take the highlight away from the arrow keys.
                            onMouseMove={() => {
                              const nextCursor = displayedIndexById.get(c.id)
                              if (nextCursor != null) setCursor(nextCursor)
                            }}
                            style={{ padding: '5px 10px 5px 24px', fontSize: 13, cursor: 'pointer', background, display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}
                          >
                            <CategoryMarker kind="category" />
                            <span style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                              {renderHighlightedCategoryName(c.name, trimmedQuery)}
                            </span>
                            {selectedRow ? <span style={{ marginLeft: 'auto', color: 'var(--accent2)', fontSize: 11 }}>✓</span> : null}
                          </div>
                        )
                      })}
                      {creatingHere ? (
                        <div style={{ padding: '4px 10px 6px 18px' }}>
                          <NewCategoryForm
                            groups={groups}
                            mode="leaf"
                            defaultGroupId={group.id}
                            defaultName={creating.defaultName ?? query.trim()}
                            onSave={handleCreated}
                            onCancel={() => setCreating(null)}
                          />
                        </div>
                      ) : !trimmedQuery ? (
                        <div
                          onMouseDown={e => { e.stopPropagation(); setCreating({ type: 'leaf', groupId: group.id }) }}
                          style={{ padding: '4px 10px 5px 24px', fontSize: 12, color: 'var(--accent2)', cursor: 'pointer', opacity: 0.8 }}
                          onMouseEnter={e => e.currentTarget.style.opacity = '1'}
                          onMouseLeave={e => e.currentTarget.style.opacity = '0.8'}
                        >
                          ＋ New category in {group.name}
                        </div>
                      ) : null}
                    </div>
                  )
                })}
                {trimmedQuery && displayGroups.length === 0 && (
                  <div style={{ padding: '10px 12px 8px', fontSize: 12, color: 'var(--muted)' }}>
                    No matching categories
                  </div>
                )}
                {trimmedQuery && (
                  <>
                    <div style={{ borderTop: '1px solid var(--border)', margin: '2px 0' }} />
                    <div
                      onMouseDown={e => { e.stopPropagation(); setCreating({ type: 'leaf', groupId: null, defaultName: query.trim() }) }}
                      style={{ padding: '5px 10px 6px', fontSize: 12, fontWeight: 600, color: 'var(--accent2)', cursor: 'pointer', opacity: 0.9 }}
                      onMouseEnter={e => e.currentTarget.style.opacity = '1'}
                      onMouseLeave={e => e.currentTarget.style.opacity = '0.9'}
                    >
                      ＋ New category
                    </div>
                  </>
                )}
                {!trimmedQuery && (
                  <>
                    <div style={{ borderTop: '1px solid var(--border)', margin: '2px 0' }} />
                    <div
                      onMouseDown={e => { e.stopPropagation(); setCreating('group') }}
                      style={{ padding: '5px 10px 6px', fontSize: 11, color: 'var(--muted)', cursor: 'pointer', opacity: 0.8 }}
                      onMouseEnter={e => e.currentTarget.style.opacity = '1'}
                      onMouseLeave={e => e.currentTarget.style.opacity = '0.8'}
                    >
                      ＋ New group
                    </div>
                  </>
                )}
              </>
            )}
          </div>
        </div>,
        document.body,
      )}
    </div>
  )
}
