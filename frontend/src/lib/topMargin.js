// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

/*
 * Top margin: space the app keeps clear at the top of the screen, for a band the device draws over it and
 * does not report. An iPad's Home Screen web app hazes the page for some way below its status bar, and the
 * safe-area inset covers only the status bar itself. No value the page can read gives the haze's depth:
 * the safe-area insets, the viewport sizes and a translucent status bar
 * (`apple-mobile-web-app-status-bar-style`, which only moves the page under the bar) were all tried on an
 * iPad. So the user sets it, for each device (`useDevicePreference`), in screen pixels, so the same
 * margin holds at every display size.
 *
 * Applied as the `--top-margin` property on <html>, mirrored into a localStorage cache that index.html's
 * pre-paint script reads, as the display size is (`displaySize.js`).
 */

import { localStore } from './browserStorage.js'
import { useDevicePreference } from './UserPreferencesContext.jsx'

export const TOP_MARGIN_PREF_KEY = 'ui.appearance.topMargin'
export const TOP_MARGIN_CACHE_KEY = 'luma.topMargin'
// Keep these in sync with index.html's pre-paint script.
export const TOP_MARGIN_STEP = 2
export const TOP_MARGIN_MAX = 80

export function normalizeTopMargin(value) {
  const margin = Math.round(Number(value) / TOP_MARGIN_STEP) * TOP_MARGIN_STEP
  return Number.isFinite(margin) ? Math.min(Math.max(margin, 0), TOP_MARGIN_MAX) : 0
}

export function applyTopMargin(value) {
  const margin = normalizeTopMargin(value)
  if (typeof document !== 'undefined') {
    const root = document.documentElement.style
    if (margin) root.setProperty('--top-margin', `${margin}px`)
    else root.removeProperty('--top-margin')
  }
  localStore.set(TOP_MARGIN_CACHE_KEY, String(margin))
  return margin
}

export function useTopMargin() {
  const [value, setValue] = useDevicePreference(TOP_MARGIN_PREF_KEY, 0)
  return [normalizeTopMargin(value), setValue]
}

// What the app keeps clear at the top: the band the device reports and the margin set for it. Both are
// screen pixels, undone by the zoom as the viewport units are.
export const topInset = () =>
  'calc((env(safe-area-inset-top, 0px) + var(--top-margin, 0px)) / var(--ui-scale, 1))'
