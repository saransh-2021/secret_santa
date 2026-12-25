import { writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { paths } from '../src/app/router.js'
import { pages } from '../src/features/organizer/routes.js'

const manifestUrl = new URL('../dist/routes.json', import.meta.url)
writeFileSync(
  fileURLToPath(manifestUrl),
  JSON.stringify({ public: paths, organizer: Object.values(pages) }),
)
