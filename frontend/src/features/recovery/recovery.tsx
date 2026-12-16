import { useState } from 'react'
import { useApi, useTask } from '../../app/providers'
import { routes } from '../../app/router'
import type { LinkResult } from '../../shared/types/public'

export function Recovery({
  path,
  token,
  page,
  renewable,
}: {
  path: string
  token: string
  page?: LinkResult
  renewable?: boolean
}) {
  const api = useApi()
  const { run, busy, error } = useTask()
  const [result, setResult] = useState<LinkResult>()
  const redeem = path === routes.recover
  const dispatch = path === routes.dispatch
  const renew = error?.renewable ?? renewable
  if ((redeem || dispatch) && !token)
    return <p role="alert">Open your original email link to continue.</p>
  if (result)
    return (
      <section role="status">
        {result.pin ? (
          <>
            <h2>Your private PIN</h2>
            <output>{result.pin}</output>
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
  return (
    <form
      autoComplete="off"
      onSubmit={(event) => {
        event.preventDefault()
        const form = new FormData(event.currentTarget)
        if (redeem) form.set('token', token)
        if (dispatch) {
          form.set('dispatch_token', token)
          form.set(renew ? 'resend' : 'confirm', '1')
        }
        void run(async () => setResult(await api.submit<LinkResult>(path, form)))
      }}
    >
      <h2>{action}</h2>
      {page?.message && <p>{page.message}</p>}
      {!redeem && !dispatch && (
        <label>
          Registered email
          <input name="email" type="email" maxLength={254} required />
        </label>
      )}
      {error && <p role="alert">{error.message}</p>}
      <button disabled={busy}>{busy ? 'Submitting...' : action}</button>
    </form>
  )
}
