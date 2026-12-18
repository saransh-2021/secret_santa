# 🎅 Zero-Knowledge Secret Santa — Visual Workflow & UI Walkthrough

Welcome to the visual tour of the **Zero-Knowledge Secret Santa Platform**! This guide illustrates the complete end-to-end experience—from participants unwrapping their cryptographically sealed matches with live snowfall and ribbon animations on the **Server-Side Rendered (SSR)** portal to organizers managing draws, dispatching emails via **Google Apps Script**, and running the interactive **Reveal Day Board** inside the stealth admin console.

<div align="center">
  <img src="./Images/0.%20Unwrap%20Animation%20Demo.gif" alt="Live Secret Santa Unwrapping Animation Demo" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Live Demo: End-to-end participant flow — selecting a name, entering a Base62 PIN, pulling the golden ribbon, and unwrapping the verified recipient match card amidst falling snow.</em></p>
</div>

---

## 🗺️ Application Flow Overview

```mermaid
graph TD
    subgraph Ingest ["📝 Participant Onboarding & Roster Lock"]
        A0["🎄 Step 1: Root Portal in Vault Standby<br/>(GET / before draw — shows Registration CTA)"]
        A1["🌐 Step 2: Self-Service Registration Form<br/>(GET & POST /register while OPEN)"]
        A2["👑 Step 3: Stealth Admin Login<br/>(Hidden URL + PIN & TOTP MFA)"]
        A3["🛠️ Step 4: Admin Setup & Close Registration<br/>(GET <ADMIN_SECRET_PATH>/setup)"]
        A4["🔒 Step 5: Registration Closed State<br/>(GET /register when locked for draw)"]
    end

    subgraph Draw ["🎲 Draw Execution & Invite Dispatch"]
        D["✉️ Step 6: Dedicated Email & Actions Page<br/>(GET <ADMIN_SECRET_PATH>/actions)"]
        E["📩 Step 7: Initial Invite Email<br/>(Delivers Base62 PIN + Portal Link)"]
    end

    subgraph Reveal ["🎁 Unwrap, Live Tracking & Reveal Day"]
        F["🎄 Step 8: Active Participant Portal<br/>(Select Name + Enter Private PIN)"]
        G["🎁 Step 9: Gift-Box Unwrap Stage<br/>(Pull Golden Ribbon Animation)"]
        H["🪪 Step 10: Verified Match Card<br/>(Name, Interests, Avoid, Address & Phone)"]
        I["📊 Step 11: Live Status Dashboard<br/>(GET <ADMIN_SECRET_PATH>)"]
        J["⏰ Step 12: Individualistic Reminder Email<br/>(Re-includes Private PIN & Deadline)"]
        K["📬 Step 13: Direct Reveal Fallback Email<br/>(Delivers Match Details Directly)"]
        L["🎉 Step 14: Interactive Reveal Day Board<br/>(GET <ADMIN_SECRET_PATH>/pairings)"]
    end

    A0 -->|"Click Register CTA"| A1
    A1 -->|"Encrypted Roster (PostgreSQL or MongoDB)"| A2
    A2 --> A3
    A3 -->|"Close Registration"| A4
    A3 -->|"Initialize Verified Draw"| D
    D --> E
    E --> F
    F --> G
    G --> H
    H --> I
    D -.->|"Mid-Week Pending Nudge"| J
    J -.-> F
    D -.->|"Deadline Safety Net"| K
    I -->|"On Reveal Day"| L

    classDef crimson fill:#a31d24,stroke:#7c1419,color:#ffffff,stroke-width:2px;
    classDef forest fill:#185c37,stroke:#0f3d23,color:#ffffff,stroke-width:2px;
    classDef gold fill:#b45309,stroke:#78350f,color:#ffffff,stroke-width:2px;

    class A2,A3,D,I,L crimson;
    class A0,A1,A4,F,G,H forest;
    class E,J,K gold;
```

---

## 📸 End-to-End Chronological System Flow

### Step 1: Root Portal in Vault Standby & Registration Open (`GET /` Before Draw)

When a participant opens the root portal (`GET /`) before the organizer has initialized the draw in the active database (`PostgreSQL` or `MongoDB`), the portal renders in **Vault Standby** mode. Instead of a dead-end message, it displays a live `🟢 Registration Open • N Signed Up` badge and a prominent **📝 Register for Secret Santa Now →** call-to-action button that routes teammates directly to `/register`.

<div align="center">
  <img src="./Images/1.%20Vault%20Standby%20and%20Registration%20Open.png" alt="Vault Standby and Registration Open" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 1: Root portal (GET /) before the draw is initialized, showing the Vault Standby state, live signup badge, and one-click Registration CTA.</em></p>
</div>

---

### Step 2: Self-Service Participant Registration Form (`GET & POST /register`)

Clicking the registration CTA (or visiting `<PORTAL_BASE_URL>/register` directly) opens the self-service signup form. Each participant fills in their display name, email, delivery address, optional phone number, and optional gift hints (`Interests` and `Please Avoid`). Every submission is sanitized against formula injection, and contact fields are encrypted at rest using `AES-256-GCM` in focused rows inside the active database (`PostgreSQL` or `MongoDB`).

<div align="center">
  <img src="./Images/2.%20Participant%20Registration%20Form.png" alt="Self-Service Participant Registration Form" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 2: Self-Service Participant Registration Form (/register) with live REGISTRATION OPEN status badge and encrypted vault counter.</em></p>
</div>

---

### Step 3: Stealth Admin Portal Login (`GET <ADMIN_SECRET_PATH>`)

Once everyone on the team has registered (or when an `.xlsx` / `.csv` sheet is ready), the organizer logs into the stealth admin portal. Standard scanner paths (`/admin`, `/login`, `/superuser`, `/docs`) return a generic `404 Not Found`. Only navigating to the configured `ADMIN_SECRET_PATH` renders the dual-factor authentication screen.

<div align="center">
  <img src="./Images/3.%20Stealth%20Admin%20Login.png" alt="Stealth Admin Login" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 3: Stealth organizer authentication requiring both a constant-time Admin PIN and a 6-digit TOTP Authenticator code.</em></p>
</div>

#### Security Hardening:
- **Dual-Factor Verification**: Validates `ADMIN_PIN` (or `ADMIN_PIN_HASH`) in constant time plus a 6-digit `pyotp` TOTP code (`valid_window=1`).
- **TOTP Anti-Replay**: Tracks the last accepted 30-second TOTP time-step counter in memory so a captured 6-digit code cannot be replayed within the same window.
- **Boot-Bound Signed Sessions**: Issues an `itsdangerous.TimestampSigner` cookie (`HttpOnly`, `SameSite=Strict`, `Secure`) bound to the server boot nonce.

---

### Step 4: Dedicated Admin Participant Setup & Registration Lock (`GET <ADMIN_SECRET_PATH>/setup`)

On the dedicated **Participant Setup & Draw** page (`/setup`), the organizer has complete control over the onboarding lifecycle:
- **Close or Reopen Registration (`POST <ADMIN_SECRET_PATH>/toggle-registration`)**: Lock the `/register` form in one click once everyone has signed up, or reopen it if a late teammate needs to join.
- **Close Registration & Initialize Draw (`POST <ADMIN_SECRET_PATH>/init-draw-from-registrations`)**: Automatically locks `/register`, runs the single-cycle Hamiltonian matcher and 6-point Zero-Knowledge self-test over all registered signups, and persists the encrypted `DrawManifest`.
- **Spreadsheet Export or Upload**: Export collected signups as `.xlsx` or upload an external `.xlsx` / `.csv` workbook.

<div align="center">
  <img src="./Images/4.%20Admin%20Participant%20Setup%20and%20Lock.png" alt="Admin Participant Setup and Registration Lock" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 4: Dedicated Participant Setup & Draw page (/setup) with live registration status pill, Close Registration toggle, 1-click draw initialization, and roster preview table.</em></p>
</div>

---

### Step 5: Registration Closed & Roster Locked State (`GET /register`)

As soon as the organizer clicks **🔒 Close Registration** (or initializes the draw), `/register` transitions to a locked state (`🔒 REGISTRATION CLOSED`) and blocks any further `POST /register` submissions with `HTTP 403` while directing participants to the Match Unwrap Portal.

<div align="center">
  <img src="./Images/5.%20Registration%20Closed%20Locked%20State.png" alt="Registration Closed Locked State" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 5: Locked Registration page (/register) after the organizer closes signups to run the Secret Santa draw.</em></p>
</div>

---

### Step 6: Dedicated Email & Status Actions Page (`GET <ADMIN_SECRET_PATH>/actions`)

Once the draw is initialized, the organizer switches to the **Email & Status Actions** tab (`/actions`) to dispatch emails via the **Google Apps Script HTTPS Relay** (or download `.zip` `.eml` archives) and reset participant statuses when needed.

<div align="center">
  <img src="./Images/6.%20Admin%20Email%20and%20Status%20Actions.png" alt="Admin Email and Status Actions" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 6: Dedicated Email & Status Actions page (/actions) for dispatching Invite, Reminder, or Fallback emails and resetting participant statuses.</em></p>
</div>

---

### Step 7: Initial Invite Email with Private Base62 PIN

When the organizer runs **1. Initial Invite PIN Emails** from the Email & Status Actions page, each participant receives a personalized crimson-and-cream email containing their double-click-copyable **Private PIN** and the hosted portal link.

<div align="center">
  <img src="./Images/7.%20Invite%20PIN%20Email.png" alt="Initial Invite PIN Email" width="680" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 7: Initial invite email delivering the participant's double-click-copyable Private PIN and portal link.</em></p>
</div>

---

### Step 8: Active Participant Portal & Private PIN Entry (`GET /`)

Now that the `DrawManifest` is active in storage, visiting `GET /` renders the participant selector and Private PIN form instead of the Vault Standby screen.

<div align="center">
  <img src="./Images/8.%20Participant%20Portal.png" alt="Participant Portal" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 8: Active participant landing portal with dropdown selection, Base62 PIN input, and event timeline guidelines.</em></p>
</div>

#### Key Interface Elements:
- **Participant Selector**: Clean dropdown populated dynamically from the encrypted `DrawManifest` (`giver_id` and `giver_name` only—zero recipient spoilers in HTML source).
- **Private PIN Input**: Accepts the participant's 8-character high-entropy Base62 PIN (`62^8 = 218 trillion` combinations).
- **Event Guidelines & Timeline**: Displays the configured gift budget (`Rs 500/-`), dispatch deadline (`Dec 15th`), and celebration reveal date (`Dec 22nd`).

---

### Step 9: Interactive Gift-Box Unwrapping Stage (`POST /reveal`)

Upon submitting a valid PIN, the server derives the 256-bit key via `PBKDF2-HMAC-SHA256` (`210,000` iterations), authenticates the `AES-256-GCM` ciphertext bound to `draw_id:giver_id`, and verifies the SHA-256 `match_commitment_hash`. Before revealing the recipient's name, the participant is presented with an interactive gift box stage so nobody peeking over their shoulder accidentally sees the match.

<div align="center">
  <img src="./Images/9.%20Gift%20Box%20Unwrap%20Stage.png" alt="Gift Box Unwrap Stage" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 9: Centered crimson-and-gold gift box stage protecting the screen until the participant taps to unwrap.</em></p>
</div>

#### Under the Hood:
1. **Constant-Time Commitment Check**: `hmac.compare_digest` verifies `SHA256(draw_id + ":" + giver_id + ":" + canonical_recipient_json + ":" + salt)` to guarantee 100% immutable pairings across repeat visits.
2. **Direct Conditional Status Write**: The participant's status transitions to `REVEALED` through one focused, conditional update in the active database (`PostgreSQL` or `MongoDB`). A stale participant or draw state refuses the write instead of publishing an unsafe update.

---

### Step 10: Unwrapped Recipient Match & Delivery Card

Tapping **Pull Golden Ribbon** triggers a smooth CSS unwrapping animation and confetti burst, revealing the recipient's complete gifting profile and delivery details.

<div align="center">
  <img src="./Images/10.%20Revealed%20Match%20Card.png" alt="Revealed Match Card" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 10: Unwrapped recipient match card displaying John Doe's interests, dietary/allergy notes, address with one-click copy, and cryptographic verification badge.</em></p>
</div>

#### Card Breakdown:
- **Verified Match Banner**: Displays the recipient's name (**John Doe**) alongside the `Consistent Match Verified ✓` badge and truncated commitment hash.
- **✨ Interests (Helpful Hint)**: Friendly gifting inspiration (*"Mountain climbing, specialty coffee, mechanical keyboards"*).
- **🚫 Please Avoid (Optional Note)**: Important preferences or allergy warnings (*"Allergic to peanuts"*).
- **🏠 Delivery Address & 📞 Phone Number**: Formatted delivery address (*"Some amazing address that has a lovely house, Apt 4B"*) with a one-click **Copy Address** button and contact number.
- **📦 Gift Dispatch Yes / No Confirmation (`POST /dispatch-status`)**: Asks *"Have you dispatched your Secret Santa gift yet?"* with **✅ Yes, I've Dispatched It!** and **⏳ No, Not Yet** buttons protected by a server-signed `TimestampSigner` claim (`draw_id:giver_id`) so nobody can spoof another participant's answer.

---

### Step 11: Clean Admin Live Status Dashboard (`GET <ADMIN_SECRET_PATH>`)

As participants unwrap their matches and answer **Yes** or **No** on gift dispatch, the organizer monitors real-time progress on the uncluttered **Live Status Dashboard**—showing live counters (`Revealed`, `Pending`, `Dispatched (Yes)`, `Not Dispatched`), the **Zero-Knowledge Integrity Proof** card, each participant's reveal + dispatch badges (`YES ✓`, `NO`, `UNANSWERED`), and one-click `.xlsx` exports for both unrevealed and undispatched participants.

<div align="center">
  <img src="./Images/11.%20Admin%20Live%20Status%20Dashboard.png" alt="Admin Live Status Dashboard" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 11: Uncluttered Admin Live Status Dashboard displaying live reveal &amp; gift dispatch counters, the 6-point Zero-Knowledge Integrity Proof card, and participant status rows.</em></p>
</div>

---

### Step 12: Individualistic Unwrap & Urgent Gift Dispatch Reminder Emails

From the **Email & Status Actions** page (`/actions`), the organizer can run two targeted reminder campaigns without revealing any pairings:
1. **Individualistic Unwrap Reminders (`email_kind=reminders`)**: Nudges participants who still haven't unwrapped their match, re-including their Private PIN while keeping their status `PENDING`.
2. **Urgent Gift Dispatch Reminders (`email_kind=dispatch_reminders`)**: Automatically skips everyone who already clicked **✅ Yes, I've Dispatched It!** and sends an urgent "please ship as soon as possible" reminder **only** to participants who answered **No** (`dispatched=False`) or haven't confirmed dispatch yet (`dispatched=None`).

<div align="center">
  <img src="./Images/12.%20Individualistic%20Reminder%20Email.png" alt="Individualistic Reminder Email" width="680" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 12A: Personalized unwrap reminder email that re-includes the participant's Private PIN and ordering instructions while keeping their status PENDING.</em></p>
</div>

<div align="center">
  <img src="./Images/12b.%20Urgent%20Gift%20Dispatch%20Reminder%20Email.png" alt="Urgent Gift Dispatch Reminder Email" width="680" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 12B: Urgent gift dispatch reminder email sent only to participants who answered "No, Not Yet" (or haven't confirmed dispatch) asking them to ship ASAP and mark Yes on the portal.</em></p>
</div>

---

### Step 13: Direct Reveal Fallback Email (Deadline Safety Net)

If any participant still hasn't logged into the portal by the dispatch deadline, the organizer triggers **3. Direct Reveal Fallback (Pending)**. This unlocks only those remaining `PENDING` entries using `MASTER_ENCRYPTION_KEY`, emails them their recipient's delivery card directly, and marks their status `FALLBACK_SENT`.

<div align="center">
  <img src="./Images/13.%20Direct%20Reveal%20Fallback%20Email.png" alt="Direct Reveal Fallback Email" width="680" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 13: Targeted fallback email sent only to remaining unrevealed participants on the deadline day with their recipient's full delivery card.</em></p>
</div>

---

### Step 14: Interactive Reveal Day Pairings Board (`GET <ADMIN_SECRET_PATH>/pairings`)

Finally, on the celebration day (`REVEAL_DAY_PAIRINGS_ENABLED=true`), the organizer opens the dedicated **Reveal Day Pairings Board** during the live team call to uncover who gifted whom one-by-one (or all at once).

<div align="center">
  <img src="./Images/14.%20Interactive%20Reveal%20Day%20Board.png" alt="Interactive Reveal Day Board" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 14A: Fixed-layout Reveal Day board where the organizer clicks "Reveal" row-by-row during the live team event (or clicks "Reveal All").</em></p>
</div>

<div align="center">
  <img src="./Images/14b.%20Reveal%20Day%20Live%20Click%20Demo.gif" alt="Reveal Day Live Click Animation" width="850" style="border-radius: 8px; box-shadow: 0 4px 20px rgba(0,0,0,0.4);" />
  <p><em>Figure 14B: Live click-to-reveal animation showing rows uncovering recipients one-by-one and via "Reveal All" with zero table layout shift.</em></p>
</div>

#### Interactive Game Features:
- **Zero-Shift Fixed Table Layout**: Uses `table-layout: fixed` and locked button dimensions so clicking **Reveal** on any row uncovers `🎁 <Recipient Name>` smoothly without shifting column widths or row heights.
- **Row-by-Row or Reveal All**: Click any individual row to reveal/hide just that pair during the live call, or use **👁 Reveal All** and **⬇ Download Pairings (.xlsx)**.
- **Address & Phone Privacy**: Even on Reveal Day, private home addresses and phone numbers are never shown on the screen or in the pairings Excel export.

---

## 📋 Visual State Reference Table

| Step | Screen / Artifact | Route / Template | Primary Objective | Security & Backend Primitives |
|---|---|---|---|---|
| **1** | **Vault Standby & Registration CTA** | `GET /` (`index.html`, pre-draw) | Guide early visitors directly to `/register` | Checks `draw_ready` & `registration_open` state |
| **2** | **Participant Registration Form** | `GET & POST /register` (`register.html`) | Collect self-service team signups online | Formula sanitization and per-contact `AES-256-GCM` encryption in PostgreSQL or MongoDB |
| **3** | **Stealth Admin Login** | `GET <ADMIN_SECRET_PATH>` (`admin_login.html`) | Authenticate organizer at hidden route | Constant-time PIN hash + `pyotp` TOTP with anti-replay |
| **4** | **Participant Setup & Lock** | `GET <ADMIN_SECRET_PATH>/setup` (`admin_setup.html`) | Close/reopen registration & initialize draw | Single-cycle Hamiltonian matcher + 6-point pre-flight ZK self-test |
| **5** | **Registration Closed State** | `GET /register` (`register.html`, locked) | Block late signups (`HTTP 403`) once roster is locked | `registration_open=False` persisted directly in the selected database |
| **6** | **Email & Status Actions** | `GET <ADMIN_SECRET_PATH>/actions` (`admin_actions.html`) | Dispatch emails via Google Apps Script / `.zip` & reset status | Encrypted PIN vault decryption, immutable status transitions |
| **7** | **Invite PIN Email** | `emails/invite_pin.html` | Deliver Base62 PIN & portal URL to team | Google Apps Script HTTPS relay / `.zip` `.eml` bundler |
| **8** | **Active Participant Portal** | `GET /` (`index.html`, post-draw) | Select participant name & enter Base62 PIN | Jinja2 SSR, strict CSP headers, zero recipient leakage |
| **9** | **Gift Box Unwrap Stage** | `POST /reveal` (`reveal.html`) | Over-the-shoulder privacy before showing match | `PBKDF2-HMAC-SHA256` (210k), `AES-256-GCM`, AAD check |
| **10** | **Revealed Match Card** | `POST /reveal` (`reveal.html`) | View recipient details, hints & copy address | `hmac.compare_digest` commitment verification and focused status write |
| **11** | **Live Status Dashboard** | `GET <ADMIN_SECRET_PATH>` (`admin_dashboard.html`) | Monitor live reveal counts & ZK proof without spoilers | Direct relational reads with zero recipient leakage |
| **12** | **Reminder Email** | `emails/reminder.html` | Mid-week individualistic nudge with PIN re-attached | Targets `PENDING` users without mutating reveal status |
| **13** | **Direct Reveal Email** | `emails/direct_reveal.html` | Deadline fallback with full recipient card | Unlocks `fallback_encrypted_blob` & marks `FALLBACK_SENT` |
| **14** | **Reveal Day Board** | `GET <ADMIN_SECRET_PATH>/pairings` (`admin_pairings.html`) | Click-to-reveal pairings live during team event | Feature-flag gated (`REVEAL_DAY_PAIRINGS_ENABLED`), fixed layout |

---

*Return to [README.md](README.md) for system architecture, database plugin configuration (`PostgreSQL` or `MongoDB`), and deployment instructions.*
