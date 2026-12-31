import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { LogOut, ShieldCheck } from 'lucide-react'
import { Snowfall } from '../../app/snowfall'
import { ApiError, UNAUTHORIZED } from '../../shared/api/client'
import { BrandMark } from '../../shared/ui/brand-mark'
import { prefetchOn } from '../../shared/ui/prefetch'
import { SecretInput } from '../../shared/ui/secret-input'
import { Activity } from './activity'
import { Actions } from './campaigns/actions'
import { Dashboard } from './dashboard'
import { Email } from './email'
import { LiveStatusBar } from './live-status'
import { tabFor, useLiveTabUnread } from './live-store'
import { visibleOrganizerTabs } from './permissions'
import { actions, organizerTabs, pages } from './routes'
import { Setup } from './setup'

const Board = lazy(() => import('./reveal-day/board').then((mod) => ({ default: mod.Board })))
const Users = lazy(() => import('./users').then((mod) => ({ default: mod.Users })))
const Editor = lazy(() =>
  import('./pairing-editor/editor').then((mod) => ({ default: mod.Editor })),
)
const Settings = lazy(() => import('./settings').then((mod) => ({ default: mod.Settings })))
const loadingState = (
  <div className="grid min-h-52 place-items-center">
    <p role="status" className="loading-state">
      Loading...
    </p>
  </div>
)

export function useOrganizerLiveSync({
  api,
  applyResult,
  beginRead,
  currentPathRef,
  liveStore,
  login,
  ownsRead,
  path,
  redirectForbidden,
  setLoadError,
  signIn,
}) {
  const [draftStale, setDraftStale] = useState(false)
  const editorDraftRef = useRef(false)
  const settingsDraftRef = useRef(false)
  const backgroundInFlightRef = useRef(new Set())
  const backgroundPendingRef = useRef(new Set())
  useEffect(() => setDraftStale(false), [path])
  const setEditorDraft = useCallback((draft) => {
    editorDraftRef.current = draft
  }, [])
  const setSettingsDraft = useCallback((draft) => {
    settingsDraftRef.current = draft
  }, [])
  const syncActiveTab = useCallback(
    (requestedPath = currentPathRef.current) => {
      if (backgroundInFlightRef.current.has(requestedPath)) {
        backgroundPendingRef.current.add(requestedPath)
        return
      }
      const activeTab = tabFor(requestedPath)
      backgroundInFlightRef.current.add(requestedPath)
      void (async () => {
        try {
          do {
            backgroundPendingRef.current.delete(requestedPath)
            const requestId = beginRead(requestedPath)
            const revisionEpoch = liveStore?.getRevisionEpoch(activeTab) ?? 0
            try {
              const result = await api.read(requestedPath, { background: true })
              if (
                ownsRead(requestedPath, requestId) &&
                revisionEpoch === liveStore?.getRevisionEpoch(activeTab)
              ) {
                applyResult(result, requestedPath, { showNotice: false })
                liveStore?.markUpdated(activeTab)
                setLoadError(undefined)
              } else if (revisionEpoch !== liveStore?.getRevisionEpoch(activeTab)) {
                liveStore?.markUnread(activeTab)
              }
            } catch (refreshError) {
              if (refreshError instanceof ApiError && refreshError.status === UNAUTHORIZED) {
                signIn()
                return
              }
              if (redirectForbidden(refreshError, requestedPath)) return
              if (
                ownsRead(requestedPath, requestId) &&
                revisionEpoch === liveStore?.getRevisionEpoch(activeTab)
              ) {
                liveStore?.markUnread(activeTab)
                if (currentPathRef.current === requestedPath)
                  setLoadError(refreshError.message ?? 'Could not refresh organizer data.')
              }
            }
          } while (
            backgroundPendingRef.current.has(requestedPath) &&
            currentPathRef.current === requestedPath
          )
        } finally {
          backgroundInFlightRef.current.delete(requestedPath)
        }
      })()
    },
    [
      api,
      applyResult,
      beginRead,
      currentPathRef,
      liveStore,
      ownsRead,
      redirectForbidden,
      setLoadError,
      signIn,
    ],
  )
  useEffect(() => {
    if (!liveStore || login) return undefined
    const activeTab = tabFor(path)
    liveStore.setActiveTab(activeTab)
    return liveStore.subscribeUpdates(({ tab: updatedTab }) => {
      if (updatedTab !== activeTab) return
      const hasDraft =
        (activeTab === 'pairing-editor' && editorDraftRef.current) ||
        (activeTab === 'settings' && settingsDraftRef.current)
      if (hasDraft) {
        liveStore.markUnread(activeTab)
        setDraftStale(true)
        return
      }
      setDraftStale(false)
      syncActiveTab(path)
    })
  }, [liveStore, login, path, syncActiveTab])
  return {
    draftStale,
    setDraftStale,
    setEditorDraft,
    setSettingsDraft,
  }
}

export function OrganizerTabButton({
  store,
  tab,
  label,
  active,
  disabled,
  onActivate,
  onPrefetch,
}) {
  const unread = useLiveTabUnread(store, tab)
  return (
    <button
      aria-current={active ? 'page' : undefined}
      aria-label={unread ? `${label}, update available` : undefined}
      disabled={disabled}
      {...prefetchOn(onPrefetch)}
      onClick={onActivate}
    >
      {label}
      {unread && (
        <span className="ml-1 text-[#d94841]" aria-hidden="true">
          •
        </span>
      )}
    </button>
  )
}

export function OrganizerSignIn({ busy, controls, error }) {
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
          Username
          <input required name="username" maxLength={32} autoCapitalize="none" spellCheck={false} />
        </label>
        <label>
          Organizer PIN
          <SecretInput required name="admin_pin" maxLength={128} />
        </label>
        <label>
          Authenticator code
          <input name="totp_code" inputMode="numeric" pattern="[0-9]{6}" maxLength={6} />
        </label>
        {error && <p role="alert">{error.message}</p>}
        <button disabled={busy}>Sign in</button>
      </form>
    </main>
  )
}

export function OrganizerWorkspace({
  activeView,
  busy,
  completeEditor,
  controls,
  draftStale,
  error,
  invalidate,
  liveStore,
  loadError,
  navigate,
  notice,
  openEmail,
  path,
  prefetchTab,
  refresh,
  revision,
  root,
  setEditorDraft,
  setSettingsDraft,
  signIn,
  title,
  viewer,
}) {
  const visibleTabs = new Set(visibleOrganizerTabs(viewer))
  let content
  if (activeView) {
    if (path === pages.board) {
      content = (
        <Board
          data={activeView}
          download={controls.download}
          reload={() => {
            invalidate()
            navigate(path, true)
          }}
        />
      )
    } else if (path === pages.editor) {
      content = (
        <Editor
          key={revision}
          data={activeView}
          signIn={signIn}
          complete={completeEditor}
          onDraftChange={setEditorDraft}
        />
      )
    } else if (path === pages.setup) content = <Setup {...controls} data={activeView} />
    else if (path === pages.email) content = <Email {...controls} data={activeView} />
    else if (path === pages.actions) content = <Actions {...controls} data={activeView} />
    else if (path === pages.users) content = <Users {...controls} data={activeView} />
    else if (path === pages.activity) content = <Activity {...controls} data={activeView} />
    else if (path === pages.settings) {
      content = (
        <Settings
          {...controls}
          data={activeView}
          key={activeView.expected_updated_at}
          onDraftChange={setSettingsDraft}
        />
      )
    } else content = <Dashboard {...controls} data={activeView} onOpenEmail={openEmail} />
  }
  return (
    <main className="organizer min-h-dvh px-3 py-6 sm:px-6 sm:py-9">
      <Snowfall />
      <header className="mx-auto mb-5 flex w-full max-w-6xl items-center gap-3.5 px-1 text-cream sm:px-2">
        <BrandMark compact className="shrink-0" />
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
            {activeView &&
              organizerTabs
                .filter(({ tab }) => visibleTabs.has(tab))
                .map(({ path: url, tab, label }) => (
                  <OrganizerTabButton
                    store={liveStore}
                    tab={tab}
                    label={label}
                    active={path === url}
                    disabled={busy}
                    key={url}
                    onPrefetch={() => prefetchTab(url)}
                    onActivate={() => {
                      if (path === url) return
                      liveStore.activateTab(tab)
                      navigate(root + url)
                    }}
                  />
                ))}
          </nav>
          <div className="flex min-w-0 flex-wrap items-center justify-end gap-2">
            {viewer?.role_label && (
              <span className="rounded-md border border-cream/25 px-2.5 py-1 text-xs">
                {viewer.role_label}
              </span>
            )}
            <LiveStatusBar store={liveStore} onRefresh={refresh} />
            <button
              className="secondary min-h-10 shrink-0 rounded-lg px-3.5 py-2 text-sm"
              disabled={busy}
              onClick={() => controls.submit(actions.logout, new FormData())}
            >
              <LogOut />
              Sign out
            </button>
          </div>
        </div>
        <div className="px-4 py-6 sm:px-6 sm:py-7">
          {(error || loadError) && (
            <p className="mb-5" role="alert">
              {error?.message ?? loadError}
            </p>
          )}
          {draftStale && (
            <p className="mb-5" role="alert">
              {path === pages.editor
                ? 'Live pairing data changed. Refresh when your swap draft is ready to apply.'
                : 'Live settings data changed. Refresh when your settings draft is ready to apply.'}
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
              <Suspense fallback={loadingState}>{content}</Suspense>
            </fieldset>
          )}
        </div>
      </div>
    </main>
  )
}
