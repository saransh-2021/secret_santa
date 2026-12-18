export const pages = {
  overview: '',
  activity: '/activity',
  setup: '/setup',
  actions: '/actions',
  board: '/pairings',
  editor: '/pairing-editor',
}
export const SAVED_SWAP_QUERY = '?saved=1'
export const actions = {
  logout: '/logout',
  toggle: '/toggle-registration',
  fromRoster: '/init-draw-from-registrations',
  upload: '/init-draw',
  email: '/email-action',
  manual: '/confirm-fallback',
  reset: '/reset-status',
}
export const exportsByKind = {
  template: '/download-template.xlsx',
  registrations: '/download-registrations.xlsx',
  pending: '/download-unrevealed.xlsx',
  dispatch: '/download-undispatched.xlsx',
  receipt: '/download-unreceived.xlsx',
  board: '/download-pairings.xlsx',
}
