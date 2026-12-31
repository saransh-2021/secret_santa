import { useEffect, useState } from 'react'
import { ArrowRight, LockKeyhole } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { actions, checkIns, routes, visibleCheckInPurposes } from '../../app/router'
import { ApiError, UNAUTHORIZED } from '../../shared/api/client'
import { prefetchOn } from '../../shared/ui/prefetch'
import { SecretInput } from '../../shared/ui/secret-input'
import { CheckIn } from '../dispatch/check-in'
import { Gift } from './gift'
import { GuessGame } from './guess-game'
import { useGuessGame } from './use-guess-game'

const GAME_UNAVAILABLE = 'The guessing game is unavailable. Your match is shown below.'

export function buildRevealCredentials(giverId, pin) {
  return new URLSearchParams({ giver_id: String(giverId), pin: String(pin) })
}

export function applyCheckInResult(current, purpose, confirmed) {
  if (!current) return current
  const statusField = checkIns[purpose].statusField
  return { ...current, match: { ...current.match, [statusField]: confirmed } }
}

function ShownSanta({ name }) {
  if (!name) return null
  return (
    <section className="check-in-stack">
      <h2>Your Santa was {name}</h2>
    </section>
  )
}

export function Participant({ page, navigate }) {
  const api = useApi()
  const { run, busy: revealBusy, error: revealError } = useTask()
  const session = useGuessGame()
  const [result, setResult] = useState()
  const [notice, setNotice] = useState()

  useEffect(() => {
    if (session.error instanceof ApiError && session.error.status === UNAUTHORIZED)
      setResult(undefined)
  }, [session.error])

  async function reveal(credentials) {
    let revealed = false
    await run(async () => {
      const match = await api.submit(actions.reveal, credentials)
      setResult({ match, credentials })
      revealed = true
    })
    if (!revealed) session.logout()
  }

  function logout() {
    setResult(undefined)
    setNotice(undefined)
    session.logout()
  }

  async function authenticate(giverId, pin) {
    const credentials = buildRevealCredentials(giverId, pin)
    setNotice(undefined)
    try {
      const game = await session.join(giverId, pin)
      if (game && !game.is_open) await reveal(credentials)
    } catch (reason) {
      if (!(reason instanceof ApiError)) throw reason
      if (reason.status === UNAUTHORIZED) return
      setNotice(GAME_UNAVAILABLE)
      await reveal(credentials)
    }
  }

  if (session.game?.is_open) {
    return (
      <>
        <GuessGame
          game={session.game}
          participants={page.participants}
          selfId={session.selfId}
          onGuess={session.guess}
          onHint={session.hint}
          busy={session.busy}
          error={session.error}
        />
        <button className="link" onClick={logout}>
          Log out
        </button>
      </>
    )
  }
  if (result) {
    const { match } = result
    const purposes = visibleCheckInPurposes(match)
    function updateStatus(purpose, confirmed) {
      setResult((current) => applyCheckInResult(current, purpose, confirmed))
    }
    return (
      <>
        <ShownSanta name={session.game?.shown_santa} />
        {notice && <p role="alert">{notice}</p>}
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
        <button className="link" onClick={logout}>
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
  if (session.token && session.game && session.credentials) {
    return (
      <>
        <ShownSanta name={session.game.shown_santa} />
        {session.error && <p role="alert">{session.error.message}</p>}
        <h2>The guessing game has ended</h2>
        <button disabled={revealBusy} onClick={() => void reveal(session.credentials)}>
          <LockKeyhole />
          {revealBusy ? 'Checking...' : 'Reveal my match'}
        </button>
        {revealError && <p role="alert">{revealError.message}</p>}
        <button className="link" onClick={logout}>
          Log out
        </button>
      </>
    )
  }
  const busy = session.busy || revealBusy
  return (
    <>
      <form
        aria-busy={busy || undefined}
        autoComplete="off"
        onSubmit={(event) => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          void authenticate(form.get('giver_id'), form.get('pin'))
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
        {session.error && <p role="alert">{session.error.message}</p>}
        {revealError && <p role="alert">{revealError.message}</p>}
        {notice && <p role="alert">{notice}</p>}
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
