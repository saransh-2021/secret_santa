import { memo, useState } from 'react'
import { Check, Mail, X } from 'lucide-react'
import { formatUtcActivity, formatUtcVerifiedAt, latestIsoTimestamp } from '../../shared/time'
import { StatusPill } from '../../shared/ui/status-pill'
import {
  CheckInStateSelect,
  checkInPurpose,
  checkInPurposeOptions,
  checkInReturnPage,
  checkInStates,
  stateForAnswer,
} from './check-in-status'
import { ExportMenu } from './export-menu'
import { actions } from './routes'
import { participantStatus } from './status'
import { useUpdateHighlight } from './update-highlight'

function statusTone(status) {
  if (status === participantStatus.revealed) return 'good'
  if (status === participantStatus.fallbackSent) return 'info'
  return 'warm'
}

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
          <QueueKindRow key={kind} kind={kind} row={row} />
        ))}
      </div>
    </>
  )
}

function CheckInCell({ entry, purpose, value, draw, submit, editing, setEditing }) {
  const label = checkInPurposeOptions[purpose].column
  const statusName = label.toLowerCase()
  if (!submit || !draw) {
    return <CheckInPill value={value} />
  }
  if (editing === purpose) {
    return (
      <form
        className="flex min-w-32 flex-col gap-1.5"
        onSubmit={(event) => {
          event.preventDefault()
          submit(actions.checkInStatus, new FormData(event.currentTarget))
        }}
      >
        <input type="hidden" name="draw_id" value={draw} />
        <input type="hidden" name="giver_id" value={entry.giver_id} />
        <input type="hidden" name="purpose" value={purpose} />
        <input type="hidden" name="return_to" value={checkInReturnPage.activity} />
        <CheckInStateSelect
          name="status_value"
          ariaLabel={`${label} status for ${entry.giver_id}`}
          defaultValue={stateForAnswer(value)}
          autoFocus
        />
        <div className="flex gap-1">
          <button
            className="secondary min-h-8 px-2 py-1 text-xs"
            aria-label={`Save ${statusName} status for ${entry.giver_id}`}
          >
            <Check />
            Save
          </button>
          <button
            type="button"
            className="secondary min-h-8 px-2 py-1 text-xs"
            aria-label={`Cancel ${statusName} status for ${entry.giver_id}`}
            onClick={() => setEditing(null)}
          >
            <X />
            Cancel
          </button>
        </div>
      </form>
    )
  }
  return (
    <button
      type="button"
      className="border-0 bg-transparent p-0"
      aria-label={`Edit ${statusName} status for ${entry.giver_id}`}
      onClick={() => setEditing(purpose)}
    >
      <CheckInPill value={value} />
    </button>
  )
}

function CheckInPill({ value }) {
  const state = stateForAnswer(value)
  const tone = value === null ? 'warm' : value ? 'good' : 'rose'
  return <StatusPill tone={tone}>{checkInStates[state]}</StatusPill>
}

export const ActivityParticipantRow = memo(function ActivityParticipantRow({
  entry,
  draw,
  submit,
}) {
  const highlightRef = useUpdateHighlight(entry)
  const [editing, setEditing] = useState(null)
  return (
    <tr ref={highlightRef}>
      <td>
        <code className="rounded bg-[#f6efe2] px-2 py-0.5 text-xs text-[#5c463b]">
          {entry.giver_id}
        </code>
      </td>
      <td>
        <span className="font-semibold text-[#2b1d19]">{entry.giver_name}</span>
        {entry.giver_email && (
          <span className="block text-xs text-(--organizer-muted)">{entry.giver_email}</span>
        )}
      </td>
      <td>
        <StatusPill tone={statusTone(entry.status)}>{entry.status}</StatusPill>
      </td>
      <td>
        <CheckInCell
          entry={entry}
          purpose={checkInPurpose.dispatch}
          value={entry.dispatched}
          draw={draw}
          submit={submit}
          editing={editing}
          setEditing={setEditing}
        />
      </td>
      <td>
        <CheckInCell
          entry={entry}
          purpose={checkInPurpose.receipt}
          value={entry.received}
          draw={draw}
          submit={submit}
          editing={editing}
          setEditing={setEditing}
        />
      </td>
      <td className="font-medium">{entry.reveal_count}</td>
      <td className="text-xs text-(--organizer-muted)">
        {formatUtcActivity(
          latestIsoTimestamp(entry.last_revealed_at, entry.dispatched_at, entry.received_at),
        )}
      </td>
    </tr>
  )
})

export function Activity({ data, download, submit }) {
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
          <ExportMenu deliveries={data.deliveries} entries={data.entries} download={download} />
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
                <ActivityParticipantRow
                  key={entry.giver_id}
                  entry={entry}
                  draw={data.draw_id}
                  submit={submit}
                />
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {data.queue_enabled && (
        <section className="organizer-flat-section">
          <div className="flex items-center gap-2">
            <Mail className="size-4 text-(--organizer-muted)" aria-hidden="true" />
            <h3>Email requests · {data.provider_label}</h3>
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
