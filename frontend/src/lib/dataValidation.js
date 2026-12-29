// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

// How a file is read for a data validation (components/dataProblems/DataValidationDialog.jsx): the settings it
// starts with, and what the server is sent.

import { DEFAULT_DECIMAL_SEPARATOR, inferImportFileCharacteristicsFromPreview, inferImportMappingFromPreview } from './importColumnInference.js'
import { findExactAccountNameMatch, findLikelyAccountMatch } from './importExport/importAccountMatching.js'

export const AMOUNT_FIELDS = {
  single_signed: [['amount', 'Amount']],
  single_unsigned: [['amount', 'Amount'], ['direction', 'Debit/credit type']],
  two_column: [['debit', 'Debit'], ['credit', 'Credit']],
}

const digitsAtEnd = value => String(value || '').match(/(\d{3,})\D*$/)?.[1] || ''

// The one checkable account whose own or provider's name ends in the same digits as `value`, or null.
function accountWithDigits(value, checkable) {
  const digits = digitsAtEnd(value)
  if (!digits) return null
  const found = checkable.filter(account => [account.name, ...account.source_names].some(name => {
    const own = digitsAtEnd(name)
    return own && digits.endsWith(own)
  }))
  return found.length === 1 ? found[0] : null
}

const POSTING_DATE = /\b(post|posted|posting|settled|settlement|cleared)\b/i

/*
 * `columnMap` with `posted_date` where the file has a posting date beside the charge date. `date` is then the
 * charge date, even where a saved source imports the posting date, so that the two can be compared.
 */
export function withPostingDate(columnMap, { headers, rows }) {
  const words = header => header.replace(/([a-z])([A-Z])/g, '$1 $2').replace(/_/g, ' ')
  const dated = headers.filter(header => (rows || []).some(row => /^\s*\d{1,4}[-/.]\d/.test(row[header] || '')))
  const posted = dated.find(header => POSTING_DATE.test(words(header)))
  const charged = dated.filter(header => header !== posted && /date/i.test(header) && !POSTING_DATE.test(words(header)))
  const date = charged.find(header => header === columnMap.date)
    || charged.find(header => /trans|purchase|charge/i.test(header)) || charged[0]
  return posted && date ? { ...columnMap, date, posted_date: posted } : columnMap
}

// The values of the file's account column, or `['']` for a file that is one account's.
export function accountValues(preview, settings) {
  const column = settings.columnMap.account
  return column ? preview.column_distinct_values?.[column] || [] : ['']
}

/*
 * Each account value's checkable account: a saved source's assignment, else a match by name, else by the last
 * digits. `accounts` is every account, so that a value naming one that no connection feeds is left unchecked
 * and is not matched to a similar one that is.
 */
export function matchAccounts(values, { profile = null, accounts, checkable }) {
  const byId = new Map(accounts.map(account => [account.id, account]))
  const checkableIds = new Set(checkable.map(account => account.id))
  const assigned = profile?.column_map?.account_assignments || {}
  const matched = {}
  for (const value of values) {
    const known = byId.get(value ? assigned[value] : profile?.account_id)
      || findExactAccountNameMatch(accounts, value) || findLikelyAccountMatch(accounts, value)
    const id = known ? known.parent_account_id || known.id : accountWithDigits(value, checkable)?.id
    if (checkableIds.has(id)) matched[value] = id
  }
  return matched
}

// A saved data source for the same columns supplies its own settings; otherwise they are worked out from the file.
export function startingSettings(preview, { profiles, accounts, checkable }) {
  const profile = profiles.find(candidate => candidate.id === preview.suggested_profile_id) || null
  let settings
  if (profile) {
    settings = {
      columnMap: { ...profile.column_map },
      dateFormat: profile.date_format,
      amountConvention: profile.amount_convention,
      decimalSeparator: profile.decimal_separator || DEFAULT_DECIMAL_SEPARATOR,
      skipRows: profile.skip_rows || 0,
    }
  } else {
    const inferred = inferImportMappingFromPreview(preview)
    settings = {
      columnMap: inferred.columnMap,
      dateFormat: inferred.dateFormat,
      amountConvention: inferred.amountConvention,
      decimalSeparator: inferImportFileCharacteristicsFromPreview(preview).decimalSeparator,
      skipRows: 0,
    }
  }
  settings.columnMap = withPostingDate(settings.columnMap, preview)
  // Whose file it is can only be asked. A saved source's name is a good guess at the service.
  return { ...settings, from: '', service: profile?.name || '', accounts: matchAccounts(accountValues(preview, settings), { profile, accounts, checkable }) }
}

export const settingsComplete = settings => Boolean(settings.from) && readable(settings)

// Whether the file can be read, whoever it is from.
export function readable({ columnMap, amountConvention, accounts }) {
  return Boolean(columnMap.date && columnMap.description
    && AMOUNT_FIELDS[amountConvention].every(([field]) => columnMap[field])
    && Object.values(accounts).some(Boolean))
}

const SENT_COLUMNS = ['date', 'posted_date', 'description', 'account', 'pending', 'currency']

export function validationRequest({ columnMap, dateFormat, amountConvention, decimalSeparator, skipRows, accounts, from }) {
  const fields = [...SENT_COLUMNS, ...AMOUNT_FIELDS[amountConvention].map(([field]) => field)]
  return {
    column_map: Object.fromEntries(fields.filter(field => columnMap[field]).map(field => [field, columnMap[field]])),
    date_format: dateFormat,
    amount_convention: amountConvention,
    decimal_separator: decimalSeparator,
    skip_rows: skipRows,
    from_holder: from === 'holder',
    accounts: Object.fromEntries(Object.entries(accounts).filter(([, id]) => id)),
  }
}

const LISTS = ['extra', 'missing', 'wrong_amounts', 'exchanged']

export const pairKey = pair => `${pair.in_luma.txn_id}:${pair.in_file.row}`

// An account's report with the possible wrong amounts named in `apart` put back as a difference on each side. A side
// outside the days compared is dropped, since nothing says the other source lacks it.
export function splitPairs(account, apart) {
  const split = account.wrong_amounts.filter(pair => apart.includes(pairKey(pair)))
  if (!split.length) return account
  const byDate = (a, b) => a.date.localeCompare(b.date)
  return {
    ...account,
    wrong_amounts: account.wrong_amounts.filter(pair => !split.includes(pair)),
    extra: [...account.extra, ...split.map(pair => pair.in_luma).filter(row => row.judged)].sort(byDate),
    missing: [...account.missing, ...split.map(pair => pair.in_file).filter(row => row.judged)].sort(byDate),
  }
}

const KEYS = {
  extra: row => `extra:${row.txn_id}`,
  missing: row => `missing:${row.row}`,
  wrong_amounts: pair => `amount:${pairKey(pair)}`,
  exchanged: group => `dates:${group.transactions[0].txn_id}`,
}
const RECORDABLE = {
  extra: row => row.can_report,
  missing: () => true,
  wrong_amounts: pair => pair.in_luma.can_report,
  exchanged: group => group.can_report,
}

/*
 * The problems a file shows in one account, `[{ key, kind, item, fine, recordable, ticked }]`. A guess starts
 * unticked, as does one called fine before, and everything where most of the file does not match, since that is
 * probably another account's. `ticks` holds the choices made by hand, by key.
 */
export function problemsIn(account, { apart = [], ticks = {} } = {}) {
  const split = splitPairs(account, apart)
  return LISTS.flatMap(kind => split[kind].map(item => {
    const key = KEYS[kind](item)
    const recordable = Boolean(RECORDABLE[kind](item))
    const usual = !item.fine && kind !== 'wrong_amounts' && !account.doubtful
    return { key, kind, item, fine: Boolean(item.fine), recordable, ticked: recordable && (ticks[`${account.account_id}:${key}`] ?? usual) }
  }))
}

/*
 * What is sent to record the ticked problems of every file. Two files can show the same one, so a transaction is
 * named once, and a missing one as often as the file that has it most.
 */
export function recordingOf(files) {
  const known = new Set()
  const missing = new Map()
  const out = []
  const add = (id, body) => { if (!known.has(id)) { known.add(id); out.push(body) } }
  // The account holder's own first, so its row is the one quoted.
  for (const file of [...files].sort((a, b) => Number(b.fromHolder) - Number(a.fromHolder))) {
    const here = new Map()
    for (const account of file.report.accounts) {
      for (const { kind, item, ticked } of problemsIn(account, file)) {
        if (!ticked) continue
        if (kind === 'extra') add(item.txn_id, { kind: 'extra', txn_id: item.txn_id })
        else if (kind === 'wrong_amounts') {
          add(item.in_luma.txn_id, { kind: 'wrong_amount', txn_id: item.in_luma.txn_id, expected_amount: item.in_file.amount })
        } else if (kind === 'exchanged') {
          for (const txn of item.transactions) {
            if (!txn.in_problems) add(txn.txn_id, { kind: 'wrong_date', txn_id: txn.txn_id, expected_date: txn.expected_date })
          }
        } else {
          const same = `${account.account_id}:${item.date}:${item.amount}`
          here.set(same, (here.get(same) || 0) + 1)
          if (here.get(same) <= (missing.get(same) || 0)) continue
          missing.set(same, here.get(same))
          out.push({
            kind: 'missing', account_id: account.account_id, date: item.date, amount: item.amount,
            description: item.description, record: item.record, from_holder: file.fromHolder, service: file.fromHolder ? null : file.service,
          })
        }
      }
    }
  }
  return out
}
