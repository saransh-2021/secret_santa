export const routes = {
  home: '/',
  register: '/register',
  forgot: '/forgot-pin',
  resendCheckIn: '/resend-check-in',
  resend: '/resend-dispatch',
  resendReceipt: '/resend-receipt',
  dispatch: '/dispatch-confirm',
  receipt: '/receipt-confirm',
  checkInEmail: '/check-in-confirm',
  recover: '/recover-pin',
}
export const reads = {
  postalCode: '/postal-code',
}
export const actions = {
  reveal: '/reveal',
  dispatchStatus: '/dispatch-status',
  receiptStatus: '/receipt-status',
  thankYouView: '/thank-you-view',
}
export function thankYouImagePath(imageId) {
  return `/thank-you-image/${encodeURIComponent(String(imageId))}`
}
export const exchangeStage = {
  registration: 'registration',
  matching: 'matching',
  dispatch: 'dispatch',
  delivery: 'delivery',
  revealDay: 'reveal_day',
}
export const exchangeStageState = {
  completed: 'completed',
  current: 'current',
  upcoming: 'upcoming',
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
  receipt: {
    key: 'receipt',
    path: routes.receipt,
    resendPath: routes.resendReceipt,
    action: actions.receiptStatus,
    tokenField: 'receipt_token',
    answerField: 'received',
    responseField: 'received',
    visibleField: 'receipt_visible',
    requestField: 'receipt_request',
    statusField: 'received',
    heading: 'Gift receipt check-in',
    dateLabel: 'Expected by',
    positiveButton: 'Received!',
    positiveStatus: 'Received',
    negativeStatus: 'Not yet',
    pendingStatus: 'Awaiting update',
    confirmPositive: 'Confirm receipt',
    confirmNegative: 'Confirm not yet',
    markingPositive: 'Marking as received',
    markingNegative: 'Marking as not received yet',
    renewAction: 'Renew link',
    resendAction: 'Resend receipt email',
    resendHint: 'Enter your registered email to receive fresh receipt check-in links.',
  },
}
export const paths = Object.values(routes)
export function visibleCheckInPurposes(match) {
  return ['receipt', 'dispatch'].filter(
    (purpose) => match[checkIns[purpose].visibleField] && match[checkIns[purpose].requestField],
  )
}
export function activeCheckInPurpose(match) {
  if (match.receipt_visible && match.receipt_request) return 'receipt'
  if (match.dispatch_visible && match.dispatch_request) return 'dispatch'
  return null
}

export function checkInByPath(path) {
  return Object.values(checkIns).find((checkIn) => checkIn.path === path)
}
export function checkInByResendPath(path) {
  return Object.values(checkIns).find((checkIn) => checkIn.resendPath === path)
}
export function linkRouteRequiresToken(path) {
  return path === routes.recover || path === routes.checkInEmail || Boolean(checkInByPath(path))
}
export function currentPage() {
  const path = location.pathname
  const token = linkRouteRequiresToken(path) ? location.hash.slice(1) : ''
  if (location.hash) history.replaceState(null, '', path + location.search)
  return { path, token }
}
