import { memo } from 'react'
import { RefreshCw } from 'lucide-react'
import { formatUtcActivity } from '../../../shared/time'
import { StatusPill } from '../../../shared/ui/status-pill'
import { actions } from '../routes'
import { useUpdateHighlight } from '../update-highlight'
import { campaignTitles } from './constants'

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

export function CampaignResults({ data, submit }) {
  return (
    <div className="space-y-3 border-t border-rule pt-5 lg:border-t-0 lg:border-l lg:pt-0 lg:pl-6">
      <h3>Latest results</h3>
      <ul className="divide-y divide-rule rounded-lg border border-rule bg-cream/45 px-3.5">
        {Object.entries(campaignTitles).map(([key, title]) => (
          <CampaignResultRow
            key={key}
            campaignKind={key}
            title={data.campaign_labels?.[key] ?? title}
            record={data.deliveries[key]}
            providerReady={data.provider_ready}
            deliveryMode={data.delivery_mode}
            draw={data.draw_id}
            submit={submit}
          />
        ))}
      </ul>
    </div>
  )
}
