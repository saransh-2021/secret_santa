import { createRoot } from 'react-dom/client'
import '@fontsource-variable/dm-sans/index.css'
import '@fontsource-variable/fraunces/index.css'
import './style.css'
import { App } from './app/App'
import { ApiProvider } from './app/providers'
import { currentPage } from './app/router'
import { createClient } from './shared/api/client'
import { Organizer } from './features/organizer/organizer'
const root = createRoot(document.getElementById('root'))
const privateRoot = decodeURIComponent(
  document.querySelector('meta[name="organizer-root"]')?.content ?? '',
)
let timer
let generation = 0
let sessionKey = 0
let currentLogin = false
let activeSession = -1
let activeApi
let activeSignIn
const navigate = (path, replace = false) => {
  if (replace) history.replaceState(null, '', path)
  else history.pushState(null, '', path)
  render()
}
function render(login = false) {
  const page = currentPage()
  const version = ++generation
  if (login !== currentLogin) {
    currentLogin = login
    sessionKey++
  }
  if (activeSession !== sessionKey) {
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
window.addEventListener('popstate', () => render())
window.addEventListener('pagehide', () => root.unmount())
window.addEventListener('pageshow', (event) => {
  if (event.persisted) location.reload()
})
render()
