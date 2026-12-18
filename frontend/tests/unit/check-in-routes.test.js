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

  test('both check-in email and PIN recovery routes require a fragment token', () => {
    expect(linkRouteRequiresToken(routes.dispatch)).toBe(true)
    expect(linkRouteRequiresToken(routes.recover)).toBe(true)
    expect(linkRouteRequiresToken(routes.resend)).toBe(false)
  })
})
