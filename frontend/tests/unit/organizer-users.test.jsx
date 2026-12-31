// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { renderOnboardingPassPng } from '../../src/features/organizer/onboarding-pass'
import { encodeQrMatrix } from '../../src/features/organizer/qr-code'
import { actions } from '../../src/features/organizer/routes'
import { Users } from '../../src/features/organizer/users'

const updatedAt = '2026-12-31T10:00:00+00:00'
const provisioningUri =
  'otpauth://totp/Secret%20Santa:org_admin?secret=JBSWY3DPEHPK3PXP&issuer=Secret%20Santa'

function roleOptions() {
  return [
    {
      role: 'superadmin',
      label: 'Super Admin',
      summary: 'Full platform administration.',
      mfa_required: true,
    },
    {
      role: 'admin',
      label: 'Event Admin',
      summary: 'Event administration.',
      mfa_required: true,
    },
    {
      role: 'coordinator',
      label: 'Coordinator',
      summary: 'Monitoring and follow-up.',
      mfa_required: true,
    },
    {
      role: 'revealer',
      label: 'Reveal Host',
      summary: 'Reveal Day access.',
      mfa_required: false,
    },
  ]
}

function userRow({
  userId,
  username,
  role,
  label,
  enabled = true,
  mfaRequired = true,
  bootstrap = false,
  revision = 2,
}) {
  return {
    user_id: userId,
    username,
    role,
    role_label: label,
    enabled,
    mfa_required: mfaRequired,
    is_bootstrap: bootstrap,
    credential_revision: revision,
    created_at: updatedAt,
    updated_at: bootstrap ? null : updatedAt,
  }
}

function usersData(overrides = {}) {
  return {
    event: { event_title: 'Secret Santa' },
    viewer: {
      user_id: 'org_admin',
      username: 'org_admin',
      role: 'superadmin',
      role_label: 'Super Admin',
      is_bootstrap: false,
      permissions: ['manage_users'],
      home_path: '',
    },
    environment: 'test',
    users: [
      userRow({
        userId: 'bootstrap',
        username: 'superadmin',
        role: 'superadmin',
        label: 'Super Admin',
        bootstrap: true,
        revision: 1,
      }),
      userRow({
        userId: 'org_admin',
        username: 'org_admin',
        role: 'superadmin',
        label: 'Super Admin',
      }),
      userRow({
        userId: 'org_coordinator',
        username: 'johndoe',
        role: 'coordinator',
        label: 'Coordinator',
      }),
      userRow({
        userId: 'org_revealer',
        username: 'party_host',
        role: 'revealer',
        label: 'Reveal Host',
        enabled: false,
        mfaRequired: false,
      }),
    ],
    role_options: roleOptions(),
    onboarding: null,
    submissions: { [actions.users]: 'users-token' },
    ...overrides,
  }
}

function rowFor(username) {
  return screen.getByText(username, { exact: true }).closest('tr')
}

function onboarding(username = 'org_admin') {
  return {
    user_id: 'org_new_admin',
    username,
    role: 'admin',
    role_label: 'Event Admin',
    portal_path: '/test-organizer',
    pin: 'AdminPin#26',
    mfa_secret: 'JBSWY3DPEHPK3PXP',
    provisioning_uri: provisioningUri,
  }
}

beforeEach(() => {
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    fillRect: vi.fn(),
    strokeRect: vi.fn(),
    fillText: vi.fn(),
    clearRect: vi.fn(),
    drawImage: vi.fn(),
    measureText: vi.fn(() => ({ width: 100 })),
    save: vi.fn(),
    restore: vi.fn(),
    beginPath: vi.fn(),
    closePath: vi.fn(),
    moveTo: vi.fn(),
    lineTo: vi.fn(),
    quadraticCurveTo: vi.fn(),
    stroke: vi.fn(),
    fill: vi.fn(),
    scale: vi.fn(),
    setTransform: vi.fn(),
  })
  vi.spyOn(HTMLCanvasElement.prototype, 'toDataURL').mockReturnValue(
    'data:image/png;base64,cGFzcw==',
  )
  vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation((callback) => {
    callback(new Blob(['pass'], { type: 'image/png' }))
  })
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function expectFinder(matrix, top, left) {
  for (let row = 0; row < 7; row++) {
    for (let column = 0; column < 7; column++) {
      const expected =
        row === 0 ||
        row === 6 ||
        column === 0 ||
        column === 6 ||
        (row >= 2 && row <= 4 && column >= 2 && column <= 4)
      expect(matrix.modules[top + row][left + column]).toBe(expected)
    }
  }
}

test('QR encoding is deterministic, boolean and includes all three finder patterns', () => {
  const first = encodeQrMatrix(provisioningUri)
  const second = encodeQrMatrix(provisioningUri)

  expect(first).toEqual(second)
  expect(first.size).toBeGreaterThanOrEqual(21)
  expect(first.modules).toHaveLength(first.size)
  expect(first.modules.every((row) => row.length === first.size)).toBe(true)
  expect(first.modules.flat().every((module) => typeof module === 'boolean')).toBe(true)
  expectFinder(first, 0, 0)
  expectFinder(first, 0, first.size - 7)
  expectFinder(first, first.size - 7, 0)
})

test('renders a deterministic PNG onboarding pass with the expected filename', async () => {
  const pass = await renderOnboardingPassPng(onboarding(), 'Secret Santa')

  expect(pass.filename).toBe('secret-santa-admin-org_admin-pass.png')
  expect(pass.dataUrl).toMatch(/^data:image\/png/)
  expect(pass.blob === null || pass.blob instanceof Blob).toBe(true)
  expect(HTMLCanvasElement.prototype.toDataURL).toHaveBeenCalledWith('image/png')
})

test('does not fall back to another image format when PNG rendering is unavailable', async () => {
  HTMLCanvasElement.prototype.getContext.mockReturnValueOnce(null)

  await expect(renderOnboardingPassPng(onboarding(), 'Secret Santa')).rejects.toThrow(
    'PNG rendering is unavailable',
  )
})

test('renders bootstrap protection and role-specific user lifecycle controls', () => {
  render(<Users data={usersData()} submit={vi.fn()} busy={false} />)

  const bootstrap = within(rowFor('superadmin'))
  expect(bootstrap.getByText('Read-only')).toBeTruthy()
  expect(bootstrap.queryByRole('button', { name: 'Update role' })).toBeNull()
  expect(bootstrap.queryByRole('button', { name: 'Disable' })).toBeNull()
  expect(bootstrap.queryByRole('button', { name: 'Remove' })).toBeNull()

  const own = within(rowFor('org_admin'))
  expect(own.getByRole('button', { name: 'Update role' }).disabled).toBe(true)
  expect(own.getByRole('button', { name: 'Disable' }).disabled).toBe(true)
  expect(own.getByRole('button', { name: 'Remove' }).disabled).toBe(true)
  expect(own.getByRole('button', { name: 'Reset PIN' }).disabled).toBe(false)
  expect(own.getByRole('button', { name: 'Rotate authenticator' }).disabled).toBe(false)

  const coordinator = within(rowFor('johndoe'))
  expect(coordinator.getByRole('button', { name: 'Update role' }).disabled).toBe(false)
  expect(coordinator.getByRole('button', { name: 'Disable' }).disabled).toBe(false)
  expect(coordinator.getByRole('button', { name: 'Reset PIN' }).disabled).toBe(false)
  expect(coordinator.getByRole('button', { name: 'Rotate authenticator' }).disabled).toBe(false)
  expect(coordinator.getByRole('button', { name: 'Remove' }).disabled).toBe(false)

  const revealer = within(rowFor('party_host'))
  expect(revealer.getByRole('button', { name: 'Enable' }).disabled).toBe(false)
  expect(revealer.queryByRole('button', { name: 'Rotate authenticator' })).toBeNull()
})

test('creates an Event Admin through the users action with LIVE confirmation', () => {
  const submit = vi.fn()
  render(<Users data={usersData({ environment: 'live' })} submit={submit} busy={false} />)

  const form = screen.getByRole('form', { name: 'Create organizer user' })
  const username = within(form).getByLabelText('Username')
  const role = within(form).getByLabelText('Role')
  const pin = within(form).getByLabelText('PIN')
  fireEvent.change(username, { target: { value: 'org_admin' } })
  fireEvent.change(role, { target: { value: 'admin' } })
  expect(within(form).getByText('Event administration.')).toBeTruthy()
  fireEvent.change(pin, { target: { value: 'AdminPin#26' } })
  fireEvent.change(within(form).getByLabelText('Type LIVE to confirm'), {
    target: { value: 'live' },
  })
  fireEvent.submit(form)

  expect(submit).toHaveBeenCalledOnce()
  const [path, payload] = submit.mock.calls[0]
  expect(path).toBe(actions.users)
  expect(path).toBe('/users')
  expect(payload.get('user_action')).toBe('create')
  expect(payload.get('username')).toBe('org_admin')
  expect(payload.get('role')).toBe('admin')
  expect(payload.get('pin')).toBe('AdminPin#26')
  expect(payload.get('confirm_environment')).toBe('live')
})

test('shows an onboarding pass image and PNG download with no Copy button', async () => {
  render(
    <Users
      data={usersData({ onboarding: onboarding('org_admin') })}
      submit={vi.fn()}
      busy={false}
    />,
  )

  const image = await screen.findByRole('img', { name: 'Onboarding pass for org_admin' })
  expect(image.getAttribute('src')).toMatch(/^data:image\/png/)
  const pass = image.closest('section') ?? image.parentElement
  const download = within(pass).getByRole('link', { name: 'Download / Share Pass (.png)' })
  expect(download.getAttribute('download')).toBe('secret-santa-admin-org_admin-pass.png')
  expect(within(pass).getByRole('button', { name: 'Share Pass (.png)' })).toBeTruthy()
  expect(within(pass).queryByRole('button', { name: /copy/i })).toBeNull()
  await waitFor(() => expect(screen.queryByText(/Copy onboarding/i)).toBeNull())
})

test('user lifecycle actions submit the expected updated-at revision', () => {
  const submit = vi.fn()
  render(<Users data={usersData({ environment: 'live' })} submit={submit} busy={false} />)

  const coordinator = within(rowFor('johndoe'))
  fireEvent.change(coordinator.getByLabelText('Role for johndoe'), {
    target: { value: 'revealer' },
  })
  coordinator.getByRole('button', { name: 'Update role' }).click()
  coordinator.getByRole('button', { name: 'Disable' }).click()
  coordinator.getByRole('button', { name: 'Reset PIN' }).click()
  coordinator.getByRole('button', { name: 'Rotate authenticator' }).click()
  coordinator.getByRole('button', { name: 'Remove' }).click()

  const actionsSubmitted = submit.mock.calls.map(([path, payload]) => ({ path, payload }))
  expect(actionsSubmitted.map(({ path }) => path)).toEqual(Array(5).fill(actions.users))
  expect(actionsSubmitted.map(({ payload }) => payload.get('user_action'))).toEqual([
    'set_role',
    'disable',
    'reset_pin',
    'rotate_mfa',
    'delete',
  ])
  actionsSubmitted.forEach(({ payload }) => {
    expect(payload.get('user_id')).toBe('org_coordinator')
    expect(payload.get('expected_updated_at')).toBe(updatedAt)
    expect(payload.get('confirm_environment')).toBe('live')
  })
  expect(actionsSubmitted[0].payload.get('role')).toBe('revealer')

  const revealer = within(rowFor('party_host'))
  revealer.getByRole('button', { name: 'Enable' }).click()
  const enablePayload = submit.mock.calls.at(-1)[1]
  expect(enablePayload.get('user_action')).toBe('enable')
  expect(enablePayload.get('user_id')).toBe('org_revealer')
  expect(enablePayload.get('expected_updated_at')).toBe(updatedAt)
})
