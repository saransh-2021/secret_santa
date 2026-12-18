export const routes = {
  home: '/',
  register: '/register',
  forgot: '/forgot-pin',
  resend: '/resend-dispatch',
  dispatch: '/dispatch-confirm',
  recover: '/recover-pin',
}
export const actions = {
  reveal: '/reveal',
  dispatchStatus: '/dispatch-status',
}
export const paths = Object.values(routes)
export function currentPage() {
  const path = location.pathname
  const token = path === routes.dispatch || path === routes.recover ? location.hash.slice(1) : ''
  if (location.hash) history.replaceState(null, '', path + location.search)
  return { path, token }
}
