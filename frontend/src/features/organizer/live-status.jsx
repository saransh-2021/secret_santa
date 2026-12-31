import { RefreshCw, Radio } from 'lucide-react'
import { useLiveStatus } from './live-store'

function formatUpdated(value) {
  if (!value) return ''
  return new Date(value).toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

export function LiveStatusBar({ store, onRefresh }) {
  const status = useLiveStatus(store)
  const label = status.refreshing
    ? 'Refreshing…'
    : status.connection === 'reconnecting'
      ? 'Reconnecting…'
      : status.connection === 'connecting'
        ? 'Connecting…'
        : status.connection === 'closed'
          ? 'Disconnected'
          : status.lastUpdated
            ? `Live · Updated ${formatUpdated(status.lastUpdated)}`
            : 'Live · Connected'
  return (
    <div className="organizer-live-cluster flex min-w-0 flex-wrap items-center gap-2">
      <span
        className="organizer-live-status inline-flex min-h-9 items-center gap-1.5 px-2.5 text-xs font-semibold"
        title={
          status.sessionSeconds === null
            ? undefined
            : `Session expires in ${status.sessionSeconds} seconds without organizer activity`
        }
        role="status"
      >
        <Radio className="size-3.5" aria-hidden="true" />
        {label}
      </span>
      <button
        type="button"
        className="organizer-refresh-btn secondary min-h-9 px-3 py-1.5 text-xs"
        aria-label="Refresh organizer data"
        disabled={status.refreshing}
        onClick={() => void onRefresh()}
      >
        <RefreshCw
          className={`size-4 ${status.refreshing ? 'animate-spin' : ''}`}
          aria-hidden="true"
        />
        Refresh
      </button>
    </div>
  )
}
