# Operations & Deployment Guide (`DEPLOY.md`)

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
   - `STORAGE_BACKEND=gist` (or `sql` / `mongodb`).
   - `GITHUB_TOKEN=<fine-grained PAT with Gists: Read and write>`.
   - `GITHUB_GIST_ID_TEST=<test gist id>` and `GITHUB_GIST_ID_LIVE=<live gist id>` (only the ID hash from the end of the Gist URL, each initialized with any dummy file on GitHub).
   - `MASTER_ENCRYPTION_KEY`, `ADMIN_SESSION_SECRET`, and `ADMIN_PIN_HASH` from Step 4 (**save `MASTER_ENCRYPTION_KEY` — Render needs the exact same value** to decrypt the outer envelope; leave `ADMIN_PIN=` blank when using `ADMIN_PIN_HASH`).
   - `ADMIN_SECRET_PATH` and `PORTAL_BASE_URL`.
   - Optional during `APP_ENV=test`: set `TEST_SAFE_RECIPIENT_OVERRIDE=johndoe@example.com` so every test email is routed only to your own inbox.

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
3. Encrypts the entire `DrawManifest` outer envelope with `MASTER_ENCRYPTION_KEY` and uploads it to your active database (`GitHub Gist`, `PostgreSQL`, or `MongoDB`).
4. Always writes double-clickable `.eml` files (`X-Unsent: 1`) into `drafts\invites\`.

Choose **any** of the 3 email delivery workflows below (works seamlessly with MFA-enabled corporate Desktop Classic Outlook, or you can initialize and send everything online from the Render Admin Dashboard):

- **Mode A — `.eml` Files Only (Double-Click in Explorer -> Click Send in Outlook)**:
  ```powershell
  python cli.py init-draw --excel "team_participants.xlsx" --draft-only
  ```
- **Mode B — `.eml` Files + Populate Desktop Outlook `Drafts` Folder Automatically**:
  *(Make sure Classic Desktop Outlook is open and signed in, then run:)*
  ```powershell
  python cli.py init-draw --excel "team_participants.xlsx" --outlook-drafts
  ```
  Review the crimson-and-cream cards inside your Outlook **Drafts** folder and click **Send**, or double-click any `.eml` file in `drafts\invites\`.
- **Mode C — `.eml` Files + Auto-Send All Invite Emails via Desktop Outlook**:
  ```powershell
  python cli.py init-draw --excel "team_participants.xlsx" --outlook-send
  ```

*(Safety Lock: Re-running `init-draw` against an already-populated database is blocked by default so an active draw can never be overwritten accidentally. Pass `--force-reinitialize` only when intentionally replacing a draw.)*

---

### 1.4 Test the Web Portal Locally Before Going Live

```powershell
uvicorn app.main:get_asgi_app --factory --port 8000
```

- **Participant Portal**: `http://127.0.0.1:8000/`
- **Health Check**: `http://127.0.0.1:8000/health`
- **Hidden Admin Dashboard**: `http://127.0.0.1:8000<ADMIN_SECRET_PATH>` (log in with `ADMIN_PIN` + 6-digit Authenticator code).

---

### 1.5 Send Reminders or Direct Matches to Unrevealed Participants

1. **Individualistic Reminders (`send-reminders`)**:
   ```powershell
   python cli.py send-reminders --arrival-date "20th Dec" --outlook-send
   ```
2. **Urgent Gift Dispatch Reminders (`send-dispatch-reminders`)** *(emails only participants who answered **No** or haven't confirmed gift dispatch yet)*:
   ```powershell
   python cli.py send-dispatch-reminders --arrival-date "18th Dec" --outlook-send
   ```
3. **Deadline Direct Reveal Fallback (`send-unrevealed`)**:
   ```powershell
   # Populate Desktop Outlook Drafts + write .eml files ONLY for still-PENDING participants:
   python cli.py send-unrevealed --unrevealed-file "$HOME\Downloads\unrevealed_<draw_id>.xlsx" --outlook-drafts

   # Or auto-send immediately via Desktop Outlook:
   python cli.py send-unrevealed --unrevealed-file "$HOME\Downloads\unrevealed_<draw_id>.xlsx" --outlook-send
   ```
   - If someone revealed online a second before you ran the command, `cli.py` re-checks the live Gist state and **skips** them automatically.
   - Everyone processed is marked `FALLBACK_SENT` in the Gist.

---

### 1.6 Preview the dispatch emails before sending

The email center and CLI share two campaigns: **Gift Dispatch Check-in** for everyone and **Urgent Gift Dispatch Reminders** for participants who have not confirmed dispatch. Both produce signed response links and a portal fallback, without including PINs. Use the ZIP or local draft option to review them before delivery.

The dispatch panel appears above the gift after PIN entry only for people included in a successful dispatch check-in or reminder send through the Google relay or `--outlook-send`. ZIP downloads and drafts do not confirm sending. The portal cannot detect messages sent manually outside the application. After a separate CLI send, allow the web server's manifest cache to refresh and reopen the match. Older draws without a recorded send start with the panel hidden.

**Dispatch by** is the shipping deadline (`DISPATCH_DATE`). **Target arrival** defaults to reveal day (`REVEAL_DATE`), inclusive. An arrival override such as `--arrival-date 2026-12-21` changes only the target arrival for that campaign and its participants' dispatch panel.

Use a synthetic TEST draw. Point `PORTAL_BASE_URL` at the test web server and use the same `ADMIN_SESSION_SECRET` on the CLI and server. Deploy the confirmation page before distributing links. Use a fresh output directory for each batch.

```powershell
python cli.py send-dispatch-request --draft-only --output-dir drafts/check-in-preview
```

1. Open one `.eml` in the target mail client. Check the personalized greeting, arrival date, **Dispatched!** and **Not Yet**. Neither the HTML nor the plain-text message should include a PIN or match details.
2. Open **Not Yet** on a phone. Before confirming, refresh the dashboard: the answer should still be **UNANSWERED**. Confirm and check for **NO**. No PIN or match reveal is required.
3. Use **Dispatched!** from the same email on desktop. Confirm, refresh the dashboard and check for **YES** with no change to the reveal count. The participant should disappear from the undispatched spreadsheet.
4. Reopen **Not Yet** and confirm again. The dashboard should stay at **YES**. After a successful Gist flush, `python cli.py send-dispatch-reminders --draft-only` should skip this participant.

Check the actual delivery path with a designated test inbox before a live campaign. The browser needs JavaScript, and any mail link rewriting must preserve the part after `#`. Do not forward personalized links or paste them into logs.

Dispatch links expire after `DISPATCH_EMAIL_MAX_AGE_SECONDS` (default seven days). When the Google Apps Script relay is configured, an expired link for the current draw offers **Send Me a New Link**. This sends fresh choices to the registered address without saving a response. With no relay or an incomplete link, use the portal or ask the organizer for a new draft. Email requests are limited per client and participant. Changing a confirmed **Yes** to **No** requires the portal PIN.

---

### 1.7 Participant PIN recovery

**Forgot PIN?** sends a separate one-use recovery link to the registered address through the configured Google Apps Script relay. The email never contains the PIN. In TEST, set `TEST_SAFE_RECIPIENT_OVERRIDE` to a designated test inbox before trying real delivery. Use a synthetic draw and HTTPS for hosted testing.

Open the link in a browser with JavaScript and select **Show My PIN**. The link expires after 15 minutes and is consumed on redemption. This recovers the existing PIN; it does not regenerate the draw, change dispatch status or count as a reveal. The request page does not confirm membership. With no relay, no encrypted PIN in an older draw, or no email after a few minutes, contact the organizer.

Use **one web worker and one running instance** for self-service recovery. Pending recovery links and request limits are process-local, even when draw storage uses Redis. Restarts invalidate pending PIN links. Each recovery action has a five-minute cooldown per participant; a client can make ten recovery requests in five minutes across both actions. A shared one-use store would be required before enabling multiple instances.

## Part 2: Deploying the Web Portal on Render

The hosted Render web service serves the zero-knowledge web portal (`GET /`, `GET /register`, `POST /reveal`, `POST /dispatch-status`, `GET /health`, and your hidden `ADMIN_SECRET_PATH`). Email delivery stays disabled on the web portal unless you explicitly configure the optional Google Apps Script HTTPS relay (`GOOGLE_SCRIPT_WEBHOOK_URL` + `GOOGLE_SCRIPT_SECRET`).

### 2.1 Push `secret_santa_app` to Your Private GitHub Repository

Inside `secret_santa_app/` (which uses repo-local Git configuration only — `.env`, `*.xlsx`, `*.eml`, and `drafts/` are excluded by `.gitignore`):

```powershell
cd "secret_santa_app"
git status
git push -u origin main
```

---

### 2.2 Create the Web Service on Render

1. Sign in to [Render Dashboard](https://dashboard.render.com/) -> **New +** -> **Web Service** (or **Blueprint** using `render.yaml`).
2. Connect your private GitHub repository:
   - **Root Directory**: leave blank if `secret_santa_app/` is the repo root, or set to `secret_santa_app` if pushing from a parent folder.
   - **Runtime**: `Python 3`
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `uvicorn app.main:get_asgi_app --factory --host 0.0.0.0 --port $PORT`
   - **Health Check Path**: `/health`

---

### 2.3 Configure Render Environment Variables

In Render -> **Service -> Environment**, set these variables:

| Key | Value on Render |
| :--- | :--- |
| `PYTHON_VERSION` | `3.12.7` |
| `APP_ENV` | `live` *(or `test` while rehearsing against `GITHUB_GIST_ID_TEST`)* |
| `GITHUB_TOKEN` | Your fine-grained GitHub token (`Gists: Read and write`) |
| `GITHUB_GIST_ID_LIVE` | Your live Secret GitHub Gist ID |
| `GITHUB_GIST_ID_TEST` | *(Optional)* Your test Secret GitHub Gist ID |
| `GIST_FLUSH_INTERVAL_SECONDS` | `180` |
| `MASTER_ENCRYPTION_KEY` | **Exact same** `>= 32`-char `MASTER_ENCRYPTION_KEY` used when running `cli.py init-draw` locally |
| `ADMIN_SECRET_PATH` | Your secret path starting with `/` (e.g., `/reveal_yourself/admin/superuser`) |
| `ADMIN_PIN` *(or `ADMIN_PIN_HASH`)* | Your Admin PIN (`>= 6` chars) or its 64-char SHA-256 hex hash |
| `ADMIN_MFA_SECRET` | Your 32-char Base32 Authenticator secret |
| `ADMIN_SESSION_SECRET` | Any random `>= 32`-char secret string |
| `APP_URL` | `https://<your-service>.onrender.com` *(self-ping keep-alive every 10 min to `/ping` so Render never sleeps; also auto-detects `RENDER_EXTERNAL_URL`)* |
| `REVEAL_DAY_PAIRINGS_ENABLED` | `false` *(flip to `true` on Reveal Day to view & download `Santa -> Recipient` `.xlsx` pairings in the Admin Dashboard)* |
| `EVENT_NAME` | Event name without the year, e.g. `Secret Santa`. The reveal year is appended. |
| `EVENT_BUDGET` | Positive amount, e.g. `500`. |
| `EVENT_CURRENCY` | Currency code, e.g. `INR`. |
| `DISPATCH_DATE` | Shipping deadline in `YYYY-MM-DD` format, e.g. `2026-12-15`. |
| `REVEAL_DATE` | Reveal day and default arrival deadline, e.g. `2026-12-22`. |
| `PIN_RECOVERY_MINUTES` | One-time recovery link validity, 1-60 minutes (default 15). |
| `RECOVERY_EMAIL_COOLDOWN_SECONDS` | Participant cooldown and client request window, 1-3600 seconds (default 300). |
| `RECOVERY_IP_MAX_REQUESTS` | Requests per client per window, 1-100 (default 10). |

> **Generating `ADMIN_PIN_HASH` (Optional Recommended Hardening for Render)**:
> Instead of storing plaintext `ADMIN_PIN` on Render, you can compute its SHA-256 hex digest locally and set `ADMIN_PIN_HASH` on Render:
> ```powershell
> python -c "import getpass, hashlib; print(hashlib.sha256(getpass.getpass('Admin PIN: ').strip().encode()).hexdigest())"
> ```

---

### Event configuration and migration

Set both event dates before creating a draw. Dispatch may be on reveal day, but not later. The portal and mail render English ordinals automatically. With dates omitted, the default season uses December 15 and 22 of the current UTC year. The older `EVENT_TITLE`, `BUDGET_LABEL`, `DISPATCH_DATE_LABEL` and `REVEAL_DATE_LABEL` are still accepted as display text. Use the typed keys instead of mixing the two formats for a new event.

An active draw keeps its saved title, budget and deadline labels. Changing the defaults does not change an existing draw or its pairings. No data migration or draw reset is required.

For mail, `PORTAL_BASE_URL` takes precedence over `RENDER_EXTERNAL_URL`. Local TEST runs can fall back to loopback. LIVE mail with participant links requires an HTTPS public URL. `APP_URL` is for keep-alive only.

### 2.4 Go-Live Checklist

1. Deploy on Render and verify `https://<your-service>.onrender.com/health` returns `{"status":"ok","environment":"live"}`.
2. Verify `https://<your-service>.onrender.com/admin` returns `404`.
3. Update your local `.env`:
   - `APP_ENV=live`
   - `PORTAL_BASE_URL=https://<your-service>.onrender.com`
   - Ensure `MASTER_ENCRYPTION_KEY` in local `.env` is identical to Render's `MASTER_ENCRYPTION_KEY`.
4. Run `init-draw` locally against your final verified Excel file (`--outlook-drafts` or `--outlook-send`) to populate `GITHUB_GIST_ID_LIVE` and send each teammate their private Base62 PIN + Render portal link.
5. Open `https://<your-service>.onrender.com<ADMIN_SECRET_PATH>`, log in with `ADMIN_PIN` + Authenticator 6-digit code, and confirm the **Zero-Knowledge Integrity Proof** card shows `VERIFIED ✓`.
