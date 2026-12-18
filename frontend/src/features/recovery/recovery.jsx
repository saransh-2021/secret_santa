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
  const combinedUpdate = path === routes.checkInEmail
  const [combinedPurpose, setCombinedPurpose] = useState(
    page?.purposes?.includes('receipt') ? 'receipt' : (page?.purposes?.[0] ?? 'dispatch'),
  )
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
  if (combinedUpdate && !renew)
    return (
      <form
        aria-busy={busy || undefined}
        autoComplete="off"
        onSubmit={(event) => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          const submitter = event.nativeEvent.submitter
          form.set('check_in_token', token)
          form.set('check_in_purpose', combinedPurpose)
          form.set('answer', submitter?.value ?? 'no')
          form.set('confirm', '1')
          void run(async () => setResult(await api.submit(path, form)))
        }}
      >
        <div className="space-y-1.5">
          <Truck className="mx-auto size-7 text-wine" aria-hidden="true" />
          <h2>Gift status update</h2>
        </div>
        {page?.message && <p className="text-sm text-(--muted)">{page.message}</p>}
        <label>
          Gift update
          <select
            value={combinedPurpose}
            onChange={(event) => setCombinedPurpose(event.target.value)}
          >
            {page?.purposes?.map((purpose) => (
              <option key={purpose} value={purpose}>
                {purpose === 'receipt' ? 'Gift receipt' : 'Gift dispatch'}
              </option>
            ))}
          </select>
        </label>
        <div className="grid grid-cols-2 gap-2.5">
          <button
            className="dispatch-yes min-h-10 text-sm"
            type="submit"
            value="yes"
            disabled={busy}
          >
            {combinedPurpose === 'receipt' ? 'Received!' : 'Dispatched!'}
          </button>
          <button className="dispatch-no min-h-10 text-sm" type="submit" value="no" disabled={busy}>
            Not yet
          </button>
        </div>
        {error && <p role="alert">{error.message}</p>}
      </form>
    )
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
          ? 'Enter your registered email to receive one combined gift status link.'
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
          {unifiedResend && (
            <label>
              Gift update
              <select name="check_in_scope" defaultValue="open">
                <option value="open">All open gift updates</option>
                <option value="dispatch">Gift dispatch</option>
                <option value="receipt">Gift receipt</option>
              </select>
            </label>
          )}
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
