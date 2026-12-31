import { useState } from 'react'
import { KeyRound, Mail, Truck } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { checkInByPath, checkInByResendPath, checkIns, routes } from '../../app/router'
import { StatusPill } from '../../shared/ui/status-pill'
import { CheckIn } from '../dispatch/check-in'

export function resolveRecoveryRouteMode(path, token, page, renewable, error) {
  const redeem = path === routes.recover
  const checkIn = checkInByPath(path)
  const resendCheckIn = checkInByResendPath(path)
  const unifiedResend = path === routes.resendCheckIn
  const combinedUpdate = path === routes.checkInEmail
  return {
    redeem,
    checkIn,
    resendCheckIn,
    unifiedResend,
    combinedUpdate,
    renew: error?.renewable ?? renewable,
    missingToken: (redeem || Boolean(checkIn) || combinedUpdate) && !token,
  }
}

export function buildRedeemRequestBody(token, form = new FormData()) {
  const body = new FormData()
  for (const [key, value] of form.entries()) body.append(key, value)
  body.set('token', token)
  return body
}

function buildCheckInRequestBody(checkIn, token, renew, form = new FormData()) {
  const body = new FormData()
  for (const [key, value] of form.entries()) body.append(key, value)
  body.set(checkIn.tokenField, token)
  body.set(renew ? 'resend' : 'confirm', '1')
  return body
}

export function buildDispatchRequestBody(token, renew, form) {
  return buildCheckInRequestBody(checkIns.dispatch, token, renew, form)
}

export function buildReceiptRequestBody(token, renew, form) {
  return buildCheckInRequestBody(checkIns.receipt, token, renew, form)
}

export function buildCombinedRenewalRequestBody(token, form = new FormData()) {
  const body = new FormData()
  for (const [key, value] of form.entries()) body.append(key, value)
  body.set('check_in_token', token)
  body.set('resend', '1')
  return body
}

export function buildEmailRequestBody(form) {
  const body = new FormData()
  for (const [key, value] of form.entries()) body.append(key, value)
  return body
}

export function getPendingCheckInPurposes(page) {
  return ['receipt', 'dispatch'].filter((purpose) => page?.purposes?.includes(purpose))
}

export function buildCombinedCheckInCredentials(token) {
  return new URLSearchParams({ check_in_token: token })
}

export function buildCombinedCheckInMatch(purposes, answers) {
  return {
    receipt_visible: purposes.includes('receipt'),
    receipt_request: {},
    received: answers.receipt,
    dispatch_visible: purposes.includes('dispatch'),
    dispatch_request: {},
    dispatched: answers.dispatch,
  }
}

export function Recovery({ path, token, page, renewable }) {
  const api = useApi()
  const { run, busy, error } = useTask()
  const [result, setResult] = useState()
  const [combinedAnswers, setCombinedAnswers] = useState({})
  const { redeem, checkIn, resendCheckIn, unifiedResend, combinedUpdate, renew, missingToken } =
    resolveRecoveryRouteMode(path, token, page, renewable, error)
  if (missingToken)
    return (
      <div className="space-y-3">
        <h2>{combinedUpdate ? 'Gift status update' : (checkIn?.heading ?? 'PIN recovery')}</h2>
        <p role="alert">Open your original email link to continue.</p>
      </div>
    )
  if (result)
    return (
      <section role="status" className={result.pin ? 'pin-vault-box' : ''}>
        {result.pin ? (
          <>
            <h2 className="text-xl text-wine">Your private PIN</h2>
            <output className="pin-vault-code">{result.pin}</output>
            <p className="text-xs text-(--muted)">
              Keep this PIN private. This one-time link has now been used.
            </p>
          </>
        ) : (
          result.message
        )}
      </section>
    )
  if (combinedUpdate && !renew) {
    const purposes = getPendingCheckInPurposes(page)
    const credentials = buildCombinedCheckInCredentials(token)
    const match = buildCombinedCheckInMatch(purposes, combinedAnswers)
    const caughtUp = purposes.length === 0
    return (
      <div className="combined-check-ins mx-auto w-full max-w-3xl">
        <div className="space-y-1.5">
          <Truck className="mx-auto size-7 text-wine" aria-hidden="true" />
          <h2>Gift status update</h2>
        </div>
        {page?.message && !caughtUp && <p className="text-sm text-(--muted)">{page.message}</p>}
        <div className="check-in-stack">
          {purposes.map((purpose) => (
            <CheckIn
              key={purpose}
              match={match}
              credentials={credentials}
              purpose={purpose}
              onUpdated={(updatedPurpose, confirmed) =>
                setCombinedAnswers((current) => ({
                  ...current,
                  [updatedPurpose]: confirmed,
                }))
              }
            />
          ))}
        </div>
        {caughtUp && (
          <p role="status" className="caught-up-message">
            You're all caught up. There are no pending requests from the organizer.
          </p>
        )}
      </div>
    )
  }
  const action = redeem
    ? 'Recover PIN'
    : combinedUpdate && renew
      ? 'Renew link'
      : checkIn
        ? renew
          ? checkIn.renewAction
          : page?.choice
            ? checkIn.confirmPositive
            : checkIn.confirmNegative
        : unifiedResend
          ? 'Resend check-in email'
          : resendCheckIn
            ? resendCheckIn.resendAction
            : 'Send PIN recovery link'
  const hint = redeem
    ? 'Only reveal your PIN on a private screen. This link works once.'
    : combinedUpdate
      ? 'Request a fresh link for the unresolved gift updates in this email.'
      : !checkIn
        ? unifiedResend
          ? 'Enter your registered email. We will send the check-in that needs your response.'
          : (resendCheckIn?.resendHint ??
            'Enter your registered email to receive a one-time PIN recovery link.')
        : ''
  const Icon =
    checkIn || resendCheckIn || unifiedResend || combinedUpdate ? Truck : redeem ? KeyRound : Mail
  return (
    <form
      aria-busy={busy || undefined}
      autoComplete="off"
      className="mx-auto w-full max-w-xl"
      onSubmit={(event) => {
        event.preventDefault()
        const form = new FormData(event.currentTarget)
        let body
        if (redeem) body = buildRedeemRequestBody(token, form)
        else if (checkIn?.key === 'dispatch') body = buildDispatchRequestBody(token, renew, form)
        else if (checkIn?.key === 'receipt') body = buildReceiptRequestBody(token, renew, form)
        else if (combinedUpdate) body = buildCombinedRenewalRequestBody(token, form)
        else body = buildEmailRequestBody(form)
        void run(async () => setResult(await api.submit(path, body)))
      }}
    >
      <div className="space-y-1.5">
        <Icon className="mx-auto size-7 text-wine" aria-hidden="true" />
        <h2>{action}</h2>
        {checkIn && !renew && typeof page?.choice === 'boolean' && (
          <StatusPill tone={page.choice ? 'good' : 'warm'}>
            {page.choice ? checkIn.markingPositive : checkIn.markingNegative}
          </StatusPill>
        )}
      </div>
      {(page?.message || hint) && <p className="text-sm text-(--muted)">{page?.message || hint}</p>}
      {!redeem && !checkIn && !combinedUpdate && (
        <>
          <label>
            Registered email
            <input
              name="email"
              type="email"
              placeholder="you@example.com"
              maxLength={254}
              required
            />
          </label>
        </>
      )}
      {error && <p role="alert">{error.message}</p>}
      <button
        className={checkIn && !renew && page?.choice ? 'reveal-forest-btn' : ''}
        disabled={busy}
      >
        {busy ? 'Submitting...' : action}
      </button>
    </form>
  )
}
