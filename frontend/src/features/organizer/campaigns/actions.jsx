import { useState } from 'react'
import { Download, Send, RefreshCw } from 'lucide-react'
import { formatUtcActivity } from '../../../shared/time'
import { StatusPill } from '../../../shared/ui/status-pill'
import { actions } from '../routes'
import { participantStatus } from '../status'
const campaigns = {
  invites: 'Invitations',
  reminders: 'Pending reminders',
  dispatch_request: 'Dispatch requests',
  dispatch_reminders: 'Dispatch reminders',
  receipt_request: 'Receipt requests',
  receipt_reminders: 'Receipt reminders',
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
  const pending = data.entries.filter((entry) => entry.status === participantStatus.pending)
  const draw = data.draw_id
  const draft = mode === delivery.zip
  const receipt = kind.startsWith('receipt_')
  const receiptOpened = ['receipt_request', 'receipt_reminders'].some(
    (receiptKind) => data.deliveries[receiptKind]?.sent.length > 0,
  )
  const gateBlocked =
    receipt &&
    !receiptOpened &&
    (data.counts.dispatched_yes_count ?? 0) < data.receipt_required_dispatched
  return (
    <div className="space-y-6">
      <section className="organizer-card grid items-start gap-6 lg:grid-cols-[1.1fr_1fr]">
        <form
          className="content-start"
          onSubmit={(event) => {
            event.preventDefault()
            const form = new FormData(event.currentTarget)
            if (draft) download(actions.email, form)
            else submit(actions.email, form)
          }}
        >
          <div className="space-y-1">
            <h2>Campaigns</h2>
            <p className="text-sm text-(--organizer-muted)">
              Prepare Outlook <code>.eml</code> archives or send directly when Apps Script is
              configured.
            </p>
          </div>
          <div className="grid gap-4 sm:grid-cols-2">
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
          </div>
          {(kind.startsWith('dispatch_') || receipt) && (
            <label>
              {receipt ? 'Expected arrival (optional)' : 'Target arrival (optional)'}
              <input name="arrival_date" placeholder={data.arrival_label} />
            </label>
          )}
          {gateBlocked && (
            <div className="rounded-md border border-rule bg-cream/55 px-3 py-2.5 text-sm">
              <p>
                {data.counts.dispatched_yes_count ?? 0} of {data.receipt_required_dispatched} (
                {data.receipt_min_dispatched_percent}%) marked Dispatched
              </p>
              <label className="mt-2 flex items-center gap-2">
                <input type="checkbox" name="force_early" />
                Send early anyway
              </label>
            </div>
          )}
          {kind === 'reminders' && (
            <label className="flex items-center gap-2 text-sm">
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
        <div className="space-y-3 border-t border-rule pt-5 lg:border-t-0 lg:border-l lg:pt-0 lg:pl-6">
          <h3>Latest results</h3>
          <ul className="divide-y divide-rule rounded-lg border border-rule bg-cream/45 px-3.5">
            {Object.entries(campaigns).map(([key, title]) => {
              const record = data.deliveries[key]
              return (
                <li key={key} className="py-2.5 text-sm">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-semibold text-[#3b261f]">{title}</span>
                    {!record ? (
                      <span className="text-xs text-(--organizer-muted)">Not sent yet</span>
                    ) : (
                      <StatusPill tone={record.failed.length ? 'rose' : 'good'}>
                        {record.sent.length} sent
                        {record.failed.length > 0 ? ` · ${record.failed.length} failed` : ''}
                      </StatusPill>
                    )}
                  </div>
                  {record && (
                    <div className="mt-1 space-y-1.5 text-xs text-(--organizer-muted)">
                      <p>
                        {formatUtcActivity(record.recorded_at)}
                        {record.arrival_date_label ? ` · Arrival ${record.arrival_date_label}` : ''}
                      </p>
                      {record.failed.length > 0 && (
                        <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5">
                          <span className="font-medium text-wine">
                            Failed: {record.failed.join(', ')}
                          </span>
                          <button
                            className="secondary min-h-8 px-2.5 py-1 text-xs"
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
                        </div>
                      )}
                    </div>
                  )}
                </li>
              )
            })}
          </ul>
        </div>
      </section>
      <div className="grid items-start gap-6 lg:grid-cols-2">
        <form
          className="organizer-card content-start"
          onSubmit={(event) => {
            event.preventDefault()
            submit(actions.manual, new FormData(event.currentTarget))
          }}
        >
          <div className="space-y-0.5">
            <h3>Manual direct reveal</h3>
            <p className="text-xs text-(--organizer-muted)">
              Mark a pending participant after sharing their match outside the app.
            </p>
          </div>
          <input type="hidden" name="draw_id" value={draw} />
          <ParticipantSelect entries={pending} />
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" name="confirmed" value="yes" required />I sent this participant
            their match outside the app.
          </label>
          <button disabled={!pending.length} className="secondary">
            Record manual send
          </button>
        </form>
        <form
          className="organizer-card content-start"
          onSubmit={(event) => {
            event.preventDefault()
            submit(actions.reset, new FormData(event.currentTarget))
          }}
        >
          <div className="space-y-0.5">
            <h3>Reset reveal status</h3>
            <p className="text-xs text-(--organizer-muted)">
              Reset reveal badges without changing pairings or PINs.
            </p>
          </div>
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
