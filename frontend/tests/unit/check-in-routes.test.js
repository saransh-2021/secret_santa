import { describe, expect, test } from 'vitest'
import {
  actions,
  activeCheckInPurpose,
  checkInByPath,
  checkIns,
  linkRouteRequiresToken,
  routes,
  visibleCheckInPurposes,
} from '../../src/app/router'

describe('check-in route descriptors', () => {
  test('dispatch descriptor reuses the public route and action tables', () => {
    const dispatch = checkIns.dispatch

    expect(dispatch.path).toBe(routes.dispatch)
    expect(dispatch.action).toBe(actions.dispatchStatus)
    expect(dispatch.resendPath).toBe(routes.resend)
    expect(checkInByPath(routes.dispatch)).toBe(dispatch)
    expect(checkInByPath(routes.recover)).toBeUndefined()
  })

  test('receipt is the active portal check-in when its request is open', () => {
    expect(
      activeCheckInPurpose({
        dispatch_visible: true,
        dispatch_request: { arrival_date_label: 'Dec 21' },
        receipt_visible: true,
        receipt_request: { arrival_date_label: 'Dec 24' },
      }),
    ).toBe('receipt')
    expect(
      activeCheckInPurpose({
        dispatch_visible: true,
        dispatch_request: { arrival_date_label: 'Dec 21' },
        receipt_visible: false,
        receipt_request: null,
      }),
    ).toBe('dispatch')
    expect(activeCheckInPurpose({ dispatch_visible: false, receipt_visible: false })).toBeNull()
  })

  test('visible portal purposes preserve receipt-first independent stages', () => {
    expect(
      visibleCheckInPurposes({
        dispatch_visible: true,
        dispatch_request: { arrival_date_label: 'Dec 21' },
        receipt_visible: true,
        receipt_request: { arrival_date_label: 'Dec 24' },
      }),
    ).toEqual(['receipt', 'dispatch'])
  })

  test('receipt descriptor uses distinct routes, action, and form fields', () => {
    const receipt = checkIns.receipt

    expect(receipt.path).toBe(routes.receipt)
    expect(receipt.action).toBe(actions.receiptStatus)
    expect(receipt.resendPath).toBe(routes.resendReceipt)
    expect(receipt.tokenField).toBe('receipt_token')
    expect(receipt.answerField).toBe('received')
    expect(checkInByPath(routes.receipt)).toBe(receipt)
  })

  test('check-in email and PIN recovery routes require a fragment token', () => {
    expect(linkRouteRequiresToken(routes.dispatch)).toBe(true)
    expect(linkRouteRequiresToken(routes.receipt)).toBe(true)
    expect(linkRouteRequiresToken(routes.recover)).toBe(true)
    expect(linkRouteRequiresToken(routes.resend)).toBe(false)
    expect(linkRouteRequiresToken(routes.resendReceipt)).toBe(false)
  })
})
