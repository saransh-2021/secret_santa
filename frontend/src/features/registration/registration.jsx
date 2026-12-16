import { useState } from 'react'
import { useApi, useTask } from '../../app/providers'
import { routes } from '../../app/router'
export function Registration({ page, onRegistered }) {
  const api = useApi()
  const { busy, error, run } = useTask()
  const [result, setResult] = useState()
  if (result) return <p role="status">{result.message}</p>
  if (!page.registration_open)
    return <p>Registration is closed. {page.registered_count} registered.</p>
  return (
    <form
      aria-busy={busy || undefined}
      autoComplete="off"
      onSubmit={(event) => {
        event.preventDefault()
        const form = new FormData(event.currentTarget)
        void run(async () => {
          const response = await api.submit(routes.register, form)
          onRegistered?.()
          setResult(response)
        })
      }}
    >
      <h2>Join the exchange</h2>
      <label>
        Full name
        <input required name="name" />
      </label>
      <label>
        Email
        <input required type="email" name="email" />
      </label>
      <label>
        Delivery address
        <textarea required name="address" />
      </label>
      <label>
        Phone (optional)
        <input type="tel" name="phone" />
      </label>
      <label>
        Interests (optional)
        <input name="interests" />
      </label>
      <label>
        Please avoid (optional)
        <input name="please_avoid" />
      </label>
      {error && <p role="alert">{error.message}</p>}
      <button disabled={busy}>{busy ? 'Registering...' : 'Register'}</button>
    </form>
  )
}
