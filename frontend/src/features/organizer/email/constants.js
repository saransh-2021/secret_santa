// Shared campaign and delivery values used by the organizer Email workspace.
export const emailCampaignKind = Object.freeze({
  invites: 'invites',
  reminders: 'reminders',
  dispatchRequest: 'dispatch_request',
  dispatchReminders: 'dispatch_reminders',
  receiptRequest: 'receipt_request',
  receiptReminders: 'receipt_reminders',
  unrevealedFallback: 'unrevealed_fallback',
  revealDay: 'reveal_day',
  eventThankYou: 'event_thank_you',
})

export const campaignTitles = Object.freeze({
  [emailCampaignKind.invites]: 'Invitations',
  [emailCampaignKind.reminders]: 'Pending reminders',
  [emailCampaignKind.dispatchRequest]: 'Dispatch requests',
  [emailCampaignKind.dispatchReminders]: 'Dispatch reminders',
  [emailCampaignKind.receiptRequest]: 'Receipt requests',
  [emailCampaignKind.receiptReminders]: 'Receipt reminders',
  [emailCampaignKind.unrevealedFallback]: 'Direct reveals',
  [emailCampaignKind.revealDay]: 'Reveal Day announcement',
  [emailCampaignKind.eventThankYou]: 'Closing thank-you',
})

export const emailDeliveryMode = Object.freeze({
  zip: 'zip',
  queue: 'queue',
  webhook: 'webhook',
})

export const dispatchCampaignKinds = Object.freeze([
  emailCampaignKind.dispatchRequest,
  emailCampaignKind.dispatchReminders,
])
export const receiptCampaignKinds = Object.freeze([
  emailCampaignKind.receiptRequest,
  emailCampaignKind.receiptReminders,
])
