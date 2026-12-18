import { createRoot } from 'react-dom/client'
import { flushSync } from 'react-dom'
import '@fontsource-variable/dm-sans/index.css'
import '@fontsource-variable/fraunces/index.css'
import './style.css'
import { App } from './app/App'
import { ApiProvider } from './app/providers'
import { currentPage, linkRouteRequiresToken } from './app/router'
import { pages, SAVED_SWAP_QUERY } from './features/organizer/routes'
import { createClient } from './shared/api/client'
const root = createRoot(document.getElementById('root'))
const privateRoot = decodeURIComponent(
  document.querySelector('meta[name="organizer-root"]')?.content ?? '',
)
const organizerLoader = privateRoot ? import('./features/organizer/organizer') : null
let OrganizerComponent = null
let timer
let generation = 0
let sessionKey = 0
let currentLogin = false
let activeSession = -1
let activeApi
let activeSignIn
function ensureSession() {
  if (activeSession === sessionKey) return
  const boundSession = sessionKey
  activeSession = boundSession
  activeSignIn = () => {
    if (boundSession !== sessionKey) return
    window.clearTimeout(timer)
    history.replaceState(null, '', privateRoot)
    currentLogin = true
    sessionKey++
    render(true)
  }
  activeApi = createClient(privateRoot, (seconds) => {
    if (boundSession !== sessionKey || !privateRoot) return
    window.clearTimeout(timer)
    timer = window.setTimeout(activeSignIn, seconds * 1000)
  })
}
const navigate = (path, replace = false) => {
  if (replace) history.replaceState(null, '', path)
  else {
    history.replaceState({ scrollY: window.scrollY }, '')
    history.pushState(null, '', path)
  }
  render()
}
function render(login = false, initialPage) {
  const page = initialPage ?? currentPage()
  const version = ++generation
  if (login !== currentLogin) {
    currentLogin = login
    sessionKey++
  }
  ensureSession()
  if (privateRoot && !OrganizerComponent) {
    organizerLoader.then((mod) => {
      OrganizerComponent = mod.Organizer
      if (version === generation) render(login, page)
    })
    return
  }
  const Organizer = OrganizerComponent
  root.render(
    <ApiProvider value={activeApi}>
      {privateRoot ? (
        <Organizer
          key={sessionKey}
          revision={version}
          root={privateRoot}
          login={login}
          path={page.path.slice(privateRoot.length)}
          navigate={(path, replace) => {
            if (version === generation) navigate(path, replace)
          }}
          signIn={activeSignIn}
        />
      ) : (
        <App revision={version} {...page} navigate={navigate} />
      )}
    </ApiProvider>,
  )
  window.scrollTo(0, 0)
}
const bootPage = currentPage()
ensureSession()
if (privateRoot) {
  const suffix = bootPage.path.slice(privateRoot.length)
  activeApi.prime(
    suffix === pages.editor && location.search === SAVED_SWAP_QUERY
      ? suffix + location.search
      : suffix,
  )
} else if (!(linkRouteRequiresToken(bootPage.path) && bootPage.token)) {
  activeApi.prime(bootPage.path)
}
history.scrollRestoration = 'manual'
window.addEventListener('popstate', (event) => {
  flushSync(() => render())
  window.scrollTo(0, event.state?.scrollY ?? 0)
})
window.addEventListener('pagehide', () => root.unmount())
window.addEventListener('pageshow', (event) => {
  if (event.persisted) location.reload()
})
render(false, bootPage)
