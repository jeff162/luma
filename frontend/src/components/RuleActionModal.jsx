// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

/*
 * The create / edit-matching-rule editor launched from a transaction's right-click menu. It is
 * shared so every transaction surface (the Transactions ledger and every report list built on
 * TransactionListTable) opens the same rule editor rather than re-implementing the conflict /
 * merge handling. Floating, so it can be moved off the transactions it is written for. `state` is { mode: 'create', txnId, categoryId, keywordSource, transactionData }
 * or { mode: 'edit', ruleId, txnId }; `onSaved` lets the host reconcile after a save/apply, or after a delete
 * ({ mode: 'delete', reconciled }, where `reconciled` means the rule's transactions were re-evaluated).
 */

import { useState, useEffect } from 'react'
import { createPortal } from 'react-dom'
import { useBusyIndicator, PAINT_GATE_DELAY_MS } from '../lib/useBusyIndicator.js'
import { api } from '../lib/api.js'
import { loadCategories, useCategories } from '../lib/useCategories.js'
import { RULE_NOT_APPLIED_TITLE, txnMutations } from '../lib/txnMutations.js'
import RuleForm, { ruleFormInitialValues } from './RuleForm.jsx'
import { AppNoticeDialog, Button } from './ui.jsx'
import FloatingDialog from './FloatingDialog.jsx'
import RuleDeleteButton from './RuleDeleteButton.jsx'

export default function RuleActionModal({ state, onClose, onSaved }) {
  const { categories } = useCategories()
  const [owners, setOwners] = useState([])
  const [accounts, setAccounts] = useState([])
  const [rule, setRule] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  // A save that collided with another rule on the same matcher, awaiting confirm to merge.
  const [pendingMerge, setPendingMerge] = useState(null)
  // Set when the rule was saved but applying it failed: { reason, info }, `info` being what `onSaved` is owed.
  const [applyFailure, setApplyFailure] = useState(null)

  useEffect(() => {
    if (!state) return
    let cancelled = false
    async function loadModalData() {
      try {
        const [, own, acc, rules] = await Promise.all([
          loadCategories(),
          api.getOwners(),
          api.getAccounts(),
          state.mode === 'edit' ? api.getRules() : Promise.resolve([]),
        ])
        if (cancelled) return
        setOwners(own)
        setAccounts(acc)
        setRule(state.mode === 'edit' ? rules.find(item => item.id === state.ruleId) || null : null)
      } finally {
        if (!cancelled) setLoading(false)
      }
    }
    loadModalData()
    return () => { cancelled = true }
  }, [state])

  // Whether the load has run long enough that opening on a loading state beats showing nothing. See
  // the paint gate below, and `useBusyIndicator`.
  const loadSlow = useBusyIndicator(loading, { delayMs: PAINT_GATE_DELAY_MS })

  if (!state) return null

  const conflictMessage = 'Another rule already matches this merchant and scope but assigns a different category. Edit that rule instead, or narrow this one’s scope.'

  // Every save ends here. Applying is a second request, made once the rule is saved, so its failure is
  // reported on its own: a form left open would invite a retry of a save that already happened. The host
  // unmounts this component from `onSaved`, so it is told once the notice is closed.
  async function finishSave({ applyToExisting, mode, ruleId }) {
    const info = { applyToExisting: !!(applyToExisting && ruleId), mode, ruleId }
    if (info.applyToExisting) {
      try {
        await txnMutations.applyRule(ruleId)
      } catch (err) {
        setApplyFailure({ reason: err?.message || 'Something went wrong.', info: { ...info, applyToExisting: false } })
        return
      }
    }
    onSaved?.(info)
    onClose()
  }

  async function handleSave(data) {
    const { applyToExisting, ...ruleData } = data
    setError('')
    if (state.mode === 'edit') {
      // An edit can make this rule collide with another. Default update only classifies; merging
      // folds this rule into the other and removes this one, so we ask first.
      const updated = await txnMutations.updateRule(state.ruleId, ruleData)
      if (updated?.status === 'conflict') {
        setError(conflictMessage)
        return
      }
      if (updated?.status === 'mergeable' || updated?.status === 'duplicate') {
        setPendingMerge({ ruleData, applyToExisting, existingRuleId: updated.existing_rule_id, fromEdit: true, editedRuleId: state.ruleId })
        return
      }
      await finishSave({ applyToExisting, mode: 'edit', ruleId: state.ruleId })
      return
    }

    // Default create only classifies a same-matcher collision (it doesn't write): a conflict is
    // surfaced so the user edits that rule instead; a mergeable save asks before folding in; a
    // duplicate already exists, so we resolve to it.
    const created = await api.createRule(ruleData)
    if (created?.status === 'conflict') {
      setError(conflictMessage)
      return
    }
    if (created?.status === 'mergeable') {
      setPendingMerge({ ruleData, applyToExisting, existingRuleId: created.existing_rule_id })
      return
    }
    // A rule with this exact matcher already exists (nothing to add category-wise), but turning it
    // recurring is purely additive — apply it to that rule so "Mark as recurring" isn't a silent no-op.
    if (created?.status === 'duplicate' && ruleData.is_recurring) {
      await api.createRule(ruleData, { onExisting: 'merge' })
      await finishSave({ applyToExisting, mode: 'create', ruleId: created.existing_rule_id })
      return
    }
    await finishSave({ applyToExisting, mode: 'create', ruleId: created?.id })
  }

  async function confirmMerge() {
    const { ruleData, applyToExisting, existingRuleId, fromEdit, editedRuleId } = pendingMerge
    setError('')
    try {
      if (fromEdit) {
        await txnMutations.updateRule(editedRuleId, ruleData, { onExisting: 'merge' })
      } else {
        await api.createRule(ruleData, { onExisting: 'merge' })
      }
    } catch (err) {
      // The question stays open beside the reason, so the merge can be tried again or cancelled.
      setError(err?.message || 'The rules could not be merged.')
      return
    }
    setPendingMerge(null)
    await finishSave({ applyToExisting, mode: fromEdit ? 'edit' : 'create', ruleId: existingRuleId })
  }

  async function handleDelete(reconcile) {
    setError('')
    try {
      await txnMutations.deleteRule(state.ruleId, { reconcile })
    } catch (err) {
      setError(err.message || 'Failed to delete rule')
      return
    }
    onSaved?.({ mode: 'delete', ruleId: state.ruleId, reconciled: reconcile })
    onClose()
  }

  // Portalled for the same reason as the delete confirm in `RuleDeleteButton`.
  if (applyFailure) {
    return createPortal(
      <AppNoticeDialog
        title={RULE_NOT_APPLIED_TITLE}
        description={applyFailure.reason}
        onClose={() => { onSaved?.(applyFailure.info); onClose() }}
      />,
      document.body,
    )
  }

  const initialValues = state.mode === 'edit'
    ? (rule ? ruleFormInitialValues(rule) : null)
    : {
      keyword: (state.keywordSource || '').toLowerCase().trim(),
      cleanName: '',
      catId: state.categoryId || '',
      tagIds: [],
      // Opened via "Mark as recurring…": pre-check the recurring box so the action is one step.
      is_recurring: !!state.recurringDefault,
      cadence: 'monthly',
    }

  // Opens fully formed rather than on a "Loading…" block that is then replaced by content of a
  // different height — the panel would jump under the cursor before it could be read. Same trade the
  // split editor and the row menu make: the wait is bounded at the app's usual ~150ms, past which the
  // panel opens on its loading state, because a control that appears to do nothing is the worse
  // failure. Placed here rather than beside the other early return because it reads `initialValues`.
  if ((loading || !initialValues) && !loadSlow) return null

  const title = state.mode === 'edit'
    ? (rule?.is_recurring ? 'Edit recurring rule' : 'Edit matching rule')
    : (state.recurringDefault ? 'Mark as recurring' : 'Create rule')

  return (
    <FloatingDialog
      panelKey="ui.ruleAction.panel"
      title={title}
      header={state.mode === 'edit' && rule ? (
        <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
          <div style={{ fontSize: 16, fontWeight: 600 }}>{title}</div>
          <RuleDeleteButton onDelete={handleDelete} />
        </div>
      ) : null}
      onClose={onClose}
      width={640}
      bodyPadding={0}
      bodyStyle={{ gap: 0 }}
      error={error}
      // Pinned above the actions, like the error: both answer the Save just pressed, and at the top of the
      // form they were scrolled out of view of it.
      outcome={pendingMerge ? (
        <div style={{ display: 'grid', gap: 8 }}>
          <span>{pendingMerge.fromEdit
            ? 'This edit makes the rule match another rule. Fold your changes into it? This rule will then be removed.'
            : 'A rule already matches this merchant and scope. Add your changes to it instead of creating a second rule?'}</span>
          <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
            <Button variant="secondary" onClick={() => setPendingMerge(null)}>Cancel</Button>
            <Button onClick={confirmMerge}>Add to existing rule</Button>
          </div>
        </div>
      ) : null}
    >
          {loading || !initialValues ? (
            <div style={{ padding: 40, textAlign: 'center', color: 'var(--muted)' }}>
              {state.mode === 'edit' ? 'Loading rule…' : 'Loading…'}
            </div>
          ) : (
            <>
              <RuleForm
                initialValues={initialValues}
                categories={categories}
                owners={owners}
                accounts={accounts}
                onSave={handleSave}
                onCancel={onClose}
                saveLabel={state.mode === 'edit' ? 'Save changes' : 'Save rule'}
                transactionData={state.mode === 'create' ? state.transactionData : null}
              />
            </>
          )}
    </FloatingDialog>
  )
}
