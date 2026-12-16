import { useState } from 'react'
import { Check, Clock } from 'lucide-react'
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
  const badge =
    answer === true
      ? ['status-pill status-pill-good', 'Dispatched']
      : answer === false
        ? ['status-pill status-pill-rose', 'Not yet']
        : ['status-pill status-pill-warm', 'Awaiting update']
  return (
    <section aria-busy={busy || undefined} className="check-in">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-base">Gift dispatch check-in</h3>
        <span className={badge[0]}>{badge[1]}</span>
      </div>
      <p className="text-sm text-(--muted)">
        Target arrival: <strong className="text-(--ink)">{match.dispatch_request.arrival_date_label}</strong>
      </p>
      <div className="grid grid-cols-2 gap-2.5">
        <button
          className="dispatch-yes min-h-10 text-sm"
          disabled={busy}
          aria-pressed={answer === true}
          onClick={() => choose('yes')}
        >
          <Check className="size-4" />
          Dispatched!
        </button>
        <button
          className="dispatch-no min-h-10 text-sm"
          disabled={busy}
          aria-pressed={answer === false}
          onClick={() => choose('no')}
        >
          <Clock className="size-4" />
          Not yet
        </button>
      </div>
      {error && <p role="alert">{error.message}</p>}
    </section>
  )
}
