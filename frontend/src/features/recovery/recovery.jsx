import { useState } from 'react'
import { KeyRound, Mail, Truck } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { checkInByPath, checkInByResendPath, routes } from '../../app/router'
import { StatusPill } from '../../shared/ui/status-pill'
import { CheckIn } from '../dispatch/check-in'
export function Recovery({ path, token, page, renewable }) {
  const api = useApi()
  const { run, busy, error } = useTask()
  const [result, setResult] = useState()
  const redeem = path === routes.recover
  const checkIn = checkInByPath(path)
  const resendCheckIn = checkInByResendPath(path)
  const unifiedResend = path === routes.resendCheckIn
  const combinedUpdate = path === routes.checkInEmail
  const [combinedAnswers, setCombinedAnswers] = useState({})
  const renew = error?.renewable ?? renewable
  if ((redeem || checkIn || combinedUpdate) && !token)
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
    const purposes = ['receipt', 'dispatch'].filter((purpose) => page?.purposes?.includes(purpose))
    const credentials = new URLSearchParams({ check_in_token: token })
    const match = {
      receipt_visible: purposes.includes('receipt'),
      receipt_request: {},
      received: combinedAnswers.receipt,
      dispatch_visible: purposes.includes('dispatch'),
      dispatch_request: {},
      dispatched: combinedAnswers.dispatch,
    }
    const caughtUp = purposes.every((purpose) => combinedAnswers[purpose] === true)
    return (
      <div className="combined-check-ins">
        <div className="space-y-1.5">
          <Truck className="mx-auto size-7 text-wine" aria-hidden="true" />
          <h2>Gift status update</h2>
        </div>
        {page?.message && <p className="text-sm text-(--muted)">{page.message}</p>}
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
      onSubmit={(event) => {
        event.preventDefault()
        const form = new FormData(event.currentTarget)
        if (redeem) form.set('token', token)
        if (checkIn) {
          form.set(checkIn.tokenField, token)
          form.set(renew ? 'resend' : 'confirm', '1')
        }
        if (combinedUpdate) {
          form.set('check_in_token', token)
          form.set('resend', '1')
        }
        void run(async () => setResult(await api.submit(path, form)))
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
