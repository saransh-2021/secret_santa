import { useState } from 'react'
import { ArrowRight, LockKeyhole } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { actions, checkIns, routes } from '../../app/router'
import { prefetchOn } from '../../shared/ui/prefetch'
import { SecretInput } from '../../shared/ui/secret-input'
import { CheckIn } from '../dispatch/check-in'
import { Gift } from './gift'
import { SantaThankYou } from './santa-thank-you'

export function shouldSkipUnwrap(match) {
  if (!match || !(match.reveal_count > 1)) return false
  return Boolean(
    match.dispatch_visible ||
    (match.dispatched !== null && match.dispatched !== undefined) ||
    match.receipt_visible ||
    (match.received !== null && match.received !== undefined) ||
    match.thank_you_available,
  )
}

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
    const hasThankYou = Boolean(match.thank_you_available)
    const showReceipt = Boolean(match.receipt_visible && match.receipt_request)
    const replaceDispatchWithThankYou = match.dispatched === true && hasThankYou && result.opened
    const showDispatch =
      Boolean(match.dispatch_visible && match.dispatch_request) && !replaceDispatchWithThankYou
    const showThankYou = hasThankYou && result.opened
    function updateStatus(purpose, confirmed) {
      setResult((current) => applyCheckInResult(current, purpose, confirmed))
    }
    return (
      <>
        <Gift
          key={match.draw_id}
          recipient={match.recipient}
          initiallyOpen={result.opened}
          onOpened={() =>
            setResult((current) => (current ? { ...current, opened: true } : current))
          }
        />
        {(showReceipt || showDispatch || showThankYou) && (
          <div className="check-in-stack">
            {showReceipt && (
              <CheckIn
                key="receipt"
                match={match}
                credentials={result.credentials}
                purpose="receipt"
                onUpdated={updateStatus}
              />
            )}
            {showDispatch && (
              <CheckIn
                key="dispatch"
                match={match}
                credentials={result.credentials}
                purpose="dispatch"
                onUpdated={updateStatus}
              />
            )}
            {showThankYou && (
              <SantaThankYou
                available={hasThankYou}
                opened={result.opened}
                credentials={result.credentials}
              />
            )}
          </div>
        )}
        <div className="participant-meta">
          <small>
            Draw {match.draw_id} · Commitment {match.commitment_prefix} · Unwrapped{' '}
            {match.reveal_count}x
          </small>
          <button className="link" onClick={() => setResult(undefined)}>
            Hide match
          </button>
        </div>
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
        className="mx-auto w-full max-w-xl"
        onSubmit={(event) => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          const credentials = buildRevealCredentials(form.get('giver_id'), form.get('pin'))
          void run(async () => {
            const revealedMatch = await api.submit(actions.reveal, credentials)
            setResult({
              match: revealedMatch,
              credentials,
              opened: shouldSkipUnwrap(revealedMatch),
            })
          })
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
