import { memo, useState } from 'react'
import { CheckCircle2, Download, Send, RefreshCw } from 'lucide-react'
import { formatUtcActivity } from '../../../shared/time'
import { StatusPill } from '../../../shared/ui/status-pill'
import {
  CheckInStateSelect,
  checkInPurpose,
  checkInPurposeOptions,
  checkInReturnPage,
  checkInState,
  checkInStates,
  stateForAnswer,
} from '../check-in-status'
import { actions } from '../routes'
import { participantStatus } from '../status'
import { useUpdateHighlight } from '../update-highlight'
const campaigns = {
  invites: 'Invitations',
  reminders: 'Pending reminders',
  dispatch_request: 'Dispatch requests',
  dispatch_reminders: 'Dispatch reminders',
  receipt_request: 'Receipt requests',
  receipt_reminders: 'Receipt reminders',
  unrevealed_fallback: 'Direct reveals',
}
const delivery = { zip: 'zip' }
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

function ManualCheckInForm({ entries, draw, submit }) {
  const [giverId, setGiverId] = useState('')
  const [purpose, setPurpose] = useState(checkInPurpose.dispatch)
  const entry = entries.find((candidate) => candidate.giver_id === giverId)
  const current = entry?.[checkInPurposeOptions[purpose].field] ?? null
  const currentState = stateForAnswer(current)
  return (
    <form
      className="organizer-card content-start"
      onSubmit={(event) => {
        event.preventDefault()
        submit(actions.checkInStatus, new FormData(event.currentTarget))
      }}
    >
      <div className="space-y-0.5">
        <h3>Manual check-in status</h3>
        <p className="text-xs text-(--organizer-muted)">
          Record a participant update received outside the portal.
        </p>
      </div>
      <input type="hidden" name="draw_id" value={draw} />
      <input type="hidden" name="return_to" value={checkInReturnPage.actions} />
      <label>
        Participant for check-in status
        <select
          name="giver_id"
          required
          value={giverId}
          onChange={(event) => setGiverId(event.target.value)}
        >
          <option disabled value="">
            Choose a participant
          </option>
          {entries.map((candidate) => (
            <option key={candidate.giver_id} value={candidate.giver_id}>
              {candidate.giver_name} · {candidate.giver_id}
            </option>
          ))}
        </select>
      </label>
      <label>
        Check-in purpose
        <select name="purpose" value={purpose} onChange={(event) => setPurpose(event.target.value)}>
          {Object.entries(checkInPurposeOptions).map(([value, option]) => (
            <option key={value} value={value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>
      <CheckInStateSelect
        key={`${giverId}:${purpose}`}
        label="New check-in status"
        name="status_value"
        defaultValue={entry ? currentState : checkInState.unanswered}
      />
      <p className="text-xs text-(--organizer-muted)">
        Current: {entry ? checkInStates[currentState] : 'Choose a participant'}
      </p>
      <button className="secondary" disabled={!entry}>
        Save check-in status
      </button>
    </form>
  )
}

export const CampaignResultRow = memo(function CampaignResultRow({
  campaignKind,
  title,
  record,
  providerReady,
  deliveryMode,
  draw,
  submit,
}) {
  const highlightRef = useUpdateHighlight(record)
  const queued = record?.queued_count ?? 0
  const sending = record?.sending_count ?? 0
  const inProgress = queued + sending > 0
  return (
    <li ref={highlightRef} className="py-2.5 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-semibold text-[#3b261f]">{title}</span>
        {!record ? (
          <span className="text-xs text-(--organizer-muted)">Not sent yet</span>
        ) : (
          <StatusPill tone={inProgress ? 'warm' : record.failed.length ? 'rose' : 'good'}>
            {inProgress
              ? sending > 0
                ? `Sending · ${sending} sending · ${queued} pending`
                : `Queued · ${queued} pending`
              : `${record.sent.length} sent`}
            {!inProgress && record.failed.length > 0 ? ` · ${record.failed.length} failed` : ''}
            {record.skipped_count > 0 ? ` · ${record.skipped_count} skipped` : ''}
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
              <span className="font-medium text-wine">Failed: {record.failed.join(', ')}</span>
              <button
                className="secondary min-h-8 px-2.5 py-1 text-xs"
                disabled={!providerReady || inProgress}
                onClick={() => {
                  const form = new FormData()
                  form.set('email_kind', campaignKind)
                  form.set('delivery_mode', deliveryMode)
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
})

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
              Prepare <code>.eml</code> archives or deliver through the available provider.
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
                <option value={data.delivery_mode} disabled={!data.provider_ready}>
                  {data.provider_label}
                </option>
              </select>
            </label>
          </div>
          {data.provider_note && (
            <p className="text-sm text-wine" role="note">
              {data.provider_note}
            </p>
          )}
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
          <button disabled={!draft && !data.provider_ready}>
            {draft ? (
              <>
                <Download />
                Download drafts
              </>
            ) : (
              <>
                <Send />
                {mode === 'queue' ? 'Queue campaign' : 'Send campaign'}
              </>
            )}
          </button>
        </form>
        <div className="space-y-3 border-t border-rule pt-5 lg:border-t-0 lg:border-l lg:pt-0 lg:pl-6">
          <h3>Latest results</h3>
          <ul className="divide-y divide-rule rounded-lg border border-rule bg-cream/45 px-3.5">
            {Object.entries(campaigns).map(([key, title]) => (
              <CampaignResultRow
                key={key}
                campaignKind={key}
                title={title}
                record={data.deliveries[key]}
                providerReady={data.provider_ready}
                deliveryMode={data.delivery_mode}
                draw={draw}
                submit={submit}
              />
            ))}
          </ul>
        </div>
      </section>
      {data.queue?.reviews?.length > 0 && (
        <section
          className="organizer-card space-y-3 border-[#ebbbbb]"
          aria-labelledby="review-title"
        >
          <div>
            <h2 id="review-title">Email outcomes need review</h2>
            <p className="text-sm text-(--organizer-muted)">
              The consumer lost contact after claiming these messages. Confirm only after checking
              Sent Items or provider logs.
            </p>
          </div>
          <ul className="divide-y divide-rule border-y border-rule">
            {data.queue.reviews.map((review) => (
              <ReviewRow
                key={`${review.kind}:${review.giver_id}`}
                review={review}
                draw={draw}
                submit={submit}
              />
            ))}
          </ul>
        </section>
      )}
      {data.worker_stale && (
        <div role="alert" className="organizer-card border-[#ebbbbb] bg-[#fff5f5] text-wine">
          Queued emails are waiting for an active consumer. Start the Apps Script trigger or local
          worker.
        </div>
      )}
      <div className="grid items-start gap-6 lg:grid-cols-3">
        <ManualCheckInForm entries={data.entries} draw={draw} submit={submit} />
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
