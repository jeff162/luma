// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import FeatureExplainer from '../help/FeatureExplainer.jsx'
import { Button, RefreshButton } from './ui.jsx'

const stopDrag = event => event.stopPropagation()

/*
 * The header of a report opened in a `DetailPanelShell` that can be minimized to the nav bar: its help, its
 * title with a Refresh beside it, a line under the title, and the Minimize button. The header is the
 * panel's drag handle, so each control stops the press from starting a drag. `children` go under the
 * subtitle, for notes about what the report was built from.
 */
export default function ReportPanelHeader({
  explainerTopic, title, subtitle, onReload, loading, reloadDisabled, onMinimize, children,
}) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 12, flex: 1 }}>
      <span onPointerDown={stopDrag} style={{ display: 'inline-flex', flexShrink: 0 }}>
        <FeatureExplainer topic={explainerTopic} placement="bottom-left" />
      </span>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 2, flex: 1 }}>
        <div style={{ fontWeight: 600, fontSize: 15, display: 'flex', alignItems: 'center', gap: 8 }}>
          {title}
          {onReload ? (
            <RefreshButton onRefresh={onReload} loading={loading} disabled={reloadDisabled} onPointerDown={stopDrag} />
          ) : null}
        </div>
        <div style={{ fontSize: 12, color: 'var(--muted)' }}>{subtitle}</div>
        {children}
      </div>
      {onMinimize ? (
        <Button
          size="compact"
          variant="secondary"
          title="Minimize to nav bar (state is preserved — click the pill to restore)"
          onClick={onMinimize}
          onPointerDown={stopDrag}
        >– Minimize</Button>
      ) : null}
    </div>
  )
}
