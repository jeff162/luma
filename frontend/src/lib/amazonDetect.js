// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

/*
 * Recognize an AZAD Amazon order-history export from its CSV header, so a file dropped on the general CSV
 * importer is routed to the Amazon import flow instead of the column-mapping flow. Mirrors the backend's
 * `services/amazon_import.AZAD_SIGNATURE`: both AZAD exports carry these two columns. Deliberately only
 * that — which export it is, and whether its layout is one this version reads, is the server's to say,
 * so a release that renamed a column still reaches the Amazon form and is told what is missing.
 */

const AZAD_SIGNATURE = ['order id', 'order url']

export function isAmazonExportHeader(headerLine) {
  if (!headerLine) return false
  const cols = new Set(
    headerLine.replace(/^\uFEFF/, '').split(',').map(c => c.trim().toLowerCase()),
  )
  return AZAD_SIGNATURE.every(m => cols.has(m))
}
