import { useState } from 'react'
import { ArrowRight, LockKeyhole } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { actions, checkIns, routes, visibleCheckInPurposes } from '../../app/router'
import { prefetchOn } from '../../shared/ui/prefetch'
import { SecretInput } from '../../shared/ui/secret-input'
import { CheckIn } from '../dispatch/check-in'
import { Gift } from './gift'

export function buildRevealCredentials(giverId, pin) {
  return new URLSearchParams({ giver_id: String(giverId), pin: String(pin) })
}

export function applyCheckInResult(current, purpose, confirmed) {
  if (!current) return current
  const statusField = checkIns[purpose].statusField
  return { ...current, match: { ...current.match, [statusField]: confirmed } }
}

export function Participant({ page, navigate }) {
  const api = useApi()
  const { run, busy, error } = useTask()
  const [result, setResult] = useState()
  if (result) {
    const { match } = result
    const purposes = visibleCheckInPurposes(match)
    function updateStatus(purpose, confirmed) {
      setResult((current) => applyCheckInResult(current, purpose, confirmed))
    }
    return (
      <>
        <div className="check-in-stack">
          {purposes.map((purpose) => (
            <CheckIn
              key={purpose}
              match={match}
              credentials={result.credentials}
              purpose={purpose}
              onUpdated={updateStatus}
            />
          ))}
        </div>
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
          const credentials = buildRevealCredentials(form.get('giver_id'), form.get('pin'))
          void run(async () =>
            setResult({ match: await api.submit(actions.reveal, credentials), credentials }),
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
          <SecretInput name="pin" autoComplete="off" required maxLength={32} />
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
          {...prefetchOn(() => api.prime?.(routes.forgot))}
          onClick={() => navigate(routes.forgot)}
        >
          Forgot PIN?
        </button>
        <button
          className="link"
          {...prefetchOn(() => api.prime?.(routes.resendCheckIn))}
          onClick={() => navigate(routes.resendCheckIn)}
        >
          Resend check-in email
        </button>
      </nav>
    </>
  )
}
