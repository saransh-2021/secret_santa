import { expect, test } from 'vitest'
import { tabFor } from '../../src/features/organizer/live-store'
import { actions, pages, reportOptions } from '../../src/features/organizer/routes'
import { mergeOverview, viewFor } from '../../src/features/organizer/use-organizer'

const overview = (drawId, emails, submissions) => ({
  draw_id: drawId,
  entries: emails.map(([id, email]) => ({ giver_id: id, giver_email: email })),
  submissions,
})

test('report exports follow the newest delivered organizer phase', () => {
  expect(reportOptions({}).map((option) => option.label)).toEqual(['Unrevealed'])
  expect(
    reportOptions({
      dispatch_request: { sent: ['p_001'], failed: [] },
    }).map((option) => option.label),
  ).toEqual(['Undispatched', 'Unrevealed'])
  expect(
    reportOptions({
      dispatch_request: { sent: ['p_001'], failed: [] },
      receipt_request: { sent: ['p_001'], failed: [] },
    }).map((option) => option.label),
  ).toEqual(['Unreceived', 'Undispatched', 'Unrevealed'])
})

test('organizer pages keep their live tab and view ownership', () => {
  expect(Object.values(pages).map((path) => [path, tabFor(path), viewFor(path)])).toEqual([
    ['', 'overview', 'overview'],
    ['/activity', 'activity', 'overview'],
    ['/setup', 'setup', 'overview'],
    ['/email', 'email', 'overview'],
    ['/actions', 'actions', 'overview'],
    ['/settings', 'settings', 'settings'],
    ['/pairings', 'pairings', 'board'],
    ['/pairing-editor', 'pairing-editor', 'editor'],
    ['/users', 'users', 'users'],
  ])
  expect(actions.users).toBe('/users')
})

test('emails loaded by the overview carry over only within the same draw', () => {
  const loaded = overview('draw-1', [['p_001', 'johndoe@example.com']], { '/setup': 'a' })
  const setup = overview('draw-1', [['p_001', null]], { '/actions': 'b' })
  expect(mergeOverview(loaded, setup)).toEqual(
    overview('draw-1', [['p_001', 'johndoe@example.com']], { '/setup': 'a', '/actions': 'b' }),
  )
  const redraw = overview('draw-2', [['p_001', null]], {})
  expect(mergeOverview(loaded, redraw)).toBe(redraw)
  expect(mergeOverview(undefined, setup)).toBe(setup)
})
