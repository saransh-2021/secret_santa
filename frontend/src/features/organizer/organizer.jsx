import { lazy, Suspense } from 'react'
import { Gift, LogOut, ShieldCheck } from 'lucide-react'
import { Snowfall } from '../../app/snowfall'
import { prefetchOn } from '../../shared/ui/prefetch'
import { SecretInput } from '../../shared/ui/secret-input'
import { pages, actions } from './routes'
import { loadBoard, loadEditor, loadSettings, useOrganizer, viewFor } from './use-organizer'
import { Activity } from './activity'
import { Dashboard } from './dashboard'
import { Setup } from './setup'
import { Actions } from './campaigns/actions'

const Board = lazy(() => loadBoard().then((mod) => ({ default: mod.Board })))
const Editor = lazy(() => loadEditor().then((mod) => ({ default: mod.Editor })))
const Settings = lazy(() => loadSettings().then((mod) => ({ default: mod.Settings })))

const loadingState = (
  <div className="grid min-h-52 place-items-center">
    <p role="status" className="loading-state">
      Loading...
    </p>
  </div>
)

export function Organizer({ root, path, revision, login, navigate, signIn }) {
  const { views, notice, loadError, busy, error, controls, invalidate, prefetchTab } = useOrganizer(
    { path, revision, login, navigate, signIn },
  )
  if (login)
    return (
      <main className="public min-h-dvh px-4 pt-20 text-center">
        <Snowfall />
        <form
          aria-busy={busy || undefined}
          className="sheet mx-auto max-w-sm bg-paper p-7"
          autoComplete="off"
          onSubmit={(event) => {
            event.preventDefault()
            controls.submit(pages.overview, new FormData(event.currentTarget))
            event.currentTarget.reset()
          }}
        >
          <ShieldCheck className="mx-auto size-9 text-wine" />
          <h2>Organizer sign in</h2>
          <label>
            Organizer PIN
            <SecretInput required name="admin_pin" maxLength={128} />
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
  const { overview } = views
  const activeView = views[viewFor(path)]
  const title = (activeView?.event ?? overview?.event)?.event_title ?? 'Organizer'
  const links = [
    [pages.overview, 'Overview'],
    [pages.activity, 'Activity'],
    [pages.setup, 'Setup'],
    [pages.actions, 'Actions'],
    [pages.board, 'Reveal day'],
    [pages.editor, 'Pairing editor'],
    [pages.settings, 'Settings'],
  ]
  return (
    <main className="organizer min-h-dvh px-3 py-6 sm:px-6 sm:py-9">
      <Snowfall />
      <header className="mx-auto mb-5 flex w-full max-w-6xl items-center gap-3.5 px-1 text-cream sm:px-2">
        <Gift className="size-7 shrink-0 text-gold sm:size-8" aria-hidden="true" />
        <div className="min-w-0">
          <h1 className="text-3xl text-inherit sm:text-4xl">{title}</h1>
          <p className="text-xs tracking-wide text-[#f3dfc1]/80 sm:text-sm">
            Organizer console · Zero-knowledge encrypted vault
          </p>
        </div>
      </header>
      <div
        aria-busy={busy || undefined}
        className="organizer-shell mx-auto w-full max-w-6xl overflow-hidden"
      >
        <div className="organizer-toolbar flex flex-wrap items-center justify-between gap-2.5 px-4 py-3 sm:px-6">
          <nav aria-label="Organizer" className="organizer-nav gap-2">
            {links.map(([url, label]) => (
              <button
                aria-current={path === url ? 'page' : undefined}
                disabled={busy}
                key={url}
                {...prefetchOn(() => prefetchTab(url))}
                onClick={() => {
                  if (path !== url) navigate(root + url)
                }}
              >
                {label}
              </button>
            ))}
          </nav>
          <button
            className="secondary min-h-10 shrink-0 rounded-lg px-3.5 py-2 text-sm"
            disabled={busy}
            onClick={() => controls.submit(actions.logout, new FormData())}
          >
            <LogOut />
            Sign out
          </button>
        </div>
        <div className="px-4 py-6 sm:px-6 sm:py-7">
          {(error || loadError) && (
            <p className="mb-5" role="alert">
              {error?.message ?? loadError}
            </p>
          )}
          {!activeView && !loadError && loadingState}
          {notice && (
            <p className="mb-5" role="status">
              {notice}
            </p>
          )}
          {activeView && (
            <fieldset disabled={busy} className="min-w-0">
              <Suspense fallback={loadingState}>
                {path === pages.board ? (
                  <Board
                    data={activeView}
                    download={controls.download}
                    reload={() => {
                      invalidate()
                      navigate(path, true)
                    }}
                  />
                ) : path === pages.editor ? (
                  <Editor
                    key={revision}
                    data={activeView}
                    signIn={signIn}
                    complete={(destination) => {
                      invalidate()
                      navigate(destination, true)
                    }}
                  />
                ) : path === pages.setup ? (
                  <Setup {...controls} data={activeView} />
                ) : path === pages.actions ? (
                  <Actions {...controls} data={activeView} />
                ) : path === pages.activity ? (
                  <Activity {...controls} data={activeView} />
                ) : path === pages.settings ? (
                  <Settings {...controls} data={activeView} key={activeView.expected_updated_at} />
                ) : (
                  <Dashboard
                    {...controls}
                    data={activeView}
                    onOpenActivity={() => navigate(root + pages.activity)}
                  />
                )}
              </Suspense>
            </fieldset>
          )}
        </div>
      </div>
    </main>
  )
}
