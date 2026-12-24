// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState, useEffect, useCallback, useMemo, useRef } from 'react'
import { Link } from 'react-router-dom'
import { api } from '../lib/api.js'
import { useFilters } from '../lib/FilterContext.jsx'
import { useOwnerLens } from '../lib/OwnerLensContext.jsx'
import { AppNoticeDialog, Card, LoadFailed, PageHeader, Spinner, Button } from '../components/ui.jsx'
import { useViewLoad } from '../lib/useViewLoad.js'
import FeatureExplainer from '../help/FeatureExplainer.jsx'
import { UndoToast } from '../components/CategoryTreePrimitives.jsx'
import CornerTab from '../components/CornerTab.jsx'
import { useVaultGateContext } from '../contexts/VaultGateContext.jsx'
import { StatusPill } from '../components/connections/ConnectionStatus.jsx'

/*
 * The nag inbox. Tasks are computed server-side (routers/tasks.py) and re-fetched whenever work
 * elsewhere resolves one, so nothing here is patched in place.
 *
 * A task carrying a `dismiss_key` can be put away. What that stores is the count it was dismissed at,
 * and the task returns when the count rises above it — so dismissing is "not now", never "never
 * again", and new work always resurfaces. The dismissed ones stay reachable at the foot of the page
 * rather than vanishing, because a card that disappears without a trace is indistinguishable from one
 * that was lost.
 *
 * A task carries a `link` to the page that resolves it, or an `action` when what resolves it is a dialog
 * that opens over any page — then sending the user elsewhere would only add a step.
 *
 * A `mutable` task can also be muted: it stays in the dismissed list however high its count goes, until it
 * is dismissed or restored there.
 *
 * The server orders the list like an inbox and marks a task `unread` when it appeared or rose since the last
 * visit. The page records the visit after its first read and passes that read's `visited_at` back as `since`
 * for the rest of the visit, so the New marks and the order hold while it is open.
 */

// The page's content column, named once so the header, the cards and the dismissed list agree.
const TASK_COLUMN = 640

const SEVERITY_COLORS = {
  warning: { bg: 'color-mix(in srgb, var(--warning) 10%, var(--surface2))', border: 'var(--warning)', icon: '!' },
  info: { bg: 'color-mix(in srgb, var(--accent) 8%, var(--surface2))', border: 'var(--accent)', icon: 'i' },
}

function TaskSeverityIcon({ severity }) {
  const style = SEVERITY_COLORS[severity] || SEVERITY_COLORS.info
  const isInfo = severity === 'info'
  return (
    <span
      aria-hidden="true"
      style={{
        width: 22,
        height: 22,
        flexShrink: 0,
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        borderRadius: '50%',
        border: `1px solid ${style.border}`,
        background: isInfo
          ? 'color-mix(in srgb, var(--accent) 84%, var(--surface) 16%)'
          : 'color-mix(in srgb, var(--warning) 72%, var(--surface) 28%)',
        color: isInfo ? '#f8fafc' : '#fff7ed',
        fontSize: isInfo ? 13 : 15,
        fontWeight: 700,
        fontFamily: isInfo ? 'Georgia, "Times New Roman", serif' : 'inherit',
        fontStyle: isInfo ? 'italic' : 'normal',
        lineHeight: 1,
        marginTop: 1,
      }}
    >
      {style.icon}
    </span>
  )
}

function TaskCard({ task, onDismiss, onMute }) {
  const style = SEVERITY_COLORS[task.severity] || SEVERITY_COLORS.info
  const { replaceFilters } = useFilters()
  const { openVault, changePassphrase } = useVaultGateContext()
  const actions = {
    vault_passphrase_check: () => openVault('check'),
    vault_passphrase_change: changePassphrase,
  }
  // Task counts are global (e.g. all-time uncategorized), but the shared FilterBar defaults to a
  // "Past 12 months" date window. Clear filters when jumping to a transaction view so the user lands
  // on the same set the badge counted instead of a narrower, confusingly-different number. A task whose
  // count leaves something out sends `link_filters`, the chips that leave the same rows out of the list.
  const handleClick = task.link?.startsWith('/transactions')
    ? () => replaceFilters({ selections: task.link_filters || [] })
    : undefined
  const actionStyle = {
    display: 'inline-block',
    fontSize: 13,
    fontWeight: 500,
    color: 'var(--accent2)',
    textDecoration: 'none',
    padding: '5px 14px',
    borderRadius: 6,
    border: '1px solid var(--border)',
    background: 'var(--surface)',
  }
  return (
    <div
      style={{
        position: 'relative',
        display: 'flex',
        alignItems: 'flex-start',
        gap: 16,
        padding: '16px 20px',
        background: style.bg,
        border: `1px solid ${style.border}`,
        borderRadius: 10,
        marginBottom: 12,
      }}
    >
      <TaskSeverityIcon severity={task.severity} />
      <div style={{ flex: 1 }}>
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 10, marginBottom: 4 }}>
          <span style={{ fontSize: 15, fontWeight: 600 }}>{task.title}</span>
          {task.unread ? <StatusPill small>New</StatusPill> : null}
          <span
            style={{
              fontSize: 12,
              fontWeight: 700,
              padding: '1px 8px',
              background: style.border,
              color: '#fff',
              borderRadius: 99,
            }}
          >
            {task.count}
          </span>
        </div>
        <div style={{ fontSize: 13, color: 'var(--muted)', marginBottom: 10 }}>
          {task.description}
        </div>
        {/* Room on the right for the corner tab, so a wrapped action row can never run under it. */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', paddingRight: task.dismiss_key ? 72 : 0 }}>
          {task.action ? (
            <button type="button" onClick={actions[task.action]} style={{ ...actionStyle, cursor: 'pointer' }}>
              {task.action_label}
            </button>
          ) : (
            <Link to={task.link} onClick={handleClick} style={actionStyle}>
              {task.link_label} {'->'}
            </Link>
          )}
          {task.mutable ? (
            <button
              type="button"
              onClick={() => onMute(task)}
              title="Keep this with the dismissed tasks however many more arrive, until it is dismissed"
              style={{ ...actionStyle, cursor: 'pointer' }}
            >
              Mute
            </button>
          ) : null}
        </div>
      </div>
      {task.dismiss_key ? (
        // Muted on purpose, as a corner tab: the task's link is the main action.
        <CornerTab
          corner="bottom-right"
          borderColor={style.border}
          onClick={() => onDismiss(task)}
          title="Hide this until there is more of it"
        >
          Dismiss
        </CornerTab>
      ) : null}
    </div>
  )
}

// The dismissed ones, kept at the foot of the page. Collapsed by default: they are deliberately quiet,
// but they must stay reachable, and each says what it is hiding so restoring one is an informed choice.
function DismissedSection({ dismissed, onRestore, onDismiss }) {
  const [open, setOpen] = useState(false)
  if (!dismissed || dismissed.length === 0) return null
  return (
    <div style={{ marginTop: 18, paddingTop: 12, borderTop: '1px solid var(--border)', maxWidth: TASK_COLUMN }}>
      <button
        onClick={() => setOpen(v => !v)}
        style={{ background: 'none', border: 'none', cursor: 'pointer', color: 'var(--muted)', fontSize: 12, fontWeight: 600, padding: 0, display: 'inline-flex', alignItems: 'center', gap: 6 }}
      >
        <span style={{ fontSize: 9 }}>{open ? '▾' : '▸'}</span>
        {dismissed.length} dismissed
      </button>
      {open ? (
        <div style={{ marginTop: 8 }}>
          {dismissed.map(task => (
            <div
              key={task.id}
              style={{
                display: 'flex', alignItems: 'center', gap: 12, padding: '7px 2px',
                borderBottom: '1px solid color-mix(in srgb, var(--border) 60%, transparent)',
              }}
            >
              <span style={{ flex: 1, minWidth: 0, fontSize: 13 }}>{task.title}</span>
              <span style={{ fontSize: 12, color: 'var(--muted)' }}>{task.count}</span>
              {task.muted ? (
                <Button size="compact" variant="secondary" onClick={() => onDismiss(task)}>
                  Dismiss
                </Button>
              ) : null}
              <Button size="compact" variant="secondary" onClick={() => onRestore(task)}>
                {task.muted ? 'Unmute' : 'Restore'}
              </Button>
            </div>
          ))}
        </div>
      ) : null}
    </div>
  )
}

export default function Tasks() {
  const [result, setResult] = useState(null)
  // The last dismissal or mute, for the toast: { title, description, task }.
  const [undo, setUndo] = useState(null)
  const [actionNotice, setActionNotice] = useState(null)   // { title, description } of an action that failed
  // The owner lens recounts the tasks whose page it narrows; dismissal still judges the whole count on the
  // server, so dismissing here hides the reminder for every view (`routers/tasks.py` → `_narrow_to_lens`).
  const { params: ownerLensParams } = useOwnerLens()
  // The last visit this one's New marks are judged against, from the first read.
  const [since, setSince] = useState(null)
  const visitRecorded = useRef(false)
  const params = useMemo(() => ({ ...ownerLensParams, since }), [ownerLensParams, since])

  // The list has two writers, a read and an action's answer, so each takes a ticket and only the newest
  // may set it: a read that was already in flight when an action answered would put back the old list.
  const resultTicketRef = useRef(0)
  const loadTasks = useCallback(async () => {
    const ticket = ++resultTicketRef.current
    const r = await api.getTasks(params)
    if (ticket !== resultTicketRef.current) return
    setResult(r)
    if (!visitRecorded.current) {
      visitRecorded.current = true
      setSince(r?.visited_at || null)
      // eslint-disable-next-line luma/no-silent-write-failure -- a missed visit only leaves tasks marked new
      api.markTasksVisited().catch(() => { })
    }
  }, [params])
  const { busy, error: loadError, reload } = useViewLoad(loadTasks, { view: 'Tasks' })
  // Re-fetch when work elsewhere (categorizing transactions, etc.) resolves task items, so the per-task
  // counts shown here stay current without a manual reload. Every successful mutation emits
  // `luma:data-mutated` from the api layer (see `signalDataMutated`).
  useEffect(() => {
    window.addEventListener('luma:data-mutated', reload)
    return () => window.removeEventListener('luma:data-mutated', reload)
  }, [reload])

  // Every call returns the recomputed list, so the page never has to guess what dismissing changed. A
  // failure re-reads it, because the usual cause is a task that something else has since resolved.
  const runAction = useCallback(async (failureTitle, request, nextUndo = null) => {
    setUndo(null)
    const ticket = ++resultTicketRef.current
    try {
      const next = await request()
      if (ticket === resultTicketRef.current) setResult(next)
      setUndo(nextUndo)
    } catch (err) {
      setActionNotice({ title: failureTitle, description: err?.message || 'Something went wrong.' })
      reload()
    }
  }, [reload])

  const restore = useCallback(task => runAction(
    `Could not restore "${task.title}"`,
    () => api.restoreTask(task.dismiss_key, params),
  ), [params, runAction])

  const dismiss = useCallback(task => runAction(
    `Could not dismiss "${task.title}"`,
    () => api.dismissTask(task.dismiss_key, params),
    { title: 'Task dismissed', description: `"${task.title}" is hidden until there is more of it.`, task },
  ), [params, runAction])

  const mute = useCallback(task => runAction(
    `Could not mute "${task.title}"`,
    () => api.muteTask(task.dismiss_key, params),
    { title: 'Task muted', description: `"${task.title}" stays with the dismissed tasks until it is dismissed.`, task },
  ), [params, runAction])

  // UndoToast keys its auto-dismiss timer on this callback, so it has to be stable.
  const closeUndo = useCallback(() => setUndo(null), [])

  return (
    <div data-browser-context-passthrough="true" style={{ height: '100%', display: 'flex', flexDirection: 'column', minHeight: 0 }}>
      {/* The column goes inside the padding, not on the padded element — a maxWidth on a padded box
          measures the column inside the padding, which leaves the header a padding's width narrower
          than the cards below it. Invisible here only because both are left-aligned; it would show the
          moment either was centred. */}
      <div style={{ padding: '32px 32px 0', flexShrink: 0 }}>
        <div style={{ maxWidth: TASK_COLUMN }}>
          <PageHeader title="Tasks" help={<FeatureExplainer topic="page-tasks" placement="bottom-left" />} />
        </div>
      </div>
      <div data-browser-context-passthrough="true" style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: '0 32px 32px' }}>
        {result && loadError ? <LoadFailed what="tasks" onRetry={reload} inline /> : null}
        {!result ? (
          loadError ? <LoadFailed what="tasks" onRetry={reload} /> : busy ? <Spinner /> : null
        ) : result.tasks?.length === 0 ? (
          // Keep the empty state intentionally quiet so this page feels like an inbox:
          // visual urgency comes from the tasks themselves, not from "all clear."
          <Card
            style={{
              textAlign: 'center',
              padding: '48px 32px',
              maxWidth: TASK_COLUMN,
              border: '2px dashed var(--border)',
              borderRadius: 12,
              background: 'var(--surface2)',
            }}
          >
            <div style={{ fontSize: 15, fontWeight: 600, marginBottom: 6 }}>
              {'<'}<span style={{ fontStyle: 'italic' }}>empty</span>{'>'}
            </div>
            <div style={{ fontSize: 13, color: 'var(--muted)' }}>
              Nothing requires attention
            </div>
          </Card>
        ) : (
          <div style={{ maxWidth: TASK_COLUMN }}>
            {result?.tasks?.map(task => <TaskCard key={task.id} task={task} onDismiss={dismiss} onMute={mute} />)}
          </div>
        )}
        <DismissedSection dismissed={result?.dismissed} onRestore={restore} onDismiss={dismiss} />
      </div>

      {actionNotice ? (
        <AppNoticeDialog title={actionNotice.title} description={actionNotice.description} onClose={() => setActionNotice(null)} />
      ) : null}

      {undo && (
        <UndoToast
          title={undo.title}
          description={undo.description}
          onUndo={() => restore(undo.task)}
          onDismiss={closeUndo}
        />
      )}
    </div>
  )
}
