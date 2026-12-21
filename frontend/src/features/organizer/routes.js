export const pages = {
  overview: '',
  activity: '/activity',
  setup: '/setup',
  actions: '/actions',
  settings: '/settings',
  board: '/pairings',
  editor: '/pairing-editor',
}
export const streams = {
  events: '/events',
}
export const SAVED_SWAP_QUERY = '?saved=1'
export const actions = {
  logout: '/logout',
  toggle: '/toggle-registration',
  fromRoster: '/init-draw-from-registrations',
  upload: '/init-draw',
  email: '/email-action',
  review: '/email-review',
  manual: '/confirm-fallback',
  reset: '/reset-status',
  checkInStatus: '/check-in-status',
  settings: '/settings',
}
export const exportsByKind = {
  template: '/download-template.xlsx',
  registrations: '/download-registrations.xlsx',
  pending: '/download-unrevealed.xlsx',
  dispatch: '/download-undispatched.xlsx',
  receipt: '/download-unreceived.xlsx',
  board: '/download-pairings.xlsx',
}

const receiptCampaigns = ['receipt_request', 'receipt_reminders']
const dispatchCampaigns = ['dispatch_request', 'dispatch_reminders']

function hasDelivered(deliveries, kinds) {
  return kinds.some((kind) => deliveries?.[kind]?.sent.length > 0)
}

export function reportOptions(deliveries) {
  const unrevealed = { label: 'Unrevealed', path: exportsByKind.pending }
  const undispatched = { label: 'Undispatched', path: exportsByKind.dispatch }
  const unreceived = { label: 'Unreceived', path: exportsByKind.receipt }
  if (hasDelivered(deliveries, receiptCampaigns)) return [unreceived, undispatched, unrevealed]
  if (hasDelivered(deliveries, dispatchCampaigns)) return [undispatched, unrevealed]
  return [unrevealed]
}
