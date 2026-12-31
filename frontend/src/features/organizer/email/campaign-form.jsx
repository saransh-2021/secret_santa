import { useEffect, useState } from 'react'
import { Download, Send } from 'lucide-react'
import { followupCampaignKinds, hasPermission, organizerPermission } from '../permissions'
import { actions } from '../routes'
import {
  campaignTitles,
  dispatchCampaignKinds,
  emailCampaignKind,
  emailDeliveryMode,
  receiptCampaignKinds,
} from './constants'

export function CampaignForm({ data, submit, download }) {
  const canSendAll = hasPermission(data.viewer, organizerPermission.sendAllCampaigns)
  const canDownloadDrafts = hasPermission(data.viewer, organizerPermission.downloadCampaignDrafts)
  const allowedKinds = canSendAll ? Object.values(emailCampaignKind) : followupCampaignKinds
  const [kind, setKind] = useState(
    canSendAll ? emailCampaignKind.invites : emailCampaignKind.reminders,
  )
  const [mode, setMode] = useState(canDownloadDrafts ? emailDeliveryMode.zip : data.delivery_mode)
  useEffect(() => {
    if (!allowedKinds.includes(kind)) setKind(allowedKinds[0])
  }, [allowedKinds, kind])
  useEffect(() => {
    if (!canDownloadDrafts && mode === emailDeliveryMode.zip) setMode(data.delivery_mode)
  }, [canDownloadDrafts, data.delivery_mode, mode])
  const draft = mode === emailDeliveryMode.zip
  const receipt = receiptCampaignKinds.includes(kind)
  const receiptOpened = receiptCampaignKinds.some(
    (receiptKind) => data.deliveries[receiptKind]?.sent.length > 0,
  )
  const gateBlocked =
    receipt &&
    !receiptOpened &&
    (data.counts.dispatched_yes_count ?? 0) < data.receipt_required_dispatched

  return (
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
          <select name="email_kind" value={kind} onChange={(event) => setKind(event.target.value)}>
            {Object.entries(campaignTitles)
              .filter(([key]) => allowedKinds.includes(key))
              .map(([key, title]) => (
                <option key={key} value={key}>
                  {data.campaign_labels?.[key] ?? title}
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
            {canDownloadDrafts && (
              <option value={emailDeliveryMode.zip}>Download drafts (.zip)</option>
            )}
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
      {(dispatchCampaignKinds.includes(kind) || receipt) && (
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
          {canSendAll && (
            <label className="mt-2 flex items-center gap-2">
              <input type="checkbox" name="force_early" />
              Send early anyway
            </label>
          )}
        </div>
      )}
      {kind === emailCampaignKind.reminders && (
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
            {mode === emailDeliveryMode.queue ? 'Queue campaign' : 'Send campaign'}
          </>
        )}
      </button>
    </form>
  )
}
