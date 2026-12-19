import { useState } from 'react'
import { Check, Clock } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { checkIns } from '../../app/router'
import { StatusPill } from '../../shared/ui/status-pill'
export function CheckIn({ match, credentials, purpose = 'dispatch' }) {
  const config = checkIns[purpose]
  const [answer, setAnswer] = useState(match[config.statusField])
  const api = useApi()
  const { run, busy, error } = useTask()
  const request = match[config.requestField]
  if (!match[config.visibleField] || !request) return null
  function choose(value) {
    const form = new URLSearchParams(credentials)
    form.set(config.answerField, value)
    void run(async () => setAnswer((await api.submit(config.action, form))[config.responseField]))
  }
  const [tone, label] =
    answer === true
      ? ['good', config.positiveStatus]
      : answer === false
        ? ['rose', config.negativeStatus]
        : ['warm', config.pendingStatus]
  return (
    <section aria-busy={busy || undefined} className="check-in">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-base">{config.heading}</h3>
        <StatusPill tone={tone}>{label}</StatusPill>
      </div>
      <p className="text-sm text-(--muted)">
        {config.dateLabel}: <strong className="text-(--ink)">{request.arrival_date_label}</strong>
      </p>
      <div className="grid grid-cols-2 gap-2.5">
        <button
          className="dispatch-yes min-h-10 text-sm"
          disabled={busy}
          aria-pressed={answer === true}
          onClick={() => choose('yes')}
        >
          <Check className="size-4" />
          {config.positiveButton}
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
