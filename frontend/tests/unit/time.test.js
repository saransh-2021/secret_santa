import { expect, test } from 'vitest'
import { formatUtcActivity, formatUtcVerifiedAt } from '../../src/shared/time'

test('formats general activity timestamps in UTC without numeric offsets', () => {
  expect(formatUtcActivity('2026-12-16T22:24:45.987654+00:00')).toBe(
    'Wed, 16 Dec 2026 at 22:24 UTC',
  )
  expect(formatUtcActivity('2026-12-16T03:54:00+05:30')).toBe('Tue, 15 Dec 2026 at 22:24 UTC')
  expect(formatUtcActivity('2026-12-01T09:05:00Z')).toBe('Tue, 1 Dec 2026 at 09:05 UTC')
  expect(formatUtcActivity('latest')).toBe('latest')
  expect(formatUtcActivity(null)).toBe('-')
})

test('formats Verified At with full month, 3 millisecond digits and UTC', () => {
  expect(formatUtcVerifiedAt('2026-12-11T11:48:01.700891+00:00')).toBe(
    '11 December 2026 at 11:48:01.700 UTC',
  )
  expect(formatUtcVerifiedAt('2026-12-01T11:48:01.7+00:00')).toBe(
    '1 December 2026 at 11:48:01.700 UTC',
  )
  expect(formatUtcVerifiedAt('2026-12-01T11:48:01Z')).toBe(
    '1 December 2026 at 11:48:01.000 UTC',
  )
})
