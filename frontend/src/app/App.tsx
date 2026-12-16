import { useEffect, useState } from 'react'
import { ArrowLeft, Gift as Present, Truck, CalendarDays } from 'lucide-react'
import { Participant } from '../features/participant/portal'
import { Registration } from '../features/registration/registration'
import { Recovery } from '../features/recovery/recovery'
import { ApiError } from '../shared/api/client'
import type { Portal, LinkResult } from '../shared/types/public'
import { useApi } from './providers'
import { routes, type Navigate } from './router'

export function App({
  path,
  token,
  navigate,
}: {
  path: string
  token: string
  navigate: Navigate
}) {
  const api = useApi()
  const [data, setData] = useState<{ portal?: Portal; link?: LinkResult }>()
  const [error, setError] = useState<ApiError>()
  useEffect(() => {
    let current = true
    async function load() {
      if (path === routes.home || path === routes.register)
        return { portal: await api.read<Portal>(path) }
      if (path === routes.dispatch && token)
        return {
          link: await api.submit<LinkResult>(path, new URLSearchParams({ dispatch_token: token })),
        }
      return { link: await api.read<LinkResult>(path) }
    }
    load().then(
      (result) => {
        if (current) setData(result)
      },
      (reason) => {
        if (current) setError(reason)
      },
    )
    return () => {
      current = false
    }
  }, [api, path, token])
  const event = data?.portal?.event ?? data?.link?.event
  return (
    <main className="public min-h-dvh px-4 pt-8 pb-20 text-center sm:pt-14">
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
      <div className="sheet mx-auto max-w-[30rem] rounded-lg border-t-[6px] border-gold bg-paper px-4 py-6 sm:p-8">
        {error && <p role="alert">{error.message}</p>}
        {!data && !error && <p role="status">Loading...</p>}
        {data?.portal &&
          (path === routes.home ? (
            <Participant page={data.portal} navigate={navigate} />
          ) : (
            <Registration page={data.portal} />
          ))}
        {(data?.link || error?.renewable) && (
          <Recovery path={path} token={token} page={data?.link} renewable={error?.renewable} />
        )}
        {path !== routes.home && (
          <button className="link" onClick={() => navigate(routes.home)}>
            <ArrowLeft />
            Back to portal
          </button>
        )}
      </div>
    </main>
  )
}
