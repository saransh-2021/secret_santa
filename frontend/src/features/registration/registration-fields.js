import { DEFAULT_PHONE_COUNTRY, PHONE_COUNTRY_CODES } from './phone-country-codes'
import { isSixDigitPinCode } from './postal-code'

export const registrationFormModes = Object.freeze({
  create: 'create',
  unlock: 'unlock',
  edit: 'edit',
})

export function serializeRegistrationRequestBody(form, phoneCountry) {
  const body = new FormData()
  for (const field of ['name', 'email', 'phone', 'interests', 'please_avoid']) {
    if (field === 'phone') continue
    body.set(field, String(form.get(field) ?? ''))
  }
  const localNumber = String(form.get('phone') ?? '').trim()
  const addressLine = String(form.get('address_line') ?? '').trim()
  const state = String(form.get('state') ?? '').trim()
  const district = String(form.get('district') ?? '').trim()
  const country = String(form.get('country') ?? '').trim()
  const pinCode = String(form.get('pincode') ?? '').trim()
  body.set('phone', `${phoneCountry.code} ${localNumber}`)
  body.set('address', `${addressLine}, ${district}, ${state}, ${country} ${pinCode}`)
  return body
}

export function serializeRegistrationEditRequestBody(form, phoneCountry, currentEmail, pin) {
  const body = serializeRegistrationRequestBody(form, phoneCountry)
  body.set('current_email', currentEmail)
  body.set('pin', pin)
  return body
}

export function mergePostalAddress(address, addressSources, location) {
  const nextAddress = { ...address }
  const nextSources = { ...addressSources }
  let updatedFieldCount = 0
  if (nextSources.state !== 'manual' && nextAddress.state !== location.state) {
    nextAddress.state = location.state
    nextSources.state = 'pincode'
    updatedFieldCount += 1
  }
  if (nextSources.district !== 'manual' && nextAddress.district !== location.district) {
    nextAddress.district = location.district
    nextSources.district = 'pincode'
    updatedFieldCount += 1
  }
  if (nextSources.country !== 'manual' && nextAddress.country !== location.country) {
    nextAddress.country = location.country
    nextSources.country = 'pincode'
    updatedFieldCount += 1
  }
  return { address: nextAddress, addressSources: nextSources, updatedFieldCount }
}

export function updateAddressFieldState(address, addressSources, field, value, source) {
  const nextAddress = { ...address, [field]: value }
  const nextSources = { ...addressSources }
  if (field === 'pincode' && isSixDigitPinCode(value) && nextSources.country !== 'manual') {
    nextAddress.country = 'India'
    nextSources.country = 'pincode'
  }
  if (source) nextSources[field] = source
  return { address: nextAddress, addressSources: nextSources }
}

export function parseStoredAddress(storedAddress) {
  const trimmed = String(storedAddress ?? '').trim()
  const segments = trimmed.split(', ')
  if (segments.length < 4) {
    return {
      line: trimmed,
      district: '',
      state: '',
      country: DEFAULT_PHONE_COUNTRY.country,
      pincode: '',
    }
  }

  const tail = segments.at(-1)
  const state = segments.at(-2)
  const district = segments.at(-3)
  const line = segments.slice(0, -3).join(', ')
  const countryEntries = [...PHONE_COUNTRY_CODES].sort(
    (left, right) => right.country.length - left.country.length,
  )
  const matchedCountry = countryEntries.find(
    ({ country }) => tail === country || tail.startsWith(`${country} `),
  )
  if (matchedCountry) {
    return {
      line,
      district,
      state,
      country: matchedCountry.country,
      pincode:
        tail === matchedCountry.country ? '' : tail.slice(matchedCountry.country.length + 1).trim(),
    }
  }

  const lastSpace = tail.lastIndexOf(' ')
  return {
    line,
    district,
    state,
    country:
      lastSpace >= 0 && tail.slice(0, lastSpace).trim()
        ? tail.slice(0, lastSpace).trim()
        : DEFAULT_PHONE_COUNTRY.country,
    pincode: lastSpace >= 0 ? tail.slice(lastSpace + 1).trim() : '',
  }
}

export function parseStoredPhone(storedPhone) {
  const trimmed = String(storedPhone ?? '').trim()
  const matchedCountry = [...PHONE_COUNTRY_CODES]
    .sort((left, right) => right.code.length - left.code.length)
    .find(
      ({ code }) => trimmed === code || trimmed.startsWith(`${code} `) || trimmed.startsWith(code),
    )
  if (!matchedCountry) {
    return {
      country: DEFAULT_PHONE_COUNTRY.country,
      code: DEFAULT_PHONE_COUNTRY.code,
      number: trimmed,
    }
  }
  return {
    country: matchedCountry.country,
    code: matchedCountry.code,
    number: trimmed.slice(matchedCountry.code.length).trim(),
  }
}
