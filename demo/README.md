# Local Secret Santa Demo

Try the real React portal and FastAPI backend on one computer. The launcher uses a fresh encrypted in-memory database, binds only to `127.0.0.1`, opens a ready-to-unwrap draw, and makes no external requests. No hosting account, `.env` file, database server, SQLite driver, mail account, authenticator app, or Docker setup is required.

## Visitor: 0 commands

Download the `secret-santa-demo` release for your operating system and run it:

- Windows: `secret-santa-demo.exe`
- macOS: `secret-santa-demo`
- Linux: `secret-santa-demo`

The browser opens `/__demo/` automatically. The executable is self-contained and keeps every secret, draw, reveal count, PIN and organizer session in process memory only.

## Visitor: 1 command

With Python and `uv` already installed:

```console
uvx --from <github-release-wheel-url> secret-santa-demo
```

The release wheel includes the built React portal and uses the same offline runtime as the standalone executable.

## Developer checkout

Build the portal once, then run the module entry point from the repository root:

```console
npm --prefix frontend ci
npm --prefix frontend run build
node --input-type=module -e "import { writeFileSync } from 'node:fs'; import { paths } from './frontend/src/app/router.js'; import { pages } from './frontend/src/features/organizer/routes.js'; writeFileSync('./frontend/dist/routes.json', JSON.stringify({ public: paths, organizer: Object.values(pages) }));"
python -m demo
```

Use `python -m demo --no-browser` for a headless run.

## Participant walkthrough

1. On `/__demo/`, choose one of the 17 starting points. The default is **Ready to unwrap and dispatch**.
2. Copy a fictional participant PIN from **Participant passes**. These are decrypted only from `pin_encrypted_blob`; the control page never decrypts or displays pairings.
3. Open **Participant portal**, select the matching name, paste the PIN, and pull the gift ribbon.
4. Confirm whether the gift has been dispatched. The organizer dashboard updates through the real production API and repository.

Repeat visits return the same committed pairing. A reset creates fresh pairings, PINs, organizer credentials, cookies and tokens.

## Organizer walkthrough

The `/__demo/` page shows a temporary organizer PIN and a live six-digit authenticator code. Open **Organizer portal**, sign in, and use the real pages to:

- register participants or import `.xlsx` participant workbooks;
- export signup, unrevealed, undispatched and Reveal Day `.xlsx` files;
- download all five organizer `.zip` archives containing `.eml` drafts;
- inspect the zero-knowledge proof and preview pairing swaps;
- confirm a manual direct reveal, correct status, or reset one participant;
- open the Reveal Day board in the scenario that enables it.

Downloading a `.zip` draft archive does not change participant status. Dispatch, reveal, fallback and reset transitions still go through production repository methods.

## Starting points

The scenario picker covers registration, draw invitations, participant return visits, pairing adjustments, reminders, direct reveal fallback, dispatch progress, completed gifts and Reveal Day. Reset controls are grouped into the same workflow sections.

Choose **Reset demo**, then **Restart current** or a different scenario. The progress bar stays visible while a fresh backend is prepared. If preparation fails, the active session remains available. Old tabs, cookies, submission IDs, PINs and recovery tokens cannot affect the new draw.

## Shutdown and storage

Stop the launcher with the terminal interrupt command or close the standalone process. Draw rows, signups, runtime settings and email jobs exist only in process memory. Writes commit immediately through the direct relational repository; no Redis process, staging worker, database file or persistent session exists.

The demo state is shared by everyone using the loopback server on that computer. Every included participant and address is fictional. Do not enter private participant data into a demo process.

## Current email limit

The Core Demo is email-free. `GOOGLE_SCRIPT_WEBHOOK_URL` is empty, Outlook recovery is disabled, and the demo never monkey-patches mail functions. Organizer campaigns still generate and download real Jinja2 `.eml` drafts inside `.zip` archives, but no email is sent and no inbox is simulated.

The separate email feature branch can add an in-memory `DemoEmailPlugin`, `/__demo/inbox`, and email-recovery scenarios through `SessionHooks` without rewriting the core server, portal, settings or database modules.

## Feature-branch recipe

Add a workflow scenario without duplicating demo plumbing:

1. Create one file under `demo/scenarios/` that exports `SCENARIOS: tuple[ScenarioSpec, ...]`.
2. Seed state through the shared `SeedContext` (`settings`, `database`, `participants`, `extra`) and production services or `ManifestRepository` methods.
3. Register the module in `SCENARIO_MODULES` under `demo/scenarios/__init__.py`.
4. Use `SessionHooks` for additive `create_app` keyword arguments, `/__demo/<subpath>` routers, and helper cards. Pass a hooks factory during server construction when reset must create a fresh plugin instance.
5. Add one scenario test module. The registry and `/__demo/api/scenarios` pick up the new spec automatically.

The AST boundary test keeps `backend/` and `cli.py` independent from `demo/`, and blocks demo imports of `backend.tests`, concrete database plugins, database drivers and mail transport modules.
