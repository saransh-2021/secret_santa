import { mkdir } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { test, expect } from '@playwright/test'
import { actions, routes } from '../../src/app/router.js'
import { API_PREFIX } from '../../src/shared/api/client.js'

const shots = path.join(tmpdir(), 'ss_guess_sandbox', 'shots')

const event = {
  event_title: 'Secret Santa',
  budget_label: 'INR 500',
  dispatch_date_label: 'Dec 15',
  arrival_date_label: 'Dec 19',
  reveal_date_label: 'Dec 22',
}

const portal = {
  event,
  participants: [
    { giver_id: 'giver', name: 'johndoe' },
    { giver_id: 'giver-two', name: 'janedoe' },
    { giver_id: 'giver-three', name: 'alexdoe' },
  ],
  draw_ready: true,
  registration_open: true,
  registered_count: 3,
  event_timezone: 'Asia/Kolkata',
  registration_closes_at_utc: '2026-12-10T12:30:00Z',
  registration_closes_label: 'Dec 10th at 18:00 Asia/Kolkata',
  timeline: [],
}

async function screenshot(page, name) {
  await page.screenshot({
    path: path.join(shots, `${test.info().project.name}-${name}.png`),
    fullPage: true,
  })
}

async function join(page, game) {
  await page.route('**' + API_PREFIX + actions.guessGameJoin, (route) =>
    route.fulfill({ json: { token: 'guess-game-token', game } }),
  )
}

async function login(page, giverId = 'giver') {
  await page.goto(routes.home)
  await page.getByRole('combobox').selectOption(giverId)
  await page.getByLabel('Private PIN').fill('test-only')
  await page.getByLabel('Private PIN').press('Enter')
}

test.beforeAll(async () => {
  await mkdir(shots, { recursive: true })
})

test.beforeEach(async ({ page }) => {
  await page.route(
    (url) => url.pathname.startsWith(API_PREFIX + '/'),
    (route) => route.fulfill({ json: portal }),
  )
})

test('player sees the picker and hints and makes a wrong guess', async ({ page }) => {
  const playerGame = {
    is_open: true,
    shown_santa: null,
    player: {
      status: 'active',
      chances_left: 3,
      guesses: [],
      hints: ['I love warm drinks', 'Look for a blue scarf'],
    },
    santa: null,
    board: null,
  }
  await join(page, playerGame)
  await page.route('**' + API_PREFIX + actions.guessGameGuess, (route) =>
    route.fulfill({
      json: {
        is_open: true,
        shown_santa: null,
        player: {
          status: 'active',
          chances_left: 2,
          guesses: [{ name: 'janedoe', correct: false }],
          hints: ['I love warm drinks', 'Look for a blue scarf'],
        },
        santa: null,
        board: null,
      },
    }),
  )
  await page.route('**' + API_PREFIX + actions.guessGameState, (route) =>
    route.fulfill({ json: playerGame }),
  )

  await login(page)

  await expect(page.getByText('I love warm drinks')).toBeVisible()
  await expect(page.getByText('Look for a blue scarf')).toBeVisible()
  const picker = page.getByRole('combobox', { name: 'Who is your Santa?' })
  await expect(picker).toBeVisible()
  await expect(picker).not.toContainText('johndoe')
  await picker.selectOption('giver-two')
  await page.getByRole('button', { name: 'Guess', exact: true }).click()

  await expect(page.getByText('janedoe', { exact: true })).toBeVisible()
  await expect(page.getByLabel('Incorrect guess for janedoe')).toBeVisible()
  await expect(page.getByText('2 chances left')).toBeVisible()
  await screenshot(page, 'player')
})

test('Santa sends a hint and sees the giftee guesses', async ({ page }) => {
  const santaGame = {
    is_open: true,
    shown_santa: null,
    player: null,
    santa: {
      giftee_name: 'johndoe',
      status: 'active',
      chances_left: 3,
      guesses: [{ name: 'johndoe', correct: false }],
      hints: ['The gift is handmade'],
      hints_left: 2,
    },
    board: null,
  }
  await join(page, santaGame)
  await page.route('**' + API_PREFIX + actions.guessGameHint, (route) =>
    route.fulfill({
      json: {
        is_open: true,
        shown_santa: null,
        player: null,
        santa: {
          giftee_name: 'johndoe',
          status: 'active',
          chances_left: 3,
          guesses: [{ name: 'johndoe', correct: false }],
          hints: ['The gift is handmade', 'It is useful every morning'],
          hints_left: 1,
        },
        board: null,
      },
    }),
  )
  await page.route('**' + API_PREFIX + actions.guessGameState, (route) =>
    route.fulfill({ json: santaGame }),
  )

  await login(page, 'giver-two')

  await expect(page.getByText('johndoe', { exact: true })).toBeVisible()
  await expect(page.getByText('The gift is handmade')).toBeVisible()
  await expect(page.getByLabel('Incorrect guess for johndoe')).toBeVisible()
  await expect(page.getByText('3 chances left')).toBeVisible()
  const hint = page.getByLabel('Send a hint to your giftee')
  await expect(hint).toHaveAttribute('maxlength', '200')
  await hint.fill('It is useful every morning')
  await page.getByRole('button', { name: 'Send hint', exact: true }).click()

  await expect(page.getByText('It is useful every morning')).toBeVisible()
  await expect(page.getByText('1 hint left')).toBeVisible()
  await screenshot(page, 'santa')
})

test('a page already showing the match switches when the game starts', async ({ page }) => {
  const idle = { is_open: false, shown_santa: null, player: null, santa: null, board: null }
  await join(page, idle)
  await page.route('**' + API_PREFIX + actions.reveal, (route) =>
    route.fulfill({
      json: {
        event,
        recipient: { name: 'Recipient', address: 'Address' },
        dispatch_visible: false,
        receipt_visible: false,
        reveal_count: 1,
      },
    }),
  )
  await page.route('**' + API_PREFIX + actions.guessGameState, (route) =>
    route.fulfill({
      json: {
        ...idle,
        is_open: true,
        board: [{ name: 'janedoe', status: 'active', chances_left: 3, marks: [] }],
      },
    }),
  )

  await login(page)

  await expect(page.getByRole('button', { name: /unwrap/i })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Guessing board' })).toBeVisible({
    timeout: 10000,
  })
})

test('a bystander sees the board', async ({ page }) => {
  const boardGame = {
    is_open: true,
    shown_santa: null,
    player: null,
    santa: null,
    board: [
      { name: 'johndoe', status: 'active', chances_left: 2, marks: [true, false] },
      { name: 'janedoe', status: 'solved', chances_left: 1, marks: [true] },
    ],
  }
  await join(page, boardGame)
  await page.route('**' + API_PREFIX + actions.guessGameState, (route) =>
    route.fulfill({ json: boardGame }),
  )

  await login(page, 'giver-three')

  await expect(page.getByRole('heading', { name: 'Guessing board' })).toBeVisible()
  await expect(page.getByText('johndoe', { exact: true })).toBeVisible()
  await expect(page.getByText('janedoe', { exact: true })).toBeVisible()
  await expect(page.getByLabel('Guess 1 correct for johndoe')).toBeVisible()
  await expect(page.getByLabel('Guess 2 incorrect for johndoe')).toBeVisible()
  await expect(page.getByText('2 chances left')).toBeVisible()
  await expect(page.getByText('1 chance left')).toBeVisible()
  await screenshot(page, 'board')
})

test('a closed game shows the normal reveal and shown Santa card', async ({ page }) => {
  const closedGame = {
    is_open: false,
    shown_santa: 'janedoe',
    player: null,
    santa: null,
    board: null,
  }
  await join(page, closedGame)
  await page.route('**' + API_PREFIX + actions.reveal, (route) =>
    route.fulfill({
      json: {
        event,
        recipient: {
          name: 'Recipient',
          address: 'Address',
          interests: 'Books',
          please_avoid: 'Flowers',
          email: null,
          phone: null,
        },
        dispatch_visible: false,
        dispatch_request: null,
        received: null,
        receipt_visible: false,
        receipt_request: null,
        reveal_count: 1,
      },
    }),
  )

  await login(page)

  await expect(page.getByText('Your Santa was janedoe', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Unwrap your gift' }).click()
  await expect(page.getByRole('heading', { name: 'Recipient', exact: true })).toBeVisible()
})
