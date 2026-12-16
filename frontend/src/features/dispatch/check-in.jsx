import { useState } from 'react'
import { useApi, useTask } from '../../app/providers'
export function CheckIn({ match, credentials }) {
  const [answer, setAnswer] = useState(match.dispatched)
  const api = useApi()
  const { run, busy, error } = useTask()
  if (!match.dispatch_visible || !match.dispatch_request) return null
  function choose(value) {
    const form = new URLSearchParams(credentials)
    form.set('dispatched', value)
    void run(async () => setAnswer((await api.submit('/dispatch-status', form)).dispatched))
  }
  return (
    <section className="check-in">
      <h3>Gift dispatch check-in</h3>
      <p>Target arrival: {match.dispatch_request.arrival_date_label}</p>
      <div className="row">
        <button disabled={busy} aria-pressed={answer === true} onClick={() => choose('yes')}>
          Dispatched!
        </button>
        <button disabled={busy} aria-pressed={answer === false} onClick={() => choose('no')}>
          Not yet
        </button>
      </div>
      {error && <p role="alert">{error.message}</p>}
    </section>
  )
}
