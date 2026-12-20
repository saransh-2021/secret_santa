import { memo } from 'react'
import { CheckCircle2, RefreshCw } from 'lucide-react'
import { actions } from '../routes'
import { useUpdateHighlight } from '../update-highlight'

export const ReviewRow = memo(function ReviewRow({ review, draw, submit }) {
  const highlightRef = useUpdateHighlight(review)
  return (
    <li ref={highlightRef} className="flex flex-wrap items-center justify-between gap-3 py-3">
      <div className="text-sm">
        <strong>{review.giver_id}</strong>
        <span className="text-(--organizer-muted)"> · {review.kind}</span>
      </div>
      <div className="flex flex-wrap gap-2">
        {[
          ['mark_sent', 'Mark sent', <CheckCircle2 key="mark" />],
          ['retry', 'Retry', <RefreshCw key="retry" />],
        ].map(([reviewAction, label, icon]) => (
          <button
            key={reviewAction}
            type="button"
            className="secondary min-h-8 px-2.5 py-1 text-xs"
            onClick={() => {
              const form = new FormData()
              form.set('giver_id', review.giver_id)
              form.set('email_kind', review.kind)
              form.set('draw_id', draw)
              form.set('review_action', reviewAction)
              submit(actions.review, form)
            }}
          >
            {icon}
            {label}
          </button>
        ))}
      </div>
    </li>
  )
})

export function ReviewList({ data, submit }) {
  if (!data.queue?.reviews?.length) return null
  return (
    <section className="organizer-card space-y-3 border-[#ebbbbb]" aria-labelledby="review-title">
      <div>
        <h2 id="review-title">Email outcomes need review</h2>
        <p className="text-sm text-(--organizer-muted)">
          The consumer lost contact after claiming these messages. Confirm only after checking Sent
          Items or provider logs.
        </p>
      </div>
      <ul className="divide-y divide-rule border-y border-rule">
        {data.queue.reviews.map((review) => (
          <ReviewRow
            key={`${review.kind}:${review.giver_id}`}
            review={review}
            draw={data.draw_id}
            submit={submit}
          />
        ))}
      </ul>
    </section>
  )
}
