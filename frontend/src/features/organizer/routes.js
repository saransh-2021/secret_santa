import { dispatchCampaignKinds, receiptCampaignKinds } from './email/constants.js'

// One source for organizer page paths, labels, live tabs, and data views.
export const pages = {
  overview: '',
  activity: '/activity',
  setup: '/setup',
  email: '/email',
  actions: '/actions',
  settings: '/settings',
  board: '/pairings',
  editor: '/pairing-editor',
  guessGame: '/guess-game',
}
export const organizerRoutes = Object.freeze({
  [pages.overview]: { label: 'Overview', tab: 'overview', view: 'overview' },
  [pages.activity]: { label: 'Activity', tab: 'activity', view: 'overview' },
  [pages.setup]: { label: 'Setup', tab: 'setup', view: 'overview' },
  [pages.email]: { label: 'Email', tab: 'email', view: 'overview' },
  [pages.actions]: { label: 'Reveal tools', tab: 'actions', view: 'overview' },
  [pages.settings]: { label: 'Settings', tab: 'settings', view: 'settings' },
  [pages.board]: { label: 'Reveal day', tab: 'pairings', view: 'board' },
  [pages.editor]: { label: 'Pairing editor', tab: 'pairing-editor', view: 'editor' },
  [pages.guessGame]: { label: 'Guess game', tab: 'guess-game', view: 'guess-game' },
})
export const organizerTabs = Object.freeze(
  Object.entries(organizerRoutes).map(([path, route]) => Object.freeze({ path, ...route })),
)
export function organizerRouteFor(path) {
  return organizerRoutes[path] ?? organizerRoutes[pages.overview]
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
  settings: pages.settings,
  guessGameAction: '/guess-game-action',
}
export const guessGameActions = Object.freeze({
  start: 'start',
  settings: 'settings',
  pickNext: 'pick_next',
  addChance: 'add_chance',
  skip: 'skip',
  showSanta: 'show_santa',
  showAllSantas: 'show_all_santas',
  end: 'end',
})
export const exportsByKind = {
  template: '/download-template.xlsx',
  registrations: '/download-registrations.xlsx',
  pending: '/download-unrevealed.xlsx',
  dispatch: '/download-undispatched.xlsx',
  receipt: '/download-unreceived.xlsx',
  board: '/download-pairings.xlsx',
}

function hasDelivered(deliveries, kinds) {
  return kinds.some((kind) => deliveries?.[kind]?.sent.length > 0)
}

export function reportOptions(deliveries, entries = []) {
  const unrevealed = { label: 'Unrevealed', path: exportsByKind.pending }
  const undispatched = { label: 'Undispatched', path: exportsByKind.dispatch }
  const unreceived = { label: 'Unreceived', path: exportsByKind.receipt }
  const hasDispatchData =
    hasDelivered(deliveries, dispatchCampaignKinds) ||
    entries.some((entry) => entry.dispatched !== null && entry.dispatched !== undefined)
  const hasReceiptData =
    hasDelivered(deliveries, receiptCampaignKinds) ||
    entries.some((entry) => entry.received !== null && entry.received !== undefined)
  if (hasReceiptData) {
    return hasDispatchData ? [unreceived, undispatched, unrevealed] : [unreceived, unrevealed]
  }
  if (hasDispatchData) return [undispatched, unrevealed]
  return [unrevealed]
}
