# Local Secret Santa Demo

This packaged release is a self-contained, offline showcase of the production participant and organizer experience. It is not a production deployment package. It uses the real React portal and FastAPI backend on one computer, with a fresh direct in-memory database. The launcher binds only to `127.0.0.1`, opens a combined dispatch and receipt check-in email, captures demo email in a local inbox, and makes no external requests. Packaged visitor demos show a curated 15-scenario journey; source checkouts show the full 36-scenario developer catalog. No client runtime switch exposes the developer catalog. No hosting account, `.env` file, database server, SQLite driver, mail account, authenticator app, or Docker setup is required.

## Visitor: 0 commands

Download the release asset for your operating system and run it:

- Windows: `secret-santa-demo-windows.exe`
- macOS: `secret-santa-demo-macos`
- Linux: `secret-santa-demo-linux`

Use the asset built for the same operating system. The browser opens `/__demo` automatically. The executable is self-contained, uses the compact client catalog, and keeps every secret, draw, reveal count, PIN and organizer session in process memory only.

Windows Smart App Control can block the standalone executable because it is unsigned. Do not disable the protection or bypass the warning for this file. Use the direct-Python fallback below instead.

## Visitor: 1 command

With Python and `uv` already installed:

```console
uvx --from <github-release-wheel-url> secret-santa-demo
```

If Windows Smart App Control blocks the `uvx` generated launcher, invoke the wheel through Python directly:

```powershell
uv run --no-project --isolated --with "<github-release-wheel-url>" python -m demo
```

The release wheel includes the built React portal and installs only the dependencies required by the local demo. It excludes the production database drivers, cloud integrations, and desktop Outlook integration. The wheel uses the same compact client catalog as the standalone executable and does not expose a developer-mode switch.

## Developer checkout

Build the portal once, then run the module entry point from the repository root. Because this is an unpacked source checkout, the picker exposes all 36 developer scenarios:

```console
npm --prefix frontend ci
npm --prefix frontend run build
node --input-type=module -e "import { writeFileSync } from 'node:fs'; import { paths } from './frontend/src/app/router.js'; import { pages } from './frontend/src/features/organizer/routes.js'; writeFileSync('./frontend/dist/routes.json', JSON.stringify({ public: paths, organizer: Object.values(pages) }));"
python -m demo
```

Use `python -m demo --no-browser` for a headless run.

## Participant walkthrough

1. On `/__demo`, choose one of the 15 client-friendly starting points. The default is **Unwrap your gift and confirm delivery**, a simple participant-first walkthrough. More diagnostic presets remain available internally for testing without cluttering the client picker.
2. Copy a fictional participant PIN from **Participant passes**. These are decrypted only from `pin_encrypted_blob`; the control page never decrypts or displays pairings.
3. Open **Participant portal**, select the matching name, paste the PIN, and pull the gift ribbon.
4. Confirm whether the gift was dispatched, then answer the separate gift-receipt check-in when the selected scenario opens it.
5. Open **Demo inbox** to inspect invites, PIN recovery mail, dispatch/receipt requests, reminders, and combined check-in links.

![Participant login, gift unwrap, and private match reveal](../docs/assets/0.%20Unwrap%20Animation%20Demo.gif)

Repeat visits return the same committed pairing. A reset creates fresh pairings, PINs, organizer credentials, cookies and tokens.

## Organizer walkthrough

The `/__demo` page shows a temporary organizer PIN and a live six-digit authenticator code. Open **Organizer portal**, sign in, and use the real pages to:

- register participants or import `.xlsx` participant workbooks;
- export signup, unrevealed, undispatched, unreceived and Reveal Day `.xlsx` files;
- download or send every organizer email campaign to the local demo inbox;
- inspect the zero-knowledge proof and preview pairing swaps;
- confirm a manual direct reveal, correct status, or reset one participant;
- open the Reveal Day board in the scenario that enables it.

Downloading a `.zip` draft archive does not change participant status. Dispatch, reveal, fallback and reset transitions still go through production repository methods.

## Starting points

The 15-scenario client picker covers setup/import, pairing, invitations, PIN recovery, participant unwrap and return visits, organizer follow-up, dispatch progress, receipt/combined check-ins, completed gifts and Reveal Day. Queue failures, expired links, forced overrides and other diagnostic states remain internal so visitors see a focused demo journey.

Choose **Reset demo**, then **Restart current** or a different scenario. The progress bar stays visible while a fresh backend is prepared. If preparation fails, the active session remains available. Old tabs, cookies, submission IDs, PINs and recovery tokens cannot affect the new draw.

## Shutdown and storage

Stop the launcher with the terminal interrupt command or close the standalone process. Draw rows, signups, runtime settings and email jobs exist only in process memory. Writes commit immediately through the direct relational repository; no Redis process, staging worker, database file or persistent session exists.

The demo state is shared by everyone using the loopback server on that computer. Every included participant and address is fictional. Do not enter private participant data into a demo process.

## Demo email

The core demo uses the production durable email queue and `EmailQueueWorker` with an in-memory sink. Organizer campaigns and participant resend/PIN-recovery requests render production Jinja2 messages through a real worker pass before appearing at `/__demo/inbox`. No SMTP, Outlook, Apps Script request or external network call occurs.

Each scenario declares whether its inbox starts empty, comes preloaded, expects an organizer send, or expects a participant request. Interactive scenarios process queue jobs automatically; queue and failure scenarios can pause processing, run one pass, retry failures, and inspect lifecycle state from the inbox. The inbox groups messages in workflow order and shows sandboxed HTML plus plain text. Direct-reveal messages stay collapsed with an explicit spoiler warning.

The inbox and its signed links belong to the current disposable session. Switching scenarios or restarting the executable clears the inbox, draw, cookies, PINs and recovery tokens together.

## Feature-branch recipe

Add a workflow scenario without duplicating demo plumbing:

1. Create one file under `demo/scenarios/` that exports `SCENARIOS: tuple[ScenarioSpec, ...]`.
2. Seed state through the shared `SeedContext` (`settings`, `database`, `participants`, `extra`) and production services or `ManifestRepository` methods.
3. Register the module in `SCENARIO_MODULES` under `demo/scenarios/__init__.py`.
4. Use `SessionHooks` for additive `create_app` keyword arguments, `/__demo/<subpath>` routers, helper cards, and the session-owned mail controller. The core queue, worker and inbox are recreated together on every reset.
5. Add focused scenario tests. The registry and `/__demo/api/scenarios` pick up the new spec automatically.

The AST boundary test keeps `backend/` and `cli.py` independent from `demo/`, and blocks demo imports of `backend.tests`, concrete database plugins, database drivers and mail transport modules.
