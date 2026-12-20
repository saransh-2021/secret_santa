import { reads } from '../../app/router'
import { API_PREFIX } from '../../shared/api/client'

export function isSixDigitPinCode(value) {
  return /^\d{6}$/.test(value)
}

export async function lookupIndiaPostalCode(pinCode, signal) {
  const response = await fetch(
    `${API_PREFIX}${reads.postalCode}?pin_code=${encodeURIComponent(pinCode)}`,
    {
      headers: {
        Accept: 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
      },
      signal,
    },
  )
  if (!response.ok) throw new Error('Postal code lookup failed')

  const result = await response.json()
  const state = typeof result?.state === 'string' ? result.state.trim() : ''
  const district = typeof result?.district === 'string' ? result.district.trim() : ''
  const country = typeof result?.country === 'string' ? result.country.trim() : ''
  return state && country ? { state, district, country } : undefined
}
