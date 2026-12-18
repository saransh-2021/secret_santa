# 🎅 Zero-Knowledge Secret Santa Platform

> **Cryptographically Verifiable, Zero-Knowledge Gift Exchange Engine** — A 100% online Secret Santa platform with a **React** single-page portal, a **FastAPI** JSON API, **Single-Cycle Hamiltonian Graph Pairing**, **AES-256-GCM Dual-Lock + Envelope Encryption**, optional **Redis Stage-and-Commit Buffering**, a **PostgreSQL or MongoDB** database plugin selected per deployment, and a zero-cost **Google Apps Script HTTPS Mail Relay**.

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.167.0-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Cryptography](https://img.shields.io/badge/Security-AES--256--GCM%20%7C%20PBKDF2-critical?logo=letsencrypt&logoColor=white)](https://cryptography.io/)
[![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2.1%20Async-D71F00?logo=sqlalchemy&logoColor=white)](https://www.sqlalchemy.org/)
[![MongoDB](https://img.shields.io/badge/MongoDB-Async%20PyMongo-47A248?logo=mongodb&logoColor=white)](https://www.mongodb.com/)
[![Redis](https://img.shields.io/badge/Redis-Write--Behind%20Buffer-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![React](https://img.shields.io/badge/React-19%20%2B%20Vite-61DAFB?logo=react&logoColor=white)](https://react.dev/)
[![Architecture](https://img.shields.io/badge/Architecture-Zero--Knowledge%20SPA-FF6F00?logo=render&logoColor=white)](WALKTHROUGH.md)

<div align="center">
  <img src="./Images/0.%20Unwrap%20Animation%20Demo.gif" alt="Zero-Knowledge Secret Santa Unwrapping Demo" width="820" style="border-radius: 10px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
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
9. [🗄️ Database Plugins, Redis Buffer & Free Email Relay Setup](#cloud-setup)
10. [🔌 API & Route Reference](#api-reference)
11. [💼 Resume & Portfolio Highlights](#portfolio-highlights)
12. [🤝 Contributing](#contributing)
13. [ Visual UI & Email Walkthrough (WALKTHROUGH.md)](WALKTHROUGH.md)

---

<a id="overview"></a>
## 🌟 Overview & Sellable Value Proposition

In almost every corporate or community Secret Santa draw, organizers face an uncomfortable paradox: **if the organizer runs the draw, they see who got whom (ruining the surprise for themselves), and if they use a black-box script, they live in fear that the pairing is broken, someone got themselves, or repeat logins will show inconsistent matches.** Worse yet, free cloud platforms like Render block outbound SMTP ports (`25`, `465`, `587`), forcing organizers into clumsy local scripts.

**Zero-Knowledge Secret Santa** solves all three problems mathematically and architecturally:

1. **Mathematically Proven Single-Cycle Hamiltonian Pairing**: Guarantees every participant gives `1` gift and receives `1` gift in a **single continuous closed loop of length $N$** (`0` self-matches, `0` isolated 2-person mutual swaps when $N > 2$). Before saving a draw, an automated **Pre-Flight Zero-Knowledge Self-Test** test-decrypts every lock in memory and verifies all 6 mathematical invariants without exposing a single match to the organizer.
2. **Triple-Layer Authenticated Encryption (`AES-256-GCM`)**: Each participant's match card (`Name`, `Email-id`, `Delivery Address`, `Phone Number`, `Interests`, `Please Avoid`) is padded to a uniform `512` bytes (preventing ciphertext length analysis) and encrypted under separate locks using `PBKDF2-HMAC-SHA256` (`210,000` iterations) + `AES-256-GCM` with Associated Authenticated Data (`AAD`) bound to `draw_id:giver_id`. Even the outer database payload is encrypted end-to-end.
3. **100% Unified Cloud Control Center + Free HTTPS Email Relay**: Upload the team `.xlsx` sheet, initialize the draw, send **Initial Invites**, **Individualistic Reminders**, or **Deadline Direct Reveals** over HTTPS (`port 443`) via a free **Google Apps Script Web App** (or download a `.zip` of `.eml` files), and host the live **Interactive Reveal Day Board**—all from a stealth, TOTP MFA-protected Admin Dashboard.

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
| **Write Scalability** | **Stage-and-Commit Buffer** — in-memory (or optional Redis) staged updates committed as one conditional write to PostgreSQL or MongoDB | Synchronous whole-file rewrites or unpooled DB connections |
| **Cloud Email Delivery** | **Free HTTPS (`port 443`) Google Apps Script Relay** + `.zip` `.eml` bundler + Desktop Outlook COM | Blocked on free cloud hosts due to SMTP port (`25/465/587`) restrictions |
| **Admin Security** | **Stealth Route (`404` on `/admin`)** + Constant-Time PIN + **6-Digit TOTP MFA** with Anti-Replay | Basic password prompt on predictable `/admin` or `/login` URLs |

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
- **Outer Envelope Encryption**: The entire `DrawManifest` persisted in PostgreSQL, MongoDB, or Redis is wrapped in an authenticated `AES-256-GCM` outer envelope (`MANIFEST_ENVELOPE_AAD`).

<a id="feature-proof"></a>
### 🛡️ 2. Pre-Flight Zero-Knowledge Self-Test & Commitment Hashes
- Before any draw is saved to storage, `run_preflight_zk_self_test()` verifies in memory:
  - **Bijection**: `len(givers) == len(recipients) == len(unique_givers) == len(unique_recipients) == N`.
  - **Zero Self-Matches & Zero Mutual Swaps**: Verified across all $N$ edges.
  - **Single Hamiltonian Cycle**: Traversing `giver -> recipient` from node `0` visits all $N$ participants before returning to `0`.
  - **Zero Salt/Nonce Reuse & 100% Lock Decryptability**: Every user PIN lock, fallback lock, and PIN vault blob is test-decrypted and checked against `match_commitment_hash`.

<a id="feature-multi-db"></a>
### 🗄️ 3. Database Plugins (`PostgreSQL` / `MongoDB`) + Redis Stage Buffer
- **One Primary Database per Deployment (`DATABASE_PLUGIN` + `DATABASE_URL`)**:
  - `postgres`: Stores the encrypted manifest, encrypted signups and the Outlook request queue in **PostgreSQL** (**Neon**, **Supabase**, Render Postgres) via the SQLAlchemy 2.1 async ORM and `asyncpg`.
  - `mongodb`: Stores the same data in **MongoDB** (for example **MongoDB Atlas**) via Beanie 2.2 documents on the PyMongo async client.
  - `DATABASE_PLUGIN` has no default. The web app, the organizer CLI and the container entrypoint refuse to start if it is missing or unknown, or if `DATABASE_URL` is empty or not valid for that plugin. Error messages never print the URL.
  - Draw writes are conditional (compare-and-set). A status commit only succeeds if the stored draw id and manifest hash still match; otherwise the write is refused instead of overwriting newer data.
- **Stage-and-Commit Buffer (in memory by default, Redis with `REDIS_URL`)**:
  - Reveals and dispatch answers are staged and committed in batches. With Redis, staged updates are encrypted and queued with `RPUSH secret_santa:{env}:tx_queue` next to an encrypted cached manifest.
  - Staged updates are committed as one conditional write every `STORAGE_FLUSH_INTERVAL_SECONDS` (default `30`), on explicit flush, before organizer actions that need fresh data, and on graceful shutdown. A forced stop can still lose unflushed in-memory changes; with Redis, staged changes survive a restart and are committed once.

<a id="feature-online-admin"></a>
### 👑 4. Unified Online Admin Portal & Interactive Reveal Day Board
- **Stealth Route Mounting**: Mounted strictly at `ADMIN_SECRET_PATH`; probing `/admin`, `/login`, or `/docs` returns `404 Not Found`.
- **Browser `.xlsx` Upload & Formula Sanitization**: Upload the team spreadsheet directly in the browser; neutralizes spreadsheet formula injection prefixes (`=`, `+`, `-`, `@`, `\t`, `\r`) and normalizes numeric phone numbers automatically.
- **3-Stage Email Lifecycle (Online Webhook or `.zip` Download)**:
  1. **Initial Invites**: Sends each participant their Base62 PIN and portal URL.
  2. **Individualistic Reminders**: Targets only `PENDING` participants, re-includes their Private PIN and arrival deadline, and keeps their status `PENDING`.
  3. **Direct Reveal Fallback**: Targets only `PENDING` participants. Drafts and ZIPs do not change status. Acknowledged sends or manual confirmation mark participants `FALLBACK_SENT`. See [campaign progress and selective retries](DEPLOY.md#retrying-a-partial-campaign).
- **Interactive Reveal Day Pairings Board**: Feature-flag gated (`REVEAL_DAY_PAIRINGS_ENABLED=true`). A fixed-layout table with **Participant (Recipient)** and **Secret Santa** columns. Each Santa stays hidden until the organizer clicks **Reveal** on that row, or **Reveal all**.

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="system-architecture"></a>
## 🏛️ System Architecture

The platform runs as one Docker container: **Nginx** serves the built React portal on Render's `$PORT` and proxies `/api`, organizer downloads, `/health` and `/ping` to a single **Uvicorn** worker on `127.0.0.1:8001`. The tiers are the **React Portal**, the **Nginx + FastAPI JSON API**, the **Cryptographic & Hamiltonian Engine**, and the **Buffered Multi-Database & HTTPS Relay Layer**.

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
    end

    %% TIER 3: CRYPTOGRAPHIC & PAIRING ENGINE
    subgraph Tier3 ["⚙️ Tier 3: Zero-Knowledge & Hamiltonian Engine"]
        direction LR
        Excel_IO["Formula-Safe Excel Engine<br/>(openpyxl + Sanitizer)"]
        Matcher["Single-Cycle Matcher<br/>+ 6-Point ZK Self-Test"]
        Crypto_Vault["AES-256-GCM Vault<br/>(210k PBKDF2 + 512B Padding + AAD)"]
    end

    %% TIER 4: BUFFER, MULTI-DB & HTTPS RELAY
    subgraph Tier4 ["☁️ Tier 4: Stage Buffer, Database Plugin & Mail Relay"]
        direction LR
        Redis_Buf[("⚡ Stage-and-Commit Buffer<br/>(memory or Redis tx_queue)")]
        DB_Engines[("💾 Active database plugin<br/>(PostgreSQL or MongoDB)")]
        GAS_Relay["✉️ Google Apps Script<br/>(HTTPS Port 443 Mail Relay)"]
    end

    UI_Public -->|Same-origin JSON| Nginx
    UI_Admin -->|Stealth Path + MFA| Nginx
    UI_Board -->|Authenticated Session| Nginx

    Nginx -->|Proxy to 127.0.0.1:8001| Public_Router
    Nginx -->|Proxy to 127.0.0.1:8001| Admin_Guard

    Public_Router -->|Verify PIN & Commitment| Crypto_Vault
    Admin_Guard -->|Upload .xlsx| Excel_IO
    Excel_IO --> Matcher
    Matcher --> Crypto_Vault

    Public_Router <-->|Buffered Reveal| Redis_Buf
    Admin_Guard <-->|Manage State| Redis_Buf
    Redis_Buf <-->|Conditional Batched Commit| DB_Engines
    Admin_Guard -->|1-Click HTTPS Dispatch| GAS_Relay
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
    E --> F["💾 Encrypted Envelope<br/>Saved to PostgreSQL or MongoDB"]
```

- **Step 1 (Dual-Mode Ingestion & Roster Lock)**:
  - **Self-Service Registration Form (`/register`)**: Before the draw is initialized, the home page shows **Registration is open** (or **Draw pending** once closed) with the signup count and a **Join the exchange** button. Teammates submit their `Name`, `Email-id`, `Address`, `Phone Number`, `Interests`, and `Please Avoid` notes directly into the encrypted vault in the active database (`PostgreSQL` or `MongoDB`).
  - **Close Registration & Lock Roster (`POST <ADMIN_SECRET_PATH>/api/toggle-registration`)**: The organizer can close `/register` in one click (late signups get `HTTP 403`). **Initialize from registrations** runs the draw from the signups. Initializing any draw also closes registration. When an active draw exists without web registrations (for example, one imported by Excel or the CLI), registration defaults to closed and the registration page shows the active draw's participant count.
  - **Spreadsheet Upload (`.xlsx` or `.csv`)**: Or upload an existing Excel/CSV sheet on the organizer **Setup** page (`<ADMIN_SECRET_PATH>/setup`).
- **Step 2 (Single-Cycle Topology & Triple-Lock Proof)**: Shuffles participants using OS CSPRNG (`secrets.SystemRandom`) into a single closed Hamiltonian loop (`0 -> 1 -> ... -> N-1 -> 0`), encrypts each payload under the giver's Base62 PIN and `MASTER_ENCRYPTION_KEY`, encrypts the PIN into `pin_encrypted_blob`, and runs `run_preflight_zk_self_test()` before writing the outer encrypted envelope to storage.

---

<a id="pipeline-2"></a>
### 2️⃣ Pipeline 2: Participant Unwrapping, Reminders & Write-Behind Buffering

```mermaid
flowchart LR
    A["🎄 Participant<br/>Selects Name + Enters PIN"] --> B["🔑 PBKDF2-SHA256<br/>Derives 256-Bit Key (210k)"]
    B --> C["🛡️ AES-GCM + Commitment<br/>Verifies AAD & SHA-256 Hash"]
    C --> D["⚡ Write-Behind Buffer<br/>Records Reveal (memory or Redis)"]
    D --> E["🎁 React Reveal View<br/>Unwrap Animation + Match Card"]
    D -.-> F["⏱️ Background Worker<br/>Batched Flush to Primary DB"]
```

- **Step 1 (Authenticated Decryption)**: Derives the AES-256 key from the submitted PIN and verifies the GCM authentication tag bound to `draw_id:giver_id`.
- **Step 2 (Commitment Proof)**: Recomputes `SHA-256` over the canonical payload and verifies it in constant time (`hmac.compare_digest`), guaranteeing the exact same match on every visit.
- **Step 3 (Buffered Persistence & Reveal Day)**: Updates `status = REVEALED` and increments `reveal_count` in the in-memory or Redis buffer, while the background worker flushes batched updates to the primary store. With `PAIRING_SWAPS_ENABLED=true`, the reveal is saved to the primary store before the match is shown.

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="directory-structure"></a>
## 📂 Directory Structure

```text
<repository root>/
├── Images/                              # Walkthrough screenshots (captured from an earlier UI; labels may differ)
├── backend/
│   ├── api/                             # JSON response models and same-origin checks (API.md)
│   ├── routes/                          # Public, organizer, dispatch-link, PIN-recovery and pairing-editor routers
│   ├── tests/                           # Python API, service, CLI and deployment tests
│   ├── constants.py                     # Single source of truth for domain constants & enums
│   ├── container.py                     # Writes the Nginx config and React page shells at container start
│   ├── event.py                         # Event date, arrival and budget labels
│   ├── settings.py                      # Typed Pydantic settings (TEST/LIVE fail-closed checks)
│   ├── main.py                          # FastAPI app factory, security headers & lifespan hooks
│   ├── models/domain.py                 # DrawManifest, EncryptedEntry, ProofReport & SHA-256 hashes
│   ├── database/                        # Database boundary; routes, services, CLI and settings never import DB or Redis drivers (AST guard test)
│   │   ├── interface.py                 # Storage contracts
│   │   ├── registry.py                  # Validates DATABASE_PLUGIN / DATABASE_URL, imports only the selected plugin, wraps it in the stage buffer
│   │   ├── envelopes.py                 # Shared AES-256-GCM envelope codec
│   │   ├── mutations.py, exceptions.py  # Manifest updates and storage errors
│   │   ├── buffer/                      # in_memory.py and redis_stage.py stage-and-commit buffers
│   │   └── plugins/
│   │       ├── postgres/                # SQLAlchemy 2.x ORM + asyncpg (connection, models, operations, repository)
│   │       └── mongodb/                 # Beanie 2.2 documents + PyMongo async client (connection, models, operations, repository)
│   ├── security/
│   │   ├── crypto.py                    # Base62 PINs, PBKDF2-SHA256, AES-256-GCM & envelope crypto
│   │   ├── mfa.py                       # Constant-time PIN check, TOTP anti-replay & signed sessions
│   │   ├── dispatch_email.py            # Signed, expiring dispatch email links
│   │   ├── rate_limit.py                # Sliding-window brute-force protection
│   │   └── sanitize.py                  # Formula-injection neutralization, phone/email/webhook checks
│   ├── services/
│   │   ├── excel_io.py                  # Bounded .xlsx/.csv parser, template & exports
│   │   ├── matcher.py                   # Single-cycle Hamiltonian matcher & pre-flight ZK verifier
│   │   ├── campaigns.py                 # Shared web/CLI campaign builder and retries
│   │   ├── mailer.py                    # Jinja2 email builder, .eml/.zip, Outlook COM & Apps Script relay
│   │   ├── recovery.py, outlook_recovery.py # PIN recovery / dispatch resend delivery and Outlook worker
│   │   ├── pairing_swaps.py             # Private pairing editor previews and rotations
│   │   ├── progress.py                  # CLI progress display
│   │   └── keep_alive.py                # Background self-ping for the Render free tier
│   └── templates/emails/                # Invite, reminder, dispatch, recovery and direct reveal mail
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
├── compose.yaml                         # Local container rehearsal (optional postgres, mongodb and redis profiles)
├── Code.gs                              # Google Apps Script HTTPS mail relay
├── cli.py                               # Local organizer CLI (draws, campaigns, retries, queue, pairings)
├── .env.example                         # Documented environment variable template
├── API.md                               # Browser API contract
├── DEPLOY.md                            # Cloud & CLI operations runbook
├── WALKTHROUGH.md                       # Visual step-by-step UI & email walkthrough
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

### Database Plugins & Buffering
- **PostgreSQL Plugin**: [SQLAlchemy 2.1 Async](https://www.sqlalchemy.org/) | [asyncpg](https://github.com/MagicStack/asyncpg) (PostgreSQL / Neon / Supabase)
- **MongoDB Plugin**: [Beanie 2.2](https://beanie-odm.dev/) | [PyMongo 4.20 Async](https://pymongo.readthedocs.io/) (`AsyncMongoClient` for MongoDB Atlas)
- **Stage Buffer**: [redis-py Async](https://redis.readthedocs.io/) (`redis.asyncio`)
- **HTTP Client**: [HTTPX Async](https://www.python-httpx.org/) (Google Apps Script relay and keep-alive)
- **Tests Only**: [aiosqlite](https://aiosqlite.omnilib.dev/) (dev/test only; runs the PostgreSQL plugin tests offline)

### Frontend, Delivery, Spreadsheets & Quality Assurance
- **Portal**: [React 19](https://react.dev/) (JavaScript/JSX) | [Vite](https://vite.dev/) | [Tailwind CSS 4](https://tailwindcss.com/)
- **Container**: one Docker image. [Nginx](https://nginx.org/) serves the React build and proxies to a single Uvicorn worker. No Gunicorn.
- **Email Templates**: [Jinja2](https://jinja.palletsprojects.com/) (HTML/XML autoescaping, inline-styled mail in `backend/templates/emails`)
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
- **Docker** *(optional)* for the single-container rehearsal in [DEPLOY.md](DEPLOY.md#rehearse-locally-with-docker)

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

In TEST, email links default to `http://127.0.0.1:8000`, which has no pages. Set `PORTAL_BASE_URL` to the Vite URL when you open email links locally. To run the production layout (Nginx + one Uvicorn worker), use the Docker steps in [DEPLOY.md](DEPLOY.md#rehearse-locally-with-docker).

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="cloud-setup"></a>
## 🗄️ Database Plugins, Redis Buffer & Free Email Relay Setup

### 1. Choosing Your Primary Database (`DATABASE_PLUGIN`)

- **PostgreSQL** (`DATABASE_PLUGIN=postgres`): Neon, Supabase, Render Postgres, or a local PostgreSQL server.
- **MongoDB** (`DATABASE_PLUGIN=mongodb`): MongoDB Atlas or a local MongoDB server.

The `DATABASE_URL` format for each plugin is in `.env.example`. Run `python cli.py check-env` to see which settings are required, and whether the web portal, the organizer CLI or both read them.

- `DATABASE_PLUGIN` has no default, and each deployment uses exactly one primary database. The web app, the organizer CLI and the container entrypoint refuse to start if `DATABASE_PLUGIN` is missing or unknown, or if `DATABASE_URL` is empty or not valid for that plugin. Error messages never print the URL.
- Everything lives in the selected database: the encrypted draw manifest (`secret_santa_manifests`), encrypted participant signups (`participant_registrations`, with the open/closed flag inside the encrypted envelope) and the Outlook email request queue (`participant_email_requests`, `participant_email_worker`). Draw and signup data is AES-256-GCM encrypted with `MASTER_ENCRYPTION_KEY`; the queue stores only IDs, a per-draw scope hash and a SHA-256 digest of one-time links.
- Missing tables or collections and queue indexes are created on startup. Existing ones are never altered or dropped.
- **Older signup rows are not read**: signups stored as `"{env}:reg"` rows by the previous SQL/MongoDB layout are ignored. Finish or export an in-progress event before switching, then initialize the draw in the new database.

### 2. Enabling the Optional Redis Stage Buffer (`REDIS_URL`)

Set `REDIS_URL` in `.env` to turn it on:
- Bursts of participant updates (reveals, dispatch answers) are staged encrypted in Redis (`secret_santa:{env}:tx_queue`) next to the encrypted cached manifest. The app runs exactly one Uvicorn worker.
- Staged updates are committed as one conditional (compare-and-set) write to the active database every `STORAGE_FLUSH_INTERVAL_SECONDS` (default `30`), on explicit flush, before organizer actions that need fresh data, and on graceful shutdown. Staged changes survive a restart and are committed once.
- Without `REDIS_URL` the same batching happens in process memory, and a forced stop can lose unflushed changes.

### 3. Free Google Apps Script Email Relay

Free cloud hosts block outbound SMTP, so [Code.gs](Code.gs) lets the hosted app send email over **HTTPS (`port 443`)** for free. Setup steps are next to `GOOGLE_SCRIPT_WEBHOOK_URL` in `.env.example`.

### 4. Participant recovery with local Outlook

Without Apps Script, the portal can queue **Forgot PIN?** and **Resend check-in email** requests for Classic Outlook on Windows. The application selects the email from the participant's current unresolved status: an existing purpose-specific check-in when only one stage is open, or one PIN-free `/check-in-confirm#...` link when both stages are open. Set `OUTLOOK_RECOVERY_ENABLED=true` and use the same `DATABASE_PLUGIN` and `DATABASE_URL` on the portal and sender. The request queue lives in the same database as the draw. See [Outlook setup and retries](DEPLOY.md#17-participant-email-recovery).

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="api-reference"></a>
## 🔌 API & Route Reference

The React portal serves the pages; FastAPI returns JSON only. In the container, Nginx serves built `/assets/` files and React pages only for exact known `GET`/`HEAD` page paths, and returns `404` for anything else. It proxies `/api/...`, `<ADMIN_SECRET_PATH>/api/...`, the six organizer `.xlsx` downloads, `/health` and `/ping` to Uvicorn. API `POST` requests need a matching `Origin` and `X-Requested-With: XMLHttpRequest`. Full contract: [API.md](API.md).

### Public Participant API (prefix `/api`)
| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/` | Event, registration and draw state; participant name list once a draw exists |
| `GET` | `/api/register` | Registration availability and count |
| `POST` | `/api/register` | Validates, sanitizes, and encrypts a participant signup into the active database (PostgreSQL or MongoDB), staged in Redis when enabled |
| `POST` | `/api/reveal` | Checks the Base62 PIN, verifies `match_commitment_hash`, records the reveal, and returns the match card plus independent dispatch and receipt check-in state |
| `POST` | `/api/dispatch-status` | Records a `yes` / `no` gift dispatch answer, authenticated by the participant's PIN |
| `POST` | `/api/receipt-status` | Records a recipient's independent gift-received answer, authenticated by PIN or receipt token |
| `GET`, `POST` | `/api/dispatch-confirm` | Preview a signed dispatch email choice. Only explicit confirmation updates the active draw. |
| `GET`, `POST` | `/api/receipt-confirm` | Preview a signed receipt choice without a PIN. Only explicit confirmation records the answer. |
| `GET`, `POST` | `/api/check-in-confirm` | Preview unresolved purposes in one signed combined link and record one explicit stage choice. |
| `GET`, `POST` | `/api/resend-dispatch` | Request fresh links after a recorded dispatch email to that participant. |
| `GET`, `POST` | `/api/resend-receipt` | Request fresh receipt links after a recorded receipt email to that participant. |
| `GET`, `POST` | `/api/resend-check-in` | Server selects direct dispatch/receipt mail for one unresolved stage, combined mail for two, and no mail when both are confirmed. |
| `GET`, `POST` | `/api/forgot-pin` | Request a single-use PIN link through Apps Script or the Outlook queue. |
| `GET`, `POST` | `/api/recover-pin` | Show the existing PIN only after explicit confirmation of a valid one-time link. |

The React pages for these live at the same paths without `/api` (`/`, `/register`, `/dispatch-confirm`, `/receipt-confirm`, `/check-in-confirm`, `/resend-check-in`, `/resend-dispatch`, `/resend-receipt`, `/forgot-pin`, `/recover-pin`). The portal shows one current panel: receipt when opened, otherwise dispatch. **Resend check-in email** accepts only the registered email; the application selects the message. One unresolved stage uses its existing dispatch or receipt email and direct Yes/Not yet buttons with the confirmation page. Two unresolved stages use one PIN-free `/check-in-confirm#...` link with a stage dropdown. Confirmed `True` stages are skipped, and a fully complete participant receives no email.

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
python cli.py retry-campaign --kind receipt_request --outlook-send
```

Replace `--draft-only` with `--outlook-drafts` to populate Classic Outlook drafts or `--outlook-send` to send immediately. Receipt links use `RECEIPT_EMAIL_MAX_AGE_SECONDS` (default seven days). The first receipt request or reminder is gated until `RECEIPT_MIN_DISPATCHED_PERCENT` of participants have confirmed dispatch (default 30% in this branch). Use `--force` or the organizer's **Send early anyway** option only for an explicitly approved early send.


Receipt reminders target only recipients whose `received` answer is `No` or unanswered. Draft, ZIP and manual sends do not open the portal receipt panel; a confirmed relay or Outlook send records the request. See [DEPLOY.md](DEPLOY.md#15-send-reminders-or-direct-matches-to-unrevealed-participants) for gate and retry details.

### Probes (no prefix)
| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/health` | Returns `{"status": "ok", "environment": "<APP_ENV>"}` for health checks |
| `GET` | `/ping` | Returns `pong`. When `APP_URL` or `RENDER_EXTERNAL_URL` is set, the app pings itself here every 10 minutes |

### Stealth Organizer API (prefix `<ADMIN_SECRET_PATH>/api`)
React pages: `<ADMIN_SECRET_PATH>`, `/activity`, `/setup`, `/actions`, `/pairings`, `/pairing-editor`. Overview keeps four progress summaries plus integrity and urgent queue state. Activity holds participant rows, exports, queue details and verification evidence. Each page reads the matching API path below.

| Method | Endpoint (after the prefix) | Description |
|---|---|---|
| `GET` | *(empty)* | Overview data, or `401` without a session |
| `POST` | *(empty)* | Verifies Admin PIN + 6-digit TOTP with anti-replay and sets the signed session cookie |
| `POST` | `/logout` | Ends the session and clears the cookie |
| `GET` | `/activity`, `/setup`, `/actions` | Detailed activity, setup and campaign/status data |
| `POST` | `/toggle-registration` | Opens or closes self-service signups (`/register`) |
| `POST` | `/init-draw` | Accepts an uploaded `.xlsx` or `.csv` file, runs the matcher + ZK self-test, saves the encrypted manifest and closes registration |
| `POST` | `/init-draw-from-registrations` | Generates a verified single-loop draw from the `/register` roster and closes registration |
| `POST` | `/email-action` | Builds invite, reminder, dispatch, receipt, or unrevealed-fallback campaigns; sends via Apps Script or returns a `.zip`. Receipt campaigns require the configured dispatched percentage unless forced. |
| `POST` | `/confirm-fallback` | Records an externally sent direct reveal for one pending participant without sending another email |
| `POST` | `/reset-status` | Resets one participant, everyone, or only `FALLBACK_SENT` participants back to `PENDING` (`reveal_count = 0`) |
| `GET` | `/pairings` | Reveal Day board data (requires `REVEAL_DAY_PAIRINGS_ENABLED=true`) |
| `GET`, `POST` | `/pairing-editor` | Reroll one giver automatically or from a recipient shortlist. Preview all three changes before confirming. Returns `404` unless `PAIRING_SWAPS_ENABLED=true`. See [Pairing editor](DEPLOY.md#pairing-editor). |

### Organizer Downloads (prefix `<ADMIN_SECRET_PATH>`, session required)
| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/download-registrations.xlsx` | All collected `/register` signups |
| `GET` | `/download-unrevealed.xlsx` | Currently `PENDING` participants |
| `GET` | `/download-undispatched.xlsx` | Participants who have not confirmed gift dispatch (`NO` / `UNANSWERED`) |
| `GET` | `/download-unreceived.xlsx` | Participants who have not confirmed gift receipt (`NO` / `UNANSWERED`) |
| `GET` | `/download-pairings.xlsx` | Full Secret Santa and recipient list (requires `REVEAL_DAY_PAIRINGS_ENABLED=true`) |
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

`npm test` runs Vitest on `tests/unit`. `npm run e2e` starts Vite on port `4175` with mocked API responses, so no backend is needed. To smoke-test a running deployment instead, set `PORTAL_SMOKE_URL` (and optionally `PORTAL_SMOKE_ORGANIZER_PATH`); see [DEPLOY.md](DEPLOY.md#rehearse-locally-with-docker).

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="portfolio-highlights"></a>
## 💼 Resume & Portfolio Highlights

A concise summary of the core engineering work:

- **Zero-Knowledge Applied Cryptography**: Engineered a triple-lock `AES-256-GCM` encryption pipeline (`PBKDF2-HMAC-SHA256` at `210,000` iterations) with uniform `512`-byte payload padding, Associated Authenticated Data (`AAD`) binding, and constant-time SHA-256 commitment verification so even database administrators cannot see who gifted whom.
- **Graph-Theoretic Single-Cycle Matcher & Automated Proof Verifier**: Designed a Hamiltonian cycle generator verified by a 500-run randomized property test suite and a fail-closed pre-flight self-test that proves bijection, zero self-matches, and zero mutual swaps before any state is persisted.
- **Stage-and-Commit Buffer & Database Plugins**: Built an async database boundary with **PostgreSQL** (`SQLAlchemy 2.1` + `asyncpg`) and **MongoDB** (`Beanie 2.2` + `PyMongo Async`) plugins selected by one setting, conditional compare-and-set draw writes, and an in-memory or optional **Redis** stage buffer (`redis.asyncio`) that commits staged updates as one write.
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

---

See [WALKTHROUGH.md](WALKTHROUGH.md) for the full visual UI and email tour.

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>
