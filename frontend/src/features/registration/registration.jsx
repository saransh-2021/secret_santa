import { ChevronDown, Copy } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { useApi, useTask } from '../../app/providers'
import { actions, routes } from '../../app/router'
import { SecretInput } from '../../shared/ui/secret-input'
import { DEFAULT_PHONE_COUNTRY, PHONE_COUNTRY_CODES } from './phone-country-codes'
import { isSixDigitPinCode, lookupIndiaPostalCode } from './postal-code'
import {
  mergePostalAddress,
  parseStoredAddress,
  parseStoredPhone,
  registrationFormModes,
  serializeRegistrationEditRequestBody,
  serializeRegistrationRequestBody,
  updateAddressFieldState,
} from './registration-fields'

export {
  mergePostalAddress,
  registrationFormModes,
  serializeRegistrationRequestBody,
  updateAddressFieldState,
} from './registration-fields'

const POSTAL_LOOKUP_TIMEOUT_MS = 5000
const COPY_HINT_DURATION_MS = 2000

function createEmptyAddress() {
  return {
    line: '',
    pincode: '',
    state: '',
    district: '',
    country: DEFAULT_PHONE_COUNTRY.country,
  }
}

function SelectControl({ children, className = '' }) {
  return (
    <span className={`select-control ${className}`}>
      {children}
      <ChevronDown aria-hidden="true" />
    </span>
  )
}

function RegistrationAddressFields({ address, postalLookupStatus, updateAddressField }) {
  return (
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
  )
}

function RegistrationPhoneField({ editing, phoneCountry, selectPhoneCountry, unlockedSession }) {
  return (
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
          defaultValue={editing ? unlockedSession?.localPhone : ''}
          inputMode="tel"
          minLength={6}
          maxLength={20}
          name="phone"
          placeholder="98765 43210"
          type="tel"
        />
      </div>
    </fieldset>
  )
}

function RegistrationFields({
  address,
  editing,
  phoneCountry,
  postalLookupStatus,
  selectPhoneCountry,
  unlockedSession,
  updateAddressField,
}) {
  return (
    <>
      <label>
        Full name
        <input
          required
          name="name"
          placeholder="John Doe"
          defaultValue={editing ? unlockedSession?.name : ''}
        />
      </label>
      <label>
        Email
        <input
          required
          type="email"
          name="email"
          placeholder="john@example.com"
          defaultValue={editing ? unlockedSession?.email : ''}
        />
      </label>
      <RegistrationAddressFields
        address={address}
        postalLookupStatus={postalLookupStatus}
        updateAddressField={updateAddressField}
      />
      <RegistrationPhoneField
        editing={editing}
        phoneCountry={phoneCountry}
        selectPhoneCountry={selectPhoneCountry}
        unlockedSession={unlockedSession}
      />
      <label>
        Interests (optional)
        <input
          name="interests"
          placeholder="Books, travel, cooking"
          defaultValue={editing ? unlockedSession?.interests : ''}
        />
      </label>
      <label>
        Please avoid (optional)
        <input
          name="please_avoid"
          placeholder="Perfume, food allergies"
          defaultValue={editing ? unlockedSession?.pleaseAvoid : ''}
        />
      </label>
    </>
  )
}

export function Registration({ page, onRegistered }) {
  const api = useApi()
  const { busy, clearError, error, run } = useTask()
  const [result, setResult] = useState()
  const [mode, setMode] = useState(registrationFormModes.create)
  const [unlockedSession, setUnlockedSession] = useState()
  const [copied, setCopied] = useState(false)
  const [phoneCountry, setPhoneCountry] = useState(DEFAULT_PHONE_COUNTRY)
  const [address, setAddress] = useState(createEmptyAddress)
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

  useEffect(() => {
    if (!copied) return undefined
    const timeout = setTimeout(() => setCopied(false), COPY_HINT_DURATION_MS)
    return () => clearTimeout(timeout)
  }, [copied])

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

  function startNewRegistration() {
    const nextAddress = createEmptyAddress()
    clearError()
    addressSources.current = { state: '', district: '', country: 'phone' }
    addressRef.current = nextAddress
    setAddress(nextAddress)
    setPhoneCountry(DEFAULT_PHONE_COUNTRY)
    setPostalLookupStatus('')
    setUnlockedSession(undefined)
    setMode(registrationFormModes.create)
  }

  function submitRegistration(event) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const editing = mode === registrationFormModes.edit
    if (editing && !unlockedSession) return
    const body = editing
      ? serializeRegistrationEditRequestBody(
          form,
          phoneCountry,
          unlockedSession.currentEmail,
          unlockedSession.pin,
        )
      : serializeRegistrationRequestBody(form, phoneCountry)
    void run(async () => {
      const response = await api.submit(editing ? actions.registerEdit : routes.register, body)
      onRegistered?.()
      setResult(response)
    })
  }

  function unlockRegistration(event) {
    event.preventDefault()
    const formData = new FormData(event.currentTarget)
    const pin = String(formData.get('pin') ?? '')
    void run(async () => {
      const { registration } = await api.submit(actions.registerLookup, formData)
      const parsedAddress = parseStoredAddress(registration.address)
      const parsedPhone = parseStoredPhone(registration.phone)
      addressSources.current = {
        state: parsedAddress.state ? 'manual' : '',
        district: parsedAddress.district ? 'manual' : '',
        country: parsedAddress.country ? 'manual' : 'phone',
      }
      addressRef.current = parsedAddress
      setAddress(parsedAddress)
      setPhoneCountry({ country: parsedPhone.country, code: parsedPhone.code })
      setUnlockedSession({
        currentEmail: registration.email,
        pin,
        name: registration.name,
        email: registration.email,
        localPhone: parsedPhone.number,
        interests: registration.interests ?? '',
        pleaseAvoid: registration.please_avoid ?? '',
      })
      setMode(registrationFormModes.edit)
    })
  }

  function copyRegistrationPin() {
    const clipboard = navigator.clipboard
    if (!clipboard || !result?.registration_pin) return
    void clipboard
      .writeText(result.registration_pin)
      .then(() => setCopied(true))
      .catch(() => setCopied(false))
  }

  if (result) {
    if (!result.registration_pin) return <p role="status">{result.message}</p>
    return (
      <section role="status" className="pin-vault-box space-y-3">
        <h2 className="text-xl text-wine">Your confidential registration PIN</h2>
        {result.message && <p className="text-sm">{result.message}</p>}
        <output className="pin-vault-code">{result.registration_pin}</output>
        <p className="text-xs text-(--muted)">
          Save this PIN privately. Use it with your registered email to edit your details while
          registration stays open. A separate Secret Santa reveal PIN will be sent after the draw.
        </p>
        <button type="button" className="secondary" onClick={copyRegistrationPin}>
          <Copy aria-hidden="true" />
          Copy registration PIN
        </button>
        {copied && <span aria-live="polite">Copied</span>}
      </section>
    )
  }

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

  const drawWarning = page.draw_ready ? (
    <p>
      An active draw is already underway. Earlier signup PINs are no longer valid, and new or edited
      registrations apply only if the organizer replaces the active draw.
    </p>
  ) : null

  if (mode === registrationFormModes.unlock) {
    return (
      <>
        {drawWarning}
        <form
          aria-busy={busy || undefined}
          autoComplete="off"
          className="registration-form min-w-0"
          onSubmit={unlockRegistration}
        >
          <h2>Edit your registration</h2>
          <label>
            Registered email
            <input required type="email" name="email" placeholder="john@example.com" />
          </label>
          <label>
            Registration PIN
            <SecretInput name="pin" autoComplete="off" required maxLength={32} />
          </label>
          {error && <p role="alert">{error.message}</p>}
          <button disabled={busy}>{busy ? 'Unlocking...' : 'Unlock registration'}</button>
          <button type="button" className="link" onClick={startNewRegistration}>
            Back to new registration
          </button>
        </form>
      </>
    )
  }

  const editing = mode === registrationFormModes.edit
  return (
    <>
      {drawWarning}
      <form
        key={mode}
        aria-busy={busy || undefined}
        autoComplete="off"
        className="registration-form min-w-0"
        onSubmit={submitRegistration}
      >
        <h2>{editing ? 'Edit your registration' : 'Join the exchange'}</h2>
        {!editing && (
          <button
            type="button"
            className="link"
            onClick={() => {
              clearError()
              setMode(registrationFormModes.unlock)
            }}
          >
            Edit existing registration
          </button>
        )}
        <RegistrationFields
          address={address}
          editing={editing}
          phoneCountry={phoneCountry}
          postalLookupStatus={postalLookupStatus}
          selectPhoneCountry={selectPhoneCountry}
          unlockedSession={unlockedSession}
          updateAddressField={updateAddressField}
        />
        {error && <p role="alert">{error.message}</p>}
        <button disabled={busy}>
          {editing ? (busy ? 'Saving...' : 'Save changes') : busy ? 'Registering...' : 'Register'}
        </button>
        {editing && (
          <button type="button" className="link" onClick={startNewRegistration}>
            Back to new registration
          </button>
        )}
      </form>
    </>
  )
}
