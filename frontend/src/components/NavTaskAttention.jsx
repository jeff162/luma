// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// What the nav pane shows of the Tasks list: the count on the Tasks link, and a dot on each other page an
// open task links to.
//
// **One list, two readings.** The dots are the same `/tasks` response as the count, grouped by the page each
// task's `link` opens, so a dot cannot disagree with the Tasks page: dismissing, muting or resolving a task
// takes it out of that response, and its dot goes with it. There is no attention state of its own to keep.
//
// The data comes from `useNavTaskAttention` (`lib/navTaskAttention.js`).

// Mirrors `SEVERITY_COLORS` in Tasks.jsx so the count and dots read as the same severity the task cards
// render with. Extending: add the new severity here AND in SEVERITY_ORDER (`lib/navTaskAttention.js`),
// then ensure the backend uses the same key.
const SEVERITY_COLORS = {
  info: 'var(--accent)',
  warning: 'var(--warning)',
}

export function NavTaskBadge({ count, severity, collapsed }) {
  if (count <= 0) return null
  return (
    <span style={{
      background: SEVERITY_COLORS[severity] || SEVERITY_COLORS.info,
      color: '#fff',
      fontWeight: 700,
      borderRadius: 99,
      textAlign: 'center',
      ...(collapsed
        ? { position: 'absolute', top: 3, left: 22, fontSize: 10, padding: '0 4px', lineHeight: '15px', minWidth: 15 }
        : { fontSize: 11, padding: '1px 7px', lineHeight: '18px', minWidth: 20 }),
    }}>
      {count}
    </span>
  )
}

export function NavAttentionDot({ severity, collapsed }) {
  if (!severity) return null
  return (
    <span
      role="img"
      aria-label="Has an open task"
      title="Has an open task"
      data-testid="nav-attention-dot"
      style={{
        background: SEVERITY_COLORS[severity] || SEVERITY_COLORS.info,
        borderRadius: 99,
        width: 6,
        height: 6,
        flexShrink: 0,
        ...(collapsed ? { position: 'absolute', top: 8, left: 31 } : null),
      }}
    />
  )
}
