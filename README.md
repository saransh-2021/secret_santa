# 🎅 Zero-Knowledge Secret Santa Platform

> **Cryptographically Verifiable, Zero-Knowledge Gift Exchange Engine** — A 100% online, Server-Side Rendered (SSR) Secret Santa platform engineered with **FastAPI**, **Single-Cycle Hamiltonian Graph Pairing**, **AES-256-GCM Dual-Lock + Envelope Encryption**, **Redis Transaction Buffering**, pluggable **GitHub Gist / PostgreSQL / MongoDB** persistence, and a zero-cost **Google Apps Script HTTPS Mail Relay**.

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.167.0-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Cryptography](https://img.shields.io/badge/Security-AES--256--GCM%20%7C%20PBKDF2-critical?logo=letsencrypt&logoColor=white)](https://cryptography.io/)
[![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2.1%20Async-D71F00?logo=sqlalchemy&logoColor=white)](https://www.sqlalchemy.org/)
[![MongoDB](https://img.shields.io/badge/MongoDB-Async%20PyMongo-47A248?logo=mongodb&logoColor=white)](https://www.mongodb.com/)
[![Redis](https://img.shields.io/badge/Redis-Write--Behind%20Buffer-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![Architecture](https://img.shields.io/badge/Architecture-Zero--Knowledge%20SSR-FF6F00?logo=render&logoColor=white)](WALKTHROUGH.md)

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
9. [🗄️ Pluggable Storage, Redis Buffer & Free Email Relay Setup](#cloud-setup)
10. [🔌 API & Route Reference](#api-reference)
11. [💼 Resume & Portfolio Highlights](#portfolio-highlights)
12. [🤝 Contributing](#contributing)
13. [👤 Author](#author)
14. [📸 Visual UI & Email Walkthrough (WALKTHROUGH.md)](WALKTHROUGH.md)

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
| **Reveal Consistency** | **Cryptographic Commitment (`SHA-256` + `AAD`)** — Verified via `hmac.compare_digest` on every login | Stateless or mutable rows that can drift if re-run |
| **Database Flexibility** | **Pluggable Multi-Engine** — **GitHub Secret Gist**, **PostgreSQL** (Neon / Supabase), or **MongoDB Atlas** | Hardcoded to a single vendor or local CSV file |
| **Write Scalability** | **Redis Transaction Buffer** — `< 1ms` buffered writes with background batched polling to SQL/NoSQL/Gist | Synchronous whole-file rewrites or unpooled DB connections |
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
- **Outer Envelope Encryption**: The entire `DrawManifest` persisted in GitHub Gist, PostgreSQL, MongoDB, or Redis is wrapped in an authenticated `AES-256-GCM` outer envelope (`MANIFEST_ENVELOPE_AAD`).

<a id="feature-proof"></a>
### 🛡️ 2. Pre-Flight Zero-Knowledge Self-Test & Commitment Hashes
- Before any draw is saved to storage, `run_preflight_zk_self_test()` verifies in memory:
  - **Bijection**: `len(givers) == len(recipients) == len(unique_givers) == len(unique_recipients) == N`.
  - **Zero Self-Matches & Zero Mutual Swaps**: Verified across all $N$ edges.
  - **Single Hamiltonian Cycle**: Traversing `giver -> recipient` from node `0` visits all $N$ participants before returning to `0`.
  - **Zero Salt/Nonce Reuse & 100% Lock Decryptability**: Every user PIN lock, fallback lock, and PIN vault blob is test-decrypted and checked against `match_commitment_hash`.

<a id="feature-multi-db"></a>
### 🗄️ 3. Pluggable Storage (`Gist` / `PostgreSQL` / `MongoDB`) + Redis Transaction Buffer
- **Switch Databases via One Env Var (`STORAGE_BACKEND`)**:
  - `gist`: Stores the encrypted manifest inside a free **GitHub Secret Gist**.
  - `sql`: Stores the encrypted manifest in **PostgreSQL** (**Neon**, **Supabase**, RDS) or **SQLite** via async SQLAlchemy (`asyncpg` / `aiosqlite`).
  - `mongodb`: Stores the encrypted manifest in **MongoDB Atlas** via `pymongo` (`AsyncMongoClient`).
- **Redis Write-Behind Transaction Buffer (`REDIS_URL`)**:
  - Queues `record_reveal`, `mark_fallback_sent`, and `reset_status` operations in `< 1ms` (`RPUSH secret_santa:{env}:tx_queue`) and updates the Redis-cached manifest atomically.
  - A background poller drains the Redis queue at configurable intervals (`GIST_FLUSH_INTERVAL_SECONDS=180`) and commits a single batched write to the primary SQL/NoSQL/Gist database—plus an automatic zero-loss flush on `SIGTERM` shutdown.

<a id="feature-online-admin"></a>
### 👑 4. Unified Online Admin Portal & Interactive Reveal Day Board
- **Stealth Route Mounting**: Mounted strictly at `ADMIN_SECRET_PATH`; probing `/admin`, `/login`, or `/docs` returns `404 Not Found`.
- **Browser `.xlsx` Upload & Formula Sanitization**: Upload the team spreadsheet directly in the browser; neutralizes spreadsheet formula injection prefixes (`=`, `+`, `-`, `@`, `\t`, `\r`) and normalizes numeric phone numbers automatically.
- **3-Stage Email Lifecycle (Online Webhook or `.zip` Download)**:
  1. **Initial Invites**: Sends each participant their Base62 PIN and portal URL.
  2. **Individualistic Reminders**: Targets only `PENDING` participants, re-includes their Private PIN and arrival deadline, and keeps their status `PENDING`.
  3. **Direct Reveal Fallback**: Targets only `PENDING` participants. Drafts and ZIPs do not change status. Acknowledged sends or manual confirmation mark participants `FALLBACK_SENT`. See [campaign progress and selective retries](DEPLOY.md#retrying-a-partial-campaign).
- **Interactive Reveal Day Pairings Board**: Feature-flag gated (`REVEAL_DAY_PAIRINGS_ENABLED=true`) dedicated board with fixed table geometry where the organizer can click **Reveal** row-by-row during the live call or click **Reveal All**.

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="system-architecture"></a>
## 🏛️ System Architecture

The platform follows a 4-tier cloud architecture comprising the **Client & Stealth Admin Presentation Layer**, **FastAPI SSR & Security Gateway**, **Cryptographic & Hamiltonian Engine**, and **Redis-Buffered Multi-Database & HTTPS Relay Layer**.

```mermaid
flowchart TB
    %% TIER 1: PRESENTATION LAYER
    subgraph Tier1 ["🖥️ Tier 1: SSR Client & Stealth Admin Layer"]
        direction LR
        UI_Public["🎄 Participant Portal<br/>(Name Select + Base62 PIN + Gift Unwrap)"]
        UI_Admin["👑 Stealth Admin Console<br/>(Upload .xlsx, Email Center, ZK Proof)"]
        UI_Board["🎉 Reveal Day Board<br/>(Row-by-Row Click-to-Reveal + .xlsx)"]
    end

    %% TIER 2: FASTAPI SECURITY GATEWAY
    subgraph Tier2 ["🛡️ Tier 2: FastAPI SSR & Security Middleware"]
        direction LR
        CSP_Guard["Security Headers & CSP<br/>(nosniff, DENY, no-store)"]
        Public_Router["Public Router<br/>GET / | POST /reveal | GET /health"]
        Admin_Guard["Stealth Admin Router<br/>PIN Hash + TOTP MFA + Anti-Replay"]
    end

    %% TIER 3: CRYPTOGRAPHIC & PAIRING ENGINE
    subgraph Tier3 ["⚙️ Tier 3: Zero-Knowledge & Hamiltonian Engine"]
        direction LR
        Excel_IO["Formula-Safe Excel Engine<br/>(openpyxl + Sanitizer)"]
        Matcher["Single-Cycle Matcher<br/>+ 6-Point ZK Self-Test"]
        Crypto_Vault["AES-256-GCM Vault<br/>(210k PBKDF2 + 512B Padding + AAD)"]
    end

    %% TIER 4: REDIS BUFFER, MULTI-DB & HTTPS RELAY
    subgraph Tier4 ["☁️ Tier 4: Redis Buffer, Pluggable DBs & Mail Relay"]
        direction LR
        Redis_Buf[("⚡ Redis Buffer<br/>(tx_queue + Poller)")]
        DB_Engines[("💾 Primary Store<br/>• GitHub Gist<br/>• PostgreSQL (Neon/Supabase)<br/>• MongoDB Atlas")]
        GAS_Relay["✉️ Google Apps Script<br/>(HTTPS Port 443 Mail Relay)"]
    end

    UI_Public -->|HTTPS Form POST| CSP_Guard
    UI_Admin -->|Stealth Path + MFA| CSP_Guard
    UI_Board -->|Authenticated Session| CSP_Guard

    CSP_Guard --> Public_Router
    CSP_Guard --> Admin_Guard

    Public_Router -->|Verify PIN & Commitment| Crypto_Vault
    Admin_Guard -->|Upload .xlsx| Excel_IO
    Excel_IO --> Matcher
    Matcher --> Crypto_Vault

    Public_Router <-->|< 1ms Reveal Tx| Redis_Buf
    Admin_Guard <-->|Manage State| Redis_Buf
    Redis_Buf <-->|Batched Flush & Sync| DB_Engines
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
    E --> F["💾 Encrypted Envelope<br/>Saved to Gist / SQL / MongoDB"]
```

- **Step 1 (Dual-Mode Ingestion & Roster Lock)**:
  - **Self-Service Registration Form (`GET & POST /register`)**: Before the draw is initialized, visiting `GET /` displays a **Vault Standby** screen with a live signup counter and a one-click **Register for Secret Santa Now →** button. Teammates submit their `Name`, `Email-id`, `Address`, `Phone Number`, `Interests`, and `Please Avoid` notes directly into the encrypted vault (`Gist`, `PostgreSQL`, or `MongoDB`).
  - **Close Registration & Lock Roster (`POST <ADMIN_SECRET_PATH>/toggle-registration`)**: Once everyone has signed up, the organizer can lock `/register` in one click (blocking late signups with `HTTP 403`) or click **Close Registration & Initialize Draw** to lock signups and run the draw simultaneously.
  - **Spreadsheet Upload (`.xlsx` or `.csv`)**: Or upload an existing Excel/CSV sheet directly on the dedicated **Participant Setup & Draw** page (`<ADMIN_SECRET_PATH>/setup`).
- **Step 2 (Single-Cycle Topology & Triple-Lock Proof)**: Shuffles participants using OS CSPRNG (`secrets.SystemRandom`) into a single closed Hamiltonian loop (`0 -> 1 -> ... -> N-1 -> 0`), encrypts each payload under the giver's Base62 PIN and `MASTER_ENCRYPTION_KEY`, encrypts the PIN into `pin_encrypted_blob`, and runs `run_preflight_zk_self_test()` before writing the outer encrypted envelope to storage.

---

<a id="pipeline-2"></a>
### 2️⃣ Pipeline 2: Participant Unwrapping, Reminders & Redis Write-Behind Buffering

```mermaid
flowchart LR
    A["🎄 Participant<br/>Selects Name + Enters PIN"] --> B["🔑 PBKDF2-SHA256<br/>Derives 256-Bit Key (210k)"]
    B --> C["🛡️ AES-GCM + Commitment<br/>Verifies AAD & SHA-256 Hash"]
    C --> D["⚡ Redis Buffer<br/>Queues Reveal Tx (< 1ms)"]
    D --> E["🎁 SSR Reveal Page<br/>Unwrap Animation + Match Card"]
    D -.-> F["⏱️ Background Poller<br/>Batched Flush to Primary DB"]
```

- **Step 1 (Authenticated Decryption)**: Derives the AES-256 key from the submitted PIN and verifies the GCM authentication tag bound to `draw_id:giver_id`.
- **Step 2 (Commitment Proof)**: Recomputes `SHA-256` over the canonical payload and verifies it in constant time (`hmac.compare_digest`), guaranteeing the exact same match on every visit.
- **Step 3 (Buffered Persistence & Reveal Day)**: Updates `status = REVEALED` and increments `reveal_count` in the Redis / in-memory buffer in under `1 ms`, while the background worker flushes batched updates to the primary store.

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="directory-structure"></a>
## 📂 Directory Structure

```text
secret_santa_app/
├── Images/                              # Chronological UI & Email walkthrough screenshots
│   ├── 0. Unwrap Animation Demo.gif     # Live animated GIF of the gift unwrapping flow
│   ├── 1. Vault Standby and Registration Open.png # Step 1: Root portal before draw (Vault Standby + CTA)
│   ├── 2. Participant Registration Form.png       # Step 2: Self-service signup form (/register)
│   ├── 3. Stealth Admin Login.png       # Step 3: Hidden organizer login (PIN + TOTP MFA)
│   ├── 4. Admin Participant Setup and Lock.png    # Step 4: Dedicated Setup, Close Registration & Draw page
│   ├── 5. Registration Closed Locked State.png    # Step 5: Locked /register state once signups close
│   ├── 6. Admin Email and Status Actions.png      # Step 6: Dedicated Email & Status Actions page (/actions)
│   ├── 7. Invite PIN Email.png          # Step 7: Initial crimson/cream invite email with PIN
│   ├── 8. Participant Portal.png        # Step 8: Active landing page with name selector & PIN
│   ├── 9. Gift Box Unwrap Stage.png     # Step 9: Over-the-shoulder privacy gift box stage
│   ├── 10. Revealed Match Card.png      # Step 10: Unwrapped recipient card with hints
│   ├── 11. Admin Live Status Dashboard.png   # Step 11: Clean, uncluttered Live Status Dashboard
│   ├── 12. Individualistic Reminder Email.png # Step 12A: Mid-week reminder for pending users
│   ├── 12b. Urgent Gift Dispatch Reminder Email.png # Step 12B: Urgent shipping nudge for undispatched users
│   ├── 13. Direct Reveal Fallback Email.png  # Step 13: Deadline fallback email with match card
│   ├── 14. Interactive Reveal Day Board.png  # Step 14A: Fixed-layout Reveal Day board (/pairings)
│   └── 14b. Reveal Day Live Click Demo.gif   # Step 14B: Live GIF of Reveal Day board
├── backend/
│   ├── api/                             # Browser responses and same-origin checks (API.md)
│   ├── tests/                           # Python API, service, legacy, CLI and deployment tests
│   ├── __init__.py
│   ├── constants.py                     # Single source of truth for all domain constants & enums
│   ├── settings.py                      # Typed Pydantic settings (TEST/LIVE fail-closed checks)
│   ├── main.py                          # FastAPI SSR app factory, CSP middleware & lifespan hooks
│   ├── models/
│   │   └── domain.py                    # DrawManifest, EncryptedEntry, ProofReport & SHA-256 hashes
│   ├── repositories/
│   │   ├── gist_store.py                # Base write-behind repo, GitHub Gist store & factory
│   │   ├── sql_store.py                 # Async SQLAlchemy repo (PostgreSQL, Neon, Supabase, SQLite)
│   │   ├── mongo_store.py               # Async MongoDB Atlas repository (PyMongo AsyncMongoClient)
│   │   └── redis_buffer.py              # Async Redis transaction queue & batched DB poller
│   ├── security/
│   │   ├── crypto.py                    # Base62 PINs, PBKDF2-SHA256, AES-256-GCM & envelope crypto
│   │   ├── mfa.py                       # Constant-time PIN check, TOTP anti-replay & signed cookies
│   │   ├── rate_limit.py                # Sliding-window brute-force protection
│   │   └── sanitize.py                  # Excel formula injection neutralization & phone/email normalizer
│   ├── services/
│   │   ├── excel_io.py                  # Bounded .xlsx/.csv parser, template & pairings exporter
│   │   ├── matcher.py                   # Single-cycle Hamiltonian matcher & pre-flight ZK verifier
│   │   ├── mailer.py                    # Jinja2 HTML email builder, .zip bundler & Google Script relay
│   │   └── keep_alive.py                # Background self-ping service for Render free tier
│   └── templates/emails/                # Invite, reminder, recovery and direct reveal mail
├── legacy/
│   ├── routes/
│   │   ├── public.py                    # GET /, GET/POST /register, POST /reveal, POST /dispatch-status
│   │   ├── admin.py                     # Multi-page stealth admin console (/setup, /actions, /pairings)
│   │   └── templating.py                # Auto-escaped Jinja2 template environment
│   └── templates/
│       ├── base.html                    # Crimson/cream layout with snowfall CSS
│       ├── index.html                   # Participant PIN entry screen
│       ├── register.html                # Self-service participant registration form
│       ├── reveal.html                  # Interactive gift box unwrapping, match card & Yes/No dispatch prompt
│       ├── admin_login.html             # Stealth Admin PIN + TOTP login page
│       ├── admin_dashboard.html         # Clean Admin Live Status Dashboard
│       ├── admin_setup.html             # Dedicated Participant Setup & Draw Initialization page
│       ├── admin_actions.html           # Dedicated Email Dispatch & Status Reset page
│       └── admin_pairings.html          # Fixed-layout interactive Reveal Day pairings board
├── Code.gs                              # Ready-to-deploy free Google Apps Script HTTPS mail relay
├── frontend/
│   ├── src/                             # React application
│   └── tests/
│       ├── unit/                        # Vitest component tests
│       └── e2e/                         # Playwright desktop and mobile tests
├── cli.py                               # Optional local CLI (init-draw, send-reminders, send-unrevealed)
├── .env.example                         # Documented environment variable template
├── DEPLOY.md                            # Cloud & CLI operations runbook
├── WALKTHROUGH.md                       # Visual step-by-step UI & email walkthrough
├── render.yaml                          # Render Blueprint deployment spec
├── pyproject.toml                       # Ruff, Mypy (--strict), and Pytest configuration
└── requirements.txt                     # Pinned production dependencies
```

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="tech-stack"></a>
## 🛠️ Tech Stack & Tooling

### Backend & Cryptography
- **Core Framework**: [Python 3.12+](https://www.python.org/) | [FastAPI](https://fastapi.tiangolo.com/) | [Uvicorn](https://www.uvicorn.org/)
- **Authenticated Encryption**: [pyca/cryptography](https://cryptography.io/) (`AESGCM` 256-bit, `PBKDF2HMAC` SHA-256 with `210,000` iterations, `hmac.compare_digest`)
- **Multi-Factor Auth & Sessions**: [PyOTP](https://pyauth.github.io/pyotp/) (RFC 6238 TOTP) | [ItsDangerous](https://itsdangerous.palletsprojects.com/) (`TimestampSigner`)
- **Configuration & Validation**: [Pydantic v2](https://docs.pydantic.dev/) | [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)

### Pluggable Persistence & Buffering
- **RDBMS / SQL**: [SQLAlchemy 2.1 Async](https://www.sqlalchemy.org/) | [asyncpg](https://github.com/MagicStack/asyncpg) (PostgreSQL / Neon / Supabase) | [aiosqlite](https://aiosqlite.omnilib.dev/)
- **NoSQL Document Store**: [PyMongo Async](https://pymongo.readthedocs.io/) (`AsyncMongoClient` for MongoDB Atlas)
- **Cloud Key-Value / Blob**: [HTTPX Async](https://www.python-httpx.org/) (GitHub Secret Gist REST API)
- **Transaction Buffer**: [redis-py Async](https://redis.readthedocs.io/) (`redis.asyncio`)

### SSR Presentation, Spreadsheets & Quality Assurance
- **Server-Side Rendering**: [Jinja2](https://jinja.palletsprojects.com/) (strict HTML/XML autoescaping + inline-styled email templates)
- **Spreadsheet Engine**: [OpenPyXL](https://openpyxl.readthedocs.io/) (formula-safe `.xlsx` ingestion and export)
- **Testing & Static Analysis**: [Pytest](https://docs.pytest.org/) | [pytest-asyncio](https://pytest-asyncio.readthedocs.io/) | [Mypy (`--strict`)](https://mypy-lang.org/) | [Ruff](https://docs.astral.sh/ruff/)

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="getting-started"></a>
## 🚀 Getting Started

### Prerequisites

- **Python 3.12+** ([Download](https://www.python.org/))
- [`uv`](https://github.com/astral-sh/uv) *(recommended for instant dependency installation)* or standard `pip`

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

---

### 3. Generate Your Cryptographic Keys & TOTP Secret

Run these commands inside your activated virtual environment to generate your TOTP MFA secret and 256-bit keys:

```bash
# 1. Generate your 32-char Base32 Authenticator secret (scan/enter into Google/Microsoft Authenticator)
python cli.py setup-mfa --account organizer

# 2. Generate MASTER_ENCRYPTION_KEY, ADMIN_SESSION_SECRET, and ADMIN_PIN_HASH
python -c "import secrets, hashlib, getpass; pin = getpass.getpass('Admin PIN: ').strip(); print('MASTER_ENCRYPTION_KEY=' + secrets.token_urlsafe(32)); print('ADMIN_SESSION_SECRET=' + secrets.token_urlsafe(32)); print('ADMIN_PIN_HASH=' + hashlib.sha256(pin.encode()).hexdigest())"
```

---

### 4. Configure Environment Variables (`.env`)

Copy `.env.example` to `.env`:

```bash
# Linux / macOS
cp .env.example .env

# Windows (PowerShell)
Copy-Item .env.example .env
```

Fill in your `.env` (you can start locally in zero-setup SQLite mode with `STORAGE_BACKEND=sql` and `DATABASE_URL=sqlite+aiosqlite:///./local_santa.db`):

```ini
APP_ENV=test
STORAGE_BACKEND=sql
DATABASE_URL=sqlite+aiosqlite:///./local_santa.db

MASTER_ENCRYPTION_KEY=your_generated_32_char_master_key
ADMIN_SECRET_PATH=/reveal_yourself/admin/superuser
ADMIN_PIN_HASH=your_generated_64_char_sha256_pin_hash
ADMIN_MFA_SECRET=your_generated_base32_totp_secret
ADMIN_SESSION_SECRET=your_generated_32_char_session_secret
REVEAL_DAY_PAIRINGS_ENABLED=false
PAIRING_SWAPS_ENABLED=false
```

---

### 5. Launch the Server

```bash
uvicorn backend.main:get_asgi_app --factory --workers 1 --port 8000
```

Open your browser at:
- **Participant Portal**: `http://127.0.0.1:8000/`
- **Stealth Admin Dashboard**: `http://127.0.0.1:8000/reveal_yourself/admin/superuser`
- **Health Check**: `http://127.0.0.1:8000/health`

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="cloud-setup"></a>
## 🗄️ Pluggable Storage, Redis Buffer & Free Email Relay Setup

### 1. Choosing Your Primary Database (`STORAGE_BACKEND`)

| Backend | `.env` Configuration | Ideal Use Case |
|---|---|---|
| **GitHub Secret Gist** | `STORAGE_BACKEND=gist`<br/>`GITHUB_TOKEN=github_pat_...`<br/>`GITHUB_GIST_ID_LIVE=<32-char-id>` | 100% free serverless JSON blob storage with revision history |
| **PostgreSQL / RDBMS** | `STORAGE_BACKEND=sql`<br/>`DATABASE_URL=postgresql://user:pass@ep-xyz.neon.tech/neondb?sslmode=require` | **Neon**, **Supabase**, AWS RDS, or local SQLite (`sqlite:///./santa.db`) |
| **MongoDB Atlas** | `STORAGE_BACKEND=mongodb`<br/>`MONGODB_URI=mongodb+srv://...`<br/>`MONGODB_DATABASE=secret_santa` | Serverless NoSQL document storage on MongoDB Atlas |

### 2. Enabling the Optional Redis Transaction Buffer (`REDIS_URL`)

Set `REDIS_URL=redis://localhost:6379/0` (or Upstash / Render Redis URL) in `.env`:
- Every participant reveal is written to Redis in `< 1ms` (`secret_santa:{env}:tx_queue`) and served immediately to all workers.
- The background poller drains the queue every `GIST_FLUSH_INTERVAL_SECONDS` (default `180s`) and commits a single consolidated update to your SQL, MongoDB, or Gist backend.

### 3. Setting Up the Free Google Apps Script Email Relay (`2 Minutes`)

Because free cloud hosts block outbound SMTP ports, the project includes [Code.gs](Code.gs) so your hosted Render app can send emails over **HTTPS (`port 443`)** for free:

1. Open [script.google.com](https://script.google.com) $\rightarrow$ **New Project** $\rightarrow$ paste [Code.gs](Code.gs).
2. Open **Project Settings (⚙️)** $\rightarrow$ **Script Properties** $\rightarrow$ add `WEBHOOK_SECRET` with a strong 32-character secret.
3. Click **Deploy** $\rightarrow$ **New deployment** $\rightarrow$ **Web app** (*Execute as: Me*, *Who has access: Anyone*).
4. Paste the Web App URL into `GOOGLE_SCRIPT_WEBHOOK_URL` and the secret into `GOOGLE_SCRIPT_SECRET` in your `.env`.

### 4. Participant recovery with local Outlook

Without Apps Script, the portal can queue **Forgot PIN?** and **Resend Dispatch Email** requests for Classic Outlook on Windows. Set `OUTLOOK_RECOVERY_ENABLED=true` and use the same persistent `DATABASE_URL` on the portal and sender. The draw can still use Gist, SQL or MongoDB. See [Outlook setup and retries](DEPLOY.md#17-participant-email-recovery).

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="api-reference"></a>
## 🔌 API & Route Reference

### Public Participant Routes
| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/` | Renders the SSR participant selector and Base62 PIN entry portal |
| `GET` | `/register` | Renders the Self-Service Participant Registration Form |
| `POST` | `/register` | Validates, sanitizes, and encrypts participant signup into Gist / SQL / MongoDB / Redis |
| `POST` | `/reveal` | Authenticates Base62 PIN, verifies `match_commitment_hash`, records reveal, and renders the gift box, match card & Yes/No dispatch prompt |
| `POST` | `/dispatch-status` | Records authenticated `Yes` / `No` gift dispatch confirmation (`TimestampSigner` anti-IDOR claim) |
| `GET`, `POST` | `/dispatch-confirm` | Preview a signed email choice. Only explicit confirmation updates the active draw. |
| `GET`, `POST` | `/resend-dispatch` | Request fresh links after a recorded dispatch email to that participant. |
| `GET`, `POST` | `/forgot-pin` | Request a single-use PIN link through Apps Script or the Outlook queue. |
| `GET`, `POST` | `/recover-pin` | Show the existing PIN only after explicit confirmation of a valid one-time link. |
| `GET` | `/health` | Returns `{"status": "ok", "environment": "live"}` for cloud health probes |
| `GET` | `/ping` | Lightweight `pong` keep-alive endpoint polled every 10 minutes to prevent free-tier spin-down |

### Stealth Organizer Admin Routes (`Prefix: <ADMIN_SECRET_PATH>`)
| Method | Endpoint | Description |
|---|---|---|
| `GET` | `<ADMIN_SECRET_PATH>` | Renders login screen (if unauthenticated) or the Live Status Dashboard |
| `POST` | `<ADMIN_SECRET_PATH>` | Verifies constant-time Admin PIN + 6-digit TOTP MFA with anti-replay and sets signed session cookie |
| `GET` | `<ADMIN_SECRET_PATH>/setup` | Renders the dedicated Participant Setup, Registration Lock & Draw Initialization page |
| `GET` | `<ADMIN_SECRET_PATH>/actions` | Renders the dedicated Email Dispatch & Participant Status Reset page |
| `POST` | `<ADMIN_SECRET_PATH>/toggle-registration` | Closes or reopens self-service participant signups (`/register`) and persists encrypted state |
| `POST` | `<ADMIN_SECRET_PATH>/init-draw` | Accepts uploaded `.xlsx` or `.csv` file, runs Hamiltonian matcher + ZK self-test, and saves encrypted manifest |
| `POST` | `<ADMIN_SECRET_PATH>/init-draw-from-registrations` | Closes registration and generates a verified single-loop draw from the encrypted `/register` roster |
| `GET` | `<ADMIN_SECRET_PATH>/download-registrations.xlsx` | Exports all collected `/register` signups as a formula-safe `.xlsx` workbook |
| `POST` | `<ADMIN_SECRET_PATH>/email-action` | Builds `invites`, `reminders`, `dispatch_request`, `dispatch_reminders`, or `unrevealed_fallback` emails and dispatches via Google Apps Script or returns `.zip` |
| `POST` | `<ADMIN_SECRET_PATH>/confirm-fallback` | Records an externally sent direct reveal for one pending participant without sending another email. |
| `POST` | `<ADMIN_SECRET_PATH>/reset-status` | Resets `FALLBACK_SENT` or individual participant status back to `PENDING` (`reveal_count = 0`) |
| `GET` | `<ADMIN_SECRET_PATH>/pairings` | Renders the interactive Reveal Day click-to-reveal pairings board (requires `REVEAL_DAY_PAIRINGS_ENABLED=true`) |
| `GET`, `POST` | `<ADMIN_SECRET_PATH>/pairing-editor` | Reroll one giver automatically or from a recipient shortlist. Preview all three changes before confirming. Off by default. See [Pairing editor](DEPLOY.md#pairing-editor). |
| `GET` | `<ADMIN_SECRET_PATH>/download-unrevealed.xlsx` | Exports formula-safe `.xlsx` of currently `PENDING` participants |
| `GET` | `<ADMIN_SECRET_PATH>/download-undispatched.xlsx` | Exports formula-safe `.xlsx` of participants who have not yet confirmed gift dispatch (`NO` / `UNANSWERED`) |
| `GET` | `<ADMIN_SECRET_PATH>/download-pairings.xlsx` | Exports full `Secret Santa -> Recipient` `.xlsx` on Reveal Day |
| `GET` | `<ADMIN_SECRET_PATH>/download-template.xlsx` | Downloads a clean sample `.xlsx` workbook with the exact required headers |

---

### Running the Automated Verification Suite

```bash
ruff check .
ruff format --check .
mypy --strict backend legacy cli.py
pytest -v
```

Pytest discovers `backend/tests/` by default. Run the frontend checks separately:

```bash
cd frontend
npm ci
npx playwright install chromium --only-shell
npm run lint
npm test
npm run e2e
npm run build
```

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>

---

<a id="portfolio-highlights"></a>
## 💼 Resume & Portfolio Highlights

If you are reviewing this project as part of **Saransh Shukla's** software engineering portfolio, here is a concise summary of the core architectural achievements:

- **Zero-Knowledge Applied Cryptography**: Engineered a triple-lock `AES-256-GCM` encryption pipeline (`PBKDF2-HMAC-SHA256` at `210,000` iterations) with uniform `512`-byte payload padding, Associated Authenticated Data (`AAD`) binding, and constant-time SHA-256 commitment verification so even database administrators cannot see who gifted whom.
- **Graph-Theoretic Single-Cycle Matcher & Automated Proof Verifier**: Designed a Hamiltonian cycle generator verified by a 500-run randomized property test suite and a fail-closed pre-flight self-test that proves bijection, zero self-matches, and zero mutual swaps before any state is persisted.
- **High-Throughput Redis Write-Behind Buffer & Multi-DB Abstraction**: Built an async repository layer supporting **GitHub Gist**, **PostgreSQL** (`SQLAlchemy 2.1` + `asyncpg`), and **MongoDB** (`PyMongo Async`), fronted by a **Redis** transaction queue (`redis.asyncio`) that absorbs concurrent reveal spikes in `< 1ms` and flushes consolidated batches via a background poller.
- **Defense-in-Depth Stealth Admin Console**: Implemented a hidden administrative control center protected by constant-time PIN hashing, RFC 6238 TOTP MFA with 30-second window replay prevention, spreadsheet formula-injection sanitization, and strict Content Security Policy (`CSP`) headers.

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

<a id="author"></a>
## 👤 Author

**Saransh Shukla**
- GitHub: [@saransh-2021](https://github.com/saransh-2021)

---

See [WALKTHROUGH.md](WALKTHROUGH.md) for the full visual UI and email tour.

<p align="right"><a href="#table-of-contents">⬆️ Back to Menu</a></p>
