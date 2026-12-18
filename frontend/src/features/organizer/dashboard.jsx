import { Download, ShieldCheck } from 'lucide-react'
import { formatUtcActivity, formatUtcVerifiedAt, latestIsoTimestamp } from '../../shared/time'
import { StatusPill } from '../../shared/ui/status-pill'
import { exportsByKind } from './routes'
import { participantStatus } from './status'

const statTone = {
  revealed_count: 'text-pine',
  dispatched_yes_count: 'text-pine',
  received_yes_count: 'text-pine',
  pending_count: 'text-[#9a5b13]',
  fallback_count: 'text-[#1e468a]',
  not_dispatched_count: 'text-wine',
  not_received_count: 'text-wine',
}

function statusTone(status) {
  if (status === participantStatus.revealed) return 'good'
  if (status === participantStatus.fallbackSent) return 'info'
  return 'warm'
}

export function Dashboard({ data, download }) {
  const queue = data.queue
  const failedIntegrity = Boolean(data.draw_id && !data.integrity_ok)
  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2>Draw overview</h2>
        {data.draw_id && (
          <span className="text-xs font-medium text-(--organizer-muted)">
            Active draw · <code className="font-mono text-[#432c25]">{data.draw_id}</code>
          </span>
        )}
      </div>
      <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-7">
        {Object.entries(data.counts).map(([name, count]) => (
          <div key={name} className="organizer-stat">
            <dt className="text-[11px] leading-snug font-semibold tracking-wider text-(--organizer-muted) uppercase">
              {name.replace('_count', '').replaceAll('_', ' ')}
            </dt>
            <dd className={`font-display text-3xl ${statTone[name] ?? 'text-[#3b261f]'}`}>
              {count}
            </dd>
          </div>
        ))}
      </dl>
      <section
        className={
          failedIntegrity ? 'organizer-card border-[#ebbbbb] bg-[#fff5f5]' : 'organizer-integrity'
        }
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="flex items-center gap-2 text-pine">
            <ShieldCheck className="size-5 shrink-0" aria-hidden="true" />
            Draw integrity
          </h3>
          <StatusPill tone={!data.draw_id ? 'warm' : data.integrity_ok ? 'good' : 'rose'}>
            {data.draw_id
              ? data.integrity_ok
                ? 'Verified'
                : 'Verification failed'
              : 'No active draw'}
          </StatusPill>
        </div>
        <p className="mt-1.5 text-sm text-[#355243]">
          {data.draw_id
            ? `${data.draw_id} · ${data.integrity_ok ? 'Verified' : 'Verification failed'}`
            : 'No active draw'}
        </p>
        {data.proof && (
          <details className="mt-3 border-t border-[#cde2d2] pt-2.5 text-sm">
            <summary className="cursor-pointer font-semibold text-pine">
              Verification details
            </summary>
            <code className="mt-2 block rounded bg-white/80 px-2.5 py-1.5 text-xs text-[#2b1d19]">
              {data.manifest_hash}
            </code>
            <dl className="mt-3 grid gap-2.5 sm:grid-cols-3">
              {Object.entries(data.proof).map(([key, value]) => (
                <div key={key} className="rounded-md bg-white/75 px-3 py-2">
                  <dt className="text-xs tracking-wide text-(--organizer-muted) uppercase">
                    {key.replaceAll('_', ' ')}
                  </dt>
                  <dd className="font-semibold text-[#253b2f]">
                    {typeof value === 'boolean'
                      ? value
                        ? 'Verified'
                        : 'Failed'
                      : key === 'verified_at'
                        ? formatUtcVerifiedAt(value)
                        : value}
                  </dd>
                </div>
              ))}
            </dl>
          </details>
        )}
      </section>
      {data.queue_enabled && (
        <section className="organizer-card space-y-2">
          <h3>Email requests · Outlook</h3>
          {queue ? (
            <>
              <p className="text-sm text-(--organizer-muted)">
                Oldest pending:{' '}
                {queue.oldest_seconds === null
                  ? 'None'
                  : `${Math.floor(queue.oldest_seconds / 60)} min`}{' '}
                · Worker check-in:{' '}
                {queue.checked_at ? formatUtcActivity(queue.checked_at) : 'Unavailable'}
              </p>
              <div className="grid gap-2 pt-1 sm:grid-cols-3">
                {Object.entries(queue.counts).map(([kind, row]) => (
                  <p
                    key={kind}
                    className="rounded-lg border border-rule bg-cream/60 px-3 py-2 text-sm"
                  >
                    <strong className="capitalize">{kind}</strong> · {row.pending} pending ·{' '}
                    {row.sending} sending · {row.sent} sent · {row.failed} failed
                  </p>
                ))}
              </div>
            </>
          ) : (
            <p className="text-sm text-(--organizer-muted)">Request data unavailable</p>
          )}
        </section>
      )}
      <section className="organizer-card space-y-4">
        <div className="row">
          <h3 className="w-full sm:mr-auto sm:w-auto">Participant activity</h3>
          <button
            className="secondary min-h-10 px-3.5 py-2 text-sm"
            onClick={() => download(exportsByKind.pending)}
          >
            <Download />
            Unrevealed
          </button>
          <button
            className="secondary min-h-10 px-3.5 py-2 text-sm"
            onClick={() => download(exportsByKind.dispatch)}
          >
            <Download />
            Undispatched
          </button>
          <button
            className="secondary min-h-10 px-3.5 py-2 text-sm"
            onClick={() => download(exportsByKind.receipt)}
          >
            <Download />
            Unreceived
          </button>
        </div>
        <div className="organizer-table-wrap">
          <table className="min-w-3xl">
            <thead>
              <tr>
                {[
                  'ID',
                  'Participant',
                  'Status',
                  'Dispatched',
                  'Received',
                  'Reveals',
                  'Last activity',
                ].map((title) => (
                  <th key={title}>{title}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {data.entries.map((entry) => (
                <tr key={entry.giver_id}>
                  <td>
                    <code className="rounded bg-[#f6efe2] px-2 py-0.5 text-xs text-[#5c463b]">
                      {entry.giver_id}
                    </code>
                  </td>
                  <td>
                    <span className="font-semibold text-[#2b1d19]">{entry.giver_name}</span>
                    {entry.giver_email && (
                      <span className="block text-xs text-(--organizer-muted)">
                        {entry.giver_email}
                      </span>
                    )}
                  </td>
                  <td>
                    <StatusPill tone={statusTone(entry.status)}>{entry.status}</StatusPill>
                  </td>
                  <td>
                    <StatusPill
                      tone={entry.dispatched === null ? 'warm' : entry.dispatched ? 'good' : 'rose'}
                    >
                      {entry.dispatched === null ? 'Unanswered' : entry.dispatched ? 'Yes' : 'No'}
                    </StatusPill>
                  </td>
                  <td>
                    <StatusPill
                      tone={entry.received === null ? 'warm' : entry.received ? 'good' : 'rose'}
                    >
                      {entry.received === null ? 'Unanswered' : entry.received ? 'Yes' : 'No'}
                    </StatusPill>
                  </td>
                  <td className="font-medium">{entry.reveal_count}</td>
                  <td className="text-xs text-(--organizer-muted)">
                    {formatUtcActivity(
                      latestIsoTimestamp(
                        entry.last_revealed_at,
                        entry.dispatched_at,
                        entry.received_at,
                      ),
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  )
}
