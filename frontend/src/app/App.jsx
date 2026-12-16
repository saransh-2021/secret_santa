import { useEffect, useRef, useState } from 'react'
import { ArrowLeft, Gift as Present, Truck, CalendarDays } from 'lucide-react'
import { Participant } from '../features/participant/portal'
import { Registration } from '../features/registration/registration'
import { Recovery } from '../features/recovery/recovery'
import { useApi } from './providers'
import { routes } from './router'
import { Snowfall } from './snowfall'
export function App({ path, token, revision, navigate }) {
  const api = useApi()
  const [portal, setPortal] = useState()
  const [links, setLinks] = useState({})
  const [error, setError] = useState()
  const portalRef = useRef()
  const linksRef = useRef({})
  const portalDirtyRef = useRef(false)
  const registerLoadedRef = useRef(false)
  const isPortal = path === routes.home || path === routes.register
  const linkKey = `${path}:${token}`
  const link = links[linkKey]
  const missingToken = (path === routes.dispatch || path === routes.recover) && !token
  useEffect(() => {
    setError(undefined)
    if (isPortal && portalRef.current && !portalDirtyRef.current) {
      const hasHomeRoster = !portalRef.current.draw_ready || portalRef.current.participants.length > 0
      if (path === routes.home ? hasHomeRoster : registerLoadedRef.current) return
    }
    if (!isPortal && linksRef.current[linkKey] && !(path === routes.dispatch && token)) return
    let current = true
    async function load() {
      if (isPortal) return { portal: await api.read(path) }
      if (path === routes.dispatch && token)
        return {
          link: await api.submit(path, new URLSearchParams({ dispatch_token: token })),
        }
      return { link: await api.read(path) }
    }
    load().then(
      (result) => {
        if (!current) return
        if (result.portal) {
          portalDirtyRef.current = false
          if (path === routes.register || !result.portal.draw_ready) registerLoadedRef.current = true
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
  }, [api, isPortal, linkKey, path, revision, token])
  const event = portal?.event ?? link?.event
  const showRecovery =
    !isPortal && (Boolean(link) || Boolean(error?.renewable) || (missingToken && Boolean(event)))
  const pending = isPortal ? !portal && !error : !showRecovery && !error
  return (
    <main className="public min-h-dvh px-4 pt-8 pb-20 text-center sm:pt-14">
      <Snowfall />
      <header className="mx-auto max-w-3xl text-cream">
        <div className="ribbon flex items-center justify-center gap-5 text-3xl text-[#ffe1a0]">
          <Present aria-hidden="true" />
        </div>
        <h1 className="mt-3 mb-6 text-4xl text-inherit sm:text-6xl">
          {event?.event_title ?? 'Secret Santa'}
        </h1>
        {event && (
          <ul className="dates mx-auto mb-8 flex max-w-xl justify-center text-sm">
            <li>
              <Present />
              Budget <strong>{event.budget_label}</strong>
            </li>
            <li>
              <Truck />
              Ship by <strong>{event.dispatch_date_label}</strong>
            </li>
            <li>
              <CalendarDays />
              Reveal <strong>{event.reveal_date_label}</strong>
            </li>
          </ul>
        )}
      </header>
      <div className="sheet mx-auto max-w-[30rem] bg-paper px-5 py-6 sm:p-8">
        {error && <p role="alert">{error.message}</p>}
        {pending && (
          <p role="status" className="loading-state">
            Loading...
          </p>
        )}
        {isPortal &&
          portal &&
          (path === routes.home ? (
            <Participant key={revision} page={portal} navigate={navigate} />
          ) : (
            <Registration
              key={revision}
              page={portal}
              onRegistered={() => {
                portalDirtyRef.current = true
              }}
            />
          ))}
        {showRecovery && (
          <Recovery
            key={`${path}:${revision}`}
            path={path}
            token={token}
            page={link}
            renewable={error?.renewable}
          />
        )}
        {path !== routes.home && (
          <button
            className="link justify-self-center"
            onPointerEnter={() => {
              if (
                !portalRef.current ||
                portalDirtyRef.current ||
                (portalRef.current.draw_ready && !portalRef.current.participants.length)
              )
                api.prime?.(routes.home)
            }}
            onFocus={() => {
              if (
                !portalRef.current ||
                portalDirtyRef.current ||
                (portalRef.current.draw_ready && !portalRef.current.participants.length)
              )
                api.prime?.(routes.home)
            }}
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
