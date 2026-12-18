import { useEffect, useRef, useState } from 'react'
import { ChevronDown, Download, Mail } from 'lucide-react'
import { formatUtcActivity, formatUtcVerifiedAt, latestIsoTimestamp } from '../../shared/time'
import { StatusPill } from '../../shared/ui/status-pill'
import { exportsByKind } from './routes'
import { participantStatus } from './status'

function statusTone(status) {
  if (status === participantStatus.revealed) return 'good'
  if (status === participantStatus.fallbackSent) return 'info'
  return 'warm'
}

function ExportMenu({ download }) {
  const [open, setOpen] = useState(false)
  const containerRef = useRef()
  const options = [
    { label: 'Unrevealed', path: exportsByKind.pending },
    { label: 'Undispatched', path: exportsByKind.dispatch },
    { label: 'Unreceived', path: exportsByKind.receipt },
  ]
  const primary = options[2]

  useEffect(() => {
    function close(event) {
      if (!containerRef.current?.contains(event.target)) setOpen(false)
    }
    function escape(event) {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('pointerdown', close)
    document.addEventListener('keydown', escape)
    return () => {
      document.removeEventListener('pointerdown', close)
      document.removeEventListener('keydown', escape)
    }
  }, [])

  function select(option) {
    setOpen(false)
    download(option.path)
  }

  return (
    <div className="organizer-download-split" ref={containerRef}>
      <button className="organizer-download-main" onClick={() => select(primary)}>
        <Download />
        {primary.label}
      </button>
      <button
        className="organizer-download-toggle"
        aria-label="Choose participant export"
        aria-expanded={open}
        aria-haspopup="menu"
        onClick={() => setOpen((value) => !value)}
      >
        <ChevronDown />
      </button>
      {open && (
        <div className="organizer-download-menu" role="menu">
          {options.map((option) => (
            <button key={option.label} role="menuitem" onClick={() => select(option)}>
              <Download />
              <span>{option.label}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

function QueueDetails({ queue }) {
  if (!queue) return <p className="text-sm text-(--organizer-muted)">Request data unavailable</p>
  return (
    <>
      <p className="text-sm text-(--organizer-muted)">
        Oldest pending:{' '}
        {queue.oldest_seconds === null ? 'None' : `${Math.floor(queue.oldest_seconds / 60)} min`} ·
        Worker check-in: {queue.checked_at ? formatUtcActivity(queue.checked_at) : 'Unavailable'}
      </p>
      <div className="organizer-queue-grid">
        {Object.entries(queue.counts).map(([kind, row]) => (
          <div key={kind}>
            <strong className="capitalize">{kind}</strong>
            <span>{row.pending} pending</span>
            <span>{row.sending} sending</span>
            <span>{row.sent} sent</span>
            <span>{row.failed} failed</span>
          </div>
        ))}
      </div>
    </>
  )
}

export function Activity({ data, download }) {
  return (
    <div className="organizer-detail-page">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div>
          <h2>Participant activity</h2>
          <p className="mt-1 text-sm text-(--organizer-muted)">
            Detailed status, exports, recovery queues, and integrity evidence.
          </p>
        </div>
        {data.draw_id && (
          <span className="text-xs font-medium text-(--organizer-muted)">
            Active draw · <code className="font-mono text-[#432c25]">{data.draw_id}</code>
          </span>
        )}
      </div>

      <section className="organizer-flat-section">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3>Participants</h3>
            <p className="mt-1 text-xs text-(--organizer-muted)">
              Dispatch and receipt answers remain independent.
            </p>
          </div>
          <ExportMenu download={download} />
        </div>
        <div className="organizer-table-wrap mt-4">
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

      {data.queue_enabled && (
        <section className="organizer-flat-section">
          <div className="flex items-center gap-2">
            <Mail className="size-4 text-(--organizer-muted)" aria-hidden="true" />
            <h3>Email requests · Outlook</h3>
          </div>
          <div className="mt-3">
            <QueueDetails queue={data.queue} />
          </div>
        </section>
      )}

      {data.proof && (
        <section className="organizer-flat-section">
          <details className="text-sm">
            <summary className="cursor-pointer font-semibold text-pine">
              Verification details
            </summary>
            <code className="mt-3 block bg-white/70 px-3 py-2 text-xs text-[#2b1d19]">
              {data.manifest_hash}
            </code>
            <dl className="mt-3 grid gap-x-5 gap-y-3 sm:grid-cols-3">
              {Object.entries(data.proof).map(([key, value]) => (
                <div key={key}>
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
        </section>
      )}
    </div>
  )
}
