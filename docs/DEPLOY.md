# Operations & Deployment Guide (`docs/DEPLOY.md`)

This guide has two parts:
1. **Part 1 — Running the Local Organizer CLI (`cli.py`)** (draw generation, `.eml` files, Desktop Outlook automation, and targeted unrevealed fallback emails).
2. **Part 2 — Deploying the Web Portal on Render** (hosting the zero-knowledge participant & hidden admin web app).

---

## Part 1: Running the Local Organizer CLI (`cli.py`)

> **Virtual Environment Setup**: Activate your virtual environment first (`.\.venv\Scripts\activate` on Windows or `source .venv/bin/activate` on Linux/macOS) before running `python cli.py ...`.

### 1.1 One-Time Setup & Authenticator MFA

1. Create and activate your virtual environment in the project root:
   ```powershell
   uv venv
   .\.venv\Scripts\activate
   uv pip install -r requirements.txt
   ```
2. Generate your 32-character Base32 MFA secret:
   ```powershell
   python cli.py setup-mfa --account organizer
   ```
3. Copy **only** the 32-character string after `Generated Base32 Secret:`:
   - Paste it into `ADMIN_MFA_SECRET=` in `.env`.
   - Add it to Microsoft/Google Authenticator (**Other account -> Enter code manually**).
4. Generate `MASTER_ENCRYPTION_KEY`, `ADMIN_SESSION_SECRET`, and `ADMIN_PIN_HASH` in one command (prompts invisibly for your chosen Admin PIN so it never stays in terminal history):
   ```powershell
   python -c "import secrets, hashlib, getpass; pin = getpass.getpass('Admin PIN: ').strip(); print('MASTER_ENCRYPTION_KEY=' + secrets.token_urlsafe(32)); print('ADMIN_SESSION_SECRET=' + secrets.token_urlsafe(32)); print('ADMIN_PIN_HASH=' + hashlib.sha256(pin.encode()).hexdigest())"
   ```
   *(Or non-interactively with a placeholder you replace locally:)*
   ```powershell
   python -c "import secrets, hashlib; pin = 'YOUR_CHOSEN_ADMIN_PIN'; print('MASTER_ENCRYPTION_KEY=' + secrets.token_urlsafe(32)); print('ADMIN_SESSION_SECRET=' + secrets.token_urlsafe(32)); print('ADMIN_PIN_HASH=' + hashlib.sha256(pin.encode()).hexdigest())"
   ```
5. Create `.env` from `.env.example` and fill in:
   - `APP_ENV=test` (for rehearsal) or `APP_ENV=live` (for the real draw).
   - `DATABASE_PLUGIN=postgres` or `DATABASE_PLUGIN=mongodb` (no default; one primary database per deployment).
   - `DATABASE_URL=<database URL>`: for `postgres` a `postgres://` or `postgresql://` URL with host and database name, where `ssl` is the only allowed option (see [Preparing a PostgreSQL `DATABASE_URL`](#111-preparing-a-postgresql-database_url)); for `mongodb` a `mongodb://` or `mongodb+srv://` URL with a host (the database name comes from the URL path and defaults to `secret_santa`). Production MongoDB must be a replica set, Atlas cluster or mongos deployment with multi-document transactions. A standalone server can serve reads, but registration, campaign, pairing, settings and thank-you writes that require grouped atomicity fail closed. The CLI and app refuse to start if either database setting is missing or invalid.
   - `MASTER_ENCRYPTION_KEY`, `ADMIN_SESSION_SECRET`, and `ADMIN_PIN_HASH` from Step 4 (**save `MASTER_ENCRYPTION_KEY` — Render needs the exact same value** to decrypt participant and registration fields; leave `ADMIN_PIN=` blank when using `ADMIN_PIN_HASH`).
   - `ADMIN_SECRET_PATH` and `PORTAL_BASE_URL`.
   - Optional during `APP_ENV=test`: set `TEST_SAFE_RECIPIENT_OVERRIDE=johndoe@example.com` so every test email is routed only to your own inbox.
6. Check the result with `python cli.py check-env`. It lists every setting as set or not set and prints modes, flags, numbers and dates. Secrets, URLs, paths and email addresses show only `present` or `absent`. It ends with any problems by setting name, and exits with code 1 if there are any.

After the database is available, use the organizer **Settings** tab or `python cli.py settings show`, `settings set <name> <value>` and `settings del <name>` for database-backed event, feature, email-timing and recovery settings. Both paths use the same typed model and conditional write version. Browser saves submit a fresh one-time action ID and reject stale versions; LIVE CLI changes require `--env live`, while LIVE browser saves require typing `LIVE`.

Keep bootstrap and secret values in `.env` or the hosting dashboard: `DATABASE_PLUGIN`, `DATABASE_URL`, encryption and signing keys, organizer PIN/MFA/session secrets, `ADMIN_SECRET_PATH`, portal/webhook URLs, provider credentials and SMTP values. They are deliberately absent from the Settings page and cannot be changed through the runtime `settings` command. Changing runtime event values does not rewrite labels already saved with an active draw.

### 1.1.1 Preparing a PostgreSQL `DATABASE_URL`

The app uses the URL exactly as you give it. It must look like this:

```text
postgresql://USER:PASSWORD@HOST:PORT/DBNAME?ssl=require
```

- `postgres://` works the same as `postgresql://`. The port is optional (default `5432`).
- `ssl` is the **only** option allowed after `?`. Its value must be `disable`, `allow`, `prefer` or `require`. Use `ssl=require` for any hosted database.
- Hosting dashboards often give a URL with other options. Change it once before pasting:

| The URL from your provider has | Change it to |
| --- | --- |
| `sslmode=require` | `ssl=require` |
| `channel_binding=require` | remove it |
| any other `?option=...` | remove it |
| no `?ssl=` at all (hosted database) | add `?ssl=require` |

- If the password contains special characters such as `@`, `:`, `/` or `#`, URL-encode them (for example `@` becomes `%40`).

Examples (made-up hosts and passwords):

```text
Given:  postgresql://app_owner:PASSWORD@ep-quiet-river-123456-pooler.us-east-2.db.example.com/appdb?sslmode=require&channel_binding=require
Use:    postgresql://app_owner:PASSWORD@ep-quiet-river-123456-pooler.us-east-2.db.example.com/appdb?ssl=require

Given:  postgresql://postgres:PASSWORD@db.abcdefghijklmnop.example.com:5432/postgres
Use:    postgresql://postgres:PASSWORD@db.abcdefghijklmnop.example.com:5432/postgres?ssl=require

Given:  postgresql://postgres.abcdefghijklmnop:PASSWORD@aws-0-eu-central-1.pooler.example.com:5432/postgres
Use:    postgresql://postgres.abcdefghijklmnop:PASSWORD@aws-0-eu-central-1.pooler.example.com:5432/postgres?ssl=require
```

**Connection poolers:** use a direct connection or a **session** pooler. Do not use a **transaction** pooler (often port `6543`): it breaks the prepared statements the database driver relies on, so the app fails at its first queries. Session poolers can cap clients (for example 15). One app process opens up to 15 connections, so keep the cap at least that high.

For MongoDB, verify transaction topology without embedding credentials in the command:

```powershell
mongosh $env:DATABASE_URL --quiet --eval 'const h=db.adminCommand({hello:1}); print(JSON.stringify({setName:h.setName ?? null, msg:h.msg ?? null}))'
```

Production is ready only when `setName` is present or `msg` is `isdbgrid`. A successful single-document read on a standalone server does not prove transaction readiness.

`ssl=verify-ca` and `ssl=verify-full` are not supported, because they need a certificate file on the server's disk. If the URL breaks any rule above, the app, CLI and container refuse to start and name the option to fix. The URL itself is never printed.

**Tables and indexes:** on first start the app creates any missing tables together with their indexes. It never changes a table that already exists. `participant_thank_you_records` is a dedicated encrypted aggregate, separate from ordinary participant reads. It stores the note and up to two images as binary ciphertext and no queue row contains that content. No Redis, filesystem, object-storage or CDN location is used. If your `participant_email_requests` table was created before its indexes were added, run this once in the database's SQL console (safe to repeat):

```sql
CREATE INDEX IF NOT EXISTS ix_participant_email_requests_scope_state_ready_at
    ON participant_email_requests (scope, state, ready_at);
CREATE INDEX IF NOT EXISTS ix_participant_email_requests_claim
    ON participant_email_requests (claim);
CREATE INDEX IF NOT EXISTS ix_participant_email_requests_scope_kind_pin_digest
    ON participant_email_requests (scope, kind, pin_digest);
```

---

### 1.2 Generate a Sample Input Sheet (Optional)

```powershell
python cli.py generate-template --out drafts\sample_team.xlsx
```

Ensure your workbook has a sheet with exact headers:
`Name`, `Interests`, `Address`, `Phone Number`, `Email-id`, `Please Avoid (Optional)`.

---

### 1.3 Initialize the Draw & Deliver Invite PINs (`init-draw`)

Every `init-draw` run:
1. Validates the Excel sheet and normalizes phone/email fields.
2. Pairs everyone into a single closed loop and runs the **Pre-Flight Zero-Knowledge Self-Test** in memory.
3. Encrypts per-participant assignment, PIN and registration fields with `MASTER_ENCRYPTION_KEY`, then saves focused rows or documents to the active database (`PostgreSQL` or `MongoDB`).
4. Performs the selected email action: writes local `.eml` files, submits through the selected direct transport, enqueues messages, or defers invite generation.

Choose the action and optional transport for the invite workflow (works with MFA-enabled corporate Desktop Classic Outlook, or you can initialize and send everything online from the hosted organizer console):

- **Mode A — `.eml` Files Only (Double-Click in Explorer -> Click Send in Outlook)**:
  ```powershell
  python cli.py init-draw --excel "team_participants.xlsx" --action draft
  ```
- **Mode B — `.eml` Files + Populate Desktop Outlook `Drafts` Folder Automatically**:
  *(Make sure Classic Desktop Outlook is open and signed in, then run:)*
  ```powershell
  python cli.py init-draw --excel "team_participants.xlsx" --action draft --via outlook
  ```
   Review the cards inside Outlook **Drafts**, or open the `.eml` files in the exact directory printed by the CLI. Do not send both copies.
- **Mode C — Auto-Send All Invite Emails via Desktop Outlook or SMTP**:
  ```powershell
  python cli.py init-draw --excel "team_participants.xlsx" --action send --via outlook
  # SMTP alternative:
  python cli.py init-draw --excel "team_participants.xlsx" --action send --via smtp
  ```
- **Mode D — Queue Invites or Defer Invite Generation**:
  ```powershell
  # Initialize the draw and enqueue invite emails for Apps Script or the CLI worker:
  python cli.py init-draw --excel "team_participants.xlsx" --action queue

  # Initialize the draw and defer invite generation:
  python cli.py init-draw --excel "team_participants.xlsx" --action none
  ```
  `--action queue` cannot be combined with `--via`. The active queue consumer determines the transport; use one consumer at a time.

*(Safety Lock: Re-running `init-draw` against an already-populated database is blocked by default so an active draw can never be overwritten accidentally. Pass `--force` only when intentionally replacing a draw.)*

---

### 1.4 Test the Web Portal Locally Before Going Live

Uvicorn serves only the JSON API, organizer downloads, `/health` and `/ping`. Run the React portal with Vite in a second terminal. Vite proxies API and download requests to `BACKEND_URL` (default `http://127.0.0.1:8000`) and needs the same `ADMIN_SECRET_PATH` as the backend in its own environment.

```powershell
# Terminal 1 (repository root)
uvicorn backend.main:get_asgi_app --factory --workers 1 --port 8000

# Terminal 2
cd frontend
npm ci
$env:ADMIN_SECRET_PATH = '<ADMIN_SECRET_PATH>'
npm run dev
```

- **Participant Portal**: `http://localhost:5173/` (use the URL Vite prints)
- **Health Check**: `http://127.0.0.1:8000/health`
- **Hidden Organizer Console**: `http://localhost:5173<ADMIN_SECRET_PATH>` (log in with `ADMIN_PIN` + 6-digit Authenticator code).

In TEST, email links default to `http://127.0.0.1:8000`, which has no pages; set `PORTAL_BASE_URL` to the Vite URL to open them locally. For the production layout (Nginx + one Uvicorn worker), see [Rehearse locally with Docker](#rehearse-locally-with-docker).

---

### 1.5 Send Reminders, Check-Ins, Queue Campaigns, or Direct Matches

Use `python cli.py mail --kind <kind> --action <draft|send|queue> [--via <local|outlook|smtp>]` for organizer mail campaigns. The `queue` action needs no `--via`; the active consumer determines transport.

The idempotent duplicate-campaign safeguard protects the active draw from accidental re-delivery. Re-running `python cli.py mail --kind <kind> --action queue` or `python cli.py mail --kind <kind> --action send --via <outlook|smtp>` after that campaign has already run prompts `[y/N]`, with **No** as the default. Declining or running non-interactively stops without re-sending and reminds the organizer to append `--retry` to target only failed recipients.

1. **Reveal / Ordering Reminders** *(the first invitation/PIN email is already created by `init-draw`)*:
   ```powershell
   python cli.py mail --kind reminders --arrival-date "20th Dec" --action send --via outlook
   ```
2. **Gift Dispatch Requests and Reminders** *(requests reach eligible participants; reminders include participants who answered **No** or have not confirmed gift dispatch)*:
   ```powershell
   python cli.py mail --kind dispatch_request --action queue
   python cli.py mail --kind dispatch_reminders --arrival-date "18th Dec" --action send --via outlook
   ```
3. **Gift Receipt Requests and Reminders** *(requests and reminders skip already-confirmed `Yes`; `No` and unanswered participants remain eligible)*:
   ```powershell
   python cli.py mail --kind receipt_request --arrival-date "24th Dec" --action draft
   python cli.py mail --kind receipt_reminders --arrival-date "24th Dec" --action send --via outlook

   # Use only when the organizer has explicitly approved an early receipt send:
   python cli.py mail --kind receipt_request --arrival-date "24th Dec" --action draft --force
   ```
   The first receipt request or reminder is blocked until the configured `RECEIPT_MIN_DISPATCHED_PERCENT` has confirmed dispatch. Add `--force` only when the organizer has explicitly approved an early send. Once a receipt campaign has recorded successful delivery, later reminders and retries remain unlocked.

   When a participant confirms by chat or another offline channel, use a status pill in **Activity** or **Actions > Manual check-in status**. Choose `Yes`, `No`, or `Unanswered`; the same trusted command is available as `python cli.py set-check-in --giver-id p_001 --purpose receipt --status yes`. Manual `Yes` does not create a thank-you. After a participant submits a real thank-you, receipt cannot be cleared or set to `No`.
4. **Deadline Direct Reveal Fallback**:
   ```powershell
   # Select still-PENDING participants directly from the active database and send by Outlook:
   python cli.py mail --kind unrevealed_fallback --action send --via outlook

   # Target an exported list and enqueue the same fallback campaign:
   python cli.py mail --kind unrevealed_fallback --unrevealed-file "$HOME\Downloads\unrevealed_<draw_id>.xlsx" --action queue

   # Target an exported list and populate Desktop Outlook Drafts:
   python cli.py mail --kind unrevealed_fallback --unrevealed-file "$HOME\Downloads\unrevealed_<draw_id>.xlsx" --action draft --via outlook
   ```
   - `--unrevealed-file` is optional because `cli.py` can select `PENDING` participants directly from the active database. Keep the file option for targeted exports; it remains supported with queued, direct and draft actions.
   - If someone revealed online a second before you ran the command, `cli.py` re-checks the live draw state and **skips** them automatically.
   - Only acknowledged sends mark recipients `FALLBACK_SENT`. A ZIP, `.eml` or Outlook draft leaves them `PENDING`. After sending a direct reveal yourself, use **Reveal tools > Manual direct reveal**, select the participant, tick the confirmation and choose **Record manual send**. This records the send without sending another message.
   - Unwrap reminders include only `PENDING` participants. `--include-revealed` also sends ordering reminders to `REVEALED` participants. Neither mode targets `FALLBACK_SENT`.

#### CLI progress and draft folders

Campaign commands show stage names, real item counts and elapsed time on stderr. During long operations, the interactive display updates every second and shows the time since the last progress update. A moving timer alone does not confirm delivery. Redirected logs use periodic updates instead of terminal redraws.

Each nonempty CLI campaign writes to `<output-dir>/<draw-id>/<campaign>_<UTC timestamp>_<unique suffix>/`. Use only the printed run folder. Older files stay untouched.

#### Retrying a partial campaign

Focused `emails` rows store the latest acknowledged recipient result for each campaign. A normal campaign replaces the previous result for that type; it is **not** a retry. Apps Script, SMTP and Outlook settle failures into the same durable queue.

After checking Sent Items and Outbox, use **Retry failed** under **Latest results** on the **Email** tab, or retry failed recipients through the same `mail` command:

```powershell
# Queue retry for Apps Script or a worker:
python cli.py mail --kind dispatch_request --retry --action queue

# Direct retry through Classic Outlook:
python cli.py mail --kind dispatch_request --retry --action send --via outlook

# Direct SMTP or local draft alternatives:
python cli.py mail --kind dispatch_request --retry --action send --via smtp
python cli.py mail --kind dispatch_request --retry --action draft
```

Kinds: `invites`, `reminders`, `dispatch_request`, `dispatch_reminders`, `receipt_request`, `receipt_reminders`, `unrevealed_fallback`, `reveal_day`, `event_thank_you`. The retry rebuilds messages for failed participants who are still eligible. `reveal_day` is one pairing-free announcement per participant; `event_thank_you` is one shared `To:` thread chunked at 50 participants and anchored on existing participant IDs in the email queue.

Manual Reveal Day and closing campaigns use the same command:

```powershell
python cli.py mail --kind reveal_day --action draft
python cli.py mail --kind reveal_day --action queue
python cli.py mail --kind event_thank_you --action draft --via outlook
python cli.py mail --kind event_thank_you --action queue
```

Use `--action send` with `--via outlook` or `--via smtp` for confirmed direct delivery. The command never initializes another draw. Use one consumer at a time. A provider acknowledgement means submission, not inbox delivery. If the process stops mid-send or settlement fails, the queue marks the ticket for organizer review after its lease expires. Check sent mail before choosing mark sent or retry.

Sending a new campaign, replaying a queue item and consuming a one-time PIN are not idempotent external actions. Organizer forms, settlement receipts and CAS versions prevent an exact stale request from being replayed silently, but a successful provider send must still be treated as an accepted external effect. If storage conflicts after delivery, read the latest draw, campaign or settings state and reconcile it from provider or Sent Items evidence; do not resend merely to complete persistence.

---

### 1.6 Preview check-in emails before sending

The email center and CLI share dispatch and receipt request/reminder campaigns. New mail always uses one `/check-in-confirm#...` link even when only one stage is unresolved. The token contains no Yes/No value, purpose, pairing, note or image. A page preview is side-effect free, and the page renders receipt first and dispatch second from current persisted state. Requests and reminders include `False` or unanswered states and skip current `True` confirmations, including confirmations entered manually by the organizer. Legacy purpose-specific URLs remain compatible for existing mail but are not generated for new sends. Use the ZIP or local draft option to review the exact unified copy before delivery.

The independent receipt and dispatch sections appear above the gift after PIN entry only for people included in a successful acknowledged campaign. ZIP downloads and drafts do not confirm sending. Completed states remain visible without unsafe actions. Receipt `Not yet` only saves `received=false` and does not lock a later thank-you. Positive receipt opens a final dialog with the optional note/photos and the irreversible-submission notice.

**Dispatch by** is the shipping deadline (`DISPATCH_DATE`). **Arrive by** is the expected delivery deadline (`ARRIVAL_DATE`, falling back to `REVEAL_DATE`). **Reveal day** is the Admin pairing unlock calendar date. A campaign override such as `--arrival-date 2026-12-21` changes only that campaign's effective arrival label and persisted participant check-in request.

Use a synthetic TEST draw. Point `PORTAL_BASE_URL` at the test web server and use the same `ADMIN_SESSION_SECRET` on the CLI and server. Deploy the confirmation page before distributing links.

```powershell
python cli.py mail --kind dispatch_request --action draft --output-dir drafts/check-in-preview
```

1. Open one `.eml` in the target mail client. Check one `/check-in-confirm#...` URL. The URL and token must not reveal an answer, purpose, pairing, note or image; neither body should include a PIN or match details.
2. Open the page on a phone. Refresh the dashboard before confirmation: the answer must still be **UNANSWERED**. Receipt appears before dispatch and the page must show only the currently open stages.
3. Choose **Not yet**, confirm, and verify `received=false` or `dispatched=false` with no thank-you mail for a negative receipt. The status remains actionable.
4. Confirm dispatch through its small dialog and verify `dispatched=true` without changing reveal count. Confirm receipt through the final dialog, verify an immutable generic thank-you intent, and confirm the first positive write cannot be replaced by a second submission.

For positive receipt, rehearse all content paths against a throwaway TEST draw:

1. Submit no note and no photo. Verify one generic thank-you email is queued and the encrypted record is an empty valid aggregate.
2. Submit note-only, image-only, then note plus images. Use real JPEG/JPG, PNG, WebP, HEIC, HEIF and AVIF fixtures. GIF, animated/multi-frame, SVG, TIFF, BMP, PDF, damaged and unknown files must fail without changing receipt state.
3. Verify the server applies approved orientation, strips EXIF/GPS/metadata, flattens to one static frame and converts to JPEG. The two normalized files combined must be at most 10 MiB.
4. Inspect the selected database: `participant_thank_you_records` contains ciphertext, not plaintext or base64. Inspect the `THANK_YOU` queue row: it contains no note, image bytes, Santa identity, mailbox, PIN or token.
5. Inspect the received Santa email in a designated test inbox. The note is in the body, JPEGs are direct attachments, the required anonymity sentence is present, and the recipient never receives a reverse Santa mapping.
6. Re-submit the same positive receipt and verify the original content and timestamp remain unchanged and no second mail intent exists.

Check the actual delivery path with a designated test inbox before a live campaign. The browser needs JavaScript, and any mail link rewriting must preserve the part after `#`. Do not forward personalized links or paste them into logs.

All new links use the combined lifetime: the shortest `DISPATCH_EMAIL_MAX_AGE_SECONDS` or `RECEIPT_EMAIL_MAX_AGE_SECONDS` among included purposes (both default seven days). After a recorded send, **Resend check-in email** requests the current unresolved scope; an expired link exposes **Renew link** and preserves that token's original scope. None of these preview or renewal actions records an answer. Drafts, ZIP exports and manual sends outside the app do not enable resends.

---

### 1.7 Participant email recovery

**Forgot PIN?** sends a one-use link to the registered address, never the PIN itself. Open the link in a browser with JavaScript and select **Recover PIN**. The default 60-minute lifetime starts when the sender prepares the email, not when the participant requests it, and can be configured up to 240 minutes. Recovery does not count as a reveal, change dispatch status or regenerate the draw. Older draws without an encrypted PIN require organizer help.

The portal exposes one participant action, **Resend check-in email**. The participant supplies only a registered email; the server selects current open stages and sends one `/check-in-confirm#...` link. The page itself renders receipt first and dispatch second; there is no stage selector or direct Yes/No URL. Confirmed `True` stages are omitted; if both are complete, the neutral response produces no check-in email. Legacy resend URLs remain compatible. The portal queues eligible recovery mail even when consumers are offline.

**Apps Script queue consumer**

1. Keep `GOOGLE_SCRIPT_SECRET` on the portal. In Apps Script project settings, add `CONSUMER_SECRET` with the same value and `PORTAL_BASE_URL` with the portal origin.
2. Paste [Code.gs](../Code.gs) into the project and run `installEmailQueueTrigger` once. Approve its `UrlFetchApp`, trigger and `MailApp` permissions. No Apps Script Web App deployment is required.
3. The one-minute trigger calls the authenticated claim and finish endpoints. It renders nothing itself: the backend re-checks current state, renders each message and returns a signed settlement receipt.

**Local SMTP or Outlook consumer**

1. Keep the same `DATABASE_PLUGIN`, `DATABASE_URL`, active environment, encryption and signing settings, `PORTAL_BASE_URL` and link lifetimes on the portal and sender. The queue stores only draw, giver, kind, state and timing/options, never PINs, addresses or pairings.
2. For SMTP on Windows, macOS or Linux, set `SMTP_HOST`, `SMTP_PORT` (`587` STARTTLS or `465` implicit TLS), `SMTP_SENDER_EMAIL` and `SMTP_APP_PASSWORD` only on the machine/container that sends mail. Keep these values blank on Render. Apps Script and SMTP support `THANK_YOU` JPEG attachments. Classic Outlook cannot receive attachment bytes without temporary filesystem storage, so the application explicitly fails that transport for image-bearing jobs rather than dropping attachments. Start or retry the queue with Apps Script or SMTP for receipt thank-you delivery.
3. Start one `worker` command with `--via smtp` or `--via outlook`. One-shot runs may include `--retry-failed`; add `--watch` for a continuous worker. Each worker registers its transport, refreshes the queue heartbeat on every pass and clears only its local heartbeat on graceful shutdown.

```powershell
# One batch of up to 50 requests:
python cli.py worker --via smtp
# Windows Classic Outlook alternative:
python cli.py worker --via outlook
# Optional one-shot retry for confirmed failed requests:
python cli.py worker --via smtp --retry-failed

# Continuous worker until Ctrl+C:
python cli.py worker --via smtp --watch
# Windows Classic Outlook alternative:
python cli.py worker --via outlook --watch

# Self-hosted Docker profile (same image, SMTP credentials from .env):
docker compose --profile email-worker up
```

Requests remain queued while every consumer is offline and are processed after one starts. Recovery jobs, including `THANK_YOU`, run before campaigns, with at most 50 ready jobs per pass. A thank-you queue row stores only draw scope, recipient giver ID, kind and timing; the note, images, Santa identity and mailbox are loaded privately when the worker prepares the message. Queue rows default to seven days and use `EMAIL_QUEUE_RETENTION_HOURS` for a configurable 1–720-hour window on newly queued or settled rows. A successful count means the selected transport accepted the message, not that it reached the inbox.

The organizer **Overview** shows concise progress and actionable email state. Open **Email** for the resolved provider, queue heartbeat, counts by request type, oldest pending age, campaign results and uncertain outcomes. Open **Activity** for participant dispatch/receipt state, proof and phase-aware exports. Before confirmed sends, the export is **Unrevealed**; after dispatch it promotes **Undispatched**; after receipt it promotes **Unreceived**. Draft ZIPs do not advance that phase.

Confirmed failed sends are not retried automatically. Check Sent Items or provider logs before using an explicit retry. For recovery rows, use `--retry-failed`; for organizer campaigns, use **Retry failed** on Email. A five-minute lease that expires without a confirmed finish appears as **Needs review** and is never silently resent. The organizer chooses **Mark sent** after checking the provider, or **Retry** after confirming no mail was accepted.

Use one web process and one active consumer at a time for predictable operations. Atomic claims prevent simultaneous consumers from claiming the same row. Stopping every consumer does not stop new queue requests. One-time PIN links issued by any queue consumer remain consumable from persistent queue state.

Use **one web worker and one running instance**. Client limits are process-local (default ten requests per five minutes across both actions). Queue-backed PIN links survive restarts while the same queue and draw remain active. The default participant cooldown is five minutes per action.

### Sharing registration

On the organizer **Setup** tab, **Copy registration link** copies the full public registration URL. **Preview registration form** opens the same public page in a new tab. Organizers who participate must submit the same form as everyone else. Previewing does not create a registration or reopen a closed roster.

The admin session expires after 15 minutes without an authenticated admin request, or one hour from login, whichever comes first. Public registration activity does not extend it. Use **Sign out** before leaving a shared computer.

If an admin page, download or form requires a new login, the browser returns to the sign-in screen. Logging in does not repeat the interrupted action. Check the current draw before trying again. Non-browser requests without an active session still receive `401`.

Admin forms that change data or send email are single-use. Successful submissions redirect to a page you can refresh. For another operation, use a fresh form. ZIP previews and spreadsheet downloads remain direct downloads.

### Pairing editor

The pairing editor and Reveal Day board are available to every authenticated organizer. The editor and CLI show all giver and recipient names. Keep them off shared screens and out of redirected logs.

**Portal:** Sign in as an organizer and open the **Pairing editor** tab. Search for one eligible Secret Santa. Choose **Anyone eligible** or **Shortlist**, select the allowed recipients, then **Generate preview**. The first row shows the chosen giver. Review all three changes before choosing **Reroll again**, **Cancel** or **Confirm swap**. Only confirmation writes the rotation. The server preserves one complete loop without self or mutual matches.

The shortlist controls only the chosen giver's new recipient. A person's own gift-giving assignment can be locked while they are still a possible recipient. All three givers whose assignments change must be eligible.

**Local organizer CLI:** Use the same environment, draw store and encryption settings. Listing and previewing do not save assignments. Example IDs below are placeholders. Only the last command writes.

```powershell
python cli.py pairings
python cli.py pairings --reroll p_001
python cli.py pairings --reroll p_001 --recipients p_005 p_009 p_012
python cli.py pairings --reroll p_001 --recipients p_005 p_009 p_012 --again PREVIEW_CODE
python cli.py pairings --reroll p_001 --recipients p_005 p_009 p_012 --confirm PREVIEW_CODE --exclusive
```

`--reroll` takes one giver. `--recipients` takes **possible recipients**, not the other two givers. Supply a single ID for a specific recipient, multiple IDs for a shortlist, or omit the option for an unrestricted reroll. Each reachable recipient has one chance regardless of how many helpers are available. The other two givers are chosen automatically. No eligible option means no change, never a pick outside the shortlist.

Keep the giver and shortlist the same when using a preview code. `--again` prefers a different recipient, then a different helper if only one recipient is possible. `--confirm` uses the exact preview without making a fresh random choice. Do not combine the two actions.

For CLI changes, stop the portal gracefully and stop other writers, then read and preview again before confirming. Reveals are already committed directly, so there is no pending buffer to flush. `--exclusive` is your acknowledgement, not a distributed lock. For browser changes use one web worker and no other writers. Draw writes are conditional: a rotation only succeeds if the stored draw is exactly the one that was read, and a status commit only succeeds if the stored draw id and manifest hash still match. If another writer changed the draw, the write is refused and you preview again.

Only pending givers with no recorded reveal, fallback disclosure or confirmed dispatch can move. Draws must have encrypted PIN records. A status reset cannot make a previously disclosed assignment eligible again going forward. The application cannot reconstruct disclosures erased by older resets or detect unrecorded manual email sends. Record any external fallback sends before editing. Discard outdated direct-reveal drafts, exports and printed lists for affected participants.

The preview expires when the draw or selection changes. Applying it re-encrypts three assignments, verifies the entire draw, keeps the original PINs and sends no mail. With editing enabled the portal verifies and records a reveal before displaying it. Turn the flag off and restart after use. Confirmed rotations remain saved.

## Part 2: Deploying the Web Portal on Render

Nginx serves the React portal and proxies browser API requests, organizer downloads, `/health` and `/ping` to FastAPI. The web portal always queues mail; delivery occurs only when Apps Script, a local SMTP worker or a local Outlook worker consumes the queue.

### Rehearse locally with Docker

Run from the repository root with a test-only `.env` and synthetic data. Keep relay and Outlook delivery disabled. Docker needs BuildKit; Compose requires Docker Compose v2.24 or newer.

```powershell
docker build --tag secret-santa:local .
docker run --rm --stop-timeout 60 --env-file .env -e PORT=8090 -p 127.0.0.1:8090:8090 secret-santa:local
```

From a second terminal, check `curl.exe --fail http://127.0.0.1:8090/health`. Nginx listens on the published port; the single Uvicorn worker is reachable only inside the container. Open `http://127.0.0.1:8090/` for the React portal. Unknown URLs return `404` rather than the React shell.

Run the same read-only browser smoke checks against local Docker or a Render test deployment. The target must report `APP_ENV=test` on `/health`. The checks use real HTTP responses, do not start Vite, and use no credentials or form submissions.

```powershell
$env:PORTAL_SMOKE_URL = 'http://127.0.0.1:8090'
npm --prefix frontend run e2e
Remove-Item Env:PORTAL_SMOKE_URL
```

Set `PORTAL_SMOKE_ORGANIZER_PATH` as well to check organizer deep links and session-required downloads. Use only a synthetic test path, not the live one. Clear both variables after the run. The public smoke checks still run when no organizer path is set.

For Compose, optionally set `PORT` in the test `.env`, then run `docker compose config --quiet`. The `web` service needs a database. Start one with its profile and point `DATABASE_URL` at it:

- **PostgreSQL** (`postgres:17.6-bookworm`, database `secret_santa`, user `santa`): set `POSTGRES_PASSWORD` in `.env`, then `DATABASE_PLUGIN=postgres` and `DATABASE_URL=postgresql://santa:<POSTGRES_PASSWORD>@postgres:5432/secret_santa`. Run `docker compose --profile postgres up --build`.
- **MongoDB** (`mongo:8.0.13-noble`, root user `santa`): set `MONGO_PASSWORD` in `.env`, then `DATABASE_PLUGIN=mongodb` and `DATABASE_URL=mongodb://santa:<MONGO_PASSWORD>@mongodb:27017/secret_santa?authSource=admin`. The checked-in local Compose Mongo service is standalone, so use it only to rehearse startup/read behavior; atomic positive receipt is intentionally rejected until that local service is configured as a replica set. For the complete thank-you flow, use a replica-set test database (for example an isolated Atlas test database) instead.

The `postgres` and `mongodb` services have no published ports and are reachable only on the private internal `data` network, under the hosts `postgres` and `mongodb`. The web service writes directly to the selected primary store; there is no secondary buffer or flush worker.

Back up and restore the selected primary store as one consistent database. Restore into an isolated copy with the matching encryption and draw settings before restarting the app. Live deployments need their own persistent primary store.

### 2.1 Select the test revision

Use the reviewed commit on the release or test branch for the Render test service. Do not change the production branch or service for this rehearsal. Use a separate test store and signing settings, disable delivery, and keep `.env`, participant files, and drafts out of Git and the image.

---

### 2.2 Create the Web Service on Render

1. Sign in to [Render Dashboard](https://dashboard.render.com/) -> **New +** -> **Web Service**. Create a separate test service manually. The checked-in `render.yaml` sets `APP_ENV=live`, so do not import it for this rehearsal.
2. Connect your private GitHub repository:
   - **Branch**: the release or test branch containing the reviewed commit. Render can deploy only commits published to GitHub.
   - **Root Directory**: leave it blank if the Dockerfile is at the repository root.
   - **Runtime**: `Docker`, with `./Dockerfile` and no Docker command override.
   - **Health Check Path**: `/health`
   - **Auto-Deploy**: Off. Configure test-only environment variables before deploying the reviewed commit.

---

### 2.3 Configure Render Environment Variables

In Render -> **Service -> Environment**, set these variables. The checked-in `render.yaml` sets `DATABASE_PLUGIN=postgres` and asks for `DATABASE_URL` as a secret (`sync: false`) together with `MASTER_ENCRYPTION_KEY`, `ADMIN_PIN_HASH`, `ADMIN_MFA_SECRET` and `ADMIN_SESSION_SECRET`. To use MongoDB Atlas instead, set `DATABASE_PLUGIN=mongodb` and an Atlas `DATABASE_URL` in Render -> **Environment**.

| Key | Value on Render |
| :--- | :--- |
| `APP_ENV` | `live` *(or `test` while rehearsing against a separate test database)* |
| `DATABASE_PLUGIN` | `postgres` or `mongodb` (no default) |
| `DATABASE_URL` | Secret URL for that plugin: `postgres://` / `postgresql://` with host and database name and only `?ssl=require` as an option (see [Preparing a PostgreSQL `DATABASE_URL`](#111-preparing-a-postgresql-database_url)), or `mongodb://` / `mongodb+srv://` with a host (MongoDB Atlas) |
| `MASTER_ENCRYPTION_KEY` | **Exact same** `>= 32`-char `MASTER_ENCRYPTION_KEY` used when running `cli.py init-draw` locally |
| `ADMIN_SECRET_PATH` | Your secret path starting with `/` (e.g., `/reveal_yourself/admin/superuser`) |
| `ADMIN_PIN` *(or `ADMIN_PIN_HASH`)* | Your Admin PIN (`>= 6` chars) or its 64-char SHA-256 hex hash |
| `ADMIN_MFA_SECRET` | Your 32-char Base32 Authenticator secret |
| `ADMIN_SESSION_SECRET` | Any random `>= 32`-char secret string |
| `ADMIN_SESSION_IDLE_SECONDS` | Seconds of admin inactivity before login is required again (1-3600, default 900). |
| `APP_URL` | `https://<your-service>.onrender.com` *(self-ping to `/ping` every 10 min to reduce free-tier spin-down; falls back to `RENDER_EXTERNAL_URL` when unset)* |
| `EVENT_NAME` | Event name without the year, e.g. `Secret Santa`. The reveal year is appended. |
| `EVENT_BUDGET` | Positive amount, e.g. `500`. |
| `EVENT_CURRENCY` | Currency code, e.g. `INR`. |
| `DISPATCH_DATE` | Shipping deadline in `YYYY-MM-DD` format, e.g. `2026-12-15`. |
| `ARRIVAL_DATE` | Gift arrival deadline in `YYYY-MM-DD`; defaults to `REVEAL_DATE` when unset. |
| `REVEAL_DATE` | Calendar day when organizer pairings unlock at local midnight, e.g. `2026-12-22`. |
| `AUTOMATION_ENABLED` | `true` to run the configured lifecycle; defaults fail-safe to `false`. |
| `EVENT_TIMEZONE` | Valid IANA timezone, e.g. `Asia/Kolkata`; Windows deployments require the pinned `tzdata==2026.5`. |
| `DRAW_AT` through `THANK_YOU_AT` | Nine chronological local `YYYY-MM-DDTHH:MM` schedules. `REVEAL_DAY_AT` sends only the announcement email and does not unlock pairings. |
| `EMAIL_QUEUE_RETENTION_HOURS` | Queue lifetime on the portal and each consumer, 1-720 hours (default 168). Use the same value everywhere. |
| `PIN_RECOVERY_MINUTES` | One-time recovery link validity, 1-240 minutes (default 60). |
| `RECOVERY_EMAIL_COOLDOWN_SECONDS` | Participant cooldown and client request window, 1-3600 seconds (default 300). |
| `RECOVERY_IP_MAX_REQUESTS` | Requests per client per window, 1-100 (default 10). |

> **Generating `ADMIN_PIN_HASH` (Optional Recommended Hardening for Render)**:
> Instead of storing plaintext `ADMIN_PIN` on Render, you can compute its SHA-256 hex digest locally and set `ADMIN_PIN_HASH` on Render:
> ```powershell
> python -c "import getpass, hashlib; print(hashlib.sha256(getpass.getpass('Admin PIN: ').strip().encode()).hexdigest())"
> ```

---

### Event configuration and migration

Set `DISPATCH_DATE <= ARRIVAL_DATE <= REVEAL_DATE` before creating a draw. When arrival is unset, its effective label defaults to Reveal Day. The portal and giver/shipping mail render all three dates; receipt mail renders Expected by plus Reveal Day. Post-event and security mail contain no past shipping deadlines. The older `EVENT_TITLE`, `BUDGET_LABEL`, `DISPATCH_DATE_LABEL` and `REVEAL_DATE_LABEL` remain display-text compatibility inputs.

Automation uses exact `YYYY-MM-DDTHH:MM` local wall-clock values in `EVENT_TIMEZONE`. The application rejects invalid IANA zones, offsets/seconds in local fields, DST gaps/ambiguity, and non-chronological milestones. The nine steps are draw/invites, reveal reminder, direct reveal fallback, dispatch request/reminder, receipt request/reminder, Reveal Day announcement, and grouped closing thank-you. The scheduler survives restarts through its CAS automation ledger, skips obsolete reminder steps after downtime, and never force-reinitializes an existing draw. At `draw_at`, fewer than two registrations blocks the step visibly until signup is reopened and another participant joins.

`reveal_day_at` schedules an announcement stating when Secret Santas will be revealed. It never decrypts or unlocks pairings. Organizer pairings JSON and `.xlsx` remain backend-locked, with an accurate countdown, until `00:00:00` on `reveal_date` in `event_timezone`. Manual Actions, ZIP drafts, retries, and CLI campaign sends remain available at all times; automated delivery does not disable organizer follow-up rounds.

An active draw keeps its saved title, budget and three deadline labels. Changing defaults does not change the active draw or its pairings. No draw reset is required.

Signups stored as `"{env}:reg"` rows by the previous SQL/MongoDB layout are not read. Finish or export an in-progress event before switching, then initialize the draw in the new database.

### Optional non-live PostgreSQL email-kind constraint refresh

Fresh tables created from current metadata include `reveal_day` and `event_thank_you` in `emails.ck_emails_kind`. For an existing non-live PostgreSQL development/test database created before these kinds existed, refresh only the constraint in an approved maintenance window:

```sql
ALTER TABLE emails DROP CONSTRAINT ck_emails_kind;
ALTER TABLE emails ADD CONSTRAINT ck_emails_kind CHECK (
  kind IN (
    'pin', 'dispatch', 'receipt', 'thank_you', 'check_in',
    'check_in_dispatch', 'check_in_receipt', 'invites', 'reminders',
    'dispatch_request', 'dispatch_reminders', 'receipt_request',
    'receipt_reminders', 'unrevealed_fallback', 'reveal_day', 'event_thank_you'
  )
);
```

Rollback before reusing an older application revision, after confirming no rows use either new kind:

```sql
SELECT kind, count(*) FROM emails
WHERE kind IN ('reveal_day', 'event_thank_you') GROUP BY kind;

ALTER TABLE emails DROP CONSTRAINT ck_emails_kind;
ALTER TABLE emails ADD CONSTRAINT ck_emails_kind CHECK (
  kind IN (
    'pin', 'dispatch', 'receipt', 'thank_you', 'check_in',
    'check_in_dispatch', 'check_in_receipt', 'invites', 'reminders',
    'dispatch_request', 'dispatch_reminders', 'receipt_request',
    'receipt_reminders', 'unrevealed_fallback'
  )
);
```

Never run this maintenance against `APP_ENV=live` as part of the automated feature rollout. MongoDB has no equivalent stored check constraint because current document validation is model-backed.

For mail, `PORTAL_BASE_URL` takes precedence over `RENDER_EXTERNAL_URL`. Local TEST runs can fall back to loopback. LIVE mail with participant links requires an HTTPS public URL. `APP_URL` is for keep-alive only.

### Rehearse cutover and rollback

1. Verify the exact test revision in Render's deploy history. Leave Render in charge of HTTPS and the public `PORT`; Uvicorn remains private. Confirm `/health` and run the browser smoke checks against the test URL. Review startup and shutdown logs without capturing private links or credentials.
2. With synthetic data only, exercise registration, match reveal, independent dispatch/receipt, negative receipt, note-only/image-only/both/generic positive receipt, Santa-only previews, queue delivery, organizer sign-in and downloads. Check ciphertext, transaction rollback, duplicate submission, durable queue and primary-store state after restart. Run the separate Docker and Compose lifecycle checks; the hosted smoke suite does not verify database failure recovery or process shutdown.
3. Before production cutover, pause CLI and Outlook writers, let the old web process finish current requests, and confirm it has stopped before the replacement can use the same store. [Render's normal deploy and restart can overlap instances](https://render.com/docs/deploys#zero-downtime-deploys), even with one configured instance. Keep cutover blocked until a stop-before-start procedure has been rehearsed and approved.
4. Rehearse rollback to the last verified revision against the current synthetic data. Stop the replacement first. Verify that rollback preserves confirmed rotations, pending email requests, and delivery history without restoring an older snapshot over newer data.

### 2.4 Go-Live Checklist

Use this checklist only after the cutover rehearsal passes and the production rollout is approved separately. For an existing draw, reuse its verified store and keys; do not run `init-draw` to deploy or roll back the web app.

1. Deploy on Render and verify `https://<your-service>.onrender.com/health` returns `{"status":"ok","environment":"live"}`.
2. Verify `https://<your-service>.onrender.com/admin` returns `404`.
3. Update your local `.env`:
   - `APP_ENV=live`
   - `PORTAL_BASE_URL=https://<your-service>.onrender.com`
   - Ensure `MASTER_ENCRYPTION_KEY` in local `.env` is identical to Render's `MASTER_ENCRYPTION_KEY`.
4. For an existing draw, verify it loads from the existing store without initializing or sending anything. Only for a new event, run `init-draw` against the verified Excel file and follow the chosen delivery workflow in [Section 1.3](#13-initialize-the-draw--deliver-invite-pins-init-draw).
5. Open `https://<your-service>.onrender.com<ADMIN_SECRET_PATH>`, log in with `ADMIN_PIN` + Authenticator 6-digit code, and confirm the **Draw integrity** card shows **Verified**.
