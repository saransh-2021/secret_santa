import { Download } from 'lucide-react'
import { exportsByKind } from './routes'
export function Dashboard({ data, download }) {
  const queue = data.queue
  return (
    <div className="space-y-7">
      <h2>Draw overview</h2>
      <dl className="grid grid-cols-2 gap-4 border-y border-rule py-5 sm:grid-cols-4 lg:grid-cols-7">
        {Object.entries(data.counts).map(([name, count]) => (
          <div key={name}>
            <dt className="capitalize">{name.replace('_count', '').replaceAll('_', ' ')}</dt>
            <dd className="font-display text-3xl">{count}</dd>
          </div>
        ))}
      </dl>
      <section>
        <h3>Draw integrity</h3>
        <p>
          {data.draw_id
            ? `${data.draw_id} · ${data.integrity_ok ? 'Verified' : 'Verification failed'}`
            : 'No active draw'}
        </p>
        {data.proof && (
          <details className="mt-2">
            <summary className="cursor-pointer font-semibold text-pine">
              Verification details
            </summary>
            <code>{data.manifest_hash}</code>
            <dl className="mt-3 grid gap-3 sm:grid-cols-3">
              {Object.entries(data.proof).map(([key, value]) => (
                <div key={key}>
                  <dt>{key.replaceAll('_', ' ')}</dt>
                  <dd>{typeof value === 'boolean' ? (value ? 'Verified' : 'Failed') : value}</dd>
                </div>
              ))}
            </dl>
          </details>
        )}
      </section>
      {data.queue_enabled && (
        <section>
          <h3>Email requests · Outlook</h3>
          {queue ? (
            <>
              <p>
                Oldest pending:{' '}
                {queue.oldest_seconds === null
                  ? 'None'
                  : `${Math.floor(queue.oldest_seconds / 60)} min`}{' '}
                · Worker check-in: {queue.checked_at ?? 'Unavailable'}
              </p>
              {Object.entries(queue.counts).map(([kind, row]) => (
                <p key={kind}>
                  <strong>{kind}</strong> · {row.pending} pending · {row.sending} sending ·{' '}
                  {row.sent} sent · {row.failed} failed
                </p>
              ))}
            </>
          ) : (
            <p>Request data unavailable</p>
          )}
        </section>
      )}
      <div className="row">
        <h3 className="mr-auto">Participant activity</h3>
        <button className="secondary" onClick={() => download(exportsByKind.pending)}>
          <Download />
          Unrevealed
        </button>
        <button className="secondary" onClick={() => download(exportsByKind.dispatch)}>
          <Download />
          Undispatched
        </button>
      </div>
      <div className="overflow-x-auto">
        <table className="min-w-3xl">
          <thead>
            <tr>
              {['ID', 'Participant', 'Status', 'Dispatched', 'Reveals', 'Last activity'].map(
                (title) => (
                  <th key={title}>{title}</th>
                ),
              )}
            </tr>
          </thead>
          <tbody>
            {data.entries.map((entry) => (
              <tr key={entry.giver_id}>
                <td>{entry.giver_id}</td>
                <td>
                  {entry.giver_name}
                  <br />
                  {entry.giver_email}
                </td>
                <td>{entry.status}</td>
                <td>
                  {entry.dispatched === null ? 'Unanswered' : entry.dispatched ? 'Yes' : 'No'}
                </td>
                <td>{entry.reveal_count}</td>
                <td>
                  {[entry.last_revealed_at, entry.dispatched_at].filter(Boolean).sort().at(-1) ??
                    '-'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}
