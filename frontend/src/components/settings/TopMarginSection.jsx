// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { createPortal } from 'react-dom'
import { Button } from '../ui.jsx'
import { TOP_MARGIN_MAX, TOP_MARGIN_STEP, topInset, useTopMargin } from '../../lib/topMargin.js'

// Space kept clear at the top of this device's screen (`lib/topMargin.js`). Each step moves the whole app
// at once. Nothing at the top of this page shows where the haze ends, so while a margin is set a line marks
// the app's top edge, to be stepped until it sits just below the haze. It is placed on the page, not the
// screen, so pulling the page down carries it into the haze to compare.
export default function TopMarginSection() {
  const [margin, setMargin] = useTopMargin()
  return (
    <div style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
      {margin > 0 ? createPortal(
        <div
          aria-hidden="true"
          style={{
            position: 'absolute', top: topInset(), left: 0, right: 0, height: 2, zIndex: 10000,
            background: 'var(--accent)', pointerEvents: 'none',
          }}
        />,
        document.body,
      ) : null}
      <Button
        variant="secondary"
        size="compact"
        aria-label="Less top margin"
        disabled={margin <= 0}
        onClick={() => setMargin(Math.max(margin - TOP_MARGIN_STEP, 0))}
      >
        −
      </Button>
      <span style={{ minWidth: 44, textAlign: 'center', fontVariantNumeric: 'tabular-nums' }}>{margin} px</span>
      <Button
        variant="secondary"
        size="compact"
        aria-label="More top margin"
        disabled={margin >= TOP_MARGIN_MAX}
        onClick={() => setMargin(Math.min(margin + TOP_MARGIN_STEP, TOP_MARGIN_MAX))}
      >
        +
      </Button>
    </div>
  )
}
