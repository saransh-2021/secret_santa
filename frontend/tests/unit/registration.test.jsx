// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { actions, routes } from '../../src/app/router'
import { Registration } from '../../src/features/registration/registration'
import {
  parseStoredAddress,
  parseStoredPhone,
  registrationFormModes,
} from '../../src/features/registration/registration-fields'

function postalResponse(location) {
  return {
    ok: true,
    json: async () => location,
  }
}

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

test('registration form modes are frozen and explicit', () => {
  expect(registrationFormModes).toEqual({ create: 'create', unlock: 'unlock', edit: 'edit' })
  expect(Object.isFrozen(registrationFormModes)).toBe(true)
})

test('registration combines phone and address fields with address autofill priority', async () => {
  const submit = vi.fn().mockResolvedValue({ message: 'Registered' })
  const fetchPostalCode = vi.fn().mockResolvedValue({
    ok: true,
    json: async () => ({ state: 'Karnataka', district: 'Bengaluru Urban', country: 'India' }),
  })
  vi.stubGlobal('fetch', fetchPostalCode)
  render(
    <ApiProvider.Provider value={{ submit }}>
      <Registration page={{ registration_open: true, registered_count: 0 }} />
    </ApiProvider.Provider>,
  )

  const countryCode = screen.getByRole('combobox', { name: 'Country code' })
  const phone = screen.getByRole('textbox', { name: 'Phone number' })
  const state = screen.getByRole('textbox', { name: 'State' })
  const district = screen.getByRole('textbox', { name: 'District' })
  const country = screen.getByRole('combobox', { name: 'Country' })
  const pincode = screen.getByRole('textbox', { name: 'Pincode' })
  expect(countryCode.required).toBe(true)
  expect(phone.required).toBe(true)
  expect(countryCode.value).toBe('India')
  expect(country.value).toBe('India')
  expect(phone.closest('.phone-number-control')).toBe(countryCode.closest('.phone-number-control'))
  expect(countryCode.parentElement.classList.contains('select-control')).toBe(true)
  expect(district.compareDocumentPosition(state) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(state.compareDocumentPosition(country) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(country.compareDocumentPosition(pincode) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(screen.getByPlaceholderText('John Doe')).toBeTruthy()
  expect(screen.getByPlaceholderText('john@example.com')).toBeTruthy()
  expect(screen.getByPlaceholderText('560001')).toBe(pincode)
  expect(screen.getByPlaceholderText('98765 43210')).toBe(phone)

  fireEvent.change(countryCode, { target: { value: 'United Kingdom' } })
  expect(country.value).toBe('United Kingdom')

  fireEvent.change(pincode, { target: { value: '560001' } })
  expect(country.value).toBe('India')
  await waitFor(() => expect(state.value).toBe('Karnataka'))
  expect(district.value).toBe('Bengaluru Urban')
  expect(country.value).toBe('India')
  expect(fetchPostalCode.mock.calls[0][0]).toBe('/api/postal-code?pin_code=560001')

  fireEvent.change(countryCode, { target: { value: 'Australia' } })
  expect(country.value).toBe('India')
  fireEvent.change(state, { target: { value: 'Manual State' } })
  fireEvent.change(district, { target: { value: 'Manual District' } })
  fireEvent.change(country, { target: { value: 'United States' } })
  fireEvent.change(screen.getByRole('textbox', { name: 'Pincode' }), {
    target: { value: '560002' },
  })
  await waitFor(() => expect(fetchPostalCode).toHaveBeenCalledTimes(2))
  await waitFor(() =>
    expect(screen.getByText('PIN code checked. Manual address details were kept.')).toBeTruthy(),
  )
  expect(state.value).toBe('Manual State')
  expect(district.value).toBe('Manual District')
  expect(country.value).toBe('United States')

  fireEvent.change(screen.getByRole('textbox', { name: 'Full name' }), {
    target: { value: 'John Doe' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Email' }), {
    target: { value: 'johndoe@example.com' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Street address' }), {
    target: { value: '1 Test Street' },
  })
  fireEvent.change(phone, { target: { value: '98765 43210' } })
  fireEvent.click(screen.getByRole('button', { name: 'Register' }))

  await waitFor(() => expect(submit).toHaveBeenCalledOnce())
  expect(submit.mock.calls[0][0]).toBe(routes.register)
  const form = submit.mock.calls[0][1]
  expect(form.get('phone')).toBe('+61 98765 43210')
  expect(form.get('address')).toBe(
    '1 Test Street, Manual District, Manual State, United States 560002',
  )
  expect(form.has('country_code')).toBe(false)
  expect(form.has('address_line')).toBe(false)
  expect(form.has('state')).toBe(false)
  expect(form.has('district')).toBe(false)
  expect(form.has('country')).toBe(false)
  expect(form.has('pincode')).toBe(false)
})

test('registration serializes only API fields and calls onRegistered after submit succeeds', async () => {
  const order = []
  const submit = vi.fn(async () => {
    order.push('submit')
    return { message: 'Registered' }
  })
  const onRegistered = vi.fn(() => order.push('callback'))
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(postalResponse(null)))
  render(
    <ApiProvider.Provider value={{ submit }}>
      <Registration
        page={{ registration_open: true, registered_count: 0 }}
        onRegistered={onRegistered}
      />
    </ApiProvider.Provider>,
  )

  fireEvent.change(screen.getByRole('textbox', { name: 'Full name' }), {
    target: { value: 'Test Member' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Email' }), {
    target: { value: 'member@example.test' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Street address' }), {
    target: { value: '1 Test Street' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'District' }), {
    target: { value: 'Test District' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'State' }), {
    target: { value: 'Test State' },
  })
  fireEvent.change(screen.getByRole('combobox', { name: 'Country' }), {
    target: { value: 'United States' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Pincode' }), {
    target: { value: '560001' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Phone number' }), {
    target: { value: '98765 43210' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Interests (optional)' }), {
    target: { value: 'Books' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Please avoid (optional)' }), {
    target: { value: 'Perfume' },
  })

  fireEvent.click(screen.getByRole('button', { name: 'Register' }))

  await screen.findByRole('status')
  const [path, form] = submit.mock.calls[0]
  expect(path).toBe(routes.register)
  expect(Object.fromEntries(form.entries())).toEqual({
    name: 'Test Member',
    email: 'member@example.test',
    phone: '+91 98765 43210',
    interests: 'Books',
    please_avoid: 'Perfume',
    address: '1 Test Street, Test District, Test State, United States 560001',
  })
  expect(order).toEqual(['submit', 'callback'])
  expect(onRegistered).toHaveBeenCalledOnce()
})

test('postal input forces the address country to India without changing the phone override', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(postalResponse(null)))
  const submit = vi.fn().mockResolvedValue({ message: 'Registered' })
  render(
    <ApiProvider.Provider value={{ submit }}>
      <Registration page={{ registration_open: true, registered_count: 0 }} />
    </ApiProvider.Provider>,
  )

  const countryCode = screen.getByRole('combobox', { name: 'Country code' })
  const country = screen.getByRole('combobox', { name: 'Country' })
  fireEvent.change(countryCode, { target: { value: 'Australia' } })
  expect(country.value).toBe('Australia')

  fireEvent.change(screen.getByRole('textbox', { name: 'Pincode' }), {
    target: { value: '560001' },
  })
  expect(country.value).toBe('India')
  fireEvent.change(countryCode, { target: { value: 'India' } })
  expect(countryCode.value).toBe('India')
  expect(country.value).toBe('India')

  fireEvent.change(screen.getByRole('textbox', { name: 'Full name' }), {
    target: { value: 'Phone Member' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Email' }), {
    target: { value: 'phone-member@example.test' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Street address' }), {
    target: { value: '2 Test Street' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'District' }), {
    target: { value: 'Bengaluru Urban' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'State' }), {
    target: { value: 'Karnataka' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Phone number' }), {
    target: { value: '9876543210' },
  })
  fireEvent.click(screen.getByRole('button', { name: 'Register' }))

  await screen.findByRole('status')
  expect(submit.mock.calls[0][1].get('phone')).toBe('+91 9876543210')
  expect(submit.mock.calls[0][1].get('address')).toBe(
    '2 Test Street, Bengaluru Urban, Karnataka, India 560001',
  )
})

test('rapid postal edits abort the superseded request and the active request on unmount', () => {
  const fetchPostalCode = vi.fn(() => new Promise(() => {}))
  vi.stubGlobal('fetch', fetchPostalCode)
  const view = render(
    <ApiProvider.Provider value={{ submit: vi.fn() }}>
      <Registration page={{ registration_open: true, registered_count: 0 }} />
    </ApiProvider.Provider>,
  )
  const pincode = screen.getByRole('textbox', { name: 'Pincode' })

  fireEvent.change(pincode, { target: { value: '560001' } })
  const firstSignal = fetchPostalCode.mock.calls[0][1].signal
  fireEvent.change(pincode, { target: { value: '560002' } })
  const secondSignal = fetchPostalCode.mock.calls[1][1].signal

  expect(firstSignal.aborted).toBe(true)
  expect(secondSignal.aborted).toBe(false)
  view.unmount()
  expect(secondSignal.aborted).toBe(true)
})

test('postal lookup aborts after five seconds', () => {
  vi.useFakeTimers()
  const fetchPostalCode = vi.fn(() => new Promise(() => {}))
  vi.stubGlobal('fetch', fetchPostalCode)
  render(
    <ApiProvider.Provider value={{ submit: vi.fn() }}>
      <Registration page={{ registration_open: true, registered_count: 0 }} />
    </ApiProvider.Provider>,
  )

  fireEvent.change(screen.getByRole('textbox', { name: 'Pincode' }), {
    target: { value: '560001' },
  })
  const signal = fetchPostalCode.mock.calls[0][1].signal
  vi.advanceTimersByTime(4999)
  expect(signal.aborted).toBe(false)
  vi.advanceTimersByTime(1)
  expect(signal.aborted).toBe(true)
})

test('stored address parser preserves comma-rich street lines and multi-word countries', () => {
  expect(
    parseStoredAddress(
      'Flat 4B, Prestige Tech Park, Bellandur, Bengaluru Urban, Karnataka, India 560001',
    ),
  ).toEqual({
    line: 'Flat 4B, Prestige Tech Park, Bellandur',
    district: 'Bengaluru Urban',
    state: 'Karnataka',
    country: 'India',
    pincode: '560001',
  })
  expect(
    parseStoredAddress('1 Test Street, Manual District, Manual State, United States 560002'),
  ).toEqual({
    line: '1 Test Street',
    district: 'Manual District',
    state: 'Manual State',
    country: 'United States',
    pincode: '560002',
  })
  expect(parseStoredAddress('101 Maple Street')).toEqual({
    line: '101 Maple Street',
    district: '',
    state: '',
    country: 'India',
    pincode: '',
  })
})

test('stored phone parser restores country code and local number', () => {
  expect(parseStoredPhone('+61 98765 43210')).toEqual({
    country: 'Australia',
    code: '+61',
    number: '98765 43210',
  })
  expect(parseStoredPhone('+91 98765 43210')).toEqual({
    country: 'India',
    code: '+91',
    number: '98765 43210',
  })
})

test('registration exposes a confidential PIN vault after signup', async () => {
  const pin = 'K9x2Qm7P'
  const message = 'You are registered, John Doe!'
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(postalResponse(null)))
  const submit = vi.fn().mockResolvedValue({ message, registration_pin: pin })
  const { container } = render(
    <ApiProvider.Provider value={{ submit }}>
      <Registration page={{ registration_open: true, registered_count: 0 }} />
    </ApiProvider.Provider>,
  )

  fireEvent.change(screen.getByRole('textbox', { name: 'Full name' }), {
    target: { value: 'John Doe' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Email' }), {
    target: { value: ['john', 'doe@example.com'].join('') },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Street address' }), {
    target: { value: '1 Test Street' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'District' }), {
    target: { value: 'Test District' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'State' }), {
    target: { value: 'Test State' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Pincode' }), {
    target: { value: '560001' },
  })
  fireEvent.change(screen.getByRole('textbox', { name: 'Phone number' }), {
    target: { value: '98765 43210' },
  })
  fireEvent.click(screen.getByRole('button', { name: 'Register' }))

  await waitFor(() => expect(container.querySelector('.pin-vault-box')).toBeTruthy())
  const vault = container.querySelector('.pin-vault-box')
  expect(vault.getAttribute('role')).toBe('status')
  expect(container.querySelector('output.pin-vault-code').textContent).toBe(pin)
  fireEvent.click(screen.getByRole('button', { name: 'Copy registration PIN' }))
  await waitFor(() => expect(writeText).toHaveBeenCalledWith(pin))
  expect(screen.getByText(message)).toBeTruthy()
})

test('registration unlocks and edits an existing signup without postal overwrites', async () => {
  const storedEmail = ['john', 'doe@example.com'].join('')
  const storedName = ['Jonh', 'Doe'].join(' ')
  const updatedName = ['John', 'Doe'].join(' ')
  const pin = 'A1b2C3d4'
  const fetchPostalCode = vi.fn().mockResolvedValue({
    ok: true,
    json: async () => ({
      state: 'Automatic State',
      district: 'Automatic District',
      country: 'India',
    }),
  })
  vi.stubGlobal('fetch', fetchPostalCode)
  const onRegistered = vi.fn()
  const submit = vi.fn(async (path) => {
    if (path === actions.registerLookup) {
      return {
        registration: {
          name: storedName,
          email: storedEmail,
          address:
            'Flat 4B, Prestige Tech Park, Manual District, Manual State, United States 560002',
          phone: '+61 98765 43210',
          interests: 'Chess',
          please_avoid: 'Peanuts',
        },
      }
    }
    return { message: 'Registration updated.' }
  })
  render(
    <ApiProvider.Provider value={{ submit }}>
      <Registration
        page={{ registration_open: true, registered_count: 1 }}
        onRegistered={onRegistered}
      />
    </ApiProvider.Provider>,
  )

  fireEvent.click(screen.getByRole('button', { name: 'Edit existing registration' }))
  const email = screen.getByRole('textbox', { name: 'Registered email' })
  const unlockPin = screen.getByLabelText('Registration PIN')
  expect(unlockPin.type).toBe('password')
  fireEvent.click(screen.getByRole('button', { name: 'Show PIN' }))
  expect(unlockPin.type).toBe('text')
  expect(screen.getByRole('button', { name: 'Hide PIN' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Unlock registration' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Back to new registration' })).toBeTruthy()

  fireEvent.change(email, { target: { value: storedEmail } })
  fireEvent.change(unlockPin, { target: { value: pin } })
  fireEvent.click(screen.getByRole('button', { name: 'Unlock registration' }))

  await waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
  expect(submit.mock.calls[0][0]).toBe(actions.registerLookup)
  expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
    email: storedEmail,
    pin,
  })

  const fullName = await screen.findByRole('textbox', { name: 'Full name' })
  expect(fullName.value).toBe(storedName)
  expect(screen.getByRole('textbox', { name: 'Email' }).value).toBe(storedEmail)
  expect(screen.getByRole('textbox', { name: 'Street address' }).value).toBe(
    'Flat 4B, Prestige Tech Park',
  )
  const district = screen.getByRole('textbox', { name: 'District' })
  const state = screen.getByRole('textbox', { name: 'State' })
  const country = screen.getByRole('combobox', { name: 'Country' })
  expect(district.value).toBe('Manual District')
  expect(state.value).toBe('Manual State')
  expect(country.value).toBe('United States')
  expect(screen.getByRole('textbox', { name: 'Pincode' }).value).toBe('560002')
  expect(screen.getByRole('combobox', { name: 'Country code' }).value).toBe('Australia')
  expect(screen.getByRole('textbox', { name: 'Phone number' }).value).toBe('98765 43210')
  expect(screen.getByRole('textbox', { name: 'Interests (optional)' }).value).toBe('Chess')
  expect(screen.getByRole('textbox', { name: 'Please avoid (optional)' }).value).toBe('Peanuts')
  await waitFor(() => expect(fetchPostalCode).toHaveBeenCalled())
  await waitFor(() => expect(district.value).toBe('Manual District'))
  expect(state.value).toBe('Manual State')
  expect(country.value).toBe('United States')

  fireEvent.change(fullName, { target: { value: updatedName } })
  fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))

  await waitFor(() => expect(submit).toHaveBeenCalledTimes(2))
  expect(submit.mock.calls[1][0]).toBe(actions.registerEdit)
  expect(Object.fromEntries(submit.mock.calls[1][1].entries())).toEqual({
    current_email: storedEmail,
    pin,
    name: updatedName,
    email: storedEmail,
    address: 'Flat 4B, Prestige Tech Park, Manual District, Manual State, United States 560002',
    phone: '+61 98765 43210',
    interests: 'Chess',
    please_avoid: 'Peanuts',
  })
  expect(onRegistered).toHaveBeenCalledOnce()
  expect((await screen.findByRole('status')).textContent).toContain('Registration updated.')
})

test('registration warns when an active draw has reopened signup', () => {
  render(
    <ApiProvider.Provider value={{ submit: vi.fn() }}>
      <Registration page={{ registration_open: true, draw_ready: true, registered_count: 3 }} />
    </ApiProvider.Provider>,
  )

  expect(screen.getByText(/earlier signup pins are no longer valid/i)).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Edit existing registration' })).toBeTruthy()
})

test('closed registration shows the closed state without self-service editing', () => {
  render(
    <ApiProvider.Provider value={{ submit: vi.fn() }}>
      <Registration page={{ registration_open: false, draw_ready: false, registered_count: 3 }} />
    </ApiProvider.Provider>,
  )

  expect(screen.getByRole('heading', { name: 'Registration is closed' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Edit existing registration' })).toBeNull()
})
