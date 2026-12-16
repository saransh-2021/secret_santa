import type { Recipient } from '../../features/participant/gift'

export interface Page {
  event: {
    event_title: string
    budget_label: string
    dispatch_date_label: string
    reveal_date_label: string
  }
  message?: string | null
}
export interface Portal extends Page {
  registration_open: boolean
  registered_count: number
  draw_ready: boolean
  participants: { giver_id: string; name: string }[]
}
export interface Match extends Page {
  recipient: Recipient
  reveal_count: number
  dispatched: boolean | null
  dispatch_visible: boolean
  dispatch_request: { arrival_date_label: string } | null
  commitment_prefix: string
  draw_id: string
}
export interface LinkResult extends Page {
  choice?: boolean | null
  pin?: string | null
}
