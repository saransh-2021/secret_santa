import { createRoot } from 'react-dom/client'
import '@fontsource-variable/dm-sans/index.css'
import '@fontsource-variable/fraunces/index.css'
import './style.css'
import { App } from './app/App'
import { ApiProvider } from './app/providers'
import { currentPage, type Navigate } from './app/router'
import { createClient } from './shared/api/client'

const root = createRoot(document.getElementById('root')!)
const api = createClient()
const navigate: Navigate = (path, replace = false) => {
  if (replace) history.replaceState(null, '', path)
  else history.pushState(null, '', path)
  render()
}
function render() {
  const page = currentPage()
  root.render(
    <ApiProvider value={api}>
      <App key={page.path} {...page} navigate={navigate} />
    </ApiProvider>,
  )
  window.scrollTo(0, 0)
}
window.addEventListener('popstate', render)
window.addEventListener('pagehide', () => root.unmount())
window.addEventListener('pageshow', (event) => {
  if (event.persisted) location.reload()
})
render()
