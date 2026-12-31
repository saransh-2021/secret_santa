import { LogOut } from 'lucide-react'
import { BrandMark } from '../../shared/ui/brand-mark'
import { ExchangeStageRail } from '../../shared/ui/exchange-stage-rail'
import { LiveStatusBar } from './live-status'

export function OrganizerHeaderBar({ title, liveStore, onRefresh, busy, onSignOut, stages }) {
  return (
    <header className="organizer-header mx-auto mb-5 w-full max-w-6xl px-1 text-cream sm:px-2">
      <div className="organizer-header-bar">
        <div className="flex min-w-0 items-center gap-3.5">
          <BrandMark compact className="shrink-0" />
          <div className="min-w-0">
            <h1 className="text-3xl text-inherit sm:text-4xl">{title}</h1>
            <p className="text-xs tracking-wide text-[#f3dfc1]/80 sm:text-sm">
              Organizer console · Zero-knowledge encrypted vault
            </p>
          </div>
        </div>
        <div className="organizer-utility-bar">
          <LiveStatusBar store={liveStore} onRefresh={onRefresh} />
          <button
            type="button"
            className="organizer-signout-btn"
            disabled={busy}
            onClick={onSignOut}
          >
            <LogOut className="size-4" aria-hidden="true" />
            Sign out
          </button>
        </div>
      </div>
      <ExchangeStageRail stages={stages} className="mt-4" />
    </header>
  )
}
