import { useState } from 'react'
import { KeyRound, Mail, Truck } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { checkInByPath, checkInByResendPath, routes } from '../../app/router'
import { StatusPill } from '../../shared/ui/status-pill'
export function Recovery({ path, token, page, renewable }) {
  const api = useApi()
  const { run, busy, error } = useTask()
  const [result, setResult] = useState()
  const redeem = path === routes.recover
  const checkIn = checkInByPath(path)
  const resendCheckIn = checkInByResendPath(path)
  const unifiedResend = path === routes.resendCheckIn
  const renew = error?.renewable ?? renewable
  if ((redeem || checkIn) && !token)
    return (
      <div className="space-y-3">
        <h2>{checkIn?.heading ?? 'PIN recovery'}</h2>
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
  const action = redeem
    ? 'Recover PIN'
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
    : !checkIn
      ? unifiedResend
        ? 'Enter your registered email to receive fresh links for your latest check-in.'
        : (resendCheckIn?.resendHint ??
          'Enter your registered email to receive a one-time PIN recovery link.')
      : ''
  const Icon = checkIn || resendCheckIn || unifiedResend ? Truck : redeem ? KeyRound : Mail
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
      {!redeem && !checkIn && (
        <label>
          Registered email
          <input name="email" type="email" placeholder="you@example.com" maxLength={254} required />
        </label>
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
