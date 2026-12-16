import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { Gift, LogOut, ShieldCheck } from 'lucide-react'
import { useApi, useTask } from '../../app/providers'
import { Snowfall } from '../../app/snowfall'
import { ApiError } from '../../shared/api/client'
import { pages, actions } from './routes'
import { Dashboard } from './dashboard'
import { Setup } from './setup'
import { Actions } from './campaigns/actions'

const loadBoard = () => import('./reveal-day/board')
const loadEditor = () => import('./pairing-editor/editor')
const Board = lazy(() => loadBoard().then((mod) => ({ default: mod.Board })))
const Editor = lazy(() => loadEditor().then((mod) => ({ default: mod.Editor })))

function mergeOverview(previous, incoming) {
  if (!previous || previous.draw_id !== incoming.draw_id) return incoming
  const emails = new Map(previous.entries.map((row) => [row.giver_id, row.giver_email]))
  return {
    ...incoming,
    entries: incoming.entries.map((row) => ({
      ...row,
      giver_email: row.giver_email ?? emails.get(row.giver_id) ?? null,
    })),
    submissions: { ...previous.submissions, ...incoming.submissions },
  }
}

export function Organizer({ root, path, revision, login, navigate, signIn }) {
  const api = useApi()
  const { busy, error, clearError, run } = useTask()
  const [overview, setOverview] = useState()
  const [board, setBoard] = useState()
  const [editor, setEditor] = useState()
  const [notice, setNotice] = useState()
  const [loadError, setLoadError] = useState()
  const overviewRef = useRef()
  const boardRef = useRef()
  const editorRef = useRef()
  const emailsLoadedRef = useRef(false)
  const dirtyRef = useRef(false)
  const submissionsRef = useRef({})
  const pendingRead = useRef(null)
  const applyResult = useCallback((result, sourcePath) => {
    setNotice(result.message)
    if ('pairs' in result) {
      boardRef.current = result
      setBoard(result)
      return
    }
    if ('rows' in result) {
      editorRef.current = result
      setEditor(result)
      return
    }
    if (sourcePath === pages.overview) emailsLoadedRef.current = true
    submissionsRef.current = { ...submissionsRef.current, ...result.submissions }
    setOverview((previous) => {
      const merged = mergeOverview(previous, result)
      overviewRef.current = merged
      return merged
    })
  }, [])
  useEffect(() => {
    if (login) return
    if (path === pages.board) loadBoard()
    else if (path === pages.editor) loadEditor()
    clearError()
    setLoadError(undefined)
    const savedSwap = path === pages.editor && location.search === '?saved=1'
    const needsFetch =
      dirtyRef.current ||
      savedSwap ||
      (path === pages.board
        ? !boardRef.current
        : path === pages.editor
          ? !editorRef.current
          : !overviewRef.current || (path === pages.overview && !emailsLoadedRef.current))
    if (!needsFetch) {
      setNotice(undefined)
      return
    }
    dirtyRef.current = false
    setNotice(undefined)
    let current = true
    const url = savedSwap ? path + location.search : path
    const request = api.read(url).then(
      (result) => {
        if (current) applyResult(result, path)
      },
      (reason) => {
        if (!current) return
        if (reason.status === 401) {
          signIn()
          return
        }
        if (path === pages.board) {
          boardRef.current = undefined
          setBoard(undefined)
        } else if (path === pages.editor) {
          editorRef.current = undefined
          setEditor(undefined)
        } else {
          overviewRef.current = undefined
          setOverview(undefined)
        }
        setLoadError(reason.message)
      },
    )
    pendingRead.current = request
    return () => {
      current = false
      if (pendingRead.current === request) pendingRead.current = null
    }
  }, [api, applyResult, clearError, login, path, revision, signIn])
  const invalidate = () => {
    dirtyRef.current = true
    boardRef.current = undefined
    editorRef.current = undefined
    setBoard(undefined)
    setEditor(undefined)
  }
  const perform = (operation) =>
    void run(async () => {
      try {
        await operation()
      } catch (reason) {
        if (reason instanceof ApiError && !login) {
          if (reason.status === 401) return signIn()
          if (overviewRef.current) {
            try {
              applyResult(await api.read(path), path)
            } catch (refresh) {
              if (refresh instanceof ApiError && refresh.status === 401) return signIn()
              overviewRef.current = undefined
              setOverview(undefined)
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
        if (url !== pages.overview && url !== actions.logout) {
          if (!submissionsRef.current[url] && pendingRead.current) await pendingRead.current
          if (!submissionsRef.current[url]) applyResult(await api.read(path), path)
          const id = submissionsRef.current[url]
          if (id) {
            delete submissionsRef.current[url]
            form.set('submission_id', id)
          }
        }
        const result = await api.submit(url, form)
        if (url === actions.logout) return signIn()
        invalidate()
        navigate(result.destination, true)
      }),
  }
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
  const activeView = path === pages.board ? board : path === pages.editor ? editor : overview
  const title = (activeView?.event ?? overview?.event)?.event_title ?? 'Organizer'
  const links = [
    [pages.overview, 'Overview'],
    [pages.setup, 'Setup'],
    [pages.actions, 'Actions'],
  ]
  if (overview?.board || path === pages.board) links.push([pages.board, 'Reveal day'])
  if (overview?.editor || path === pages.editor) links.push([pages.editor, 'Pairing editor'])
  function prefetchTab(url) {
    if (url === pages.board) {
      loadBoard()
      if (!boardRef.current) api.prime?.(url)
    } else if (url === pages.editor) {
      loadEditor()
      if (!editorRef.current) api.prime?.(url)
    }
  }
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
                onPointerEnter={() => prefetchTab(url)}
                onFocus={() => prefetchTab(url)}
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
          {!activeView && !loadError && (
            <div className="grid min-h-52 place-items-center">
              <p role="status" className="loading-state">
                Loading...
              </p>
            </div>
          )}
          {notice && (
            <p className="mb-5" role="status">
              {notice}
            </p>
          )}
          {activeView && (
            <fieldset disabled={busy} className="min-w-0">
              <Suspense fallback={null}>
                {path === pages.board ? (
                  <Board data={activeView} download={controls.download} />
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
                ) : (
                  <Dashboard {...controls} data={activeView} />
                )}
              </Suspense>
            </fieldset>
          )}
        </div>
      </div>
    </main>
  )
}
