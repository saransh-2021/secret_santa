# Browser contract

Same origin only. Public operations prepend `/api` to the existing path. Private operations insert `/api` **after** the configured organizer root, before its suffix. There is no public organizer alias. The organizer API is mounted only under the configured `ADMIN_SECRET_PATH` (a built-in default applies when unset), and pairing tools are available to authenticated organizers. Health, ping and authenticated XLSX downloads keep their original URLs and methods; unknown routes return 404. Never switch transports to retry an operation.

Use URL-encoded form fields (strings unless noted), or multipart when submitting thank-you photos. Send `X-Requested-With: XMLHttpRequest` and a matching browser Origin on every API POST. No cross-origin grants. Trust forwarding only from a configured, sanitizing proxy. The unified check-in route rejects total request bodies above 24 MiB before multipart parsing. A receipt submission accepts at most two static JPEG/JPG, PNG, WebP, HEIC, HEIF or AVIF files; the server checks decoded format, frame count, dimensions and pixels rather than filenames or browser MIME types. The normalized JPEG files must total no more than 10 MiB. Use the signed HttpOnly, SameSite=Strict cookie scoped to the organizer root, Secure in live mode. No public request or polling extends it. Idle expiry defaults to 15 minutes, absolute expiry is one hour. Logout revokes the session. Enforce constant-time PIN/TOTP, replay, IP and cooldown checks on the server.

Responses are no-store JSON except binary downloads. A failure has `detail: string`; validation 400/422, unauthorized 401, forbidden or expired link 403, absent/disabled 404, stale/duplicate 409, too large 413 or form validation 400, throttled 429, delivery failure 502, unavailable 503. Expired dispatch, receipt or combined check-in links may return `renewable: true`. A missing response or failed persistence after a send means outcome unknown: reconcile before submitting again. No automatic write retries. Successful organizer writes return a destination for a fresh GET, not a repeatable mutation. On 401 clear private state and return to login without resuming the action. Use a fresh GET after errors for new action IDs, keeping the error on its source screen. `X-Session-Seconds` reports the earlier of idle and absolute expiry.

## Public

Page data includes `event` with saved title, budget, `dispatch_date_label`, `arrival_date_label` and `reveal_date_label`. Portal and registration responses also include `event_timezone`, `registration_closes_at_utc`, `registration_closes_label`, and a typed `timeline` of configured milestones with `milestone`, `label`, `scheduled_at_utc` and `state`. Roster lists are a single bounded page (up to 500, no cursors). Public routes never serialize a manifest, runtime settings, claims or participant contact lists.

| Path | Input | Result |
| --- | --- | --- |
| `/` | GET | registration and draw state; participants: list of giver_id and name |
| `/register` | GET or POST name, email, address, phone, interests, please_avoid | availability and confirmation; preview is GET only |
| `/reveal` | POST giver_id, pin | authorized recipient, repeat state, independent dispatch and receipt visibility/answers from recorded requests; no drafts |
| `/guess-game/join` | POST giver_id, pin | `{token, game}` for a draw-bound, commitment-checked 12-hour participant session; works while closed and never records a reveal |
| `/guess-game/state` | POST token | the exact privacy-filtered participant `game` view |
| `/guess-game/guess` | POST token, guessed_giver_id | save one valid guess and return the committed participant `game` view |
| `/guess-game/hint` | POST token, text | save one normalized 1-200 character hint and return the committed participant `game` view |
| `/dispatch-status` | POST giver_id, pin, dispatched=yes/no | saved answer; changing Yes to No requires PIN |
| `/dispatch-confirm` | GET or POST dispatch_token; optional confirm=1 or resend=1 | preview, explicit dispatch choice or renewal; never answer on renewal |
| `/receipt-confirm` | GET or POST receipt_token; optional confirm=1 or resend=1 | preview, explicit receipt choice or renewal; never answer on renewal |
| `/receipt-status` | POST giver_id, pin or receipt_token, received=yes/no | legacy status-only compatibility; use `/check-in-confirm` for new positive receipt submissions so a durable thank-you intent is created |
| `/check-in-confirm` | GET; or POST `check_in_token` or `giver_id` + `pin`, `check_in_purpose`, `answer`, `confirm=1`, optional `thank_you_message`, repeated `thank_you_images`; expired token may POST `resend=1` | render current open purposes without changing state; `confirm=1` saves one explicit stage. Positive receipt atomically commits `received=true`, one immutable encrypted record and one unique `THANK_YOU` intent. `Not yet` only saves `received=false`. `resend=1` is token-only and preserves the token's original purpose set |
| `/thank-you-view` | POST giver_id, pin | PIN-authenticated Santa-only access to their authorized recipient's note and opaque image IDs; no image bytes or reverse Santa mapping |
| `/thank-you-image/{image_id}` | POST giver_id, pin | re-check the requesting Santa's current forward pairing and return one authorized JPEG; another participant receives 404 |
| `/forgot-pin`, `/resend-dispatch`, `/resend-receipt` | GET or POST email | neutral durable queue acceptance, even when every consumer is offline; legacy purpose-specific paths remain compatible |
| `/resend-check-in` | GET or POST email | server creates one `/check-in-confirm#...` link for the current unresolved stage set and no mail when all applicable stages are complete |
| `/recover-pin` | GET or POST token | explicitly redeem once from persistent queue state |

Guessing-game tokens are signed separately from check-in links and are invalid after 12 hours, a draw change, or a viewer commitment change. `join` returns `game` with exact keys `is_open`, `shown_santa`, `player`, `santa`, and `board`. Closed games keep only `shown_santa`; player, Santa and board details stay private. A bad or expired token returns 401, a rule conflict returns 409, invalid hint input returns 422, and unavailable game storage returns 503 without internal details.

New check-in email URLs contain a token in the URL fragment but no Yes/No value, purpose, Santa mapping, note or image. Capture and remove the fragment before rendering and send it only in the POST body. Opening a link is side-effect free. The backend reads current persisted state and decides which stages are open. Receipt renders before dispatch, and either, both or neither stage may be actionable independently.

A positive receipt is first-write-wins. A later positive submission cannot replace the note, images or first receipt timestamp and cannot create a second queue intent. The participant sees only completion after submission and cannot retrieve, edit, download or resend submitted content. A Santa may retrieve that content only after PIN authentication and a fresh commitment check of the forward pairing. A recipient never receives a reverse mapping identifying their own Santa. Do not persist tokens, PINs, note text, image bytes, mailbox addresses or Santa identities in the email queue.

## Organizer

| Suffix | Input | Result |
| --- | --- | --- |
| empty | POST admin_pin, totp_code; GET | login or authenticated event, roster progress, integrity and queue summary by kind/state, oldest age and worker heartbeat (unavailable is not zero) |
| `/events` | GET `text/event-stream` | authenticated, zero-polling tab revision snapshots and updates plus 25-second `heartbeat`, `unavailable`, and `session-expired` frames; no participant data |
| `/logout` | POST | clear cookie and private state |
| `/activity` | GET | participant status plus draw and verification state |
| `/setup` | GET | registration and draw setup state |
| `/email` | GET | campaign delivery history, `email_provider`, `delivery_mode`, `provider_label`, `provider_ready`, `provider_note`, queue counts, worker heartbeat/stale state, review jobs and `submissions: Record<suffix,string>` |
| `/actions` | GET | manual direct reveal and reveal-status reset state under **Reveal tools** plus scoped submission IDs |
| `/toggle-registration` | POST action=open/close | refreshed setup |
| `/init-draw-from-registrations`, `/init-draw` | POST optional force_reinitialize; latter requires excel_file and optional sheet_name | verified draw; CSV/XLSX at most 5 MiB, 500 participants, XLSX 128 entries and 25 MiB expanded |
| `/email-action` | POST email_kind, delivery_mode=zip/queue, optional arrival_date, include_revealed, force_early, draw_id, retry_at | ZIP of drafts or zero-decryption intent enqueue. Supported campaigns are invites, reminders, direct fallback, dispatch/receipt request and reminders, `reveal_day`, and grouped `event_thank_you`. Receipt requests/reminders are gated by confirmed dispatch percentage until the first delivered receipt campaign; `force_early` bypasses the gate. Queue retries require the latest campaign retry token. |
| `/email-review` | POST giver_id, email_kind, draw_id, review_action=mark_sent/retry | atomically resolve an uncertain claim. Mark sent applies post-send side effects; retry returns it to pending. |
| `/confirm-fallback` | POST draw_id, giver_id, confirmed | record external delivery without sending |
| `/check-in-status` | POST draw_id, giver_id, purpose=dispatch/receipt, status_value=yes/no/unanswered, return_to=activity/actions | authenticated one-time organizer update; `None` clears the selected status timestamp. A submitted thank-you blocks receipt `no` or `unanswered` with `409` |
| `/reset-status` | POST reset_scope=single/all/fallback_only; giver_id only for single | refreshed Reveal tools page |
| `/settings` | GET or POST supported runtime fields, `expected_updated_at`, repeated optional `reset_name`, and `confirmed_environment=live` for LIVE | safe settings projection with current/default state and a fresh submission ID; POST conditionally saves selected values or restores named defaults |
| `/pairings` | GET | independently gated, read-only verified giver/recipient names; before local `reveal_date` midnight returns `locked=true`, empty `pairs`, server time, and UTC/label countdown metadata without decrypting pairings |
| `/pairing-editor` | GET or POST giver_id, preference=any/shortlist, repeated recipients, optional previous or confirmation | eligible options, exact three-row preview and opaque confirmation; cancel locally, stale requires new preview |
| `/guess-game` | GET | privacy-safe organizer game view plus one fresh scoped action ID |
| `/guess-game-action` | POST `submission_id`, `action`, optional `player_giver_id`, `group_size`, `chances` | consume the one-time ID and return the organizer page destination; supported actions are `start`, `settings`, `pick_next`, `add_chance`, `skip`, `show_santa`, `show_all_santas`, and `end` |

A successful Guess game page GET returns:

```json
{
  "event": {
    "event_title": "string",
    "budget_label": "string",
    "dispatch_date_label": "string",
    "arrival_date_label": "string",
    "reveal_date_label": "string"
  },
  "message": null,
  "draw_id": "string or null",
  "draw_ready": true,
  "is_open": false,
  "group_size": 1,
  "chances": 3,
  "group": 0,
  "max_group": 1,
  "turns": [
    {
      "player_giver_id": "string",
      "name": "string",
      "group": 1,
      "status": "active",
      "chances_left": 3,
      "marks": [true],
      "hint_count": 1,
      "hints_left": 2,
      "shown_santa_giver_id": null,
      "shown_santa_name": null
    }
  ],
  "submissions": {
    "/guess-game-action": "one-time-string"
  }
}
```

With no active draw, the same GET returns `draw_ready: false`, `draw_id: null`, `message: "No active draw yet."`, closed/default state, and an empty `turns` list. A successful Guess game action returns only `{"destination":"<ADMIN_SECRET_PATH>/guess-game"}`. The frontend follows that destination and uses the new `submissions["/guess-game-action"]` value from the GET for the next action. `show_all_santas` reveals only missed turns from earlier groups, not an active current group. Hint text, guessed participant names, and unrevealed pairing names never appear in the organizer response. A replayed or expired submission is `409`; an unknown action, missing required target, or out-of-range/malformed setting is `422`; a rule conflict is `409`; and storage or state decryption failure is `503`.

Send `submission_id` for setup, settings and action mutations, including manual check-ins and sends, separately from origin protection. IDs are session-bound, consumed once for the exact action. ZIP and XLSX responses preserve attachment name and type. The private editor uses its own bound, single-use confirmation. Assignment rules, shortlist selection and proof verification stay server-side.

The Settings endpoint accepts only the fixed `EnvironmentSettingName` values: worker polling, event name/budget/currency, `dispatch_date`, `arrival_date`, `reveal_date`, `automation_enabled`, `event_timezone`, the nine `*_at` schedule fields, email/recovery limits, and PIN recovery settings. A GET returns the exact `expected_updated_at`, current/default values, and authoritative automation milestone labels. It never returns or writes database URLs, credentials, organizer secrets, hidden paths or provider secrets. A stale or replayed POST returns `409`. Storage failures return `503`, and invalid, ambiguous/DST-gap, or out-of-order schedule values return `400`. LIVE writes require the separate `confirmed_environment=live` field. A successful save preserves unrelated registration, draw, worker, and automation ledger state and refreshes the running process without a restart.

The `/events` stream and silent reads carrying `X-Organizer-Sync: background` validate the organizer cookie without extending idle expiry, consuming notices, or issuing form IDs. Browser keepalives perform no database queries. A foreground tab switch or toolbar Refresh sends a normal GET. Inactive changed tabs display an update dot; the active tab reconciles only changed rows, except an open Pairing Editor, Settings, or Guess game draft, which waits for explicit Refresh.

Organizer responses preserve stable `registration_ids` alongside display-name `registrations` so refreshed Setup rows keep identity. Overview and Actions responses include `automation_enabled`, `event_timezone`, `automation_timeline`, and authoritative `campaign_labels`. Delivery records include `queued_count`, `sending_count`, `sent`, `failed`, `needs_review`, `skipped_count`, `recorded_at`, `arrival_date_label` and `include_revealed`. Queue payloads also include `reviews` with server-authoritative giver, kind and draw identifiers. Grouped `event_thank_you` is one durable queue message per participant chunk (50 recipients maximum), anchored on an existing participant ID for database foreign-key integrity. `needs_review` means the five-minute claim expired or settlement could not be confirmed. The organizer must inspect provider evidence and choose mark sent or retry; the worker never silently reclaims it. `worker_stale=true` means email work is pending or sending while no fresh queue-consumer heartbeat is active. Apps Script, SMTP and Outlook consumers claim and settle the same durable queue. The legacy `relay` field is retained for injected transports.

## Email Consumer

These endpoints are server-to-server and do not use browser Origin or `X-Requested-With` checks. Authenticate both with `X-Email-Consumer-Secret: GOOGLE_SCRIPT_SECRET` using the configured shared secret.

| Path | Input | Result |
| --- | --- | --- |
| `/email-consumer/claim` | POST `{}` | atomically lease and freshly render a bounded batch; each row includes `claim`, `message`, a signed `settlement_receipt`, and optional `attachments` as `{filename, content_type, data_base64}`. Base64 is transport-only; ciphertext is persisted in the thank-you table/collection, never in the queue |
| `/email-consumer/finish` | POST `settlement_receipt`, `sent` | verify the signed receipt, apply post-send participant changes and settle the claim as `sent` or `failed` |

Never expose claim messages or receipts in browser responses or logs. A finish request with an expired or lost claim returns a conflict. A lost acknowledgement remains an uncertain send and must be reconciled before retrying.

## Integration

The React frontend uses JavaScript, JSX and Tailwind CSS. Inject the same-origin client at startup. Screens take page data and navigation callbacks. The client provides reads, form submissions and binary downloads with timeouts. FastAPI owns the typed response models. Keep hidden routing runtime-only. The application factory supplies shared repositories, session, rate limit, campaign and recovery services. Activity's split export control derives its primary action and newest-first menu from confirmed deliveries: Unrevealed, then Undispatched, then Unreceived. Draft downloads do not advance the phase.

From `frontend/`, use `npm ci`, `npm run format:check`, `npm run lint`, `npm test`, `npm run e2e` and `npm run build`. Install Chromium once with `npx playwright install chromium --only-shell`. For development, run `npm run dev` with `BACKEND_URL` pointing to the local Uvicorn process (default `http://127.0.0.1:8000`) and the same server-side `ADMIN_SECRET_PATH` as the backend, set in the shell environment. Do not use a `VITE_` prefix for these settings. The dev server supplies the organizer root only on matching private pages. Public pages and the production bundle contain no configured organizer path.

Writes go directly to the selected database through focused row or document operations. Registration replacement plus `registration_open`, multi-recipient campaign outcomes plus participant state, pairing rotations plus the draw seal, and positive receipt plus thank-you content and queue intent each use one provider transaction where multiple rows or documents participate. Revision-guarded settings and single-participant reveal, dispatch and receipt writes use bounded conditional operations. PostgreSQL uses short transactions; production MongoDB must provide replica-set or mongos multi-document transaction support and fails closed on a standalone server. Pairing and private contact fields are encrypted, while directly read status, metadata, proof and settings fields are not.

A successful API response means all required storage writes completed. Delivery uncertainty is separate: a provider acceptance can precede a settlement failure or storage conflict. Inspect provider or Sent Items evidence before retrying an uncertain send. A stale pairing or settings request is a conflict and must use a fresh read; never resend mail merely to force a post-delivery storage write. The dedicated `participant_thank_you_records` storage keeps encrypted note and image ciphertext separate from ordinary participant reads and queue rows. Exercise rollback, duplicate, provider-evidence and CAS-conflict paths in tests.