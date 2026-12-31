// @vitest-environment jsdom
import { useState } from 'react'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { Organizer } from '../../src/features/organizer/organizer'
import { OrganizerSignIn } from '../../src/features/organizer/organizer-runtime'
import {
  followupCampaignKinds,
  hasPermission,
  organizerPermission,
  organizerRole,
  organizerUserAction,
  tabPermissions,
  visibleOrganizerTabs,
} from '../../src/features/organizer/permissions'
import { actions, pages } from '../../src/features/organizer/routes'

const ROOT = '/test-organizer'

const allPermissionValues = [
  'view_overview',
  'view_activity',
  'view_setup',
  'manage_registrations',
  'initialize_draw',
  'force_reinitialize_draw',
  'view_email',
  'send_followup_campaigns',
  'send_all_campaigns',
  'download_campaign_drafts',
  'view_actions',
  'update_check_in_status',
  'reset_participant_status',
  'confirm_direct_reveal',
  'export_status_workbooks',
  'manage_settings',
  'edit_pairings',
  'view_reveal_board',
  'export_pairings_workbook',
  'manage_users',
]

const rolePermissions = {
  superadmin: allPermissionValues,
  admin: [
    'view_overview',
    'view_activity',
    'view_setup',
    'manage_registrations',
    'initialize_draw',
    'view_email',
    'send_followup_campaigns',
    'send_all_campaigns',
    'view_actions',
    'update_check_in_status',
    'reset_participant_status',
    'export_status_workbooks',
  ],
  coordinator: [
    'view_overview',
    'view_activity',
    'view_email',
    'send_followup_campaigns',
    'view_actions',
    'update_check_in_status',
    'export_status_workbooks',
  ],
  revealer: ['view_reveal_board'],
}

const roleLabels = {
  superadmin: 'Super Admin',
  admin: 'Event Admin',
  coordinator: 'Coordinator',
  revealer: 'Reveal Host',
}

class FakeEventSource {
  addEventListener() {}
  removeEventListener() {}
  close() {}
}

function viewer(role, username = role) {
  return {
    user_id: `org_${role}`,
    username,
    role,
    role_label: roleLabels[role],
    is_bootstrap: role === organizerRole.superadmin,
    permissions: rolePermissions[role],
    home_path: role === organizerRole.revealer ? pages.board : pages.overview,
  }
}

function overview(role = organizerRole.superadmin) {
  return {
    event: { event_title: 'Secret Santa' },
    viewer: viewer(role),
    message: null,
    draw_id: 'draw-1',
    manifest_hash: 'a'.repeat(64),
    integrity_ok: true,
    proof: null,
    arrival_label: 'December 25',
    entries: [
      {
        giver_id: 'p_001',
        giver_name: 'johndoe',
        giver_email: 'johndoe@example.com',
        status: 'PENDING',
        dispatched: false,
        received: null,
        reveal_count: 0,
        first_revealed_at: null,
        last_revealed_at: null,
        dispatched_at: null,
        received_at: null,
      },
    ],
    registrations: [],
    registration_ids: [],
    registration_open: true,
    counts: {
      total_count: 1,
      revealed_count: 0,
      pending_count: 1,
      fallback_count: 0,
      dispatched_yes_count: 0,
      dispatched_no_count: 1,
      not_dispatched_count: 0,
      received_yes_count: 0,
      received_no_count: 0,
      not_received_count: 1,
    },
    submissions: {},
    deliveries: {},
    queue_enabled: false,
    queue: null,
    email_provider: 'local_worker',
    delivery_mode: 'queue',
    provider_label: 'Local worker',
    provider_ready: true,
    provider_note: null,
    worker_checked_at: null,
    worker_stale: false,
    automation_enabled: false,
    event_timezone: 'UTC',
    automation_timeline: [],
    campaign_labels: {
      invites: 'Invitations',
      reminders: 'Pending reminders',
      dispatch_request: 'Dispatch requests',
      dispatch_reminders: 'Dispatch reminders',
      receipt_request: 'Receipt requests',
      receipt_reminders: 'Receipt reminders',
      unrevealed_fallback: 'Direct reveals',
      reveal_day: 'Reveal Day announcement',
      event_thank_you: 'Closing thank-you',
    },
    receipt_min_dispatched_percent: 30,
    receipt_required_dispatched: 1,
    relay: false,
  }
}

function board(role = organizerRole.revealer, locked = true) {
  return {
    event: { event_title: 'Secret Santa' },
    viewer: viewer(role, 'party_host'),
    message: null,
    locked,
    reveal_at_utc: '2026-12-21T00:00:02Z',
    reveal_at_label: 'Dec 21st at 00:00 UTC',
    server_now_utc: '2026-12-21T00:00:00Z',
    draw_ready: true,
    participant_count: locked ? 0 : 1,
    pairs: locked
      ? []
      : [
          {
            giver: 'johndoe',
            recipient: 'Match 0',
            recipient_email: 'match@example.com',
          },
        ],
    can_export: false,
  }
}

function usersPage(role = organizerRole.superadmin) {
  return {
    event: { event_title: 'Secret Santa' },
    viewer: viewer(role),
    message: null,
    environment: 'test',
    users: [],
    role_options: [],
    onboarding: null,
    submissions: {},
  }
}

function settingsPage(role = organizerRole.superadmin) {
  return {
    event: { event_title: 'Secret Santa' },
    viewer: viewer(role),
    message: null,
    environment: 'test',
    expected_updated_at: null,
    automation_milestone_labels: {},
    settings: {},
    submissions: {},
  }
}

function editorPage(role = organizerRole.superadmin) {
  return {
    event: { event_title: 'Secret Santa' },
    viewer: viewer(role),
    message: null,
    rows: [],
    changes: [],
    confirmation: null,
    only_option: false,
  }
}

function createApi(role, boardLocked = true) {
  return {
    read: vi.fn(async (path) => {
      if (path === pages.board) return board(role, boardLocked)
      if (path === pages.users) return usersPage(role)
      if (path === pages.settings) return settingsPage(role)
      if (path === pages.editor) return editorPage(role)
      return structuredClone(overview(role))
    }),
    prime: vi.fn(),
    submit: vi.fn(async () => ({ destination: ROOT })),
    download: vi.fn(),
  }
}

function OrganizerHarness({ api, initialPath = pages.overview }) {
  const [path, setPath] = useState(initialPath)
  return (
    <ApiProvider.Provider value={api}>
      <Organizer
        root={ROOT}
        path={path}
        revision={1}
        login={false}
        navigate={(nextPath) => setPath(nextPath.slice(ROOT.length))}
        signIn={vi.fn()}
      />
    </ApiProvider.Provider>
  )
}

function organizerNav() {
  return within(screen.getByRole('navigation', { name: 'Organizer' }))
}

function tabsInNav() {
  return organizerNav()
    .getAllByRole('button')
    .map((button) => button.textContent.trim())
}

beforeEach(() => {
  vi.stubGlobal('EventSource', FakeEventSource)
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('organizer permission contracts', () => {
  test('exports Python-compatible role, permission, tab and campaign values', () => {
    expect(organizerRole).toEqual({
      superadmin: 'superadmin',
      admin: 'admin',
      coordinator: 'coordinator',
      revealer: 'revealer',
    })
    expect(organizerPermission).toEqual({
      viewOverview: 'view_overview',
      viewActivity: 'view_activity',
      viewSetup: 'view_setup',
      manageRegistrations: 'manage_registrations',
      initializeDraw: 'initialize_draw',
      forceReinitializeDraw: 'force_reinitialize_draw',
      viewEmail: 'view_email',
      sendFollowupCampaigns: 'send_followup_campaigns',
      sendAllCampaigns: 'send_all_campaigns',
      downloadCampaignDrafts: 'download_campaign_drafts',
      viewActions: 'view_actions',
      updateCheckInStatus: 'update_check_in_status',
      resetParticipantStatus: 'reset_participant_status',
      confirmDirectReveal: 'confirm_direct_reveal',
      exportStatusWorkbooks: 'export_status_workbooks',
      manageSettings: 'manage_settings',
      editPairings: 'edit_pairings',
      viewRevealBoard: 'view_reveal_board',
      exportPairingsWorkbook: 'export_pairings_workbook',
      manageUsers: 'manage_users',
    })
    expect(organizerUserAction).toEqual({
      create: 'create',
      setRole: 'set_role',
      enable: 'enable',
      disable: 'disable',
      resetPin: 'reset_pin',
      rotateMfa: 'rotate_mfa',
      delete: 'delete',
    })
    expect(tabPermissions).toEqual({
      overview: organizerPermission.viewOverview,
      activity: organizerPermission.viewActivity,
      setup: organizerPermission.viewSetup,
      email: organizerPermission.viewEmail,
      actions: organizerPermission.viewActions,
      settings: organizerPermission.manageSettings,
      pairings: organizerPermission.viewRevealBoard,
      'pairing-editor': organizerPermission.editPairings,
      users: organizerPermission.manageUsers,
    })
    expect(followupCampaignKinds).toHaveLength(7)
    expect(new Set(followupCampaignKinds)).toEqual(
      new Set([
        'reminders',
        'dispatch_request',
        'dispatch_reminders',
        'receipt_request',
        'receipt_reminders',
        'reveal_day',
        'event_thank_you',
      ]),
    )
  })

  test('checks permissions and returns tabs in organizer navigation order', () => {
    const superadmin = viewer(organizerRole.superadmin)
    const coordinator = viewer(organizerRole.coordinator)
    const revealer = viewer(organizerRole.revealer)

    expect(hasPermission(superadmin, organizerPermission.manageUsers)).toBe(true)
    expect(hasPermission(coordinator, organizerPermission.manageSettings)).toBe(false)
    expect(hasPermission(revealer, organizerPermission.viewRevealBoard)).toBe(true)
    expect(visibleOrganizerTabs(superadmin)).toEqual([
      'overview',
      'activity',
      'setup',
      'email',
      'actions',
      'settings',
      'pairings',
      'pairing-editor',
      'users',
    ])
    expect(visibleOrganizerTabs(viewer(organizerRole.admin))).toEqual([
      'overview',
      'activity',
      'setup',
      'email',
      'actions',
    ])
    expect(visibleOrganizerTabs(coordinator)).toEqual(['overview', 'activity', 'email', 'actions'])
    expect(visibleOrganizerTabs(revealer)).toEqual(['pairings'])
  })
})

test('OrganizerSignIn requires identity and PIN but permits a blank Reveal Host code', () => {
  const submit = vi.fn()
  render(<OrganizerSignIn busy={false} controls={{ submit }} />)

  const username = screen.getByLabelText('Username')
  const pin = screen.getByLabelText('Organizer PIN')
  const code = screen.getByLabelText('Authenticator code')
  expect(username.name).toBe('username')
  expect(username.required).toBe(true)
  expect(pin.name).toBe('admin_pin')
  expect(pin.required).toBe(true)
  expect(code.name).toBe('totp_code')
  expect(code.required).toBe(false)
  expect(code.pattern).toBe('[0-9]{6}')
  expect(code.inputMode).toBe('numeric')

  fireEvent.change(username, { target: { value: 'party_host' } })
  fireEvent.change(pin, { target: { value: 'RevealPin#26' } })
  fireEvent.submit(screen.getByRole('button', { name: 'Sign in' }).closest('form'))

  expect(submit).toHaveBeenCalledOnce()
  const [path, form] = submit.mock.calls[0]
  expect(path).toBe(pages.overview)
  expect(form.get('username')).toBe('party_host')
  expect(form.get('admin_pin')).toBe('RevealPin#26')
  expect(form.get('totp_code')).toBe('')
})

describe('role-gated organizer workspace', () => {
  test('Super Admin sees every tab and the role badge', async () => {
    render(<OrganizerHarness api={createApi(organizerRole.superadmin)} />)

    await screen.findByRole('heading', { name: 'Draw overview' })
    expect(tabsInNav()).toEqual([
      'Overview',
      'Activity',
      'Setup',
      'Email',
      'Reveal tools',
      'Settings',
      'Reveal day',
      'Pairing editor',
      'Users',
    ])
    expect(screen.getByText('Super Admin')).toBeTruthy()
  })

  test('Event Admin sees only allowed tabs and tools', async () => {
    render(<OrganizerHarness api={createApi(organizerRole.admin)} />)
    await screen.findByRole('heading', { name: 'Draw overview' })

    expect(tabsInNav()).toEqual(['Overview', 'Activity', 'Setup', 'Email', 'Reveal tools'])
    expect(screen.getByText('Event Admin')).toBeTruthy()

    fireEvent.click(organizerNav().getByRole('button', { name: 'Setup' }))
    await screen.findByRole('heading', { name: 'Participant setup' })
    expect(screen.queryByText(/Replace active draw/)).toBeNull()

    fireEvent.click(organizerNav().getByRole('button', { name: 'Email' }))
    await screen.findByRole('heading', { name: 'Campaigns' })
    expect(screen.queryByRole('option', { name: 'Download drafts (.zip)' })).toBeNull()

    fireEvent.click(organizerNav().getByRole('button', { name: 'Reveal tools' }))
    await screen.findByRole('heading', { name: 'Manual check-in status' })
    expect(screen.queryByRole('heading', { name: 'Manual direct reveal' })).toBeNull()
  })

  test('Coordinator sees only monitoring tabs and follow-up-safe controls', async () => {
    render(<OrganizerHarness api={createApi(organizerRole.coordinator)} />)
    await screen.findByRole('heading', { name: 'Draw overview' })

    expect(tabsInNav()).toEqual(['Overview', 'Activity', 'Email', 'Reveal tools'])
    expect(screen.getByText('Coordinator')).toBeTruthy()

    fireEvent.click(organizerNav().getByRole('button', { name: 'Email' }))
    await screen.findByRole('heading', { name: 'Campaigns' })
    const campaignOptions = within(screen.getByRole('combobox', { name: 'Campaign' }))
      .getAllByRole('option')
      .map((option) => option.textContent)
    expect(campaignOptions).toEqual([
      'Pending reminders',
      'Dispatch requests',
      'Dispatch reminders',
      'Receipt requests',
      'Receipt reminders',
      'Reveal Day announcement',
      'Closing thank-you',
    ])
    expect(screen.queryByRole('option', { name: 'Invitations' })).toBeNull()
    expect(screen.queryByRole('option', { name: 'Direct reveals' })).toBeNull()
    expect(screen.queryByRole('option', { name: 'Download drafts (.zip)' })).toBeNull()
    fireEvent.change(screen.getByRole('combobox', { name: 'Campaign' }), {
      target: { value: 'receipt_request' },
    })
    expect(screen.queryByRole('checkbox', { name: 'Send early anyway' })).toBeNull()

    fireEvent.click(organizerNav().getByRole('button', { name: 'Reveal tools' }))
    await screen.findByRole('heading', { name: 'Manual check-in status' })
    expect(screen.queryByRole('heading', { name: 'Manual direct reveal' })).toBeNull()
    expect(screen.queryByRole('heading', { name: 'Reset reveal status' })).toBeNull()
  })

  test('Reveal Host sees only a locked Reveal Day countdown', async () => {
    render(
      <OrganizerHarness api={createApi(organizerRole.revealer, true)} initialPath={pages.board} />,
    )

    await screen.findByRole('timer')
    expect(tabsInNav()).toEqual(['Reveal day'])
    expect(screen.getByText('Reveal Host')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Export pairings' })).toBeNull()
  })

  test('Reveal Host sees unlocked rows without export', async () => {
    render(
      <OrganizerHarness api={createApi(organizerRole.revealer, false)} initialPath={pages.board} />,
    )

    await screen.findByRole('button', { name: 'Reveal Match 0' })
    expect(tabsInNav()).toEqual(['Reveal day'])
    expect(screen.getByRole('button', { name: 'Reveal all' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Export pairings' })).toBeNull()
  })
})

function SessionHarness({ api }) {
  const [login, setLogin] = useState(false)
  const [path, setPath] = useState(pages.overview)
  const navigate = (nextPath) => {
    setPath(nextPath.slice(ROOT.length))
    setLogin(false)
  }
  return (
    <ApiProvider.Provider value={api}>
      <Organizer
        root={ROOT}
        path={path}
        revision={1}
        login={login}
        navigate={navigate}
        signIn={() => setLogin(true)}
      />
    </ApiProvider.Provider>
  )
}

test('a later Event Admin session cannot retain Super Admin cached tabs or data', async () => {
  let activeRole = organizerRole.superadmin
  let releaseAdminRead
  const adminRead = new Promise((resolve) => {
    releaseAdminRead = resolve
  })
  const api = {
    read: vi.fn(async (path) => {
      if (activeRole === organizerRole.admin) return adminRead
      if (path === pages.board) return board(activeRole, false)
      return structuredClone(overview(activeRole))
    }),
    prime: vi.fn(),
    submit: vi.fn(async (path, form) => {
      if (path === pages.overview) {
        activeRole =
          form.get('username') === 'org_admin' ? organizerRole.admin : organizerRole.superadmin
        return { destination: ROOT }
      }
      return { destination: ROOT }
    }),
    download: vi.fn(),
  }
  render(<SessionHarness api={api} />)
  await screen.findByRole('heading', { name: 'Draw overview' })
  expect(organizerNav().getByRole('button', { name: 'Users' })).toBeTruthy()

  fireEvent.click(screen.getByRole('button', { name: 'Sign out' }))
  await screen.findByRole('heading', { name: 'Organizer sign in' })
  fireEvent.change(screen.getByLabelText('Username'), { target: { value: 'org_admin' } })
  fireEvent.change(screen.getByLabelText('Organizer PIN'), {
    target: { value: 'EventAdmin#26' },
  })
  fireEvent.change(screen.getByLabelText('Authenticator code'), {
    target: { value: '123456' },
  })
  fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))

  await waitFor(() => expect(api.read).toHaveBeenCalledTimes(2))
  expect(screen.queryByText('Draw integrity')).toBeNull()
  expect(screen.queryByText('Super Admin')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Users' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Settings' })).toBeNull()

  releaseAdminRead(structuredClone(overview(organizerRole.admin)))
  await waitFor(() => expect(screen.getByText('Event Admin')).toBeTruthy())
  expect(organizerNav().queryByRole('button', { name: 'Users' })).toBeNull()
  expect(organizerNav().queryByRole('button', { name: 'Settings' })).toBeNull()
  expect(api.submit).toHaveBeenCalledWith(actions.logout, expect.any(FormData))
})

test('principal or role refresh purges privileged views and submission tokens', async () => {
  let activeRole = organizerRole.superadmin
  const api = {
    read: vi.fn(async (path) => {
      if (path === pages.users) {
        return {
          ...usersPage(activeRole),
          submissions:
            activeRole === organizerRole.superadmin
              ? { [actions.users]: 'superadmin-users-token' }
              : {},
        }
      }
      if (path === pages.board) return board(activeRole, false)
      if (path === pages.settings) return settingsPage(activeRole)
      return structuredClone(overview(activeRole))
    }),
    prime: vi.fn(),
    submit: vi.fn(async () => ({ destination: ROOT })),
    download: vi.fn(),
  }

  render(<OrganizerHarness api={api} />)
  await screen.findByRole('heading', { name: 'Draw overview' })

  fireEvent.click(organizerNav().getByRole('button', { name: 'Users' }))
  await screen.findByRole('heading', { name: 'Create organizer' })

  activeRole = organizerRole.admin
  fireEvent.click(screen.getByRole('button', { name: 'Refresh organizer data' }))

  await waitFor(() => expect(screen.getByText('Event Admin')).toBeTruthy())
  expect(organizerNav().queryByRole('button', { name: 'Users' })).toBeNull()
  expect(organizerNav().queryByRole('button', { name: 'Settings' })).toBeNull()

  const form = screen.getByRole('form', { name: 'Create organizer user' })
  fireEvent.change(within(form).getByLabelText('Username'), {
    target: { value: 'new_admin' },
  })
  fireEvent.submit(form)

  await waitFor(() => expect(api.submit).toHaveBeenCalled())
  const submittedForm = api.submit.mock.calls.at(-1)[1]
  expect(submittedForm.get('submission_id')).toBeNull()
})
