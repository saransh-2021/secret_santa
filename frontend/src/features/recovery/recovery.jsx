import { useState } from 'react'
import { KeyRound, Mail, Truck } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { routes } from '../../app/router'
export function Recovery({ path, token, page, renewable }) {
  const api = useApi()
  const { run, busy, error } = useTask()
  const [result, setResult] = useState()
  const redeem = path === routes.recover
  const dispatch = path === routes.dispatch
  const renew = error?.renewable ?? renewable
  if ((redeem || dispatch) && !token)
    return (
      <div className="space-y-3">
        <h2>{dispatch ? 'Gift dispatch check-in' : 'PIN recovery'}</h2>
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
    : dispatch
      ? renew
        ? 'Renew link'
        : page?.choice
          ? 'Confirm dispatch'
          : 'Confirm not yet'
      : path === routes.resend
        ? 'Resend dispatch email'
        : 'Send PIN recovery link'
  const hint = redeem
    ? 'Only reveal your PIN on a private screen. This link works once.'
    : !dispatch
      ? path === routes.resend
        ? 'Enter your registered email to receive fresh dispatch check-in links.'
        : 'Enter your registered email to receive a one-time PIN recovery link.'
      : ''
  const Icon = dispatch || path === routes.resend ? Truck : redeem ? KeyRound : Mail
  return (
    <form
      aria-busy={busy || undefined}
      autoComplete="off"
      onSubmit={(event) => {
        event.preventDefault()
        const form = new FormData(event.currentTarget)
        if (redeem) form.set('token', token)
        if (dispatch) {
          form.set('dispatch_token', token)
          form.set(renew ? 'resend' : 'confirm', '1')
        }
        void run(async () => setResult(await api.submit(path, form)))
      }}
    >
      <div className="space-y-1.5">
        <Icon className="mx-auto size-7 text-wine" aria-hidden="true" />
        <h2>{action}</h2>
        {dispatch && !renew && typeof page?.choice === 'boolean' && (
          <span
            className={
              page.choice ? 'status-pill status-pill-good' : 'status-pill status-pill-warm'
            }
          >
            {page.choice ? 'Marking as dispatched' : 'Marking as not dispatched yet'}
          </span>
        )}
      </div>
      {(page?.message || hint) && (
        <p className="text-sm text-(--muted)">{page?.message || hint}</p>
      )}
      {!redeem && !dispatch && (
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
      )}
      {error && <p role="alert">{error.message}</p>}
      <button
        className={dispatch && !renew && page?.choice ? 'reveal-forest-btn' : ''}
        disabled={busy}
      >
        {busy ? 'Submitting...' : action}
      </button>
    </form>
  )
}
