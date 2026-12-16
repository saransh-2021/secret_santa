import { useEffect, useState } from 'react'
import { Gift, LogOut, ShieldCheck } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { ApiError } from '../../shared/api/client'
import { pages, actions } from './routes'
import { Dashboard } from './dashboard'
import { Setup } from './setup'
import { Actions } from './campaigns/actions'
import { Board } from './reveal-day/board'
import { Editor } from './pairing-editor/editor'
export function Organizer({ root, path, login, navigate, signIn }) {
  const api = useApi()
  const { busy, error, run } = useTask()
  const [data, setData] = useState()
  const overview = data && 'entries' in data ? data : undefined
  const [loadError, setLoadError] = useState()
  useEffect(() => {
    if (login) return
    let current = true
    const url =
      path === pages.editor && location.search === '?saved=1' ? path + location.search : path
    api.read(url).then(
      (result) => {
        if (current) setData(result)
      },
      (reason) => {
        if (!current) return
        if (reason.status === 401) signIn()
        else setLoadError(reason.message)
      },
    )
    return () => {
      current = false
    }
  }, [api, path, login, signIn])
  const perform = (operation) =>
    void run(async () => {
      try {
        await operation()
      } catch (reason) {
        if (reason instanceof ApiError && !login) {
          if (reason.status === 401) return signIn()
          if (overview) {
            try {
              setData(await api.read(path))
            } catch (refresh) {
              if (refresh instanceof ApiError && refresh.status === 401) return signIn()
              setData(undefined)
              setLoadError('Could not refresh. Check the result before retrying.')
            }
          }
        }
        throw reason
      }
    })
  const controls = {
    busy,
    download: (url, form) => perform(() => api.download(url, form)),
    submit: (url, form) =>
      perform(async () => {
        const id = overview?.submissions[url]
        if (id) form.set('submission_id', id)
        const result = await api.submit(url, form)
        if (url === actions.logout) return signIn()
        navigate(result.destination, true)
      }),
  }
  if (login)
    return (
      <main className="public min-h-dvh px-4 pt-20 text-center">
        <form
          className="sheet mx-auto max-w-sm rounded-lg border-t-4 border-gold bg-paper p-7"
          autoComplete="off"
          onSubmit={(event) => {
            event.preventDefault()
            controls.submit(pages.overview, new FormData(event.currentTarget))
            event.currentTarget.reset()
          }}
        >
          <ShieldCheck className="mx-auto size-10 text-pine" />
          <h2>Organizer sign in</h2>
          <label>
            Organizer PIN
            <input required name="admin_pin" type="password" maxLength={128} />
          </label>
          <label>
            Authenticator code
            <input required name="totp_code" inputMode="numeric" pattern="[0-9]{6}" maxLength={6} />
          </label>
          {error && <p role="alert">{error.message}</p>}
          <button disabled={busy}>Sign in</button>
        </form>
      </main>
    )
  const links = [
    [pages.overview, 'Overview'],
    [pages.setup, 'Setup'],
    [pages.actions, 'Actions'],
  ]
  if (overview?.board || path === pages.board) links.push([pages.board, 'Reveal day'])
  if (overview?.editor || path === pages.editor) links.push([pages.editor, 'Pairing editor'])
  return (
    <main className="organizer min-h-dvh bg-paper">
      <header className="bg-pine text-cream">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-5 py-4">
          <h1 className="flex items-center gap-3 text-2xl text-inherit">
            <Gift />
            {data?.event?.event_title ?? 'Organizer'}
          </h1>
          <button
            className="border-cream bg-transparent"
            disabled={busy}
            onClick={() => controls.submit(actions.logout, new FormData())}
          >
            <LogOut />
            Sign out
          </button>
        </div>
      </header>
      <div className="mx-auto max-w-7xl px-5 pb-16">
        <nav className="mb-6 gap-1 border-b border-rule py-2">
          {links.map(([url, label]) => (
            <button
              className={path === url ? '' : 'bg-transparent text-pine hover:bg-cream'}
              disabled={busy}
              key={url}
              onClick={() => navigate(root + url)}
            >
              {label}
            </button>
          ))}
        </nav>
        {(error || loadError) && (
          <p className="mb-5" role="alert">
            {error?.message ?? loadError}
          </p>
        )}
        {!data && !loadError && <p role="status">Loading...</p>}
        {data?.message && (
          <p className="mb-5" role="status">
            {data.message}
          </p>
        )}
        {data && (
          <fieldset disabled={busy} className="min-w-0">
            {'pairs' in data ? (
              <Board data={data} download={controls.download} />
            ) : 'rows' in data ? (
              <Editor
                data={data}
                signIn={signIn}
                complete={(destination) => navigate(destination, true)}
              />
            ) : path === pages.setup ? (
              <Setup {...controls} data={data} />
            ) : path === pages.actions ? (
              <Actions {...controls} data={data} />
            ) : (
              <Dashboard {...controls} data={data} />
            )}
          </fieldset>
        )}
      </div>
    </main>
  )
}
