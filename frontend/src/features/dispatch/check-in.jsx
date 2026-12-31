import { useEffect, useState } from 'react'
import { Check, Clock } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { checkIns, routes } from '../../app/router'
import { StatusPill } from '../../shared/ui/status-pill'
import { ThankYouDialog } from '../participant/thank-you-dialog'
import { ConfirmDialog } from './confirm-dialog'

export function CheckIn({ match, credentials, purpose = 'dispatch', onUpdated }) {
  const config = checkIns[purpose]
  const [answer, setAnswer] = useState(match[config.statusField])
  const [pendingAnswer, setPendingAnswer] = useState()
  const api = useApi()
  const { run, busy, error, clearError } = useTask()
  const request = match[config.requestField]

  useEffect(() => setAnswer(match[config.statusField]), [match, config.statusField])

  if (!match[config.visibleField] || !request) return null

  function choose(value) {
    clearError()
    if (purpose === 'receipt' && value === 'yes') {
      setPendingAnswer(true)
      return
    }
    if (purpose === 'dispatch') {
      setPendingAnswer(value === 'yes')
      return
    }
    submit(value)
  }

  function submit(value, thankYou = {}) {
    const form = new FormData()
    credentials?.forEach?.((credential, key) => form.append(key, credential))
    form.set('check_in_purpose', purpose)
    form.set('answer', value)
    form.set('confirm', '1')
    if (thankYou.message !== undefined) form.set('thank_you_message', thankYou.message)
    thankYou.files?.forEach((file) => form.append('thank_you_images', file))
    void run(async () => {
      await api.submit(routes.checkInEmail, form)
      const confirmed = value === 'yes'
      setAnswer(confirmed)
      setPendingAnswer(undefined)
      onUpdated?.(purpose, confirmed)
    })
  }

  const [tone, label] =
    answer === true
      ? ['good', config.positiveStatus]
      : answer === false
        ? ['rose', config.negativeStatus]
        : ['warm', config.pendingStatus]
  const roleSubtitle =
    purpose === 'receipt' ? 'For the gift coming to you' : 'For the gift you are sending'
  const title = pendingAnswer ? config.confirmPositive : config.confirmNegative
  return (
    <>
      {answer === true ? (
        <section
          aria-busy={busy || undefined}
          className={`check-in ${purpose}-section check-in-confirmed`}
        >
          <div className="check-in-header">
            <div className="min-w-0">
              <h3 className="text-base">{config.heading}</h3>
              <p className="check-in-role">
                {purpose === 'receipt'
                  ? 'For the gift coming to you · Thank-you sent to your Secret Santa'
                  : 'For the gift you are sending · Marked as shipped'}
              </p>
            </div>
            <StatusPill tone={tone}>{label}</StatusPill>
          </div>
          {error && <p role="alert">{error.message}</p>}
        </section>
      ) : (
        <section aria-busy={busy || undefined} className={`check-in ${purpose}-section`}>
          <div className="check-in-main">
            <div className="check-in-info min-w-0">
              <div className="check-in-title-row">
                <h3 className="text-base">{config.heading}</h3>
                <StatusPill tone={tone}>{label}</StatusPill>
              </div>
              <p className="check-in-role">
                {roleSubtitle}
                {request.arrival_date_label ? (
                  <>
                    {' · '}
                    <span>
                      {config.dateLabel}:{' '}
                      <strong className="text-(--ink)">{request.arrival_date_label}</strong>
                    </span>
                  </>
                ) : null}
              </p>
            </div>
            <div className="check-in-actions">
              <button
                className="dispatch-yes check-in-btn"
                disabled={busy}
                aria-pressed={answer === true}
                onClick={() => choose('yes')}
              >
                <Check className="size-4" />
                {config.positiveButton}
              </button>
              <button
                className="dispatch-no check-in-btn"
                disabled={busy}
                aria-pressed={answer === false}
                onClick={() => choose('no')}
              >
                <Clock className="size-4" />
                Not yet
              </button>
            </div>
          </div>
          {error && <p role="alert">{error.message}</p>}
        </section>
      )}
      {purpose === 'dispatch' && pendingAnswer !== undefined && (
        <ConfirmDialog
          title={title}
          answer={pendingAnswer}
          busy={busy}
          onCancel={() => setPendingAnswer(undefined)}
          onConfirm={() => submit(pendingAnswer ? 'yes' : 'no')}
        />
      )}
      {purpose === 'receipt' && pendingAnswer === true && (
        <ThankYouDialog
          busy={busy}
          error={error}
          onCancel={() => setPendingAnswer(undefined)}
          onSubmit={(thankYou) => submit('yes', thankYou)}
        />
      )}
    </>
  )
}
