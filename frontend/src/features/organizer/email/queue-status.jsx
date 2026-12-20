import { memo } from 'react'
import { Mail } from 'lucide-react'
import { formatUtcActivity } from '../../../shared/time'
import { useUpdateHighlight } from '../update-highlight'

export const QueueKindRow = memo(function QueueKindRow({ kind, row }) {
  const highlightRef = useUpdateHighlight(row)
  return (
    <div ref={highlightRef}>
      <strong className="capitalize">{kind}</strong>
      <span>{row.pending} pending</span>
      <span>{row.sending} sending</span>
      <span>{row.sent} sent</span>
      <span>{row.failed} failed</span>
      <span>{row.needs_review ?? 0} need review</span>
    </div>
  )
})

export function QueueStatus({ data }) {
  if (!data.queue_enabled) return null
  return (
    <section className="organizer-flat-section">
      <div className="flex items-center gap-2">
        <Mail className="size-4 text-(--organizer-muted)" aria-hidden="true" />
        <h3>Email requests · {data.provider_label}</h3>
      </div>
      <div className="mt-3">
        {!data.queue ? (
          <p className="text-sm text-(--organizer-muted)">Request data unavailable</p>
        ) : (
          <>
            <p className="text-sm text-(--organizer-muted)">
              Oldest pending:{' '}
              {data.queue.oldest_seconds === null || data.queue.oldest_seconds === undefined
                ? 'None'
                : `${Math.floor(data.queue.oldest_seconds / 60)} min`}{' '}
              · Worker check-in:{' '}
              {data.queue.checked_at ? formatUtcActivity(data.queue.checked_at) : 'Unavailable'}
            </p>
            <div className="organizer-queue-grid">
              {Object.entries(data.queue.counts).map(([kind, row]) => (
                <QueueKindRow key={kind} kind={kind} row={row} />
              ))}
            </div>
          </>
        )}
      </div>
    </section>
  )
}
