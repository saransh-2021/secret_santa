// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { routes } from '../../src/app/router'
import { Registration } from '../../src/features/registration/registration'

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

  vi.unstubAllGlobals()
})
