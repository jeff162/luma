// SPDX-FileCopyrightText: 2026 Jeffrey Orlin
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState, useEffect, useRef } from 'react'
import { createPortal } from 'react-dom'
import { useBusyIndicator, PAINT_GATE_DELAY_MS } from '../lib/useBusyIndicator.js'
import { api } from '../lib/api.js'
import { loadCategories, useCategories } from '../lib/useCategories.js'
import { RULE_NOT_APPLIED_TITLE, txnMutations } from '../lib/txnMutations.js'
import { AppNoticeDialog, Badge, Button, BusyLabel } from './ui.jsx'
import RuleForm, { ruleFormInitialValues } from './RuleForm.jsx'
import FloatingDialog from './FloatingDialog.jsx'

const TIMEOUT_MS = 8000

/*
 * This prompt is intentionally low-commitment: it rides on the moment right after a manual recategorization,
 * lets the user ignore it without losing flow, and only expands into full rule editing if they opt in.
 */

function RuleModal({ prompt, onSave, onCancel }) {
  const { categories } = useCategories()
  const [owners,     setOwners]     = useState([])
  const [accounts,   setAccounts]   = useState([])
  const [existingRule, setExistingRule] = useState(null)
  const [loading,    setLoading]    = useState(true)
  const [error,      setError]      = useState('')
  // A save that collided with another rule on the same matcher and is awaiting the user's confirm to
  // merge. Shape: { ruleData, applyToExisting, existingRuleId }.
  const [pendingMerge, setPendingMerge] = useState(null)
  // The form's own actions are hidden so Save and Cancel sit in a footer that stays in view.
  const formRef = useRef(null)
  const [draftState, setDraftState] = useState({ data: null, canSave: false })
  const [saving, setSaving] = useState(false)
  // Whether the load has run long enough that opening on a loading state beats showing nothing.
  const loadSlow = useBusyIndicator(loading, { delayMs: PAINT_GATE_DELAY_MS })

  useEffect(() => {
    let cancelled = false

    Promise.all([
      loadCategories(),
      api.getOwners(),
      api.getAccounts(),
      prompt.transactionId ? api.getMatchingRuleForTransaction(prompt.transactionId) : Promise.resolve({ rule_id: null }),
    ]).then(async ([, own, acc, match]) => {
      if (cancelled) return
      setOwners(own)
      setAccounts(acc)

      if (match?.rule_id) {
        // Reopen the existing rule when one already matched this transaction so we do not encourage duplicate rules for the same pattern.
        const rules = await api.getRules()
        if (cancelled) return
        setExistingRule(rules.find(rule => rule.id === match.rule_id) || null)
      }

      if (!cancelled) setLoading(false)
    }).catch(() => {
      if (!cancelled) setLoading(false)
    })

    return () => { cancelled = true }
  }, [prompt.transactionId])

  // Every save ends here. Applying is a second request, made once the rule is saved, so its failure goes
  // to the host as `applyError` rather than keeping the form open for a retry of a save that already happened.
  async function finishSave({ applyToExisting, ruleData, ruleId, updatedExisting }) {
    let applied = null
    let applyError = ''
    if (applyToExisting && ruleId) {
      try {
        applied = await txnMutations.applyRule(ruleId)
      } catch (err) {
        applyError = err?.message || 'Something went wrong.'
      }
    }
    onSave({ applyToExisting: !!applied, applyError, ruleData, ruleId, updatedExisting, transactionIds: applied?.transaction_ids })
  }

  async function handleSave(data) {
    const { applyToExisting, ...ruleData } = data
    setError('')
    if (existingRule) {
      // Editing the matched rule can make it collide with a different rule; reconcile the same way
      // (merge folds this rule into the other and removes it).
      const updated = await txnMutations.updateRule(existingRule.id, ruleData)
      if (updated?.status === 'conflict') {
        setError('Your changes make this match another rule that assigns a different category. Edit that rule instead, or narrow the scope.')
        return
      }
      if (updated?.status === 'mergeable' || updated?.status === 'duplicate') {
        setPendingMerge({ ruleData, applyToExisting, existingRuleId: updated.existing_rule_id, fromEdit: true, editedRuleId: existingRule.id })
        return
      }
      await finishSave({ applyToExisting, ruleData, ruleId: existingRule.id, updatedExisting: true })
      return
    }

    // No rule matched this transaction, but the proposed matcher may still collide with another rule.
    // Default create only classifies (it doesn't write): a conflict (different category on the same
    // matcher) is surfaced so the user edits that rule instead; a mergeable save asks before folding
    // in; a pure duplicate already exists, so we just resolve to it.
    setError('')
    const created = await api.createRule(ruleData)
    if (created?.status === 'conflict') {
      setError('Another rule already matches this merchant and scope but assigns a different category. Edit that rule instead, or narrow this one’s scope.')
      return
    }
    if (created?.status === 'mergeable') {
      setPendingMerge({ ruleData, applyToExisting, existingRuleId: created.existing_rule_id })
      return
    }
    // 'created' (new rule) or 'duplicate' (already exists — resolve to it).
    const isDuplicate = created?.status === 'duplicate'
    // The comparison leaves out recurring, so a rule that adds it comes back as a duplicate; a merge adds it.
    if (isDuplicate && ruleData.is_recurring) await api.createRule(ruleData, { onExisting: 'merge' })
    await finishSave({ applyToExisting, ruleData, ruleId: created?.id, updatedExisting: isDuplicate })
  }

  async function submit() {
    const current = formRef.current?.getDraftState?.() || draftState
    if (!current.canSave || saving) return
    setSaving(true)
    try {
      await handleSave(current.data)
    } catch (err) {
      setError(err.message || 'Failed to save rule')
    } finally {
      // On a collision the dialog stays open, where a leaked flag would wedge Save.
      setSaving(false)
    }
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
    await finishSave({ applyToExisting, ruleData, ruleId: existingRuleId, updatedExisting: true })
  }

  // Opens fully formed rather than on a "Loading…" block that is then replaced by content of a
  // different height — the panel would jump under the cursor before it could be read. Same trade the
  // split editor and the row menu make: `useBusyIndicator` bounds the wait at the app's usual ~150ms,
  // past which the panel opens on its loading state, because a control that appears to do nothing is
  // the worse failure.
  if (loading && !loadSlow) return null

  // Floating, as the Rules page's editor is, so it can be moved off the transactions it is being written
  // for while the page behind stays live to check them.
  return (
    <FloatingDialog
      panelKey="ui.ruleSuggestion.panel"
      title="⚙️ Create categorization rule"
      onClose={onCancel}
      width={560}
      bodyPadding={0}
      bodyStyle={{ gap: 0 }}
      error={error}
      // Pinned above the actions, like the error: both answer the Save just pressed, and at the top of the
      // form they were scrolled out of view of it.
      outcome={pendingMerge ? (
        <div style={{ display: 'grid', gap: 8 }}>
          <span>{pendingMerge.fromEdit
            ? 'Your changes make this match another rule. Fold them into it? This rule will then be removed.'
            : 'A rule already matches this merchant and scope. Add your changes to it instead of creating a second rule?'}</span>
          <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
            <Button variant="secondary" onClick={() => setPendingMerge(null)}>Cancel</Button>
            <Button onClick={confirmMerge}>Add to existing rule</Button>
          </div>
        </div>
      ) : null}
      actions={loading ? null : (
        <>
          <Button variant="secondary" onClick={onCancel} disabled={saving}>Cancel</Button>
          <Button onClick={submit} disabled={saving || !draftState.canSave}>
            <BusyLabel busy={saving} busyLabel="Saving…">{existingRule ? 'Save changes' : 'Save rule'}</BusyLabel>
          </Button>
        </>
      )}
    >
      {loading ? (
        <div style={{ padding: 40, textAlign: 'center', color: 'var(--muted)' }}>Loading…</div>
      ) : (
        <>
          <RuleForm
            ref={formRef}
            initialValues={existingRule ? {
              ...ruleFormInitialValues(existingRule),
              catId: prompt.categoryId || existingRule.category_id || '',
            } : {
              keyword: (prompt.keywordSource || prompt.merchantName || '').toLowerCase().trim(),
              amount_min: null,
              amount_max: null,
              owner_id: '',
              account_id: '',
              cleanName: '',
              catId: prompt.categoryId || '',
              tagIds: [],
            }}
            categories={categories}
            owners={owners}
            accounts={accounts}
            onSave={handleSave}
            onCancel={onCancel}
            hideFooterActions
            onDraftChange={setDraftState}
            transactionData={prompt.transactionData}
          />
        </>
      )}
    </FloatingDialog>
  )
}

export default function RuleSuggestionToast({ prompt, onDismiss, onSaved }) {
  const [showModal, setShowModal] = useState(false)
  const [progress,  setProgress]  = useState(100)
  const [saved,     setSaved]     = useState(false)
  const [appliedExisting, setAppliedExisting] = useState(false)
  const [updatedExistingRule, setUpdatedExistingRule] = useState(false)
  const [applyError, setApplyError] = useState('')
  const timerRef    = useRef(null)
  const intervalRef = useRef(null)
  const startRef    = useRef(Date.now())

  useEffect(() => {
    startRef.current = Date.now()
    intervalRef.current = setInterval(() => {
      const pct = Math.max(0, 100 - ((Date.now() - startRef.current) / TIMEOUT_MS) * 100)
      setProgress(pct)
    }, 50)
    timerRef.current = setTimeout(onDismiss, TIMEOUT_MS)

    return () => { clearTimeout(timerRef.current); clearInterval(intervalRef.current) }
  // Mount-only: the countdown starts when the toast appears and must not restart when the parent
  // re-renders. That captures the first `onDismiss`, which is safe because every caller passes a
  // closer over nothing but a state setter — a callback that read changing state would need this
  // effect to hold it in a ref instead.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    if (showModal) {
      clearTimeout(timerRef.current)
      clearInterval(intervalRef.current)
    }
  }, [showModal])

  function handleSaved(result) {
    setSaved(true)
    setAppliedExisting(!!result?.applyToExisting)
    setUpdatedExistingRule(!!result?.updatedExisting)
    setShowModal(false)
    onSaved?.(result)
    // A failed apply is told in a notice, which the user closes, in place of the toast's timed message.
    if (result?.applyError) {
      setApplyError(result.applyError)
      return
    }
    setTimeout(onDismiss, 1800)
  }

  // Closing the editor answers the suggestion: the toast would only offer the same editor again.
  function handleCancel() {
    setShowModal(false)
    onDismiss()
  }

  // Portalled: one of the hosts renders this inside a floating panel.
  if (applyError) {
    return createPortal(
      <AppNoticeDialog title={RULE_NOT_APPLIED_TITLE} description={applyError} onClose={onDismiss} />,
      document.body,
    )
  }

  const merchantDisplay = prompt.merchantName || 'this merchant'

  return (
    <>
      {/* Hidden while its editor is open, which is non-modal: a second Create rule or a Dismiss would
          act on a suggestion the editor is already answering. */}
      <div style={{
        display: showModal ? 'none' : undefined,
        position: 'fixed', bottom: 28, right: 28, zIndex: 800,
        background: 'var(--surface)', border: '1px solid var(--border)',
        borderRadius: 12, boxShadow: '0 8px 32px rgba(0,0,0,0.35)',
        width: 320, overflow: 'hidden',
        animation: 'slideInToast 0.2s ease-out',
      }}>
        <div style={{ height: 3, background: 'var(--surface2)' }}>
          <div style={{
            height: '100%', background: 'var(--accent)',
            width: `${progress}%`, transition: 'width 0.1s linear',
          }} />
        </div>

        <div style={{ padding: '14px 16px' }}>
          {saved ? (
            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              <span style={{ fontSize: 18 }}>✅</span>
              <div>
                <div style={{ fontSize: 13, fontWeight: 600 }}>Rule created!</div>
                <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
                  {updatedExistingRule
                    ? (appliedExisting
                        ? `The existing ${merchantDisplay} rule was updated and reapplied`
                        : `The existing ${merchantDisplay} rule was updated`)
                    : (appliedExisting
                        ? `Matching existing ${merchantDisplay} transactions were updated too`
                        : `Future ${merchantDisplay} transactions will be updated automatically`)}
                </div>
              </div>
            </div>
          ) : (
            <>
              <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, marginBottom: 12 }}>
                <span style={{ fontSize: 18, flexShrink: 0, marginTop: 1 }}>⚙️</span>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 3 }}>Create a rule?</div>
                  <div style={{ fontSize: 12, color: 'var(--muted)', lineHeight: 1.4 }}>
                    Auto-categorize future{' '}
                    <span style={{ fontWeight: 500, color: 'var(--text)' }}>{merchantDisplay}</span>{' '}
                    transactions as{' '}
                    <Badge
                      label={prompt.categoryName}
                      toneKey={prompt.categoryId || prompt.categoryName}
                    />
                  </div>
                </div>
              </div>
              <div style={{ display: 'flex', gap: 7 }}>
                <Button onClick={() => setShowModal(true)} style={{ flex: 1 }}>Create rule</Button>
                <Button variant="secondary" onClick={onDismiss}>Dismiss</Button>
              </div>
            </>
          )}
        </div>
      </div>

      {showModal && (
        <RuleModal prompt={prompt} onSave={handleSaved} onCancel={handleCancel} />
      )}

      <style>{`
        @keyframes slideInToast {
          from { transform: translateY(20px); opacity: 0; }
          to   { transform: translateY(0);    opacity: 1; }
        }
      `}</style>
    </>
  )
}
