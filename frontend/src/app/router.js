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
export const checkIns = {
  dispatch: {
    key: 'dispatch',
    path: routes.dispatch,
    resendPath: routes.resend,
    action: actions.dispatchStatus,
    tokenField: 'dispatch_token',
    answerField: 'dispatched',
    responseField: 'dispatched',
    visibleField: 'dispatch_visible',
    requestField: 'dispatch_request',
    statusField: 'dispatched',
    heading: 'Gift dispatch check-in',
    dateLabel: 'Target arrival',
    positiveButton: 'Dispatched!',
    positiveStatus: 'Dispatched',
    negativeStatus: 'Not yet',
    pendingStatus: 'Awaiting update',
    confirmPositive: 'Confirm dispatch',
    confirmNegative: 'Confirm not yet',
    markingPositive: 'Marking as dispatched',
    markingNegative: 'Marking as not dispatched yet',
    renewAction: 'Renew link',
    resendAction: 'Resend dispatch email',
    resendHint: 'Enter your registered email to receive fresh dispatch check-in links.',
  },
}
export const paths = Object.values(routes)
export function checkInByPath(path) {
  return Object.values(checkIns).find((checkIn) => checkIn.path === path)
}
export function checkInByResendPath(path) {
  return Object.values(checkIns).find((checkIn) => checkIn.resendPath === path)
}
export function linkRouteRequiresToken(path) {
  return path === routes.recover || Boolean(checkInByPath(path))
}
export function currentPage() {
  const path = location.pathname
  const token = linkRouteRequiresToken(path) ? location.hash.slice(1) : ''
  if (location.hash) history.replaceState(null, '', path + location.search)
  return { path, token }
}
