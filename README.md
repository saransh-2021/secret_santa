# Zero-Knowledge Secret Santa Platform

A zero-knowledge Secret Santa gift-exchange platform built with **FastAPI (SSR)**, **AES-256-GCM dual-lock + outer-envelope encryption**, **Single-Cycle Hamiltonian pairing**, and **GitHub Secret Gist** persistence.

---

## Key Architecture & Security Guarantees

1. **Single-Cycle Hamiltonian Pairing (`100% Accuracy`)**:
   - Every participant gives `1` gift and receives `1` gift in a single continuous loop (`cycle_length == N`).
   - Zero self-matches (`A -> A`) and zero 2-person mutual swaps (`A <-> B` when `N > 2`).
   - Verified before any write by an in-memory **Pre-Flight Zero-Knowledge Self-Test** that test-decrypts every participant PIN lock and fallback lock and verifies every commitment hash.
2. **Triple-Layer Encryption (Zero Plaintext in GitHub Gist)**:
   - **Participant Lock (`user_encrypted_blob`)**: Uniform `512`-byte padded JSON (`Name`, `Email-id`, `Address`, `Phone Number` always shown + `Interests` and `Please Avoid` shown when provided) encrypted with each participant's random Base62 PIN via `PBKDF2-HMAC-SHA256` (`210,000` iterations) + `AES-256-GCM` bound to `draw_id:giver_id`.
   - **Fallback Lock (`fallback_encrypted_blob`)**: Identical uniform `512`-byte payload encrypted with `MASTER_ENCRYPTION_KEY` for targeted unrevealed fallback emails.
   - **Full Outer Gist Envelope**: The entire `DrawManifest` JSON stored inside `secret_santa_manifest.json` on GitHub Gist is encrypted with `MASTER_ENCRYPTION_KEY` (`AES-256-GCM`), exposing zero plaintext names, emails, or statuses in the Gist.
3. **Immutable Reveals & 3-Minute Write-Behind Gist Batching**:
   - Repeating `POST /reveal` 1 time or 100 times recomputes `match_commitment_hash` (`hmac.compare_digest`) and is mathematically guaranteed to show the exact same recipient.
   - Participant reveals update in-memory state in `<1 ms` and batch-sync to GitHub Gist every **3 minutes** (`GIST_FLUSH_INTERVAL_SECONDS=180`), with immediate zero-loss flush on server shutdown (`SIGTERM`) and on Admin Dashboard / `.xlsx` download requests.
4. **Strict Separation of Mail & Web Runtime**:
   - **Local Organizer CLI (`cli.py`)**: Generates double-clickable `.eml` files (`X-Unsent: 1`) and automates Desktop Classic Outlook (`--outlook-drafts` or `--outlook-send`, MFA-friendly with zero passwords in `.env`).
   - **Hosted Render Web Portal (`app/`)**: Has **zero** email-sending endpoints or dependencies for either participants or admins.
5. **Stealth Admin Portal (`PIN` + `TOTP MFA`)**:
   - Mounted only at `ADMIN_SECRET_PATH` (all obvious paths such as `/admin`, `/login`, `/docs` return `404`).
   - Protected by constant-time `ADMIN_PIN` / `ADMIN_PIN_HASH` verification + 6-digit `pyotp` Authenticator code with 30-second window anti-replay and `HttpOnly`, `SameSite=Strict` signed session cookies.

---

## Gift Dispatch Tracking

After revealing their match, participants can mark their gift as dispatched or not yet dispatched. The admin dashboard shows each answer and offers an undispatched spreadsheet. The pending count includes both "No" and unanswered; these are self-reported, not delivery verification.

Participants can also answer from a personal email without logging in or revealing their match. Draft the initial request for everyone, then follow up only with people who answered **Not Yet** or have not responded:

```powershell
python cli.py send-dispatch-request --draft-only
python cli.py send-dispatch-reminders --draft-only
```

The commands write to `drafts/dispatch_requests` and `drafts/dispatch_reminders` respectively. Use a fresh `--output-dir` per run to avoid mixing old and new lists. Review the drafts before using `--outlook-drafts` or `--outlook-send` instead of `--draft-only`. The initial request never invokes Outlook without an explicit flag. Reminders still honor `OUTLOOK_MODE` when no flag is given. Neither command needs invitation drafts or PINs.

Set `PORTAL_BASE_URL` to the deployed portal (HTTPS in LIVE). The CLI and server must use the same environment, draw and `ADMIN_SESSION_SECRET`. Keep these emails private: anyone with a link can confirm that answer. Links expire seven days after drafting by default (`DISPATCH_EMAIL_MAX_AGE_SECONDS`); a shorter server lifetime takes precedence. Regenerate expired drafts.

Opening a link only previews the signed answer in a browser with JavaScript. A separate confirmation saves it. Participants can later switch from **Not Yet** to **Dispatched!** using the same email. Email links cannot undo a confirmed dispatch. For corrections, use the PIN-protected portal.

Like reveals, dispatch updates are buffered in memory and normally reach Gist on the next batch flush. A separate CLI process may therefore read stale statuses; check the dashboard and allow time for a successful flush before preparing reminders. A failed flush leaves updates pending for retry.

---

## Project Structure

```text
secret_santa_app/
├── .env.example                 # Environment template (copy to .env locally)
├── DEPLOY.md                    # 2-part runbook: (1) Local CLI, (2) Render Deployment
├── README.md                    # Architecture, configuration & test guide
├── cli.py                       # Local organizer CLI (init-draw, send-unrevealed, setup-mfa)
├── pyproject.toml               # Strict ruff, mypy, and pytest configuration
├── render.yaml                  # Render web service deployment blueprint
├── requirements.txt             # Pinned runtime dependencies
├── app/
│   ├── constants.py             # Single source of truth for all domain constants
│   ├── settings.py              # Typed TEST / LIVE environment configuration
│   ├── main.py                  # FastAPI SSR app factory + lifespan flush worker
│   ├── models/domain.py         # Typed domain models & manifest SHA-256 integrity
│   ├── repositories/
│   │   └── gist_store.py        # Encrypted GitHub Gist repo + 3-min write-behind batcher
│   ├── security/
│   │   ├── crypto.py            # Base62 PINs, AES-256-GCM dual locks & outer envelope
│   │   ├── mfa.py               # Constant-time PIN, TOTP anti-replay & signed cookies
│   │   ├── rate_limit.py        # Sliding-window IP & per-account brute-force protection
│   │   └── sanitize.py          # Spreadsheet formula neutralization & input validation
│   ├── services/
│   │   ├── excel_io.py          # Input .xlsx reader, template builder & unrevealed exporter
│   │   ├── matcher.py           # Single-loop Hamiltonian matcher & ZK proof verifier
│   │   └── mailer.py            # Crimson/cream .eml drafter & Desktop Outlook COM
│   ├── routes/
│   │   ├── public.py            # GET /, POST /reveal, GET /health
│   │   └── admin.py             # Hidden <ADMIN_SECRET_PATH> dashboard & .xlsx download
│   └── templates/               # Auto-escaped Jinja2 web & HTML email templates
└── tests/                       # Full unit, property (500-run), security & E2E test suite
```

---

## Input Excel Format

Single worksheet with these exact 6 column headers in Row 1:

| Column Header | Required? | Notes |
| :--- | :--- | :--- |
| `Name` | Required | Unique display name shown in the participant dropdown |
| `Interests` | Optional | Friendly gift inspiration hint (does not restrict the Santa) |
| `Address` | Required | Full gift delivery address |
| `Phone Number` | Required | Delivery contact phone (`int`, `float`, or text normalized automatically) |
| `Email-id` | Required | Unique participant email address |
| `Please Avoid (Optional)` | Optional | Optional allergies/preferences note |

---

## Environment Variables Reference (`.env`)

| Variable | Purpose |
| :--- | :--- |
| `APP_ENV` | `test` (uses `GITHUB_GIST_ID_TEST` + shows sandbox banner) or `live` (uses `GITHUB_GIST_ID_LIVE` + enforces production checks) |
| `GITHUB_TOKEN` | Fine-grained GitHub token with **Account Permission -> Gists: Read and write** |
| `GITHUB_GIST_ID_TEST` | Gist ID hash for testing (`https://gist.github.com/<user>/<GIST_ID>`) |
| `GITHUB_GIST_ID_LIVE` | Gist ID hash for the live draw |
| `GIST_FLUSH_INTERVAL_SECONDS` | Batched Gist write-behind interval in seconds (default `180` = 3 minutes) |
| `MASTER_ENCRYPTION_KEY` | `>= 32`-char secret key encrypting the outer Gist envelope and unrevealed fallback locks (**must match between local `.env` and Render**) |
| `ADMIN_SECRET_PATH` | Hidden URL path for the organizer dashboard (e.g., `/reveal_yourself/admin/superuser`) |
| `ADMIN_PIN` / `ADMIN_PIN_HASH` | Organizer PIN (`>= 6` chars) or its 64-char SHA-256 hex digest |
| `ADMIN_MFA_SECRET` | 32-char Base32 TOTP secret generated via `cli.py setup-mfa` |
| `ADMIN_SESSION_SECRET` | `>= 32`-char random secret used to sign admin session cookies |
| `REVEAL_DAY_PAIRINGS_ENABLED` | `false` by default (zero-knowledge admin view); set to `true` on Reveal Day so admin can view & download full `Santa -> Recipient` pairings (`.xlsx`) for the game |
| `EVENT_TITLE` | Display heading shown on web pages and email banners (e.g., `Secret Santa 2026`) |
| `BUDGET_LABEL` | Gift budget text shown in guidelines cards and emails (e.g., `Rs 500/-`) |
| `DISPATCH_DATE_LABEL` | Target gift dispatch date text shown in timelines (e.g., `Dec 15th`) |
| `REVEAL_DATE_LABEL` | Final celebration reveal date text shown in timelines (e.g., `Dec 22nd`) |
| `PORTAL_BASE_URL` | Public Render URL embedded inside invite emails |
| `APP_URL` | Self-ping keep-alive base URL (pings `<APP_URL>/ping` every 10 min so Render free tier stays awake; leave blank locally, auto-falls back to Render's `RENDER_EXTERNAL_URL`) |
| `OUTLOOK_MODE` | Local CLI Desktop Outlook mode: `none` (`.eml` only), `drafts`, or `send` |
| `TEST_SAFE_RECIPIENT_OVERRIDE` | In `APP_ENV=test`, redirects all participant emails to one safe test inbox |

---

## Quality & Verification Suite

Run from inside `secret_santa_app/`:

```powershell
& "..\.venv\Scripts\python.exe" -m ruff check .
& "..\.venv\Scripts\python.exe" -m ruff format --check .
& "..\.venv\Scripts\python.exe" -m mypy --strict app tests cli.py
& "..\.venv\Scripts\python.exe" -m pytest -v
```

See [DEPLOY.md](DEPLOY.md) for step-by-step instructions on running `cli.py` locally and deploying on Render.
