// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { routes } from '../../src/app/router'
import { Registration } from '../../src/features/registration/registration'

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
