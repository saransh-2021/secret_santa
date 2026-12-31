import { organizerTabs } from './routes.js'

export const organizerRole = Object.freeze({
  superadmin: 'superadmin',
  admin: 'admin',
  coordinator: 'coordinator',
  revealer: 'revealer',
})

export const organizerUserAction = Object.freeze({
  create: 'create',
  setRole: 'set_role',
  enable: 'enable',
  disable: 'disable',
  resetPin: 'reset_pin',
  rotateMfa: 'rotate_mfa',
  delete: 'delete',
})

export const organizerEnvironment = Object.freeze({
  live: 'live',
  test: 'test',
})

export const organizerPermission = Object.freeze({
  viewOverview: 'view_overview',
  viewActivity: 'view_activity',
  viewSetup: 'view_setup',
  manageRegistrations: 'manage_registrations',
  initializeDraw: 'initialize_draw',
  forceReinitializeDraw: 'force_reinitialize_draw',
  viewEmail: 'view_email',
  sendFollowupCampaigns: 'send_followup_campaigns',
  sendAllCampaigns: 'send_all_campaigns',
  downloadCampaignDrafts: 'download_campaign_drafts',
  viewActions: 'view_actions',
  updateCheckInStatus: 'update_check_in_status',
  resetParticipantStatus: 'reset_participant_status',
  confirmDirectReveal: 'confirm_direct_reveal',
  exportStatusWorkbooks: 'export_status_workbooks',
  manageSettings: 'manage_settings',
  editPairings: 'edit_pairings',
  viewRevealBoard: 'view_reveal_board',
  exportPairingsWorkbook: 'export_pairings_workbook',
  manageUsers: 'manage_users',
})

export const tabPermissions = Object.freeze({
  overview: organizerPermission.viewOverview,
  activity: organizerPermission.viewActivity,
  setup: organizerPermission.viewSetup,
  email: organizerPermission.viewEmail,
  actions: organizerPermission.viewActions,
  settings: organizerPermission.manageSettings,
  pairings: organizerPermission.viewRevealBoard,
  'pairing-editor': organizerPermission.editPairings,
  users: organizerPermission.manageUsers,
})

export const followupCampaignKinds = Object.freeze([
  'reminders',
  'dispatch_request',
  'dispatch_reminders',
  'receipt_request',
  'receipt_reminders',
  'reveal_day',
  'event_thank_you',
])

export function hasPermission(viewer, permission) {
  if (viewer === undefined || viewer === null) return true
  return Array.isArray(viewer.permissions) && viewer.permissions.includes(permission)
}

export function visibleOrganizerTabs(viewer) {
  return organizerTabs
    .filter(({ tab }) => hasPermission(viewer, tabPermissions[tab]))
    .map(({ tab }) => tab)
}
