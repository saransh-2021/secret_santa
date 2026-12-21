import { memo } from 'react'
import { ArrowRight, Clock3, Mail, ShieldCheck } from 'lucide-react'
import { StatusPill } from '../../shared/ui/status-pill'
import { useUpdateHighlight } from './update-highlight'

function queueAttention(queue) {
  if (!queue) return 'Email request data unavailable'
  const rows = Object.values(queue.counts)
  const pending = rows.reduce((total, row) => total + row.pending, 0)
  const failed = rows.reduce((total, row) => total + row.failed, 0)
  if (failed) return `${failed} email request${failed === 1 ? '' : 's'} need retry`
  if (pending) return `${pending} email request${pending === 1 ? '' : 's'} pending`
  return null
}

export const OverviewMetric = memo(function OverviewMetric({ label, value, detail, tone }) {
  const highlightRef = useUpdateHighlight(`${label}:${value}:${detail}:${tone}`)
  return (
    <div ref={highlightRef}>
      <dt>{label}</dt>
      <dd className={`font-display ${tone}`}>{value}</dd>
      <p>{detail}</p>
    </div>
  )
})

export const IntegrityBand = memo(function IntegrityBand({ drawId, integrityOk }) {
  const failedIntegrity = Boolean(drawId && !integrityOk)
  return (
    <section
      className={`organizer-overview-band ${failedIntegrity ? 'organizer-overview-band-error' : ''}`}
    >
      <div className="flex min-w-0 items-start gap-3">
        <ShieldCheck className="mt-0.5 size-5 shrink-0 text-pine" aria-hidden="true" />
        <div className="min-w-0">
          <h3>Draw integrity</h3>
          <p className="mt-1 text-sm text-(--organizer-muted)">
            {drawId
              ? integrityOk
                ? 'Pairing, commitment, and cryptographic checks passed.'
                : 'Verification failed. Review storage and draw integrity before continuing.'
              : 'No active draw.'}
          </p>
        </div>
      </div>
      <StatusPill tone={!drawId ? 'warm' : integrityOk ? 'good' : 'rose'}>
        {drawId ? (integrityOk ? 'Verified' : 'Verification failed') : 'No active draw'}
      </StatusPill>
    </section>
  )
})

export const EmailAttentionBand = memo(function EmailAttentionBand({
  providerLabel,
  workerStale,
  message,
  onOpenEmail,
}) {
  return (
    <section
      className="organizer-overview-band organizer-attention-band"
      role={workerStale ? 'alert' : undefined}
    >
      <div className="flex min-w-0 items-start gap-3">
        <Mail className="mt-0.5 size-5 shrink-0 text-[#76551a]" aria-hidden="true" />
        <div className="min-w-0">
          <h3>Email requests · {providerLabel}</h3>
          <p className="mt-1 text-sm text-(--organizer-muted)">
            {workerStale ? 'Queued mail is waiting for an active consumer.' : message}
          </p>
        </div>
      </div>
      <button className="secondary min-h-10 shrink-0 px-3.5 py-2 text-sm" onClick={onOpenEmail}>
        Open email
        <ArrowRight className="size-4" />
      </button>
    </section>
  )
})

export function Dashboard({ data, onOpenEmail }) {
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
      label: 'Participants',
      value: total,
      detail: data.draw_id ? 'Active draw' : 'No active draw',
      tone: 'text-[#432c25]',
    },
    {
      label: 'Unwrapped',
      value: `${data.counts.revealed_count} / ${total}`,
      detail: `${data.counts.pending_count} pending · ${data.counts.fallback_count} fallback`,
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
          <OverviewMetric key={stat.label} {...stat} />
        ))}
      </dl>

      <IntegrityBand drawId={data.draw_id} integrityOk={data.integrity_ok} />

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
        <EmailAttentionBand
          providerLabel={data.provider_label}
          workerStale={data.worker_stale}
          message={attention}
          onOpenEmail={onOpenEmail}
        />
      )}
    </div>
  )
}
