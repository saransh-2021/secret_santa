import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useApi, useTask } from '../../app/providers'
import { ApiError, UNAUTHORIZED } from '../../shared/api/client'
import { tabFor } from './live-store'
import { reconcileBoard, reconcileEditor, reconcileOverview } from './live-reconcile'
import { useOrganizerLiveSync } from './organizer-runtime'
import { actions, organizerRouteFor, pages, SAVED_SWAP_QUERY } from './routes'

export const loadBoard = () => import('./reveal-day/board')
export const loadEditor = () => import('./pairing-editor/editor')
export const loadSettings = () => import('./settings')
export const loadUsers = () => import('./users')
const loaders = {
  [pages.board]: loadBoard,
  [pages.editor]: loadEditor,
  [pages.settings]: loadSettings,
  [pages.users]: loadUsers,
}

export function viewFor(path) {
  return organizerRouteFor(path).view
}

export function mergeOverview(previous, incoming) {
  return reconcileOverview(previous, incoming)
}

function mergeSubmissions(previous, incoming) {
  return { ...previous, ...incoming }
}

export function useOrganizer({ root, path, revision, login, navigate, signIn, liveStore }) {
  const api = useApi()
  const { busy, error, clearError, run } = useTask()
  const [views, setViews] = useState({})
  const [notice, setNotice] = useState()
  const [loadError, setLoadError] = useState()
  const currentPathRef = useRef(path)
  currentPathRef.current = path
  const viewsRef = useRef({})
  const emailsLoadedRef = useRef(false)
  const dirtyRef = useRef(false)
  const submissionsRef = useRef({})
  const pendingRead = useRef(null)
  const readSequenceRef = useRef(0)
  const latestReadByViewRef = useRef(new Map())
  const activeView = views[viewFor(path)]
  const viewer =
    activeView?.viewer ??
    views.overview?.viewer ??
    views.board?.viewer ??
    views.users?.viewer ??
    views.settings?.viewer ??
    views.editor?.viewer
  const viewerRef = useRef(viewer)
  viewerRef.current = viewer
  const beginRead = useCallback((readPath) => {
    const requestId = ++readSequenceRef.current
    latestReadByViewRef.current.set(viewFor(readPath), requestId)
    return requestId
  }, [])
  const ownsRead = useCallback(
    (readPath, requestId) => latestReadByViewRef.current.get(viewFor(readPath)) === requestId,
    [],
  )
  const setView = useCallback((key, value) => {
    if (viewsRef.current[key] === value) return
    viewsRef.current = { ...viewsRef.current, [key]: value }
    setViews(viewsRef.current)
  }, [])
  const clearSession = useCallback(() => {
    viewsRef.current = {}
    setViews({})
    submissionsRef.current = {}
    emailsLoadedRef.current = false
    dirtyRef.current = false
    latestReadByViewRef.current.clear()
    pendingRead.current = null
  }, [])
  const clearSessionAndSignIn = useCallback(() => {
    clearSession()
    return signIn()
  }, [clearSession, signIn])
  const redirectForbidden = useCallback(
    (reason, readPath) => {
      const homePath = viewerRef.current?.home_path
      if (reason?.status !== 403 || homePath === undefined || homePath === readPath) return false
      navigate(root + homePath, true)
      return true
    },
    [navigate, root],
  )
  useEffect(() => {
    if (login) clearSession()
  }, [clearSession, login])
  const applyResult = useCallback(
    (result, sourcePath, { showNotice = true } = {}) => {
      if (showNotice) setNotice(result.message)
      const incomingViewer = result.viewer
      const viewerChanged =
        viewerRef.current !== undefined &&
        incomingViewer !== undefined &&
        (viewerRef.current.user_id !== incomingViewer.user_id ||
          viewerRef.current.role !== incomingViewer.role ||
          viewerRef.current.credential_revision !== incomingViewer.credential_revision)
      if (viewerChanged) {
        clearSession()
        viewerRef.current = incomingViewer
      } else if (incomingViewer !== undefined) {
        viewerRef.current = incomingViewer
      }
      if ('pairs' in result) return setView('board', reconcileBoard(viewsRef.current.board, result))
      if ('rows' in result)
        return setView('editor', reconcileEditor(viewsRef.current.editor, result))
      if (sourcePath === pages.settings) {
        submissionsRef.current = mergeSubmissions(submissionsRef.current, result.submissions)
        return setView('settings', result)
      }
      if (sourcePath === pages.users) {
        submissionsRef.current = mergeSubmissions(submissionsRef.current, result.submissions)
        return setView('users', result)
      }
      if (sourcePath === pages.overview || sourcePath === pages.email)
        emailsLoadedRef.current = true
      submissionsRef.current = mergeSubmissions(submissionsRef.current, result.submissions)
      setView('overview', reconcileOverview(viewsRef.current.overview, result))
    },
    [clearSession, setView],
  )
  const { draftStale, setDraftStale, setEditorDraft, setSettingsDraft } = useOrganizerLiveSync({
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
    signIn: clearSessionAndSignIn,
  })
  useEffect(() => {
    if (login) return
    loaders[path]?.()
    clearError()
    setLoadError(undefined)
    setNotice(undefined)
    const key = viewFor(path)
    const activeTab = tabFor(path)
    const savedSwap = path === pages.editor && location.search === SAVED_SWAP_QUERY
    if (liveStore?.isUnread(activeTab)) liveStore.activateTab(activeTab)
    const foregroundRefresh = liveStore?.consumeForegroundRefresh(activeTab) ?? false
    const needsFetch =
      foregroundRefresh ||
      dirtyRef.current ||
      savedSwap ||
      !viewsRef.current[key] ||
      ((path === pages.overview || path === pages.email) && !emailsLoadedRef.current)
    if (!needsFetch) return
    dirtyRef.current = false
    let current = true
    const requestId = beginRead(path)
    const request = api
      .read(
        savedSwap ? path + location.search : path,
        foregroundRefresh ? { fresh: true } : undefined,
      )
      .then(
        (result) => {
          if (current && ownsRead(path, requestId)) {
            applyResult(result, path)
            if (foregroundRefresh) {
              liveStore?.markUpdated(activeTab)
              setDraftStale(false)
            }
          } else if (foregroundRefresh) {
            liveStore?.markUnread(activeTab)
          }
        },
        (reason) => {
          if (!current) return
          if (reason.status === UNAUTHORIZED) return clearSessionAndSignIn()
          if (redirectForbidden(reason, path)) return
          setView(key, undefined)
          setLoadError(reason.message)
        },
      )
    pendingRead.current = request
    return () => {
      current = false
      if (pendingRead.current === request) pendingRead.current = null
    }
  }, [
    api,
    applyResult,
    beginRead,
    clearError,
    liveStore,
    login,
    ownsRead,
    clearSessionAndSignIn,
    path,
    redirectForbidden,
    revision,
    setDraftStale,
    setView,
  ])
  const invalidate = useCallback(() => {
    dirtyRef.current = true
    viewsRef.current = { overview: viewsRef.current.overview }
    setViews(viewsRef.current)
  }, [])
  const perform = useCallback(
    (operation) =>
      void run(async () => {
        try {
          await operation()
        } catch (reason) {
          if (reason instanceof ApiError && !login) {
            if (reason.status === UNAUTHORIZED) return clearSessionAndSignIn()
            if (redirectForbidden(reason, path)) return
            if (viewsRef.current.overview) {
              try {
                const requestId = beginRead(path)
                const refreshed = await api.read(path)
                if (ownsRead(path, requestId) && currentPathRef.current === path)
                  applyResult(refreshed, path)
              } catch (refresh) {
                if (refresh instanceof ApiError && refresh.status === UNAUTHORIZED)
                  return clearSessionAndSignIn()
                if (redirectForbidden(refresh, path)) return
                setView('overview', undefined)
                setLoadError('Could not refresh. Check the result before retrying.')
              }
            }
          }
          throw reason
        }
      }),
    [
      api,
      applyResult,
      beginRead,
      clearSessionAndSignIn,
      login,
      ownsRead,
      path,
      redirectForbidden,
      run,
      setView,
    ],
  )
  const download = useCallback(
    (url, form) => perform(() => api.download(url, form)),
    [api, perform],
  )
  const submit = useCallback(
    (url, form) =>
      perform(async () => {
        if (url !== pages.overview && url !== actions.logout) {
          if (!submissionsRef.current[url] && pendingRead.current) await pendingRead.current
          if (!submissionsRef.current[url]) {
            const requestId = beginRead(path)
            const result = await api.read(path)
            submissionsRef.current = mergeSubmissions(submissionsRef.current, result.submissions)
            if (ownsRead(path, requestId)) applyResult(result, path)
          }
          const id = submissionsRef.current[url]
          if (id) {
            delete submissionsRef.current[url]
            form.set('submission_id', id)
          }
        }
        const result = await api.submit(url, form)
        if (url === actions.logout) return clearSessionAndSignIn()
        invalidate()
        navigate(result.destination, true)
      }),
    [
      api,
      applyResult,
      beginRead,
      clearSessionAndSignIn,
      invalidate,
      navigate,
      ownsRead,
      path,
      perform,
    ],
  )
  const controls = useMemo(() => ({ busy, download, submit }), [busy, download, submit])
  const refresh = useCallback(async () => {
    liveStore?.setRefreshing(true)
    const requestedPath = path
    const requestId = beginRead(requestedPath)
    try {
      const result = await api.read(requestedPath, { fresh: true })
      if (ownsRead(requestedPath, requestId) && currentPathRef.current === requestedPath) {
        applyResult(result, requestedPath)
        liveStore?.markUpdated(tabFor(requestedPath))
        setDraftStale(false)
        setLoadError(undefined)
      }
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === UNAUTHORIZED)
        return clearSessionAndSignIn()
      if (redirectForbidden(reason, requestedPath)) return
      if (ownsRead(requestedPath, requestId) && currentPathRef.current === requestedPath)
        setLoadError(reason.message ?? 'Could not refresh organizer data.')
    } finally {
      liveStore?.setRefreshing(false)
    }
  }, [
    api,
    applyResult,
    beginRead,
    clearSessionAndSignIn,
    liveStore,
    ownsRead,
    path,
    redirectForbidden,
    setDraftStale,
  ])
  const prefetchTab = useCallback(
    (url) => {
      const load = loaders[url]
      if (!load) return
      load()
      if (!viewsRef.current[viewFor(url)]) api.prime?.(url)
    },
    [api],
  )
  return {
    views,
    notice,
    loadError,
    draftStale,
    busy,
    error,
    viewer,
    controls,
    invalidate,
    prefetchTab,
    refresh,
    setEditorDraft,
    setSettingsDraft,
  }
}
