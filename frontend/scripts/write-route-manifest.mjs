import { mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'

import { paths } from '../src/app/router.js'
import { pages } from '../src/features/organizer/routes.js'

export function serializeRoutesPayload() {
  return JSON.stringify({ public: paths, organizer: Object.values(pages) })
}

export function writeRoutesFile(outputPath) {
  const filePath = outputPath instanceof URL ? fileURLToPath(outputPath) : outputPath
  mkdirSync(path.dirname(filePath), { recursive: true })
  writeFileSync(filePath, serializeRoutesPayload(), 'utf8')
}

const entryPointPath = fileURLToPath(import.meta.url)
const isMainEntry =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(entryPointPath)

if (isMainEntry) {
  const outputPath =
    process.argv[2] === undefined
      ? new URL('../dist/routes.json', import.meta.url)
      : path.resolve(process.cwd(), process.argv[2])
  writeRoutesFile(outputPath)
}
