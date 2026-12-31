import { useCallback, useEffect, useState } from 'react'
import { API_PREFIX } from '../../shared/api/client'
import { createOrganizerLiveStore, tabFor } from './live-store'
import { OrganizerSignIn, OrganizerWorkspace } from './organizer-runtime'
import { pages, streams } from './routes'
import { useOrganizer, viewFor } from './use-organizer'

export { OrganizerTabButton } from './organizer-runtime'

export function Organizer({ root, path, revision, login, navigate, signIn }) {
  const [liveStore] = useState(() =>
    createOrganizerLiveStore({
      url: root + API_PREFIX + streams.events,
      activeTab: tabFor(path),
      signIn,
    }),
  )
  const {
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
  } = useOrganizer({ path, revision, login, navigate, signIn, liveStore })
  useEffect(() => {
    liveStore.setActiveTab(tabFor(path))
  }, [liveStore, path])
  useEffect(() => {
    if (login) return undefined
    liveStore.start()
    return () => liveStore.stop()
  }, [liveStore, login])
  const openEmail = useCallback(() => navigate(root + pages.email), [navigate, root])
  const completeEditor = useCallback(
    (destination) => {
      invalidate()
      navigate(destination, true)
    },
    [invalidate, navigate],
  )
  if (login) return <OrganizerSignIn busy={busy} controls={controls} error={error} />
  const activeView = views[viewFor(path)]
  const title = (activeView?.event ?? views.overview?.event)?.event_title ?? 'Organizer'
  const stages = activeView?.exchange_stages ?? views.overview?.exchange_stages
  return (
    <OrganizerWorkspace
      activeView={activeView}
      busy={busy}
      completeEditor={completeEditor}
      controls={controls}
      draftStale={draftStale}
      error={error}
      invalidate={invalidate}
      liveStore={liveStore}
      loadError={loadError}
      navigate={navigate}
      notice={notice}
      openEmail={openEmail}
      path={path}
      prefetchTab={prefetchTab}
      refresh={refresh}
      revision={revision}
      root={root}
      setEditorDraft={setEditorDraft}
      setSettingsDraft={setSettingsDraft}
      signIn={signIn}
      stages={stages}
      title={title}
    />
  )
}
