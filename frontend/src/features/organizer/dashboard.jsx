import { ArrowRight, Clock3, Mail, ShieldCheck } from 'lucide-react'
import { StatusPill } from '../../shared/ui/status-pill'

function queueAttention(queue) {
  if (!queue) return { tone: 'rose', message: 'Email request data unavailable' }
  const rows = Object.values(queue.counts)
  const pending = rows.reduce((total, row) => total + row.pending, 0)
  const failed = rows.reduce((total, row) => total + row.failed, 0)
  if (failed)
    return { tone: 'rose', message: `${failed} email request${failed === 1 ? '' : 's'} need retry` }
  if (pending)
    return {
      tone: 'warm',
      message: `${pending} email request${pending === 1 ? '' : 's'} pending`,
    }
  return null
}

export function Dashboard({ data, onOpenActivity }) {
  const failedIntegrity = Boolean(data.draw_id && !data.integrity_ok)
  const total = data.counts.total_count
  const attention = data.queue_enabled ? queueAttention(data.queue) : null
  const automationAttention = data.automation_timeline?.find(
    (step) => step.state === 'failed' || step.state === 'blocked',
  )
  const automationStep =
    automationAttention ??
    data.automation_timeline?.find((step) => step.state === 'active' || step.state === 'upcoming')
  const automationTone = automationAttention ? 'rose' : 'warm'
  const stats = [
    {
      label: 'Revealed',
      value: `${data.counts.revealed_count} / ${total}`,
      detail: `${data.counts.pending_count} pending`,
      tone: 'text-pine',
    },
    {
      label: 'Dispatched',
      value: `${data.counts.dispatched_yes_count} / ${total}`,
      detail: `${data.counts.not_dispatched_count} not confirmed`,
      tone: 'text-pine',
    },
    {
      label: 'Received',
      value: `${data.counts.received_yes_count} / ${total}`,
      detail: `${data.counts.not_received_count} not confirmed`,
      tone: 'text-pine',
    },
    {
      label: 'Pending reveal',
      value: data.counts.pending_count,
      detail: `${data.counts.fallback_count} fallback sent`,
      tone: 'text-[#9a5b13]',
    },
  ]

  return (
    <div className="organizer-overview-page">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div>
          <h2>Draw overview</h2>
          <p className="mt-1 text-sm text-(--organizer-muted)">
            Current progress and items that need organizer attention.
          </p>
        </div>
        {data.draw_id && (
          <span className="text-xs font-medium text-(--organizer-muted)">
            Active draw · <code className="font-mono text-[#432c25]">{data.draw_id}</code>
          </span>
        )}
      </div>

      <dl className="organizer-overview-summary mt-5">
        {stats.map((stat) => (
          <div key={stat.label}>
            <dt>{stat.label}</dt>
            <dd className={`font-display ${stat.tone}`}>{stat.value}</dd>
            <p>{stat.detail}</p>
          </div>
        ))}
      </dl>

      <section
        className={`organizer-overview-band ${failedIntegrity ? 'organizer-overview-band-error' : ''}`}
      >
        <div className="flex min-w-0 items-start gap-3">
          <ShieldCheck className="mt-0.5 size-5 shrink-0 text-pine" aria-hidden="true" />
          <div className="min-w-0">
            <h3>Draw integrity</h3>
            <p className="mt-1 text-sm text-(--organizer-muted)">
              {data.draw_id
                ? data.integrity_ok
                  ? 'Pairing, commitment, and cryptographic checks passed.'
                  : 'Verification failed. Review storage and draw integrity before continuing.'
                : 'No active draw.'}
            </p>
          </div>
        </div>
        <StatusPill tone={!data.draw_id ? 'warm' : data.integrity_ok ? 'good' : 'rose'}>
          {data.draw_id
            ? data.integrity_ok
              ? 'Verified'
              : 'Verification failed'
            : 'No active draw'}
        </StatusPill>
      </section>

      <section className="organizer-overview-band">
        <div className="flex min-w-0 items-start gap-3">
          <Clock3 className="mt-0.5 size-5 shrink-0 text-[#9a5b13]" aria-hidden="true" />
          <div className="min-w-0">
            <h3>Automation · {data.automation_enabled ? 'On' : 'Off'}</h3>
            <p className="mt-1 flex flex-wrap gap-x-1.5 text-sm text-(--organizer-muted)">
              {data.automation_enabled ? (
                <>
                  <span>{automationStep?.label ?? 'All configured steps complete'}</span>
                  <span aria-hidden="true">·</span>
                  <span>{data.event_timezone}</span>
                </>
              ) : (
                'Manual campaign controls remain available.'
              )}
            </p>
          </div>
        </div>
        {automationStep && <StatusPill tone={automationTone}>{automationStep.state}</StatusPill>}
      </section>

      {attention && (
        <section
          className="organizer-overview-band organizer-attention-band"
          role={data.worker_stale ? 'alert' : undefined}
        >
          <div className="flex min-w-0 items-start gap-3">
            <Mail className="mt-0.5 size-5 shrink-0 text-[#76551a]" aria-hidden="true" />
            <div className="min-w-0">
              <h3>Email requests · {data.provider_label}</h3>
              <p className="mt-1 text-sm text-(--organizer-muted)">
                {data.worker_stale
                  ? 'Queued mail is waiting for an active consumer.'
                  : attention.message}
              </p>
            </div>
          </div>
          <button
            className="secondary min-h-10 shrink-0 px-3.5 py-2 text-sm"
            onClick={onOpenActivity}
          >
            View activity
            <ArrowRight className="size-4" />
          </button>
        </section>
      )}
    </div>
  )
}
