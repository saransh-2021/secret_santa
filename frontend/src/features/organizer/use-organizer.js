import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useApi, useTask } from '../../app/providers'
import { ApiError, UNAUTHORIZED } from '../../shared/api/client'
import { tabFor } from './live-store'
import { reconcileBoard, reconcileEditor, reconcileOverview } from './live-reconcile'
import { actions, pages, SAVED_SWAP_QUERY } from './routes'

export const loadBoard = () => import('./reveal-day/board')
export const loadEditor = () => import('./pairing-editor/editor')
export const loadSettings = () => import('./settings')
const loaders = {
  [pages.board]: loadBoard,
  [pages.editor]: loadEditor,
  [pages.settings]: loadSettings,
}

export function viewFor(path) {
  if (path === pages.board) return 'board'
  if (path === pages.editor) return 'editor'
  if (path === pages.settings) return 'settings'
  return 'overview'
}

export function mergeOverview(previous, incoming) {
  return reconcileOverview(previous, incoming)
}

export function useOrganizer({ path, revision, login, navigate, signIn, liveStore }) {
  const api = useApi()
  const { busy, error, clearError, run } = useTask()
  const [views, setViews] = useState({})
  const [notice, setNotice] = useState()
  const [loadError, setLoadError] = useState()
  const [draftStale, setDraftStale] = useState(false)
  const editorDraftRef = useRef(false)
  const settingsDraftRef = useRef(false)
  const currentPathRef = useRef(path)
  currentPathRef.current = path
  const viewsRef = useRef({})
  const emailsLoadedRef = useRef(false)
  const dirtyRef = useRef(false)
  const submissionsRef = useRef({})
  const pendingRead = useRef(null)
  const readSequenceRef = useRef(0)
  const latestReadByViewRef = useRef(new Map())
  const beginRead = useCallback((readPath) => {
    const requestId = ++readSequenceRef.current
    latestReadByViewRef.current.set(viewFor(readPath), requestId)
    return requestId
  }, [])
  const ownsRead = useCallback(
    (readPath, requestId) => latestReadByViewRef.current.get(viewFor(readPath)) === requestId,
    [],
  )
  useEffect(() => setDraftStale(false), [path])
  const setView = useCallback((key, value) => {
    if (viewsRef.current[key] === value) return
    viewsRef.current = { ...viewsRef.current, [key]: value }
    setViews(viewsRef.current)
  }, [])
  const applyResult = useCallback(
    (result, sourcePath, { showNotice = true } = {}) => {
      if (showNotice) setNotice(result.message)
      if ('pairs' in result) return setView('board', reconcileBoard(viewsRef.current.board, result))
      if ('rows' in result)
        return setView('editor', reconcileEditor(viewsRef.current.editor, result))
      if (sourcePath === pages.settings) {
        submissionsRef.current = { ...submissionsRef.current, ...result.submissions }
        return setView('settings', result)
      }
      if (sourcePath === pages.overview || sourcePath === pages.activity)
        emailsLoadedRef.current = true
      submissionsRef.current = { ...submissionsRef.current, ...result.submissions }
      setView('overview', reconcileOverview(viewsRef.current.overview, result))
    },
    [setView],
  )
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
      ((path === pages.overview || path === pages.activity) && !emailsLoadedRef.current)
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
          if (reason.status === UNAUTHORIZED) return signIn()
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
    path,
    revision,
    setView,
    signIn,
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
            if (reason.status === UNAUTHORIZED) return signIn()
            if (viewsRef.current.overview) {
              try {
                const requestId = beginRead(path)
                const refreshed = await api.read(path)
                if (ownsRead(path, requestId) && currentPathRef.current === path)
                  applyResult(refreshed, path)
              } catch (refresh) {
                if (refresh instanceof ApiError && refresh.status === UNAUTHORIZED) return signIn()
                setView('overview', undefined)
                setLoadError('Could not refresh. Check the result before retrying.')
              }
            }
          }
          throw reason
        }
      }),
    [api, applyResult, beginRead, login, ownsRead, path, run, setView, signIn],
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
            submissionsRef.current = { ...submissionsRef.current, ...result.submissions }
            if (ownsRead(path, requestId)) applyResult(result, path)
          }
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
    [api, applyResult, beginRead, invalidate, navigate, ownsRead, path, perform, signIn],
  )
  const controls = useMemo(() => ({ busy, download, submit }), [busy, download, submit])
  const setEditorDraft = useCallback((draft) => {
    editorDraftRef.current = draft
  }, [])
  const setSettingsDraft = useCallback((draft) => {
    settingsDraftRef.current = draft
  }, [])
  const backgroundInFlightRef = useRef(new Set())
  const backgroundPendingRef = useRef(new Set())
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
    [api, applyResult, beginRead, liveStore, ownsRead, signIn],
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
      if (reason instanceof ApiError && reason.status === UNAUTHORIZED) return signIn()
      if (ownsRead(requestedPath, requestId) && currentPathRef.current === requestedPath)
        setLoadError(reason.message ?? 'Could not refresh organizer data.')
    } finally {
      liveStore?.setRefreshing(false)
    }
  }, [api, applyResult, beginRead, liveStore, ownsRead, path, signIn])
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
    controls,
    invalidate,
    prefetchTab,
    refresh,
    setEditorDraft,
    setSettingsDraft,
  }
}
