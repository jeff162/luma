// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

/*
 * A write whose failure is swallowed leaves the user believing it was saved (`ui-patterns.md` → "A result
 * goes where it is guaranteed to be seen"). This flags an empty handler on a write: `.catch(() => {})` on
 * the call's promise chain, or an empty `catch {}` around it. A write is any `txnMutations` call and any
 * `api` call that is not a read.
 *
 * A failure that is right to ignore (a preference save, a diagnostic log line, a clean-up after work that
 * already reported) is suppressed at the site with its reason, so the reason sits beside the code.
 *
 * Reads are left out: a swallowed load is the other rule, "A failed load says so". A write through a
 * wrapper (`setPreference`, a page's reload helper) is not seen here; the `unhandledrejection` notice
 * covers what nothing catches.
 *
 * Kept to writes on purpose. Flagging every `try`/`finally` with no `catch` and every empty catch was
 * measured at about 110 sites, nearly all correct (the error reaches a caller that reports it, or the
 * catch is a read or deliberate), and what one of those would miss reaches the notice anyway.
 */

const READ_NAME = /^(get|list|browse|preview|search)[A-Z]/
// Reads whose names do not say so. One missing here is flagged as a write, which fails loudly.
const READS_NAMED_OTHERWISE = new Set([
  'checkDatabases', 'signInPasskeyParams', 'vaultAccessRequests', 'vaultCredentialsBackups', 'vaultMembers',
  'vaultPasskeyParams', 'vaultResetPreview',
])
const WRITE_OBJECTS = new Set(['txnMutations'])
const CHAIN_METHODS = new Set(['then', 'catch', 'finally'])

function writeCallName(node) {
  if (node?.type !== 'CallExpression' || node.callee.type !== 'MemberExpression') return null
  const { object, property } = node.callee
  if (object.type !== 'Identifier' || property.type !== 'Identifier') return null
  if (WRITE_OBJECTS.has(object.name)) return `${object.name}.${property.name}`
  if (object.name === 'api' && !READ_NAME.test(property.name) && !READS_NAMED_OTHERWISE.has(property.name)) return `api.${property.name}`
  return null
}

function isEmptyFunction(node) {
  return (node?.type === 'ArrowFunctionExpression' || node?.type === 'FunctionExpression')
    && node.body.type === 'BlockStatement'
    && node.body.body.length === 0
}

// The call a `.then(…).catch(…)` chain starts from.
function chainRoot(node) {
  let current = node
  while (
    current?.type === 'CallExpression'
    && current.callee.type === 'MemberExpression'
    && current.callee.property.type === 'Identifier'
    && CHAIN_METHODS.has(current.callee.property.name)
  ) {
    current = current.callee.object
  }
  return current
}

// A write made directly in the `try` block, not in a function defined there, which would run on its own.
function findWriteIn(node) {
  if (!node || typeof node.type !== 'string') return null
  if (node.type.includes('Function')) return null
  const name = writeCallName(node)
  if (name) return name
  for (const [key, value] of Object.entries(node)) {
    if (key === 'parent') continue
    for (const child of Array.isArray(value) ? value : [value]) {
      if (child && typeof child === 'object') {
        const found = findWriteIn(child)
        if (found) return found
      }
    }
  }
  return null
}

export default {
  meta: {
    type: 'problem',
    docs: { description: 'Disallow an empty failure handler on a write' },
    messages: {
      silent: 'The failure of {{name}} is swallowed. Report it, or suppress this with the reason ignoring it is right.',
    },
    schema: [],
  },
  create(context) {
    return {
      CallExpression(node) {
        if (node.callee.type !== 'MemberExpression' || node.callee.property.name !== 'catch') return
        if (!isEmptyFunction(node.arguments[0])) return
        const name = writeCallName(chainRoot(node.callee.object))
        if (name) context.report({ node, messageId: 'silent', data: { name } })
      },
      CatchClause(node) {
        if (node.body.body.length > 0) return
        const name = findWriteIn(node.parent.block)
        if (name) context.report({ node, messageId: 'silent', data: { name } })
      },
    }
  },
}
