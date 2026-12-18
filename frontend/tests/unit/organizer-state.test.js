import { expect, test } from 'vitest'
import { mergeOverview } from '../../src/features/organizer/use-organizer'

const overview = (drawId, emails, submissions) => ({
  draw_id: drawId,
  entries: emails.map(([id, email]) => ({ giver_id: id, giver_email: email })),
  submissions,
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
