import { execFileSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { execPath } from 'node:process'
import { fileURLToPath } from 'node:url'

import { expect, test } from 'vitest'

import { paths } from '../../src/app/router.js'
import { pages } from '../../src/features/organizer/routes.js'
import { serializeRoutesPayload, writeRoutesFile } from '../../scripts/write-route-manifest.mjs'

const frontendRoot = fileURLToPath(new URL('../..', import.meta.url))
const distRoutesPath = path.join(frontendRoot, 'dist', 'routes.json')

function temporaryDirectory(testScope) {
  const directory = mkdtempSync(path.join(tmpdir(), 'secret-santa-routes-'))
  testScope.onTestFinished(() => rmSync(directory, { recursive: true, force: true }))
  return directory
}

test('serializes the exact baseline route payload with organizer users', () => {
  const baseline = JSON.stringify({ public: paths, organizer: Object.values(pages) })

  expect(serializeRoutesPayload()).toBe(baseline)
  expect(JSON.parse(serializeRoutesPayload()).organizer).toContain(pages.users)
  expect(pages.users).toBe('/users')
})

test('writes exact UTF-8 bytes and an explicit CLI path never writes dist/routes.json', (testScope) => {
  const directory = temporaryDirectory(testScope)
  const tempFile = path.join(directory, 'custom', 'routes.json')
  const baseline = JSON.stringify({ public: paths, organizer: Object.values(pages) })

  writeRoutesFile(tempFile)
  const directBytes = readFileSync(tempFile)
  expect(directBytes.toString('utf8')).toBe(baseline)
  expect(directBytes.length).toBe(new TextEncoder().encode(baseline).length)
  expect(JSON.parse(directBytes.toString('utf8'))).toEqual({
    public: paths,
    organizer: Object.values(pages),
  })
  expect(directBytes.toString('utf8')).not.toMatch(/\n$/)

  const customCliFile = path.join(directory, 'cli', 'routes.json')
  let distRoutesBefore
  try {
    distRoutesBefore = readFileSync(distRoutesPath)
  } catch (error) {
    if (error.code !== 'ENOENT') throw error
  }

  execFileSync(execPath, ['scripts/write-route-manifest.mjs', customCliFile], {
    cwd: frontendRoot,
  })

  const cliBytes = readFileSync(customCliFile)
  expect(cliBytes.toString('utf8')).toBe(baseline)
  expect(cliBytes.length).toBe(new TextEncoder().encode(baseline).length)
  const payload = JSON.parse(cliBytes.toString('utf8'))
  expect(payload.public.every((route) => typeof route === 'string')).toBe(true)
  expect(payload.organizer.every((route) => typeof route === 'string')).toBe(true)

  if (distRoutesBefore) {
    expect(readFileSync(distRoutesPath).equals(distRoutesBefore)).toBe(true)
  } else {
    expect(() => readFileSync(distRoutesPath)).toThrow()
  }
})
