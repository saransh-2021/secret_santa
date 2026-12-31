import { CampaignForm } from './campaign-form'
import { CampaignResults } from './campaign-results'
import { QueueStatus } from './queue-status'
import { ReviewList } from './review-list'

export function Email({ data, submit, download }) {
  if (!data.draw_id) return <p role="status">No active draw.</p>
  return (
    <div className="space-y-6">
      <div>
        <h2>Email &amp; delivery</h2>
        <p className="mt-1 text-sm text-(--organizer-muted)">
          Send or queue stage campaigns, resolve delivery reviews, and monitor worker health.
        </p>
      </div>
      <section className="organizer-card grid items-start gap-6 lg:grid-cols-[1.1fr_1fr]">
        <CampaignForm data={data} submit={submit} download={download} />
        <CampaignResults data={data} submit={submit} />
      </section>
      <ReviewList data={data} submit={submit} />
      {data.worker_stale && (
        <div role="alert" className="organizer-card border-[#ebbbbb] bg-[#fff5f5] text-wine">
          Queued emails are waiting for an active consumer. Start the Apps Script trigger or local
          worker.
        </div>
      )}
      <QueueStatus data={data} />
    </div>
  )
}
