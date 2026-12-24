// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState } from 'react'
import { AppConfirmDialog, Button, Card, EmptyState, Spinner, BusyLabel } from '../ui.jsx'
import { LIST_EMPTYING } from '../../lib/useSettingsList.js'

/*
 * A Settings section that lists things kept aside and acts on them: the trash, and the duplicate judgements
 * that can be reopened.
 *
 * - `useSettingsList(load)` (`lib/useSettingsList.js`) holds the list and runs its actions.
 * - `SettingsListSection` is the card: its description, an optional section-wide action behind a danger
 *   confirmation (emptying the trash), the error, then a spinner, the empty message or the rows.
 * - `SettingsListFrame` and `SettingsListRow` are the bordered list and its rows.
 */

// `action`: `{ label, busyLabel, confirm: { title, description, confirmLabel, body }, onOpen, onConfirm }`.
// `onOpen` runs as the confirmation opens, to reset whatever its body chooses.
export function SettingsListSection({ list, description, emptyMessage, action = null, footer = null, children }) {
  const [confirming, setConfirming] = useState(false)
  const { items, loading, error, busy, working } = list
  return (
    <>
      {action && confirming ? (
        <AppConfirmDialog
          title={action.confirm.title}
          description={action.confirm.description}
          confirmLabel={action.confirm.confirmLabel}
          confirmVariant="danger"
          borderColor="color-mix(in srgb, var(--danger) 35%, var(--border))"
          onConfirm={() => { setConfirming(false); action.onConfirm() }}
          onCancel={() => setConfirming(false)}
          width="min(620px, 100%)"
        >
          {action.confirm.body}
        </AppConfirmDialog>
      ) : null}

      <Card style={{ display: 'grid', gap: 14 }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 16, flexWrap: 'wrap' }}>
          <div style={{ fontSize: 13, color: 'var(--muted)', lineHeight: 1.6, maxWidth: 620 }}>{description}</div>
          {action ? (
            <Button
              variant="secondary"
              onClick={() => { action.onOpen?.(); setConfirming(true) }}
              disabled={busy || loading || items.length === 0}
            >
              <BusyLabel busy={working === LIST_EMPTYING} busyLabel={action.busyLabel}>{action.label}</BusyLabel>
            </Button>
          ) : null}
        </div>
        {error ? <div style={{ fontSize: 13, color: 'var(--danger)' }}>{error}</div> : null}
        {loading && items.length === 0 ? <Spinner /> : items.length === 0 ? (
          <EmptyState message={emptyMessage} />
        ) : children}
        {footer}
      </Card>
    </>
  )
}

export function SettingsListFrame({ style, children }) {
  return (
    <div style={{ border: '1px solid var(--border)', borderRadius: 12, overflow: 'hidden', ...style }}>
      {children}
    </div>
  )
}

export function SettingsListRow({ first = false, columns = 'minmax(0, 1fr) auto', children }) {
  return (
    <div style={{
      display: 'grid', gridTemplateColumns: columns, gap: 16, alignItems: 'center', padding: '10px 14px',
      borderTop: first ? 'none' : '1px solid var(--border)', background: 'var(--surface2)',
    }}>
      {children}
    </div>
  )
}
