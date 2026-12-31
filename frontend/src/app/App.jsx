import { useEffect, useRef, useState } from 'react'
import { ArrowLeft, Gift as Present, Truck, CalendarDays, PackageCheck } from 'lucide-react'
import { BrandMark } from '../shared/ui/brand-mark'
import { Participant } from '../features/participant/portal'
import { Registration } from '../features/registration/registration'
import { Recovery } from '../features/recovery/recovery'
import { formatUtcActivity } from '../shared/time'
import { prefetchOn } from '../shared/ui/prefetch'
import { StatusPill } from '../shared/ui/status-pill'
import { useApi } from './providers'
import { checkInByPath, linkRouteRequiresToken, routes } from './router'
import { Snowfall } from './snowfall'

const timelineTone = {
  completed: 'good',
  active: 'warm',
  upcoming: 'slate',
  skipped: 'slate',
  blocked: 'rose',
  failed: 'rose',
}

/** Capitalize the server-owned timeline state without deriving product meaning locally. */
function timelineStateLabel(state) {
  return state.charAt(0).toUpperCase() + state.slice(1)
}

export function App({ path, token, revision, navigate }) {
  const api = useApi()
  const [portal, setPortal] = useState()
  const [links, setLinks] = useState({})
  const [error, setError] = useState()
  const [shown, setShown] = useState()
  const [unlocked, setUnlocked] = useState(false)
  const portalRef = useRef()
  const linksRef = useRef({})
  const portalDirtyRef = useRef(false)
  const registerLoadedRef = useRef(false)
  const isPortal = path === routes.home || path === routes.register
  const linkKey = `${path}:${token}`
  const link = links[linkKey]
  const checkIn = checkInByPath(path)
  useEffect(() => {
    setError(undefined)
    if (isPortal && portalRef.current && !portalDirtyRef.current) {
      const hasHomeRoster =
        !portalRef.current.draw_ready || portalRef.current.participants.length > 0
      if (path === routes.home ? hasHomeRoster : registerLoadedRef.current) return
    }
    if (!isPortal && linksRef.current[linkKey] && !(checkIn && token)) return
    let current = true
    async function load() {
      if (isPortal) return { portal: await api.read(path) }
      if (checkIn && token)
        return {
          link: await api.submit(path, new URLSearchParams({ [checkIn.tokenField]: token })),
        }
      if (path === routes.checkInEmail && token)
        return {
          link: await api.submit(path, new URLSearchParams({ check_in_token: token })),
        }
      return { link: await api.read(path) }
    }
    load().then(
      (result) => {
        if (!current) return
        if (result.portal) {
          portalDirtyRef.current = false
          if (path === routes.register || !result.portal.draw_ready)
            registerLoadedRef.current = true
          const merged =
            path === routes.register && portalRef.current?.participants?.length
              ? { ...result.portal, participants: portalRef.current.participants }
              : result.portal
          portalRef.current = merged
          setPortal(merged)
        } else {
          linksRef.current = { ...linksRef.current, [linkKey]: result.link }
          setLinks(linksRef.current)
        }
      },
      (reason) => {
        if (!current) return
        if (isPortal) {
          portalRef.current = undefined
          setPortal(undefined)
        } else {
          const next = { ...linksRef.current }
          delete next[linkKey]
          linksRef.current = next
          setLinks(next)
        }
        setError(reason)
      },
    )
    return () => {
      current = false
    }
  }, [api, checkIn, isPortal, linkKey, path, revision, token])
  const event = portal?.event ?? link?.event
  const primeHome = () => {
    const loaded = portalRef.current
    if (!loaded || portalDirtyRef.current || (loaded.draw_ready && !loaded.participants.length))
      api.prime?.(routes.home)
  }
  function viewOf(page) {
    if (page.path === routes.home || page.path === routes.register) {
      if (!portal) return null
      return page.path === routes.home ? (
        <Participant
          key={page.revision}
          page={portal}
          navigate={navigate}
          onUnlockedChange={setUnlocked}
        />
      ) : (
        <Registration
          key={page.revision}
          page={portal}
          onRegistered={() => {
            portalDirtyRef.current = true
          }}
        />
      )
    }
    const pageLink = links[`${page.path}:${page.token}`]
    const needsToken = linkRouteRequiresToken(page.path) && !page.token
    if (!pageLink && !error?.renewable && !(needsToken && event)) return null
    return (
      <Recovery
        key={`${page.path}:${page.revision}`}
        path={page.path}
        token={page.token}
        page={pageLink}
        renewable={error?.renewable}
      />
    )
  }
  const view = viewOf({ path, token, revision })
  const ready = Boolean(view)
  useEffect(() => {
    if (ready) setShown({ path, token, revision })
  }, [ready, path, token, revision])
  const pending = !view && !error
  // Keep the last page on screen, inert, until the next one has its data.
  const stale = pending && shown ? viewOf(shown) : null
  const sheetSizeClass =
    path === routes.home && unlocked
      ? 'public-sheet-unlocked'
      : path === routes.register || path === routes.checkInEmail
        ? 'public-sheet-medium'
        : 'public-sheet-compact'
  return (
    <main className="public min-h-dvh px-4 pt-8 pb-20 text-center sm:pt-14">
      <Snowfall />
      {stale && <div role="progressbar" aria-label="Loading page" className="page-progress" />}
      <header className="public-header mx-auto w-full max-w-3xl text-cream">
        <BrandMark className="mx-auto" />
        <h1 className="mt-3 mb-6 text-4xl text-inherit sm:text-6xl">
          {event?.event_title ?? 'Secret Santa'}
        </h1>
        {event && (
          <ul className="dates mx-auto mb-7 flex max-w-2xl justify-center text-sm">
            <li>
              <Present />
              Budget <strong>{event.budget_label}</strong>
            </li>
            <li>
              <Truck />
              Dispatch by <strong>{event.dispatch_date_label}</strong>
            </li>
            <li>
              <PackageCheck />
              Arrive by <strong>{event.arrival_date_label}</strong>
            </li>
            <li>
              <CalendarDays />
              Reveal day <strong>{event.reveal_date_label}</strong>
            </li>
          </ul>
        )}
        {portal?.registration_closes_label && (
          <p className="public-registration-cutoff">
            Registration closes {portal.registration_closes_label}
          </p>
        )}
        {portal?.timeline?.length > 0 && (
          <section className="public-timeline" aria-labelledby="public-timeline-title">
            <h2 id="public-timeline-title">Event timeline</h2>
            <ol>
              {portal.timeline.map((step) => (
                <li key={step.milestone} data-state={step.state}>
                  <span className="public-timeline-marker" aria-hidden="true" />
                  <div>
                    <strong>{step.label}</strong>
                    <span>{formatUtcActivity(step.scheduled_at_utc)}</span>
                  </div>
                  <StatusPill tone={timelineTone[step.state] ?? 'slate'}>
                    {timelineStateLabel(step.state)}
                  </StatusPill>
                </li>
              ))}
            </ol>
          </section>
        )}
      </header>
      <div
        className={`sheet public-sheet ${sheetSizeClass} mx-auto w-full bg-paper px-5 py-6 sm:p-8`}
      >
        {error && <p role="alert">{error.message}</p>}
        {pending && !stale && (
          <p role="status" className="loading-state">
            Loading...
          </p>
        )}
        <div className="contents" inert={stale ? true : undefined}>
          {stale ?? view}
        </div>
        {path !== routes.home && (
          <button
            className="link justify-self-center"
            {...prefetchOn(primeHome)}
            onClick={() => navigate(routes.home)}
          >
            <ArrowLeft />
            Back to portal
          </button>
        )}
      </div>
    </main>
  )
}
