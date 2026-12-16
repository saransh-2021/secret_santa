// @vitest-environment jsdom
import { render, screen, fireEvent } from '@testing-library/react'
import { expect, test } from 'vitest'
import { Gift } from '../../src/features/participant/gift'
test('delivery details are not displayed before unwrapping', async () => {
  render(
    <Gift
      recipient={{
        name: 'johndoe',
        email: '',
        address: 'Delivery address',
        phone: '',
        interests: '',
        please_avoid: '',
      }}
    />,
  )
  expect(screen.queryByText('Delivery address')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: /unwrap/i }))
  expect(await screen.findByText('Delivery address')).toBeTruthy()
})
