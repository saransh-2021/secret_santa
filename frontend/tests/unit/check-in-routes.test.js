import { describe, expect, test } from 'vitest'
import {
  actions,
  checkInByPath,
  checkIns,
  linkRouteRequiresToken,
  routes,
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
