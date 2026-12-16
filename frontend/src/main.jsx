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
const navigate = (path, replace = false) => {
  if (replace) history.replaceState(null, '', path)
  else history.pushState(null, '', path)
  render()
}
function render(login = false) {
  const page = currentPage()
  const version = ++generation
  function signIn() {
    if (version !== generation) return
    window.clearTimeout(timer)
    history.replaceState(null, '', privateRoot)
    render(true)
  }
  const api = createClient(privateRoot, (seconds) => {
    if (version !== generation || !privateRoot) return
    window.clearTimeout(timer)
    timer = window.setTimeout(signIn, seconds * 1000)
  })
  root.render(
    <ApiProvider value={api}>
      {privateRoot ? (
        <Organizer
          key={version}
          root={privateRoot}
          login={login}
          path={page.path.slice(privateRoot.length)}
          navigate={(path, replace) => {
            if (version === generation) navigate(path, replace)
          }}
          signIn={signIn}
        />
      ) : (
        <App key={version} {...page} navigate={navigate} />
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
