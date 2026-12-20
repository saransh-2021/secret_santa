import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useApi, useTask } from '../../app/providers'
import { ApiError, UNAUTHORIZED } from '../../shared/api/client'
import { reconcileBoard, reconcileEditor, reconcileOverview } from './live-reconcile'
import { actions, pages, SAVED_SWAP_QUERY } from './routes'

export const loadBoard = () => import('./reveal-day/board')
export const loadEditor = () => import('./pairing-editor/editor')
const loaders = { [pages.board]: loadBoard, [pages.editor]: loadEditor }

export function viewFor(path) {
  if (path === pages.board) return 'board'
  if (path === pages.editor) return 'editor'
  return 'overview'
}

export function mergeOverview(previous, incoming) {
  return reconcileOverview(previous, incoming)
}

export function useOrganizer({ path, revision, login, navigate, signIn }) {
  const api = useApi()
  const { busy, error, clearError, run } = useTask()
  const [views, setViews] = useState({})
  const [notice, setNotice] = useState()
  const [loadError, setLoadError] = useState()
  const viewsRef = useRef({})
  const emailsLoadedRef = useRef(false)
  const dirtyRef = useRef(false)
  const submissionsRef = useRef({})
  const pendingRead = useRef(null)
  const setView = useCallback((key, value) => {
    if (viewsRef.current[key] === value) return
    viewsRef.current = { ...viewsRef.current, [key]: value }
    setViews(viewsRef.current)
  }, [])
  const applyResult = useCallback(
    (result, sourcePath) => {
      setNotice(result.message)
      if ('pairs' in result) return setView('board', reconcileBoard(viewsRef.current.board, result))
      if ('rows' in result)
        return setView('editor', reconcileEditor(viewsRef.current.editor, result))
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
    const savedSwap = path === pages.editor && location.search === SAVED_SWAP_QUERY
    const needsFetch =
      dirtyRef.current ||
      savedSwap ||
      !viewsRef.current[key] ||
      ((path === pages.overview || path === pages.activity) && !emailsLoadedRef.current)
    if (!needsFetch) return
    dirtyRef.current = false
    let current = true
    const request = api.read(savedSwap ? path + location.search : path).then(
      (result) => {
        if (current) applyResult(result, path)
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
  }, [api, applyResult, clearError, login, path, revision, setView, signIn])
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
                applyResult(await api.read(path), path)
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
    [api, applyResult, login, path, run, setView, signIn],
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
    [api, applyResult, invalidate, navigate, path, perform, signIn],
  )
  const controls = useMemo(() => ({ busy, download, submit }), [busy, download, submit])
  const prefetchTab = useCallback(
    (url) => {
      const load = loaders[url]
      if (!load) return
      load()
      if (!viewsRef.current[viewFor(url)]) api.prime?.(url)
    },
    [api],
  )
  return { views, notice, loadError, busy, error, controls, invalidate, prefetchTab }
}
