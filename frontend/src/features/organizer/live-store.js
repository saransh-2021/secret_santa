import { useCallback, useSyncExternalStore } from 'react'
import { pages } from './routes'

export function tabFor(path) {
  if (path === pages.activity) return 'activity'
  if (path === pages.setup) return 'setup'
  if (path === pages.email) return 'email'
  if (path === pages.actions) return 'actions'
  if (path === pages.settings) return 'settings'
  if (path === pages.board) return 'pairings'
  if (path === pages.editor) return 'pairing-editor'
  return 'overview'
}

function parseFrame(event) {
  return JSON.parse(event.data)
}

export function createOrganizerLiveStore({
  url,
  activeTab = 'overview',
  signIn,
  reconnectDelayMs = 1000,
  maxReconnectDelayMs = 30000,
}) {
  let stopped = true
  let source
  let reconnectTimer
  let reconnectAttempt = 0
  let currentTab = activeTab
  let knownRevisions
  const revisionEpochs = {}
  let status = {
    connection: 'connecting',
    refreshing: false,
    serverTime: null,
    lastUpdated: null,
    sessionSeconds: null,
  }
  const unreadTabs = new Set()
  const pendingForegroundTabs = new Set()
  const statusListeners = new Set()
  const tabListeners = new Map()
  const updateListeners = new Set()

  const notifyStatus = () => statusListeners.forEach((listener) => listener())
  const notifyTab = (tab) => tabListeners.get(tab)?.forEach((listener) => listener())
  const updateStatus = (change) => {
    status = { ...status, ...change }
    notifyStatus()
  }

  function markUnread(tab) {
    if (unreadTabs.has(tab)) return
    unreadTabs.add(tab)
    notifyTab(tab)
  }

  function clearTab(tab) {
    if (!unreadTabs.delete(tab)) return
    notifyTab(tab)
  }

  function processRevisions(revisions) {
    const changedTabs = []
    for (const [tab, revision] of Object.entries(revisions ?? {})) {
      if (knownRevisions?.[tab] === revision) continue
      changedTabs.push(tab)
    }
    knownRevisions = { ...(knownRevisions ?? {}), ...(revisions ?? {}) }
    changedTabs.forEach((tab) => {
      revisionEpochs[tab] = (revisionEpochs[tab] ?? 0) + 1
      if (tab === currentTab) {
        updateListeners.forEach((listener) => listener({ tab }))
      } else {
        markUnread(tab)
      }
    })
  }

  function handleSnapshot(event) {
    const payload = parseFrame(event)
    const revisions = payload.revisions ?? {}
    if (knownRevisions) processRevisions(revisions)
    else {
      knownRevisions = { ...revisions }
      updateListeners.forEach((listener) => listener({ tab: currentTab }))
    }
    reconnectAttempt = 0
    updateStatus({
      connection: 'live',
      serverTime: payload.server_time ?? null,
      lastUpdated: status.lastUpdated ?? payload.server_time ?? null,
      sessionSeconds: payload.session_seconds ?? null,
    })
  }

  function handleUpdate(event) {
    const payload = parseFrame(event)
    processRevisions(payload.revisions ?? {})
    updateStatus({
      serverTime: payload.server_time ?? status.serverTime,
      sessionSeconds: payload.session_seconds ?? status.sessionSeconds,
    })
  }

  function handleHeartbeat(event) {
    const payload = parseFrame(event)
    updateStatus({
      serverTime: payload.server_time ?? status.serverTime,
      sessionSeconds: payload.session_seconds ?? status.sessionSeconds,
    })
  }

  function closeSource() {
    source?.removeEventListener('snapshot', handleSnapshot)
    source?.removeEventListener('update', handleUpdate)
    source?.removeEventListener('heartbeat', handleHeartbeat)
    source?.removeEventListener('unavailable', handleUnavailable)
    source?.removeEventListener('session-expired', handleSessionExpired)
    source?.removeEventListener('error', handleError)
    source?.close()
    source = undefined
  }

  function scheduleReconnect() {
    if (stopped || reconnectTimer) return
    closeSource()
    const delay = Math.min(reconnectDelayMs * 2 ** reconnectAttempt, maxReconnectDelayMs)
    reconnectAttempt++
    updateStatus({ connection: 'reconnecting' })
    reconnectTimer = setTimeout(() => {
      reconnectTimer = undefined
      connect()
    }, delay)
  }

  function handleUnavailable() {
    scheduleReconnect()
  }

  function handleError() {
    scheduleReconnect()
  }

  function handleSessionExpired() {
    stopped = true
    clearTimeout(reconnectTimer)
    reconnectTimer = undefined
    closeSource()
    updateStatus({ connection: 'closed', refreshing: false, sessionSeconds: 0 })
    signIn()
  }

  function connect() {
    if (stopped) return
    const nextSource = new EventSource(url)
    source = nextSource
    if (reconnectAttempt > 0) updateStatus({ connection: 'reconnecting' })
    nextSource.addEventListener('snapshot', handleSnapshot)
    nextSource.addEventListener('update', handleUpdate)
    nextSource.addEventListener('heartbeat', handleHeartbeat)
    nextSource.addEventListener('unavailable', handleUnavailable)
    nextSource.addEventListener('session-expired', handleSessionExpired)
    nextSource.addEventListener('error', handleError)
  }

  return {
    start() {
      if (!stopped) return
      stopped = false
      reconnectTimer = undefined
      updateStatus({ connection: 'connecting' })
      connect()
    },
    stop() {
      stopped = true
      clearTimeout(reconnectTimer)
      reconnectTimer = undefined
      closeSource()
    },
    subscribeStatus(listener) {
      statusListeners.add(listener)
      return () => statusListeners.delete(listener)
    },
    subscribeTab(tab, listener) {
      const listeners = tabListeners.get(tab) ?? new Set()
      listeners.add(listener)
      tabListeners.set(tab, listeners)
      return () => {
        listeners.delete(listener)
        if (!listeners.size) tabListeners.delete(tab)
      }
    },
    subscribeUpdates(listener) {
      updateListeners.add(listener)
      return () => updateListeners.delete(listener)
    },
    getStatus: () => status,
    isUnread: (tab) => unreadTabs.has(tab),
    getRevisionEpoch: (tab) => revisionEpochs[tab] ?? 0,
    setActiveTab(tab) {
      currentTab = tab
    },
    activateTab(tab) {
      currentTab = tab
      if (unreadTabs.has(tab)) pendingForegroundTabs.add(tab)
      clearTab(tab)
    },
    consumeForegroundRefresh(tab) {
      if (!pendingForegroundTabs.delete(tab)) return false
      return true
    },
    markUnread,
    clearTab,
    markUpdated(tab, serverTime = new Date().toISOString()) {
      clearTab(tab)
      pendingForegroundTabs.delete(tab)
      updateStatus({ lastUpdated: serverTime, serverTime })
    },
    setRefreshing(refreshing) {
      updateStatus({ refreshing })
    },
  }
}

export function useLiveStatus(store) {
  return useSyncExternalStore(store.subscribeStatus, store.getStatus, store.getStatus)
}

export function useLiveTabUnread(store, tab) {
  const subscribe = useCallback((listener) => store.subscribeTab(tab, listener), [store, tab])
  const getSnapshot = useCallback(() => store.isUnread(tab), [store, tab])
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot)
}
