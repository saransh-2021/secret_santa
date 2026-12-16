import { useState } from 'react'
import { Download, Send, RefreshCw } from 'lucide-react'
import { actions } from '../routes'
const campaigns = {
  invites: 'Invitations',
  reminders: 'Pending reminders',
  dispatch_request: 'Dispatch requests',
  dispatch_reminders: 'Dispatch reminders',
  unrevealed_fallback: 'Direct reveals',
}
const delivery = { zip: 'zip', send: 'webhook' }
const scopes = { single: 'One participant', fallback_only: 'Fallback only', all: 'Everyone' }
function ParticipantSelect({ entries }) {
  return (
    <label>
      Participant
      <select name="giver_id" required defaultValue="">
        <option disabled value="">
          Choose a participant
        </option>
        {entries.map((entry) => (
          <option key={entry.giver_id} value={entry.giver_id}>
            {entry.giver_name} · {entry.giver_id}
          </option>
        ))}
      </select>
    </label>
  )
}
export function Actions({ data, submit, download }) {
  const [kind, setKind] = useState('invites')
  const [mode, setMode] = useState(delivery.zip)
  const [scope, setScope] = useState('')
  if (!data.draw_id) return <p role="status">No active draw.</p>
  const pending = data.entries.filter((entry) => entry.status === 'PENDING')
  const draw = data.draw_id
  const draft = mode === delivery.zip
  return (
    <div className="space-y-8">
      <h2>Campaigns</h2>
      <div className="grid gap-8 lg:grid-cols-2">
        <form
          className="content-start"
          onSubmit={(event) => {
            event.preventDefault()
            const form = new FormData(event.currentTarget)
            if (draft) download(actions.email, form)
            else submit(actions.email, form)
          }}
        >
          <label>
            Campaign
            <select
              name="email_kind"
              value={kind}
              onChange={(event) => setKind(event.target.value)}
            >
              {Object.entries(campaigns).map(([key, title]) => (
                <option key={key} value={key}>
                  {title}
                </option>
              ))}
            </select>
          </label>
          <label>
            Delivery
            <select
              name="delivery_mode"
              value={mode}
              onChange={(event) => setMode(event.target.value)}
            >
              <option value={delivery.zip}>Download drafts (.zip)</option>
              <option value={delivery.send} disabled={!data.relay}>
                Send via Apps Script
              </option>
            </select>
          </label>
          {kind.startsWith('dispatch_') && (
            <label>
              Target arrival (optional)
              <input name="arrival_date" placeholder={data.arrival_label} />
            </label>
          )}
          {kind === 'reminders' && (
            <label className="flex items-center gap-2">
              <input type="checkbox" name="include_revealed" />
              Include revealed participants
            </label>
          )}
          <button>
            {draft ? (
              <>
                <Download />
                Download drafts
              </>
            ) : (
              <>
                <Send />
                Send campaign
              </>
            )}
          </button>
        </form>
        <section>
          <h3>Latest results</h3>
          <ul className="divide-y divide-rule">
            {Object.entries(campaigns).map(([key, title]) => {
              const record = data.deliveries[key]
              return (
                <li key={key} className="py-3">
                  <strong>{title}</strong>
                  {!record ? (
                    <p className="text-sm">No recorded result</p>
                  ) : (
                    <>
                      <p>
                        {record.sent.length} acknowledged · {record.failed.length} failed
                      </p>
                      <small>
                        {record.recorded_at} {record.arrival_date_label}
                      </small>
                      {record.failed.length > 0 && (
                        <>
                          <p>Failed: {record.failed.join(', ')}</p>
                          <button
                            className="secondary mt-2"
                            disabled={!data.relay}
                            onClick={() => {
                              const form = new FormData()
                              form.set('email_kind', key)
                              form.set('delivery_mode', delivery.send)
                              form.set('draw_id', draw)
                              form.set('retry_at', record.recorded_at)
                              submit(actions.email, form)
                            }}
                          >
                            <RefreshCw />
                            Retry failed · {title}
                          </button>
                        </>
                      )}
                    </>
                  )}
                </li>
              )
            })}
          </ul>
        </section>
      </div>
      <div className="grid gap-8 border-t border-rule pt-7 lg:grid-cols-2">
        <form
          className="content-start"
          onSubmit={(event) => {
            event.preventDefault()
            submit(actions.manual, new FormData(event.currentTarget))
          }}
        >
          <h3>Manual direct reveal</h3>
          <input type="hidden" name="draw_id" value={draw} />
          <ParticipantSelect entries={pending} />
          <label className="flex items-center gap-2">
            <input type="checkbox" name="confirmed" value="yes" required />I sent this participant
            their match outside the app.
          </label>
          <button disabled={!pending.length} className="secondary">
            Record manual send
          </button>
        </form>
        <form
          className="content-start"
          onSubmit={(event) => {
            event.preventDefault()
            submit(actions.reset, new FormData(event.currentTarget))
          }}
        >
          <h3>Reset reveal status</h3>
          <label>
            Reset scope
            <select
              name="reset_scope"
              required
              value={scope}
              onChange={(event) => setScope(event.target.value)}
            >
              <option disabled value="">
                Select scope
              </option>
              {Object.entries(scopes).map(([key, title]) => (
                <option key={key} value={key}>
                  {title}
                </option>
              ))}
            </select>
          </label>
          {scope === 'single' && <ParticipantSelect entries={data.entries} />}
          <button className="secondary">Reset status</button>
        </form>
      </div>
    </div>
  )
}
