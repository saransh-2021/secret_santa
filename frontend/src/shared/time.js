const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
const SHORT_MONTHS = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
]
const FULL_MONTHS = [
  'January',
  'February',
  'March',
  'April',
  'May',
  'June',
  'July',
  'August',
  'September',
  'October',
  'November',
  'December',
]
const AWARE_ISO_PATTERN =
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/

function pad2(number) {
  return String(number).padStart(2, '0')
}

function parseAwareUtc(value) {
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  if (!AWARE_ISO_PATTERN.test(trimmed)) return null
  const truncatedMillis = trimmed.replace(/(\.\d{3})\d+/, '$1')
  const parsed = new Date(truncatedMillis)
  return Number.isNaN(parsed.getTime()) ? null : parsed
}

export function formatUtcActivity(value) {
  if (!value) return '-'
  const date = parseAwareUtc(value)
  if (!date) return String(value)
  return `${DAYS[date.getUTCDay()]}, ${date.getUTCDate()} ${SHORT_MONTHS[date.getUTCMonth()]} ${date.getUTCFullYear()} at ${pad2(date.getUTCHours())}:${pad2(date.getUTCMinutes())} UTC`
}

export function formatUtcVerifiedAt(value) {
  if (!value) return '-'
  const date = parseAwareUtc(value)
  if (!date) return String(value)
  const millis = String(date.getUTCMilliseconds()).padStart(3, '0')
  return `${date.getUTCDate()} ${FULL_MONTHS[date.getUTCMonth()]} ${date.getUTCFullYear()} at ${pad2(date.getUTCHours())}:${pad2(date.getUTCMinutes())}:${pad2(date.getUTCSeconds())}.${millis} UTC`
}

export function latestIsoTimestamp(...values) {
  let best = null
  let bestEpoch = -Infinity
  for (const candidate of values) {
    if (!candidate) continue
    const date = parseAwareUtc(candidate)
    const epoch = date ? date.getTime() : NaN
    if (!Number.isNaN(epoch) && epoch >= bestEpoch) {
      bestEpoch = epoch
      best = candidate
    } else if (best === null) {
      best = candidate
    }
  }
  return best
}
