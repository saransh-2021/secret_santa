import { ChevronDown } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { useApi, useTask } from '../../app/providers'
import { routes } from '../../app/router'
import { DEFAULT_PHONE_COUNTRY, PHONE_COUNTRY_CODES } from './phone-country-codes'
import { isSixDigitPinCode, lookupIndiaPostalCode } from './postal-code'

const POSTAL_LOOKUP_TIMEOUT_MS = 5000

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

function SelectControl({ children, className = '' }) {
  return (
    <span className={`select-control ${className}`}>
      {children}
      <ChevronDown aria-hidden="true" />
    </span>
  )
}

export function Registration({ page, onRegistered }) {
  const api = useApi()
  const { busy, error, run } = useTask()
  const [result, setResult] = useState()
  const [phoneCountry, setPhoneCountry] = useState(DEFAULT_PHONE_COUNTRY)
  const [address, setAddress] = useState({
    line: '',
    pincode: '',
    state: '',
    district: '',
    country: DEFAULT_PHONE_COUNTRY.country,
  })
  const addressRef = useRef(address)
  const [postalLookupStatus, setPostalLookupStatus] = useState('')
  const addressSources = useRef({ state: '', district: '', country: 'phone' })

  useEffect(() => {
    const pinCode = address.pincode.trim()
    if (!isSixDigitPinCode(pinCode)) {
      setPostalLookupStatus('')
      return undefined
    }

    const controller = new AbortController()
    const timeout = setTimeout(() => controller.abort(), POSTAL_LOOKUP_TIMEOUT_MS)

    void lookupIndiaPostalCode(pinCode, controller.signal)
      .then((location) => {
        if (!location) {
          setPostalLookupStatus('PIN code not found. Enter state and country manually.')
          return
        }
        const merged = mergePostalAddress(addressRef.current, addressSources.current, location)
        addressSources.current = merged.addressSources
        if (merged.updatedFieldCount > 0) {
          addressRef.current = merged.address
          setAddress(merged.address)
        }
        setPostalLookupStatus(
          merged.updatedFieldCount > 0
            ? 'Address details filled from PIN code.'
            : 'PIN code checked. Manual address details were kept.',
        )
      })
      .catch((reason) => {
        if (reason instanceof DOMException && reason.name === 'AbortError') return
        setPostalLookupStatus('PIN code lookup unavailable. Enter state and country manually.')
      })
      .finally(() => clearTimeout(timeout))

    return () => {
      clearTimeout(timeout)
      controller.abort()
    }
  }, [address.pincode])

  function selectPhoneCountry(countryName) {
    const selected = PHONE_COUNTRY_CODES.find(({ country }) => country === countryName)
    if (!selected) return
    setPhoneCountry(selected)
    if (addressSources.current.country === 'phone') {
      const nextAddress = { ...addressRef.current, country: selected.country }
      addressRef.current = nextAddress
      setAddress(nextAddress)
    }
  }

  function updateAddressField(field, value, source) {
    const updated = updateAddressFieldState(
      addressRef.current,
      addressSources.current,
      field,
      value,
      source,
    )
    addressRef.current = updated.address
    setAddress(updated.address)
    addressSources.current = updated.addressSources
  }

  if (result) return <p role="status">{result.message}</p>
  if (!page.registration_open)
    return (
      <div className="space-y-2 py-2">
        <h2>Registration is closed</h2>
        <p className="text-sm text-(--muted)">
          {page.draw_ready
            ? `${page.registered_count} participants in the active draw.`
            : `${page.registered_count} registered.`}
        </p>
      </div>
    )
  return (
    <form
      aria-busy={busy || undefined}
      autoComplete="off"
      className="registration-form mx-auto w-full max-w-3xl"
      onSubmit={(event) => {
        event.preventDefault()
        const form = serializeRegistrationRequestBody(
          new FormData(event.currentTarget),
          phoneCountry,
        )
        void run(async () => {
          const response = await api.submit(routes.register, form)
          onRegistered?.()
          setResult(response)
        })
      }}
    >
      <h2>Join the exchange</h2>
      <label>
        Full name
        <input required name="name" placeholder="John Doe" />
      </label>
      <label>
        Email
        <input required type="email" name="email" placeholder="john@example.com" />
      </label>
      <fieldset className="address-field">
        <legend>Delivery address</legend>
        <label>
          Street address
          <textarea
            required
            autoComplete="street-address"
            className="street-address-input"
            name="address_line"
            placeholder="House / building, street, landmark"
            rows={3}
            value={address.line}
            onChange={(event) => updateAddressField('line', event.target.value)}
          />
        </label>
        <div className="address-detail-row">
          <label>
            District
            <input
              required
              autoComplete="address-level2"
              name="district"
              placeholder="Bengaluru Urban"
              value={address.district}
              onChange={(event) => updateAddressField('district', event.target.value, 'manual')}
            />
          </label>
          <label>
            State
            <input
              required
              autoComplete="address-level1"
              name="state"
              placeholder="Karnataka"
              value={address.state}
              onChange={(event) => updateAddressField('state', event.target.value, 'manual')}
            />
          </label>
          <label>
            Country
            <SelectControl>
              <select
                required
                autoComplete="country-name"
                name="country"
                value={address.country}
                onChange={(event) => updateAddressField('country', event.target.value, 'manual')}
              >
                {PHONE_COUNTRY_CODES.map(({ country }) => (
                  <option key={country} value={country}>
                    {country}
                  </option>
                ))}
              </select>
            </SelectControl>
          </label>
          <label>
            Pincode
            <input
              required
              autoComplete="postal-code"
              inputMode="numeric"
              maxLength={6}
              name="pincode"
              pattern="[0-9]{6}"
              placeholder="560001"
              value={address.pincode}
              onChange={(event) => updateAddressField('pincode', event.target.value)}
            />
          </label>
        </div>
        {postalLookupStatus && <p className="field-hint">{postalLookupStatus}</p>}
      </fieldset>
      <fieldset className="phone-number-field">
        <legend>Phone number</legend>
        <div className="phone-number-control">
          <SelectControl className="phone-country-control">
            <select
              required
              aria-label="Country code"
              autoComplete="tel-country-code"
              name="country_code"
              value={phoneCountry.country}
              onChange={(event) => selectPhoneCountry(event.target.value)}
            >
              {PHONE_COUNTRY_CODES.map(({ country, code }) => (
                <option key={country} value={country}>
                  {country} ({code})
                </option>
              ))}
            </select>
          </SelectControl>
          <input
            required
            aria-label="Phone number"
            autoComplete="tel-national"
            inputMode="tel"
            minLength={6}
            maxLength={20}
            name="phone"
            placeholder="98765 43210"
            type="tel"
          />
        </div>
      </fieldset>
      <label>
        Interests (optional)
        <input name="interests" placeholder="Books, travel, cooking" />
      </label>
      <label>
        Please avoid (optional)
        <input name="please_avoid" placeholder="Perfume, food allergies" />
      </label>
      {error && <p role="alert">{error.message}</p>}
      <button disabled={busy}>{busy ? 'Registering...' : 'Register'}</button>
    </form>
  )
}
