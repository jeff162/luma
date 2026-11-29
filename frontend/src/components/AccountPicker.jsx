// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { createContext, useContext, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useDismissiblePopup } from '../lib/uiInteractions.js'
import { useAnchoredPopup } from '../lib/anchoredPopup.js'
import { getAccountOptionLabel } from '../lib/importExport/importAccountMatching.js'
import { getFormControlStyle } from './ui.jsx'

/*
 * The account picker: "which account does this go to?", wherever a form asks it.
 *
 * A custom list rather than a native select, because a native select can only open at its current value.
 * This one can open on an account without choosing it, which is what `AccountPickerRecall` needs.
 *
 * Deliberately the same control as `ImportColumnSelect`, because it is the same problem one domain over.
 * A row usually has a few accounts it plausibly already is, buried in a list of every account there is —
 * so the count rides the closed trigger, and the candidates are hoisted to the top of the open list
 * behind a "Possible" pill with a divider under them. Candidates come from `findAccountMatchCandidates`;
 * what counts as one is that function's business, so the matching rule can widen without touching this.
 *
 * `options` is the account list, normally `selectableAccountOptions`. `actions` are entries after the
 * accounts that are not accounts, such as "Untracked" or "+ New account…": each is `{ value, label }`, is
 * handed back to `onSelectAction` by value, and shows on the trigger while `value` equals it. A form whose
 * new account needs no further question offers it as an action. The mapping grid does not: there a new
 * account may still be asked whether it nests under a candidate, so it is the row's `+New` button.
 *
 * Keyboard follows the select-only combobox pattern: focus stays on the trigger, arrows move the
 * highlighted entry, Enter chooses it, Escape and Tab close.
 */

const RecallContext = createContext(null)

// The last account chosen in any picker inside it, for as long as it is mounted. A picker that opens with
// nothing chosen opens on that account, highlighted but not chosen, so mapping several rows to the same
// account is a click each. Wrap the panel or dialog whose pickers should share it; outside one, a picker
// opens at the top as before.
export function AccountPickerRecall({ children }) {
  const lastRef = useRef('')
  const recall = useMemo(() => ({
    get: () => lastRef.current,
    set: id => { lastRef.current = id || '' },
  }), [])
  return <RecallContext.Provider value={recall}>{children}</RecallContext.Provider>
}

export default function AccountPicker({
  value = '',
  createNew = false,
  options = [],
  candidates = [],
  accountsById = null,
  onSelectAccount,
  // Shown as the list's first entry when given, and on the trigger while nothing is chosen.
  onClear,
  placeholder = '— Select —',
  // Accounts that do not exist yet because another row of the *same* import is creating them — the CSV
  // grid's "New in this import" group. `[{ value, label }]`, opaque to this component: the caller knows
  // what its own placeholder value means and is handed it back unchanged.
  inFlightOptions = [],
  onSelectInFlight,
  actions = [],
  onSelectAction,
  size = 'sm',
  width = 170,
  id,
  'aria-label': ariaLabel,
  disabled = false,
}) {
  const [open, setOpen] = useState(false)
  const [cursor, setCursor] = useState(-1)
  const wrapRef = useRef(null)
  const listRef = useRef(null)
  const recall = useContext(RecallContext)
  const listId = useId()
  useDismissiblePopup({
    open,
    setOpen,
    anchorRef: wrapRef,
    popupRef: listRef,
    blurOnEscape: false,
    disabled,
  })
  const { popupStyle: popupLayout, contentRef: listContentRef } = useAnchoredPopup({
    open,
    anchorRef: wrapRef,
    anchorWidth: 'atLeast',
    minWidth: 220,
  })

  const candidateIds = new Set(candidates.map(a => a?.id).filter(Boolean))
  // Candidates are shown once, at the top. An account appearing in both sections would read as two
  // different choices that happen to share a name — the same defect the root-collapsing in
  // `findAccountMatchCandidates` exists to prevent, reintroduced at the render.
  const otherOptions = options.filter(a => !candidateIds.has(a?.id))
  const showCandidates = candidates.length > 0 && !value && !createNew
  const selectedAccount = value ? options.find(a => a?.id === value) : null
  const selectedAction = value ? actions.find(action => action.value === value) : null
  const nothingChosen = !selectedAccount && !selectedAction && !createNew

  function chooseAccount(account) {
    recall?.set(account.id)
    onSelectAccount?.(account)
  }

  // Every entry in list order, so the keyboard and the rendering walk the same thing.
  const entries = []
  if (onClear) entries.push({ key: 'clear', selected: nothingChosen, choose: onClear, muted: true, label: placeholder })
  if (showCandidates) {
    for (const account of candidates) {
      entries.push({ key: account.id, accountId: account.id, selected: false, possible: true,
        choose: () => chooseAccount(account), label: getAccountOptionLabel(account, accountsById) })
    }
  }
  const firstInFlight = entries.length
  for (const option of inFlightOptions) {
    entries.push({ key: `new:${option.value}`, selected: false, choose: () => onSelectInFlight?.(option),
      label: `+ ${option.label}` })
  }
  const firstOther = entries.length
  for (const account of otherOptions) {
    entries.push({ key: account.id, accountId: account.id, selected: value === account.id,
      choose: () => chooseAccount(account), label: getAccountOptionLabel(account, accountsById) })
  }
  const firstAction = entries.length
  for (const action of actions) {
    entries.push({ key: `action:${action.value}`, selected: value === action.value,
      choose: () => onSelectAction?.(action.value), label: action.label })
  }

  function openList() {
    if (disabled) return
    let start = entries.findIndex(entry => entry.selected && entry.key !== 'clear')
    if (start < 0 && nothingChosen && recall?.get()) {
      start = entries.findIndex(entry => entry.accountId === recall.get())
    }
    setCursor(start)
    setOpen(true)
  }

  function choose(index) {
    entries[index]?.choose()
    setOpen(false)
  }

  // Keeps the highlighted entry in view, moving only the list: `scrollIntoView` would scroll the page too.
  // An entry opened on is centred, so the accounts around it show; one stepped to is only brought in.
  const openedRef = useRef(false)
  useLayoutEffect(() => {
    if (!open) { openedRef.current = false; return }
    const list = listRef.current
    const row = list?.querySelector(`[data-entry="${cursor}"]`)
    const justOpened = !openedRef.current
    openedRef.current = true
    if (!row) return
    const top = row.getBoundingClientRect().top - list.getBoundingClientRect().top - list.clientTop + list.scrollTop
    const bottom = top + row.offsetHeight
    if (justOpened) list.scrollTop = Math.max(0, top - (list.clientHeight - row.offsetHeight) / 2)
    else if (top < list.scrollTop) list.scrollTop = top
    else if (bottom > list.scrollTop + list.clientHeight) list.scrollTop = bottom - list.clientHeight
  }, [open, cursor])

  function handleKeyDown(event) {
    if (!open) {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault()
        openList()
      }
      return
    }
    const count = entries.length
    const moves = {
      ArrowDown: index => Math.min(count - 1, index + 1),
      ArrowUp: index => Math.max(0, index - 1),
      Home: () => 0,
      End: () => count - 1,
    }
    if (moves[event.key] && count) {
      event.preventDefault()
      setCursor(moves[event.key])
    } else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      if (cursor >= 0) choose(cursor)
      else setOpen(false)
    } else if (event.key === 'Tab') {
      setOpen(false)
    }
  }

  let triggerLabel = <span style={{ color: 'var(--muted)' }}>{placeholder}</span>
  if (createNew) triggerLabel = 'New account'
  else if (selectedAccount) triggerLabel = getAccountOptionLabel(selectedAccount, accountsById)
  else if (selectedAction) triggerLabel = selectedAction.label

  const entryStyle = (selected, highlighted) => ({
    width: '100%',
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    padding: '7px 10px',
    border: 'none',
    background: selected
      ? 'color-mix(in srgb, var(--accent2) 14%, var(--surface2))'
      : highlighted ? 'var(--surface2)' : 'transparent',
    color: 'var(--text)',
    cursor: 'pointer',
    fontSize: 12,
    textAlign: 'left',
  })

  const possiblePillStyle = {
    flexShrink: 0,
    fontSize: 10,
    fontWeight: 700,
    color: 'var(--accent2)',
    background: 'color-mix(in srgb, var(--accent2) 10%, var(--surface2))',
    border: '1px solid color-mix(in srgb, var(--accent2) 35%, var(--border))',
    borderRadius: 999,
    padding: '2px 7px',
    letterSpacing: '0.02em',
    lineHeight: 1.1,
  }

  const divider = <div style={{ height: 1, background: 'var(--border)', margin: '3px 0' }} />

  // Section headings appear only when there is more than one kind of thing in the list. With just
  // "Possible" and the rest, the pill and the divider already say everything a heading would, and the
  // headings would be pure furniture on the common case.
  const showHeadings = inFlightOptions.length > 0
  const heading = (text) => (
    <div style={{
      padding: '6px 10px 3px', fontSize: 10, fontWeight: 700, letterSpacing: '0.05em',
      textTransform: 'uppercase', color: 'var(--muted)',
    }}>{text}</div>
  )

  const renderEntry = (entry, index) => (
    <button
      key={entry.key}
      id={`${listId}-${index}`}
      data-entry={index}
      type="button" role="option" aria-selected={entry.selected} tabIndex={-1}
      style={entryStyle(entry.selected, index === cursor)}
      onMouseEnter={() => setCursor(index)}
      onMouseDown={event => { event.preventDefault(); choose(index) }}
    >
      <span style={{
        flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
        color: entry.muted ? 'var(--muted)' : undefined,
      }}>
        {entry.label}
      </span>
      {entry.possible ? <span style={possiblePillStyle}>Possible</span> : null}
    </button>
  )

  return (
    <div ref={wrapRef} style={{ position: 'relative', width, maxWidth: '100%' }}>
      <button
        id={id || undefined}
        type="button"
        role="combobox"
        aria-label={ariaLabel}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        aria-activedescendant={open && cursor >= 0 ? `${listId}-${cursor}` : undefined}
        disabled={disabled}
        onClick={() => (open ? setOpen(false) : openList())}
        onKeyDown={handleKeyDown}
        style={{
          ...getFormControlStyle({ size, clickable: !disabled }),
          width: '100%', display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 6,
          textAlign: 'left', opacity: disabled ? 0.6 : 1,
        }}
      >
        <span style={{ flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {triggerLabel}
        </span>
        {/* The count, not the names. One candidate names itself on the row's accept chip; several cannot
            fit and, more to the point, should not try — "3 possible" is a prompt to open the list and
            look, which is the decision that actually needs making. */}
        {showCandidates ? (
          <span style={{ ...possiblePillStyle, fontWeight: 600 }}>
            {candidates.length} possible
          </span>
        ) : null}
        <span style={{ fontSize: 10, color: 'var(--muted)', flexShrink: 0 }}>▾</span>
      </button>

      {open && (
        <div
          ref={listRef}
          id={listId}
          role="listbox"
          aria-label={ariaLabel || 'Accounts'}
          style={{
            ...popupLayout,
            zIndex: 720, background: 'var(--surface)',
            border: '1px solid var(--border)', borderRadius: 8,
            boxShadow: '0 4px 16px rgba(0,0,0,0.25)',
          }}
        >
          <div ref={listContentRef}>
            {entries.slice(0, firstInFlight).map((entry, offset) => renderEntry(entry, offset))}
            {showCandidates && entries.length > firstInFlight ? divider : null}
            {inFlightOptions.length && showHeadings ? heading('New in this import') : null}
            {entries.slice(firstInFlight, firstOther).map((entry, offset) => renderEntry(entry, firstInFlight + offset))}
            {showHeadings && otherOptions.length ? heading('Existing accounts') : null}
            {entries.slice(firstOther, firstAction).map((entry, offset) => renderEntry(entry, firstOther + offset))}
            {actions.length && firstAction > (onClear ? 1 : 0) ? divider : null}
            {entries.slice(firstAction).map((entry, offset) => renderEntry(entry, firstAction + offset))}
          </div>
        </div>
      )}
    </div>
  )
}
