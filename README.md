# <img src="./frontend/src/assets/brand/secret-santa.svg" alt="Zero-Knowledge Secret Santa logo" width="32" height="32" align="absbottom" />&nbsp; Zero-Knowledge Secret Santa Platform

> **Cryptographically Verifiable, Zero-Knowledge Gift Exchange Engine** — A 100% online Secret Santa platform with a **React** single-page portal, a **FastAPI** JSON API, **Single-Cycle Hamiltonian Graph Pairing**, focused **AES-256-GCM** storage, a **PostgreSQL or MongoDB** database plugin, independent receipt/dispatch check-ins, and private recipient thank-you delivery through a durable email queue.

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.167.0-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Cryptography](https://img.shields.io/badge/Security-AES--256--GCM%20%7C%20PBKDF2-critical?logo=letsencrypt&logoColor=white)](https://cryptography.io/)
[![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2.1%20Async-D71F00?logo=sqlalchemy&logoColor=white)](https://www.sqlalchemy.org/)
[![MongoDB](https://img.shields.io/badge/MongoDB-Async%20PyMongo-47A248?logo=mongodb&logoColor=white)](https://www.mongodb.com/)
[![React](https://img.shields.io/badge/React-19%20%2B%20Vite-61DAFB?logo=react&logoColor=white)](https://react.dev/)
[![Architecture](https://img.shields.io/badge/Architecture-Zero--Knowledge%20SPA-FF6F00?logo=render&logoColor=white)](demo/README.md)

<div align="center">
  <img src="./docs/assets/0.%20Unwrap%20Animation%20Demo.gif" alt="Secret Santa participant login, gift unwrap, and private match reveal" width="820" style="border-radius: 10px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><strong><a href="demo/README.md">Try locally</a></strong> with the 0-command executable or 1-command <code>uvx</code> launch.</p>
</div>

---

<a id="table-of-contents"></a>
## 📑 Table of Contents

1. [🌟 Overview & Sellable Value Proposition](#overview)
2. [⚡ Zero-Knowledge Secret Santa vs. Traditional Draw Tools](#comparison)
3. [✨ Key Product Features](#key-features)
4. [🏛️ System Architecture](#system-architecture)
5. [🔄 Core Execution Workflows](#workflows)
6. [📂 Directory Structure](#directory-structure)
7. [🛠️ Tech Stack & Tooling](#tech-stack)
8. [🚀 Getting Started](#getting-started)
9. [🗄️ Database Plugins & Email Queue Setup](#cloud-setup)
10. [🔌 API & Route Reference](#api-reference)
11. [💼 Resume & Portfolio Highlights](#portfolio-highlights)
12. [🤝 Contributing](#contributing)
13. [🎁 Try the local demo](demo/README.md)

---

<a id="overview"></a>
## 🌟 Overview & Sellable Value Proposition

In almost every corporate or community Secret Santa draw, organizers face an uncomfortable paradox: **if the organizer runs the draw, they see who got whom (ruining the surprise for themselves), and if they use a black-box script, they live in fear that the pairing is broken, someone got themselves, or repeat logins will show inconsistent matches.** Worse yet, free cloud platforms like Render block outbound SMTP ports (`25`, `465`, `587`), forcing organizers into clumsy local scripts.

**Zero-Knowledge Secret Santa** solves all three problems mathematically and architecturally:

1. **Mathematically Proven Single-Cycle Hamiltonian Pairing**: Guarantees every participant gives `1` gift and receives `1` gift in a **single continuous closed loop of length $N$** (`0` self-matches, `0` isolated 2-person mutual swaps when $N > 2$). Before saving a draw, an automated **Pre-Flight Zero-Knowledge Self-Test** test-decrypts every lock in memory and verifies all 6 mathematical invariants without exposing a single match to the organizer.
2. **Triple-Layer Authenticated Encryption (`AES-256-GCM`)**: Each participant's match card (`Name`, `Email-id`, `Delivery Address`, `Phone Number`, `Interests`, `Please Avoid`) is padded to a uniform `512` bytes (preventing ciphertext length analysis) and encrypted under separate locks using `PBKDF2-HMAC-SHA256` (`210,000` iterations) + `AES-256-GCM` with Associated Authenticated Data (`AAD`) bound to `draw_id:giver_id`. Even the outer database payload is encrypted end-to-end.
3. **Configure-Once Automated Lifecycle with Manual Override**: Set three event dates, one IANA timezone, and nine date-times once. The scheduler closes signup, creates the verified draw, and queues invites, reminders, direct reveal fallback, dispatch/receipt check-ins, Reveal Day announcement, and one grouped closing thank-you. Every campaign remains manually repeatable through Actions, ZIP drafts, SMTP, Outlook and CLI.

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="comparison"></a>
## ⚡ Zero-Knowledge Secret Santa vs. Traditional Draw Tools

| Dimension | 🎅 Zero-Knowledge Secret Santa | 🎲 Traditional Generators / Spreadsheets |
|---|---|---|
| **Organizer Privacy** | **True Zero-Knowledge** — Matches & addresses are AES-256-GCM encrypted; even DB admins see only ciphertext | Organizer sees the full plaintext spreadsheet or database table |
| **Pairing Topology** | **Single Hamiltonian Cycle ($N$-loop)** — 0 self-draws, 0 mutual `A <-> B` swaps, verified by pre-flight proof | Naive random shuffle prone to disjoint sub-loops (`A <-> B`) or self-match retries |
| **Reveal Consistency** | **Cryptographic Commitment (`SHA-256` + `AAD`)** — Verified via `hmac.compare_digest` on every reveal | Stateless or mutable rows that can drift if re-run |
| **Database Flexibility** | **Database Plugins** — **PostgreSQL** (Neon / Supabase) or **MongoDB Atlas**, one per deployment, chosen with `DATABASE_PLUGIN` | Hardcoded to a single vendor or local CSV file |
| **Write Scalability** | **Focused Conditional Writes** — one participant, campaign or setting change is committed directly to PostgreSQL or MongoDB | Synchronous whole-file rewrites or unpooled DB connections |
| **Email Delivery** | Durable queue consumed by **Apps Script**, direct **TLS SMTP**, Classic Outlook, or local `.zip` `.eml` drafts | The hosted portal only stores intent; consumer credentials remain outside the portal where possible |
| **Admin Security** | **Stealth Route (`404` on `/admin`)** + **Role-Based Organizer Accounts (`organizer_users`)** + Constant-Time PIN + **6-Digit TOTP MFA** with Anti-Replay | Basic password prompt on predictable `/admin` or `/login` URLs; zero-account **Participant** access remains unchanged |

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="key-features"></a>
## ✨ Key Product Features

<a id="feature-zk-crypto"></a>
### 🔐 1. Triple-Lock AES-256-GCM Vault & Uniform Padding
- **Uniform 512-Byte Payload Padding**: Plaintext JSON payloads are prefixed with a 2-byte big-endian length header and zero-padded to exactly `512` bytes before encryption so ciphertext size never leaks the length of a recipient's name or address.
- **Independent Cryptographic Locks per Entry**:
  1. `user_encrypted_blob`: Unlocked only by the participant's 8-character Base62 PIN.
  2. `fallback_encrypted_blob`: Unlocked only by `MASTER_ENCRYPTION_KEY` for deadline unrevealed fallback delivery.
  3. `pin_encrypted_blob`: Encrypted PIN vault allowing the online Admin Portal to send reminders without ever decrypting who the participant's recipient is.
- **Focused At-Rest Encryption**: Pairing payloads and private registration contact fields remain AES-256-GCM encrypted in their target rows; status, campaign and settings rows store only the fields needed for atomic updates.

<a id="feature-proof"></a>
### 🛡️ 2. Pre-Flight Zero-Knowledge Self-Test & Commitment Hashes
- Before any draw is saved to storage, `run_preflight_zk_self_test()` verifies in memory:
  - **Bijection**: `len(givers) == len(recipients) == len(unique_givers) == len(unique_recipients) == N`.
  - **Zero Self-Matches & Zero Mutual Swaps**: Verified across all $N$ edges.
  - **Single Hamiltonian Cycle**: Traversing `giver -> recipient` from node `0` visits all $N$ participants before returning to `0`.
  - **Zero Salt/Nonce Reuse & 100% Lock Decryptability**: Every user PIN lock, fallback lock, and PIN vault blob is test-decrypted and checked against `match_commitment_hash`.

<a id="feature-multi-db"></a>
### 🗄️ 3. Direct Database Plugins (`PostgreSQL` / `MongoDB`)
- **One Primary Database per Deployment (`DATABASE_PLUGIN` + `DATABASE_URL`)**:
  - `postgres`: Stores focused `settings`, `draws`, `participants`, `registrations`, `emails` and dedicated recovery/thank-you rows in **PostgreSQL** (**Neon**, **Supabase**, Render Postgres) via the SQLAlchemy 2.1 async ORM and `asyncpg`.
  - `mongodb`: Stores the same focused units as **MongoDB** documents (for example **MongoDB Atlas**) via Beanie 2.2 and the PyMongo async client.
  - `DATABASE_PLUGIN` has no default. The web app, the organizer CLI and the container entrypoint refuse to start if it is missing or unknown, or if `DATABASE_URL` is empty or not valid for that plugin. Error messages never print the URL.
  - Pairing ciphertext and private registration contact fields are encrypted. Directly read status, proof, metadata and settings fields remain plaintext application values so targeted operations can validate and update them.
- **Focused Direct Writes**:
  - Registration rows and `registration_open`, multi-recipient campaign results and their participant state, and pairing rotations plus the draw seal commit as one provider transaction. Reveal, dispatch, receipt and reset operations use bounded targeted conditional writes.
  - Settings saves use one revision-guarded compare-and-set operation. A stale pairing or settings write is a conflict, not a reason to overwrite newer state; read the latest version before retrying.
  - Production MongoDB must be a replica set, Atlas cluster or mongos deployment with multi-document transaction support. Standalone MongoDB can serve reads but fails closed for writes that require atomicity across documents.
  - Each successful request commits to the selected primary database before returning. No whole-manifest cache or background flush worker replays pending state after a restart.

<a id="feature-online-admin"></a>
### 👑 4. Unified Online Admin Portal & Interactive Reveal Day Board
- **Stealth Route Mounting**: Mounted strictly at `ADMIN_SECRET_PATH`; probing `/admin`, `/login`, or `/docs` returns `404 Not Found`.
- **Role-Based Organizer Accounts (`organizer_users`)**: Separate organizer identities provide platform-owner, day-to-day, monitoring, and reveal-only access. **Participants** retain their unchanged zero-account access by name and PIN.
  - **Super Admin (`superadmin`)**: Full platform owner access, including **Users**, **Settings**, the **Pairing editor**, `.zip` draft exports, and the Reveal Day board plus `.xlsx` export after the countdown reaches `00:00:00`.
  - **Event Admin (`admin`)**: 100% spoiler-free day-to-day organizer access for signups, the initial draw, check-ins, status exports, and queued/provider campaigns. It is blocked from pairings, PIN/pairing `.zip` drafts, **Settings**, **Users**, and active-draw overwrites.
  - **Coordinator (`coordinator`)**: Progress monitoring, manual dispatched/received updates, status exports, and follow-up/reminder campaigns.
  - **Reveal Host (`revealer`)**: `Username + PIN` sign-in with no Authenticator requirement. Access is locked strictly to the Reveal Day countdown until `00:00:00` on `reveal_date`, after which only the interactive card-by-card Reveal board is available; `.xlsx` export is not available.
- **One-Time PNG Onboarding Pass**: Super Admin onboarding renders a private browser PNG pass card with a scannable Authenticator QR for MFA roles. Disable, role, or credential changes revoke instant sessions and live SSE immediately.
- **Browser `.xlsx` Upload & Formula Sanitization**: Upload the team spreadsheet directly in the browser; neutralizes spreadsheet formula injection prefixes (`=`, `+`, `-`, `@`, `\t`, `\r`) and normalizes numeric phone numbers automatically.
- **Nine-Step Automated Lifecycle**: At organizer-configured local times, the platform queues draw/invites, reveal reminder, direct reveal fallback, dispatch request/reminder, receipt request/reminder, Reveal Day announcement, and grouped event thank-you. Manual campaigns remain repeatable before or after scheduled runs.
- **Three-Date Participant Context**: The portal and ordering/shipping mail show **Dispatch by**, **Arrive by**, and **Reveal day**. Receipt mail uses **Expected by** plus **Reveal day**; closing/security mail omits past deadlines.
- **Interactive Reveal Day Pairings Board**: Pairings JSON and `.xlsx` stay backend-locked until `00:00:00` on `reveal_date` in `event_timezone`. The tab shows a live countdown before that instant; `reveal_day_at` schedules only the announcement email and never unlocks pairings.
- **Organizer Settings Tab**: View, change and restore database-backed event, email-timing and recovery settings without restarting the app. It shares the CLI's typed validation and conditional write path. LIVE saves require an explicit `LIVE` confirmation; deployment credentials and secrets never enter this page.

### 5. Unified Gift Status and Private Thank-You
- Receipt and dispatch are independent. The participant sees receipt first and dispatch second, completed states stay visible, and the all-caught-up message appears only when no actionable stage remains.
- Opening `/check-in-confirm#...` never changes state. The participant explicitly confirms one POST. New links contain no Yes/No answer, stage, Santa mapping, note or image.
- `Not yet` saves only `received=false`. `Received!` opens an accessible final confirmation with an optional note and up to two photos. The browser copy is **“Up to 2 photos, 10 MB total.”** Accepted static inputs are JPEG/JPG, PNG, WebP, HEIC, HEIF and AVIF. The server applies orientation, removes metadata and converts each static frame to JPEG; GIF, animation, multi-frame, damaged and unknown files are rejected. The combined normalized JPEG limit is 10 MiB.
- The first positive receipt atomically saves `received=true`, the immutable encrypted thank-you record and one unique `THANK_YOU` queue intent. A later positive submission cannot replace content or enqueue duplicate mail. No note or image is stored in Redis, the filesystem, object storage or queue rows.
- A generic thank-you email is sent even when the participant enters no note and selects no photos. The Santa receives the optional JPEG attachments directly; the recipient receives only completion and never sees a reverse Santa mapping.

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="system-architecture"></a>
## 🏛️ System Architecture

The platform runs as one Docker container: **Nginx** serves the built React portal on Render's `$PORT` and proxies `/api`, organizer downloads, `/health` and `/ping` to a single **Uvicorn** worker on `127.0.0.1:8001`. Email consumers run outside that request path and settle the same durable queue stored in the selected database.

```mermaid
flowchart TB
    %% TIER 1: PRESENTATION LAYER
    subgraph Tier1 ["🖥️ Tier 1: React Portal (browser)"]
        direction LR
        UI_Public["🎄 Participant Portal<br/>(Name Select + Base62 PIN + Gift Unwrap)"]
        UI_Admin["👑 Stealth Organizer Console<br/>(Upload .xlsx, Email Center, Integrity Proof)"]
        UI_Board["🎉 Reveal Day Board<br/>(Recipient + Hidden Santa, Click-to-Reveal)"]
    end

    %% TIER 2: NGINX + FASTAPI
    subgraph Tier2 ["🛡️ Tier 2: Nginx + FastAPI JSON API"]
        direction LR
        Nginx["Nginx on PORT<br/>(React pages, assets, security headers)"]
        Public_Router["Public API + Probes<br/>GET /api/ | POST /api/reveal | GET /health"]
        Admin_Guard["Stealth Organizer API<br/>PIN Hash + TOTP MFA + Anti-Replay"]
        Consumer_API["Email Consumer API<br/>Authenticated claim + finish"]
    end

    %% TIER 3: CRYPTOGRAPHIC & PAIRING ENGINE
    subgraph Tier3 ["⚙️ Tier 3: Zero-Knowledge & Hamiltonian Engine"]
        direction LR
        Excel_IO["Formula-Safe Excel Engine<br/>(openpyxl + Sanitizer)"]
        Matcher["Single-Cycle Matcher<br/>+ 6-Point ZK Self-Test"]
        Crypto_Vault["AES-256-GCM Vault<br/>(210k PBKDF2 + 512B Padding + AAD)"]
    end

    %% TIER 4: DIRECT STORAGE & EMAIL QUEUE
    subgraph Tier4 ["☁️ Tier 4: Direct Database Plugin & Durable Queue"]
        direction LR
        DB_Engines[("💾 Focused relational storage<br/>(PostgreSQL or MongoDB + email intents)")]
    end

    subgraph Tier5 ["✉️ Tier 5: Queue Consumers"]
        direction LR
        Apps_Script["Google Apps Script<br/>1-minute polling trigger"]
        Local_Worker["Local SMTP / Outlook worker<br/>process or watch command"]
    end

    UI_Public -->|Same-origin JSON| Nginx
    UI_Admin -->|Stealth Path + MFA| Nginx
    UI_Board -->|Authenticated Session| Nginx

    Nginx -->|Proxy to 127.0.0.1:8001| Public_Router
    Nginx -->|Proxy to 127.0.0.1:8001| Admin_Guard
    Nginx -->|Server-to-server HTTPS| Consumer_API

    Public_Router -->|Verify PIN & Commitment| Crypto_Vault
    Admin_Guard -->|Upload .xlsx| Excel_IO
    Excel_IO --> Matcher
    Matcher --> Crypto_Vault

    Public_Router <-->|Direct Targeted Writes| DB_Engines
    Admin_Guard <-->|Atomic State Changes| DB_Engines
    Public_Router -->|Queue recovery intent| DB_Engines
    Admin_Guard -->|Queue campaign intent| DB_Engines
    Apps_Script -->|Authenticated claim + finish| Consumer_API
    Consumer_API <-->|Lease and settle intent| DB_Engines
    Local_Worker <-->|Claim and settle intent| DB_Engines
```

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="workflows"></a>
## 🔄 Core Execution Workflows

<a id="pipeline-1"></a>
### 1️⃣ Pipeline 1: Dual-Mode Ingestion (Web Registration Form or Excel/CSV) & Zero-Knowledge Draw

```mermaid
flowchart LR
    A["📝 Participant Ingestion<br/>• Self-Service Form (/register)<br/>• Or Upload .xlsx / .csv"] --> B["🧹 Sanitizer<br/>Validates Rows & Strips Formulas"]
    B --> C["🔄 Hamiltonian Matcher<br/>Builds Single Closed Loop (N)"]
    C --> D["🔐 Triple-Lock Crypto<br/>512B Pad + AES-256-GCM"]
    D --> E["✅ Pre-Flight Self-Test<br/>Verifies All 6 ZK Invariants"]
    E --> F["💾 Focused Rows<br/>Saved Directly to PostgreSQL or MongoDB"]
```

- **Step 1 (Dual-Mode Ingestion & Roster Lock)**:
  - **Self-Service Registration Form (`/register`)**: Before the draw is initialized, the home page shows **Registration is open** (or **Draw pending** once closed) with the signup count and a **Join the exchange** button. Teammates submit their `Name`, `Email-id`, `Address`, `Phone Number`, `Interests`, and `Please Avoid` notes into focused registration rows or documents in the active database (`PostgreSQL` or `MongoDB`); private contact fields are encrypted while the organizer-visible identity fields are not.
  - **Close Registration & Lock Roster (`POST <ADMIN_SECRET_PATH>/api/toggle-registration`)**: The organizer can close `/register` in one click (late signups get `HTTP 403`). **Initialize from registrations** runs the draw from the signups. Initializing any draw also closes registration. When an active draw exists without web registrations (for example, one imported by Excel or the CLI), registration defaults to closed and the registration page shows the active draw's participant count.
  - **Spreadsheet Upload (`.xlsx` or `.csv`)**: Or upload an existing Excel/CSV sheet on the organizer **Setup** page (`<ADMIN_SECRET_PATH>/setup`).
- **Step 2 (Single-Cycle Topology & Triple-Lock Proof)**: Shuffles participants using OS CSPRNG (`secrets.SystemRandom`) into a single closed Hamiltonian loop (`0 -> 1 -> ... -> N-1 -> 0`), encrypts each payload under the giver's Base62 PIN and `MASTER_ENCRYPTION_KEY`, encrypts the PIN into `pin_encrypted_blob`, and runs `run_preflight_zk_self_test()` before saving one focused draw and participant rows.

---

<a id="pipeline-2"></a>
### 2️⃣ Pipeline 2: Participant Unwrapping, Reminders & Direct Persistence

```mermaid
flowchart LR
    A["🎄 Participant<br/>Selects Name + Enters PIN"] --> B["🔑 PBKDF2-SHA256<br/>Derives 256-Bit Key (210k)"]
    B --> C["🛡️ AES-GCM + Commitment<br/>Verifies AAD & SHA-256 Hash"]
    C --> D["💾 Targeted Participant Write<br/>Records Reveal in Primary DB"]
    D --> E["🎁 React Reveal View<br/>Unwrap Animation + Match Card"]
```

- **Step 1 (Authenticated Decryption)**: Derives the AES-256 key from the submitted PIN and verifies the GCM authentication tag bound to `draw_id:giver_id`.
- **Step 2 (Commitment Proof)**: Recomputes `SHA-256` over the canonical payload and verifies it in constant time (`hmac.compare_digest`), guaranteeing the exact same match on every visit.
- **Step 3 (Direct Persistence & Reveal Day)**: Updates `status = REVEALED` and increments `reveal_count` on the participant row in the primary store before the match is shown. No process cache or background flush is required.

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="directory-structure"></a>
## 📂 Directory Structure

```text
<repository root>/
├── docs/
│   ├── assets/                          # README and demo documentation images
│   ├── API.md                           # Browser API contract
│   └── DEPLOY.md                        # Cloud & CLI operations runbook
├── demo/                                # Offline launcher, encrypted in-memory database, scenarios and release packaging
│   ├── scenarios/                       # Modular email-free starting points for the local demo
│   ├── tests/                           # Launcher, reset, scenario, packaging and boundary contracts
│   └── README.md                        # 0-command, 1-command and developer demo guide
├── backend/
│   ├── api/                             # JSON response models and same-origin checks (docs/API.md)
│   ├── routes/                          # Public, organizer, dispatch-link, PIN-recovery and pairing-editor routers
│   ├── tests/                           # Python API, service, CLI and deployment tests
│   ├── constants.py                     # Single source of truth for domain constants & enums
│   ├── container.py                     # Writes the Nginx config and React page shells at container start
│   ├── event.py                         # Event labels and IANA schedule helpers
│   ├── settings.py                      # Typed Pydantic settings (TEST/LIVE fail-closed checks)
│   ├── main.py                          # FastAPI app factory, security headers & lifespan hooks
│   ├── models/domain.py                 # DrawManifest, EncryptedEntry, ProofReport & SHA-256 hashes
│   ├── database/                        # Database boundary; routes, services, CLI and settings never import database drivers (AST guard test)
│   │   ├── interface.py                 # Focused storage contracts
│   │   ├── repository.py                # Direct application repository over focused store operations
│   │   ├── registry.py                  # Validates DATABASE_PLUGIN / DATABASE_URL and imports only the selected plugin
│   │   ├── mutations.py, exceptions.py  # Manifest updates and storage errors
│   │   └── plugins/
│   │       ├── postgres/                # SQLAlchemy 2.x ORM + asyncpg (connection, models, operations, repository)
│   │       └── mongodb/                 # Beanie 2.2 documents + PyMongo async client (connection, models, operations, repository)
│   ├── security/
│   │   ├── crypto.py                    # Base62 PINs, PBKDF2-SHA256 and focused AES-256-GCM crypto
│   │   ├── mfa.py                       # Constant-time PIN check, TOTP anti-replay & signed sessions
│   │   ├── dispatch_email.py            # Signed, expiring dispatch email links
│   │   ├── rate_limit.py                # Sliding-window brute-force protection
│   │   └── sanitize.py                  # Formula-injection neutralization, phone/email/webhook checks
│   ├── services/
│   │   ├── automation.py                # Nine-step scheduler, CAS ledger and public timeline projection
│   │   ├── excel_io.py                  # Bounded .xlsx/.csv parser, template & exports
│   │   ├── matcher.py                   # Single-cycle Hamiltonian matcher & pre-flight ZK verifier
│   │   ├── campaigns.py                 # Shared web/CLI campaign builder and retries
│   │   ├── mailer.py                    # Jinja2 email builder, .eml/.zip, Outlook and legacy webhook helpers
│   │   ├── recovery.py, email_worker.py     # Recovery mail and active mixed email queue worker
│   │   ├── pairing_swaps.py             # Private pairing editor previews and rotations
│   │   ├── progress.py                  # CLI progress display
│   │   └── keep_alive.py                # Background self-ping for the Render free tier
│   └── templates/emails/                # Invite, reminder, check-in, reveal-day, recovery, direct reveal and closing mail
├── frontend/
│   ├── src/app/                         # App shell, providers and public page routes
│   ├── src/features/                    # participant, registration, dispatch, recovery, organizer
│   ├── src/shared/                      # Same-origin API client and helpers
│   ├── tests/unit/                      # Vitest component and helper tests
│   ├── tests/e2e/                       # Playwright desktop and mobile tests (+ deployment smoke)
│   ├── package.json                     # dev, lint, test, e2e and build scripts
│   └── vite.config.js                   # Dev server and API proxy
├── docker/                              # entrypoint.sh and nginx.conf.template
├── Dockerfile                           # Single image: React build + Nginx + one Uvicorn worker
├── compose.yaml                         # Local container rehearsal (postgres or mongodb profile)
├── Code.gs                              # Google Apps Script email queue consumer
├── cli.py                               # Local organizer CLI (draws, campaigns, retries, queue, pairings)
├── .env.example                         # Documented environment variable template
├── render.yaml                          # Render Blueprint (Docker runtime)
├── pyproject.toml                       # Package, dev extras, Ruff, Mypy and Pytest configuration
└── requirements.txt                     # Pinned runtime dependencies
```

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="tech-stack"></a>
## 🛠️ Tech Stack & Tooling

### Backend & Cryptography
- **Core Framework**: [Python 3.12+](https://www.python.org/) | [FastAPI](https://fastapi.tiangolo.com/) | [Uvicorn](https://www.uvicorn.org/)
- **Authenticated Encryption**: [pyca/cryptography](https://cryptography.io/) (`AESGCM` 256-bit, `PBKDF2HMAC` SHA-256 with `210,000` iterations, `hmac.compare_digest`)
- **Multi-Factor Auth & Sessions**: [PyOTP](https://pyauth.github.io/pyotp/) (RFC 6238 TOTP) | [ItsDangerous](https://itsdangerous.palletsprojects.com/) (`TimestampSigner` sessions, signed dispatch links)
- **Configuration & Validation**: [Pydantic v2](https://docs.pydantic.dev/) | [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)

### Database Plugins
- **PostgreSQL Plugin**: [SQLAlchemy 2.1 Async](https://www.sqlalchemy.org/) | [asyncpg](https://github.com/MagicStack/asyncpg) (PostgreSQL / Neon / Supabase)
- **MongoDB Plugin**: [Beanie 2.2](https://beanie-odm.dev/) | [PyMongo 4.20 Async](https://pymongo.readthedocs.io/) (`AsyncMongoClient` for MongoDB Atlas)
- **Writes**: Focused conditional row/document updates without a process cache or write-behind service.
- **HTTP Client**: [HTTPX Async](https://www.python-httpx.org/) (consumer integrations and keep-alive)
- **Tests Only**: [aiosqlite](https://aiosqlite.omnilib.dev/) (dev/test only; runs the PostgreSQL plugin tests offline)

### Frontend, Delivery, Spreadsheets & Quality Assurance
- **Portal**: [React 19](https://react.dev/) (JavaScript/JSX) | [Vite](https://vite.dev/) | [Tailwind CSS 4](https://tailwindcss.com/)
- **Container**: one Docker image. [Nginx](https://nginx.org/) serves the React build and proxies to a single Uvicorn worker. No Gunicorn.
- **Email Templates**: [Jinja2](https://jinja.palletsprojects.com/) (HTML/XML autoescaping, inline-styled mail in `backend/templates/emails`)
- **Image Processing**: [Pillow](https://pillow.readthedocs.io/) with `pillow-heif` for real JPEG, PNG, WebP, HEIC, HEIF and AVIF decoding; output is one metadata-free JPEG per static frame.
- **Spreadsheet Engine**: [OpenPyXL](https://openpyxl.readthedocs.io/) (formula-safe `.xlsx` ingestion and export)
- **Testing & Static Analysis**: [Pytest](https://docs.pytest.org/) | [pytest-asyncio](https://pytest-asyncio.readthedocs.io/) | [Mypy (`--strict`)](https://mypy-lang.org/) | [Ruff](https://docs.astral.sh/ruff/) | [Vitest](https://vitest.dev/) | [Playwright](https://playwright.dev/) | [ESLint](https://eslint.org/)

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="getting-started"></a>
## 🚀 Getting Started

### Prerequisites

- **Python 3.12+** ([Download](https://www.python.org/))
- [`uv`](https://github.com/astral-sh/uv) *(recommended)* or standard `pip`
- **Node.js and npm** for the React portal (the Docker build uses Node 26)
- **Docker** *(optional)* for the single-container rehearsal in [DEPLOY.md](docs/DEPLOY.md#rehearse-locally-with-docker)

---

### 1. Clone the Repository

```bash
git clone https://github.com/saransh-2021/secret_santa.git
cd secret_santa
```

---

### 2. Create & Activate a Virtual Environment

#### Option A: Using `uv` (Fastest)
```bash
uv venv
# Windows (PowerShell)
.\.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

uv pip install -r requirements.txt
```

#### Option B: Using Standard `venv` + `pip`
```bash
python -m venv .venv
# Windows (PowerShell)
.\.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

pip install -r requirements.txt
```

`requirements.txt` holds runtime packages only. For tests, lint and type checks also install the dev extras: `uv pip install -e ".[dev]"` (or `pip install -e ".[dev]"`).

---

### 3. Configure `.env`

```bash
cp .env.example .env              # Windows PowerShell: Copy-Item .env.example .env
# fill in .env; each section's comments say what to put and how to generate it
python cli.py check-env           # lists set/missing settings, never prints secret values
```

You need a reachable PostgreSQL or MongoDB database (local or a free hosted tier such as Neon or MongoDB Atlas). Use your own `ADMIN_SECRET_PATH`; the example value is the public built-in default.

The organizer **Settings** tab and `python cli.py settings show`, `settings set <name> <value>` and `settings del <name>` edit the same database-backed runtime values. A stale browser or CLI write is refused instead of overwriting newer worker or organizer state. LIVE CLI changes require `--env live`; LIVE browser changes require typing `LIVE`. Database URLs, encryption keys, organizer credentials, SMTP/webhook secrets and hidden paths remain deployment configuration and are not editable in either the Settings tab or the runtime `settings` CLI command.

---

### 4. Launch the API and the React Portal

Uvicorn serves only the JSON API (`/api/...` and `<ADMIN_SECRET_PATH>/api/...`), organizer downloads, `/health` and `/ping`. The pages come from the Vite dev server, which proxies `/api` and organizer API/download paths to `BACKEND_URL` (default `http://127.0.0.1:8000`).

```bash
# Terminal 1 (repository root, virtual environment active)
uvicorn backend.main:get_asgi_app --factory --workers 1 --port 8000
```

```powershell
# Terminal 2 (Windows PowerShell)
cd frontend
npm ci
$env:ADMIN_SECRET_PATH = '/reveal_yourself/admin/superuser'   # same value as the backend .env
npm run dev
```

On Linux/macOS use `ADMIN_SECRET_PATH=/reveal_yourself/admin/superuser npm run dev`. Vite does not read the backend `.env`, and the setting must not use a `VITE_` prefix.

Open your browser at (Vite's default port is `5173`; use the URL Vite prints):
- **Participant Portal**: `http://localhost:5173/`
- **Stealth Organizer Console**: `http://localhost:5173/reveal_yourself/admin/superuser`
- **Health Check** (Uvicorn directly): `http://127.0.0.1:8000/health`

In TEST, email links default to `http://127.0.0.1:8000`, which has no pages. Set `PORTAL_BASE_URL` to the Vite URL when you open email links locally. To run the production layout (Nginx + one Uvicorn worker), use the Docker steps in [DEPLOY.md](docs/DEPLOY.md#rehearse-locally-with-docker).

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="cloud-setup"></a>
## 🗄️ Database Plugins & Email Queue Setup

### 1. Choosing Your Primary Database (`DATABASE_PLUGIN`)

- **PostgreSQL** (`DATABASE_PLUGIN=postgres`): Neon, Supabase, Render Postgres, or a local PostgreSQL server.
- **MongoDB** (`DATABASE_PLUGIN=mongodb`): a production replica set, MongoDB Atlas cluster or mongos deployment. A standalone local server is suitable only for connection/read rehearsal, not complete production writes.

The `DATABASE_URL` format for each plugin is in `.env.example`. Run `python cli.py check-env` to see which settings are required, and whether the web portal, the organizer CLI or both read them.

- `DATABASE_PLUGIN` has no default, and each deployment uses exactly one primary database. The web app, the organizer CLI and the container entrypoint refuse to start if `DATABASE_PLUGIN` is missing or unknown, or if `DATABASE_URL` is empty or not valid for that plugin. Error messages never print the URL.
- Focused state lives in the selected database: one row/document per draw, participant and registration, key/value settings, campaign state and email intent. Email queue data uses dedicated `emails` and `participant_email_requests` tables/collections; draw-specific worker heartbeats use `participant_email_worker`. Private payloads and signup contact details remain AES-256-GCM encrypted; no whole-manifest envelope is stored.
- `participant_thank_you_records` is a separate encrypted aggregate. PostgreSQL stores ciphertext as `BYTEA`; MongoDB stores BSON binary in one document. It is never embedded in ordinary participant JSON or the email queue.
- Positive receipt finalization writes receipt status, one content record and one unique `THANK_YOU` intent atomically. Registration, campaign-result groups and pairing rotations use the same provider transaction boundary where a multi-row or multi-document commit is required. PostgreSQL uses short transactions; production MongoDB requires replica-set or mongos multi-document transactions and fails closed on a standalone server.
- Missing tables or collections and queue indexes are created on startup. Existing ones are never altered or dropped.
- Every application mutation is written directly through a short transaction or atomic conditional operation.

### 2. Free Google Apps Script Email Queue Consumer

Free cloud hosts can block outbound SMTP, so [Code.gs](Code.gs) polls the hosted queue over **HTTPS (`port 443`)**. The portal never pushes participant mail to Apps Script. Add `PORTAL_BASE_URL` and `CONSUMER_SECRET` as script properties, run `installEmailQueueTrigger` once, and set the matching `GOOGLE_SCRIPT_SECRET` on the portal. Setup details are in `.env.example` and [DEPLOY.md](docs/DEPLOY.md#17-participant-email-recovery).

### 3. Local SMTP or Outlook Queue Consumers

The portal queues mail even before a consumer has started. Configure `SMTP_*` on the sender machine and run `python cli.py watch-email-requests --smtp-send` (Windows/macOS/Linux). Apps Script and SMTP support JPEG attachments. Classic Outlook cannot attach the in-memory encrypted thank-you payload without creating a temporary file, so thank-you image jobs fail explicitly on Outlook instead of silently dropping attachments; use Apps Script or SMTP for receipt thank-you delivery. All consumers claim the same durable queue. `process-email-requests` handles one available batch and exits; Docker can run the SMTP consumer with `docker compose --profile email-worker up`.

### 4. Participant recovery and check-in resend

**Forgot PIN?** and **Resend check-in email** always use the durable request queue. Every new dispatch or receipt check-in uses `/check-in-confirm#...`, even when only one stage is unresolved. The page renders the currently open receipt and dispatch sections independently. Opening the page does nothing; an explicit POST answers one stage. Completed stages are omitted from resend mail and a fully complete participant receives no check-in email. See [Email consumer setup and retries](docs/DEPLOY.md#17-participant-email-recovery).

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="api-reference"></a>
## 🔌 API & Route Reference

The React portal serves the pages; FastAPI returns JSON only. In the container, Nginx serves built `/assets/` files and React pages only for exact known `GET`/`HEAD` page paths, and returns `404` for anything else. It proxies `/api/...`, `<ADMIN_SECRET_PATH>/api/...`, the six organizer `.xlsx` downloads, `/health` and `/ping` to Uvicorn. API `POST` requests need a matching `Origin` and `X-Requested-With: XMLHttpRequest`. Full contract: [API.md](docs/API.md).

### Public Participant API (prefix `/api`)
| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/` | Three event dates, registration state/deadline/timezone, typed automation timeline, and participant name list once a draw exists |
| `GET` | `/api/register` | Registration availability, count, configured deadline/timezone and public timeline |
| `POST` | `/api/register` | Validates, sanitizes, and stores a participant signup directly in the active database (PostgreSQL or MongoDB) |
| `POST` | `/api/reveal` | Checks the Base62 PIN, verifies `match_commitment_hash`, records the reveal, and returns the match card plus independent dispatch and receipt check-in state |
| `POST` | `/api/dispatch-status` | Records a `yes` / `no` gift dispatch answer, authenticated by the participant's PIN |
| `POST` | `/api/receipt-status` | Legacy status-only route; new positive receipt clients use `/api/check-in-confirm` so thank-you delivery is durable |
| `GET`, `POST` | `/api/dispatch-confirm` | Backward-compatible purpose path; newly generated links use `/api/check-in-confirm` |
| `GET`, `POST` | `/api/receipt-confirm` | Backward-compatible purpose path; newly generated links use `/api/check-in-confirm` |
| `GET`, `POST` | `/api/check-in-confirm` | Side-effect-free preview plus explicit dispatch or receipt confirmation. Accepts a signed token or PIN, and positive receipt multipart note/photos. |
| `POST` | `/api/thank-you-view` | PIN-authenticated Santa view of an authorized recipient's note and opaque image IDs |
| `POST` | `/api/thank-you-image/{image_id}` | PIN plus pairing re-check before returning one authorized JPEG |
| `GET`, `POST` | `/api/resend-dispatch` | Request fresh links after a recorded dispatch email to that participant. |
| `GET`, `POST` | `/api/resend-receipt` | Request fresh receipt links after a recorded receipt email to that participant. |
| `GET`, `POST` | `/api/resend-check-in` | Server selects direct dispatch/receipt mail for one unresolved stage, combined mail for two, and no mail when both are confirmed. |
| `GET`, `POST` | `/api/forgot-pin` | Queue a single-use PIN link for an Apps Script, SMTP, or Outlook consumer. |
| `GET`, `POST` | `/api/recover-pin` | Show the existing PIN only after explicit confirmation of a valid one-time link. |

The React pages for these live at the same paths without `/api` (`/`, `/register`, `/check-in-confirm`, `/resend-check-in`, `/resend-dispatch`, `/resend-receipt`, `/forgot-pin`, `/recover-pin`; legacy `/dispatch-confirm` and `/receipt-confirm` pages remain compatible). The portal and `/check-in-confirm` show receipt and dispatch independently, in that order. A positive receipt opens the irreversible optional-note/photo confirmation. **Resend check-in email** accepts only the registered email; every newly generated mail uses one PIN-free `/check-in-confirm#...` link with no Yes/No value. Confirmed `True` stages are omitted from resend mail, and a fully complete participant receives no check-in email.

### Organizer mail sequence and CLI

The first email after a draw is the invitation. It contains the participant's private PIN and match-reveal entry point:

```powershell
python cli.py init-draw --excel "team_participants.xlsx" --draft-only
python cli.py init-draw --excel "team_participants.xlsx" --outlook-drafts
python cli.py init-draw --excel "team_participants.xlsx" --outlook-send
```

Choose one delivery mode. Use `send-reminders` for later reveal/order reminders to unrevealed participants; add `--include-revealed` when the ordering message should also reach people who already revealed:

```powershell
python cli.py send-reminders --arrival-date "24th Dec" --draft-only
python cli.py send-reminders --arrival-date "24th Dec" --outlook-send --include-revealed
```

Dispatch and receipt check-ins are separate campaigns:

```powershell
python cli.py send-dispatch-request --draft-only
python cli.py send-dispatch-reminders --draft-only
python cli.py send-receipt-request --draft-only
python cli.py send-receipt-reminders --draft-only
python cli.py send-campaign --kind reveal_day --draft-only
python cli.py send-campaign --kind event_thank_you --draft-only
python cli.py retry-campaign --kind receipt_request --outlook-send
```

Replace `--draft-only` with `--outlook-drafts` to populate Classic Outlook drafts or `--outlook-send` to send immediately. Receipt links use `RECEIPT_EMAIL_MAX_AGE_SECONDS` (default seven days). The first receipt request or reminder is gated until `RECEIPT_MIN_DISPATCHED_PERCENT` of participants have confirmed dispatch (default 30% in this branch). Use `--force` or the organizer's **Send early anyway** option only for an explicitly approved early send.

For offline confirmations, click a Dispatched or Received pill in **Activity**, or use **Actions > Manual check-in status**. The organizer can choose **Yes**, **No**, or **Unanswered** without sending a participant email. The same command is available locally:

```powershell
python cli.py set-check-in --giver-id p_001 --purpose dispatch --status yes
python cli.py set-check-in --giver-id p_001 --purpose receipt --status unanswered
```

A plain manual receipt `Yes` updates status only: it does not invent thank-you content or queue a thank-you email. Once a participant submits a real thank-you, receipt status remains locked at `Yes`. Initial requests and reminders skip participants already confirmed `Yes` at both selection time and worker send time. Draft, ZIP and manual campaign sends do not open the portal check-in panel; a confirmed relay or Outlook send records the request. See [DEPLOY.md](docs/DEPLOY.md#15-send-reminders-or-direct-matches-to-unrevealed-participants) for gate and retry details.

### Probes (no prefix)
| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/health` | Returns `{"status": "ok", "environment": "<APP_ENV>"}` for health checks |
| `GET` | `/ping` | Returns `pong`. When `APP_URL` or `RENDER_EXTERNAL_URL` is set, the app pings itself here every 10 minutes |

### Stealth Organizer API (prefix `<ADMIN_SECRET_PATH>/api`)
React pages: `<ADMIN_SECRET_PATH>`, `/activity`, `/setup`, `/email`, `/actions`, `/pairings`, `/pairing-editor`. Overview keeps four progress summaries plus integrity and urgent email state. **Email** owns campaigns, latest results, retries, queue health and uncertain outcomes. **Reveal tools** keeps manual direct reveal and reset controls at the compatible `/actions` URL. **Activity** holds participant rows, exports and verification evidence only. An authenticated event stream (`/events`) pushes opaque revisions for all seven organizer tabs with no browser or database polling. A compact status pill and Refresh control stay independent of tab rendering; changed inactive tabs gain a dot, while the active tab reconciles only changed rows. An in-progress Pairing Editor swap waits for explicit Refresh.

| Method | Endpoint (after the prefix) | Description |
|---|---|---|
| `GET` | *(empty)* | Overview data, or `401` without a session |
| `POST` | *(empty)* | Verifies Admin PIN + 6-digit TOTP with anti-replay and sets the signed session cookie |
| `GET` | `/events` | Streams authenticated tab revisions, wire-only heartbeats, storage-unavailable state, and session expiry without polling or exposing participant data |
| `POST` | `/logout` | Ends the session and clears the cookie |
| `GET` | `/activity` | Participant status, exports and verification data |
| `GET` | `/setup` | Registration and draw setup data |
| `GET` | `/email` | Campaign, delivery, queue, provider, worker and review data |
| `GET` | `/actions` | Manual direct reveal and reveal-status reset data under **Reveal tools** |
| `GET`, `POST` | `/settings` | Read editable runtime values or CAS-save/reset a typed settings batch |
| `POST` | `/toggle-registration` | Opens or closes self-service signups (`/register`) |
| `POST` | `/init-draw` | Accepts an uploaded `.xlsx` or `.csv` file, runs the matcher + ZK self-test, saves focused draw and participant records with encrypted pairing/contact fields, and closes registration |
| `POST` | `/init-draw-from-registrations` | Generates a verified single-loop draw from the `/register` roster and closes registration |
| `POST` | `/email-action` | Builds `.zip` drafts or queues any supported manual campaign, including Reveal Day announcement and grouped event thank-you, for Apps Script, SMTP, or Outlook. Receipt campaigns require the configured dispatched percentage unless forced. |
| `POST` | `/confirm-fallback` | Records an externally sent direct reveal for one pending participant without sending another email |
| `POST` | `/check-in-status` | Sets or clears one participant's dispatch or receipt status from an authenticated organizer form; an existing thank-you locks receipt at `Yes` |
| `POST` | `/reset-status` | Resets one participant, everyone, or only `FALLBACK_SENT` participants back to `PENDING` (`reveal_count = 0`) |
| `GET` | `/pairings` | Reveal Day board data for authenticated organizers |
| `GET`, `POST` | `/pairing-editor` | Reroll one giver automatically or from a recipient shortlist. Preview all three changes before confirming. See [Pairing editor](docs/DEPLOY.md#pairing-editor). |

### Organizer Downloads (prefix `<ADMIN_SECRET_PATH>`, session required)
| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/download-registrations.xlsx` | All collected `/register` signups |
| `GET` | `/download-unrevealed.xlsx` | Currently `PENDING` participants |
| `GET` | `/download-undispatched.xlsx` | Participants who have not confirmed gift dispatch (`NO` / `UNANSWERED`) |
| `GET` | `/download-unreceived.xlsx` | Participants who have not confirmed gift receipt (`NO` / `UNANSWERED`) |
| `GET` | `/download-pairings.xlsx` | Full Secret Santa and recipient list, available only after local Reveal Day unlock |
| `GET` | `/download-template.xlsx` | Sample workbook with the required headers |

---

### Running the Automated Verification Suite

```bash
ruff check .
ruff format --check .
mypy --strict backend cli.py
pytest -v
```

Install the dev extras first (`uv pip install -e ".[dev]"` or `pip install -e ".[dev]"`). Pytest discovers `backend/tests/` by default and runs fully offline: the PostgreSQL plugin runs over SQLite through the dev-only `aiosqlite` driver, and the MongoDB plugin runs over an in-process fake. Optionally set `TEST_POSTGRES_URL` and/or `TEST_MONGODB_URL` to also run the same contract tests against real servers. Each test then works in its own throwaway PostgreSQL schema or MongoDB database named `secret_santa_pytest_<unix time>_<12 hex>`, which is dropped when the test ends; the app's real tables and collections are never touched, and the test refuses to run if that name ever equals the configured database. Sandboxes left behind by a killed run are removed by the next live run after one hour. The database user needs permission to create schemas (PostgreSQL) or databases (MongoDB).

Run the frontend checks separately:

```bash
cd frontend
npm ci
npx playwright install chromium --only-shell
npm run format:check
npm run lint
npm test
npm run e2e
npm run build
```

`npm test` runs Vitest on `tests/unit`. `npm run e2e` starts Vite on port `4175` with mocked API responses, so no backend is needed. To smoke-test a running deployment instead, set `PORTAL_SMOKE_URL` (and optionally `PORTAL_SMOKE_ORGANIZER_PATH`); see [DEPLOY.md](docs/DEPLOY.md#rehearse-locally-with-docker).

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="portfolio-highlights"></a>
## 💼 Resume & Portfolio Highlights

A concise summary of the core engineering work:

- **Zero-Knowledge Applied Cryptography**: Engineered a triple-lock `AES-256-GCM` encryption pipeline (`PBKDF2-HMAC-SHA256` at `210,000` iterations) with uniform `512`-byte payload padding, Associated Authenticated Data (`AAD`) binding, and constant-time SHA-256 commitment verification so even database administrators cannot see who gifted whom.
- **Graph-Theoretic Single-Cycle Matcher & Automated Proof Verifier**: Designed a Hamiltonian cycle generator verified by a 500-run randomized property test suite and a fail-closed pre-flight self-test that proves bijection, zero self-matches, and zero mutual swaps before any state is persisted.
- **Focused Relational Database Plugins**: Built an async database boundary with **PostgreSQL** (`SQLAlchemy 2.1` + `asyncpg`) and **MongoDB** (`Beanie 2.2` + `PyMongo Async`) plugins selected by one setting, using direct conditional participant, campaign, draw and settings writes without a process cache or write-behind service.
- **Defense-in-Depth Stealth Organizer Console**: A hidden organizer console protected by constant-time PIN hashing, RFC 6238 TOTP MFA with 30-second window replay prevention, spreadsheet formula-injection sanitization, same-origin API checks, and Content Security Policy (`CSP`) headers.

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="contributing"></a>
## 🤝 Contributing

Contributions, issues, and feature requests are welcome!

1. Fork the Project
2. Create your Feature Branch (`git checkout -b feat/AmazingFeature`)
3. Run the Python and frontend checks under [Running the Automated Verification Suite](#running-the-automated-verification-suite).
4. Commit your Changes (`git commit -m 'feat: add AmazingFeature'`)
5. Push to the Branch (`git push origin feat/AmazingFeature`)
6. Open a Pull Request

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<p align="center">
  <strong>Free to use. If it made your Secret Santa easier, a kulhad is a meaningful way to say thanks.</strong><br><br>
  <a href="demo/README.md">
    <img src="docs/assets/try-demo-button.svg"
         alt="Try the demo"
         height="44">
  </a>
  &nbsp;&nbsp;
  <a href="https://kulhad.co/saransh" target="_blank" rel="noopener noreferrer">
    <img src="https://kulhad.co/api/button.png?text=Buy%20me%20a%20kulhad&amp;color=%238E3414"
         alt="Buy me a kulhad"
         height="44">
  </a>
</p>
