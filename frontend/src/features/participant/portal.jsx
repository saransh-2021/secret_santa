import { useState } from 'react'
import { ArrowRight, LockKeyhole } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { routes } from '../../app/router'
import { CheckIn } from '../dispatch/check-in'
import { Gift } from './gift'
export function Participant({ page, navigate }) {
  const api = useApi()
  const { run, busy, error } = useTask()
  const [result, setResult] = useState()
  if (result) {
    const { match } = result
    return (
      <>
        <CheckIn {...result} />
        <Gift recipient={match.recipient} />
        <small>
          Draw {match.draw_id} · Commitment {match.commitment_prefix} · Unwrapped{' '}
          {match.reveal_count}x
        </small>
        <button className="link" onClick={() => setResult(undefined)}>
          Hide match
        </button>
      </>
    )
  }
  if (!page.draw_ready)
    return (
      <>
        <h2>{page.registration_open ? 'Registration is open' : 'Draw pending'}</h2>
        <p>{page.registered_count} registered</p>
        {page.registration_open && (
          <button onClick={() => navigate(routes.register)}>
            Join the exchange <ArrowRight />
          </button>
        )}
      </>
    )
  return (
    <>
      <form
        aria-busy={busy || undefined}
        autoComplete="off"
        onSubmit={(event) => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          const credentials = new URLSearchParams({
            giver_id: String(form.get('giver_id')),
            pin: String(form.get('pin')),
          })
          void run(async () =>
            setResult({ match: await api.submit('/reveal', credentials), credentials }),
          )
        }}
      >
        <h2>Your secret match</h2>
        <label>
          Your name
          <select required name="giver_id" defaultValue="">
            <option disabled value="">
              Select your name
            </option>
            {page.participants.map((person) => (
              <option key={person.giver_id} value={person.giver_id}>
                {person.name}
              </option>
            ))}
          </select>
        </label>
        <label>
          Private PIN
          <input type="password" name="pin" autoComplete="off" required maxLength={32} />
        </label>
        {error && <p role="alert">{error.message}</p>}
        <button disabled={busy}>
          <LockKeyhole />
          {busy ? 'Checking...' : 'Reveal my match'}
        </button>
      </form>
      <nav>
        <button
          className="link"
          onPointerEnter={() => api.prime?.(routes.forgot)}
          onFocus={() => api.prime?.(routes.forgot)}
          onClick={() => navigate(routes.forgot)}
        >
          Forgot PIN?
        </button>
        <button
          className="link"
          onPointerEnter={() => api.prime?.(routes.resend)}
          onFocus={() => api.prime?.(routes.resend)}
          onClick={() => navigate(routes.resend)}
        >
          Resend dispatch email
        </button>
      </nav>
    </>
  )
}
