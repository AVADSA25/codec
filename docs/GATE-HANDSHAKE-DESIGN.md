# Outside approvals and handoffs in CODEC (the browser lane's handshake)

Owner decision, 20 Dec 2026: "go, move the approval key to CODEC, test on pisos, proceed with all u propose, do the
optional thing as well". Status: design, waiting for the owner's OK before any code (CLAUDE.md section 11).

## Why

The owner's browser lane (a separate local program in a private repo, called Gate below) lets agents use a website
through fixed adapters. Two moments need the owner:

- **A write** (post, comment, send) waits for his approval.
- **A handoff**: a login, 2FA, captcha or bot check pauses the run until he clears it.

Today both go through a separate broker that runs as its own macOS user and holds the approval key. The broker asks
a web page, a Telegram bot sends him a link, he taps Approve on that page, and the broker lets the write run once.
Handoff notices take the same road, with a live-view link to the Mac's private network address.

He wants one place for everything he approves: CODEC's Inbox and phone notifications, no Telegram, no outside page.
This design makes CODEC answer Gate exactly as the broker does, so Gate changes one setting, and keeps the broker as
the way back. It adds the two extras he asked for: the live view opens inside CODEC's page, and CODEC itself can use
the browser lane.

```
before:  agent -> Gate -> broker (other macOS user) -> web page -> Telegram link -> tap on the web page
after:   agent -> Gate -> CODEC (loopback, caller key) -> Inbox card + phone push -> passkey tap in CODEC
```

## 1. Outside callers

A local program that may ask the owner something is an **outside caller**, with a name (`gate`) and its own key.

- The owner adds a caller in Settings > Connectors > Outside callers (signed-in session). CODEC writes the key once
  to the path the caller reads (for Gate: `~/.gate/codec-caller.key`, 0600) and keeps only its SHA-256 in
  `~/.codec/outside_callers.json` (0600, atomic). Remove deletes the hash.
- A caller sends the key in `x-gate-key` (the header Gate already sends; `x-caller-key` is accepted too), from
  loopback only, and reaches only the `/api/outside/v1/...` routes. A request carrying an `Origin` header is refused
  (no web page can call them). The key opens nothing else; a caller never gets the internal token.
- The approval belongs to the caller of the key. The `principal` field Gate sends (`mcp`, `agent`, `--as` name) is
  kept as "asked by", shown as self-declared, and never used to decide anything (fixes review item 25).
- A caller key is attribution and least privilege, not a security boundary: any program running as the owner can
  read it. The boundary is the owner's tap (section 3).

## 2. The broker's contract, served by CODEC

Gate talks to one base URL. Pointing it at `http://127.0.0.1:8090/api/outside` makes CODEC the broker. Same
paths, bodies and error codes, because Gate's runner depends on them:

| Route | Request | Answer |
|---|---|---|
| `GET /v1/health` | | `{ok: true, sealed: false}`, or 503 while `OUTSIDE_APPROVALS_ENABLED=false` |
| `POST /v1/approvals` | `{principal, site, action, params, summary}` | `{id, expires, check}`: id 32 hex, `expires` ISO time, `check` 8 hex |
| `GET /v1/approvals/{id}` | | `{status, used}`: `pending`, `approved`, `denied`, `expired` |
| `POST /v1/approvals/{id}/use` | `{site, action, params, summary}` | `{ok: true}` once; else 403 `{error, code}` |
| `POST /v1/approvals/{id}/burn` | `{}` | `{burned: true}` |
| `POST /v1/notify` | `{kind: "handoff", site, wall, host, links: {phone, mac}, expires_in_s}` | `{ok: true, telegram: true}` (the field name is kept for Gate; it means "delivered") |

Rules copied from the broker:

- **Binding.** The digest is `sha256(json.dumps([site, action, params, summary], sort_keys=True,
  separators=(",", ":"), ensure_ascii=False))`, byte for byte, and `check` is its first 8 hex characters. CODEC keeps
  the digest, never the params.
- **Single use.** A `use` with a different digest answers code `mismatch` and burns the approval. A second use
  answers `used`. Before the tap, `use` answers the state as its code (`pending`, `denied`, `expired`). An id of
  another caller answers `unknown`.
- **Limits.** Params at most 4,000 characters; the sentence one line, 1 to 300 characters, with no links or domain
  names; 10 requests an hour per caller and 20 overall (`rate`); approvals expire after 10 minutes (the record stays
  60 s more to answer `expired`). Notices: kind `handoff` only, walls `captcha`, `challenge`, `login`; 60 to 900 s;
  6 an hour and 20 a day; both links must start with the live-view origin set for that caller and carry the same id.
- **Errors.** 403 `{error, code}` with codes `pending`, `denied`, `expired`, `used`, `mismatch`, `unknown`, `rate`,
  `refused`, `invalid`; 503 `unavailable` while switched off.

Store: `~/.codec/outside_approvals.json` and `~/.codec/outside_handoffs.json` (0600, atomic, under
`codec_jsonstore.file_lock`), newest 200 kept, expired entries swept on read.

**Inbox.** Two new item kinds in "Needs you":

- `outside_approval`: "gate wants to: <the sentence>", site, action, asked by (self-declared), time left,
  buttons **Approve** and **Decline**.
- `outside_handoff`: "<site> needs you: <wall>", time left, buttons **On my phone** and **At the Mac**.

**Phone push.** Two new fixed kinds, no site or sentence in the push:
`outside_approval` ("A website action needs your approval" / "Tap to see it.", switch approvals) and
`outside_handoff` ("A website needs you" / "Tap to clear it.", switch approvals). The owner has no device subscribed
today: he turns notifications on once in Settings on his phone.

## 3. The owner's tap: session + passkey, every time

Owner routes: `POST /api/outside/approvals/{id}/approve` and `/decline`.

- Both check the HttpOnly session cookie themselves (`_session_token_valid`). A request that passed the middleware on
  the internal token or the dashboard Bearer token is refused (403): those are what local programs hold. No skill,
  agent, MCP tool or bridge reaches these routes.
- **Approve also needs a passkey assertion** (WebAuthn, user verification required): the phone's fingerprint, or
  Touch ID in Chrome at the Mac. The challenge is `sha256(id, digest, expires, a random nonce)`, single use,
  2 minutes. Decline needs the session only.

Why the passkey: CODEC keeps sign-in sessions in `~/.codec/.auth_sessions.json`. A program running as the owner can
read that file and act as him with a cookie alone. A passkey's private key stays in the phone's or the Mac's secure
hardware, so the normal road to an approval needs his finger.

Passkeys:

- Settings > Security > Passkeys: Add (signed-in session plus the PIN typed again), list, remove. Public keys in
  `~/.codec/passkeys.json` (0600): credential id, SPKI public key from the browser's `getPublicKey()`, name, origin,
  sign count, added at. No CBOR, no attestation, no new dependency: ES256 and RS256 signatures are checked with
  `cryptography` (already required).
- Every add or remove pushes a fixed kind `passkey_changed` to all his devices and writes an audit line.
- Each origin has its own passkeys (the tunnel host on the phone, `localhost` at the Mac).
- No passkey yet: Approve answers "Add a passkey in Settings first" and nothing is approved (fail closed).

Residual risk, said plainly: code that already runs as the owner can edit `passkeys.json` and add its own key
without the API (no push then). The broker's separate macOS user stopped that; CODEC runs as the owner and cannot.
The owner accepted this on 20 Dec. Every approval's audit line names the credential that signed, and Settings lists
every stored passkey with its date.

## 4. Handoffs

On a notice CODEC opens the `outside_handoff` card and keeps the two links server-side, never in the page.

- **At the Mac**: CODEC calls the `mac` link itself (a GET on the caller's live view). Gate opens its visible window
  as it does today.
- **On my phone**: opens CODEC's own live view (section 5).
- Using one link ends both (Gate's rule). The card leaves the Inbox when the notice expires or the live view answers
  410.

## 5. The live view inside CODEC (extra 1)

Today the phone opens a one-time link to the Mac's private network address, port 8788. In CODEC:

- `/outside/live/{handoff id}`: a CODEC page (normal sign-in, CODEC's CSP) with its own small viewer
  (`static/outside-live.js`): the picture, tap, type, Enter/Backspace/Tab/Escape, scroll, **Done**, **Give up**.
- The dashboard proxies only to the live-view origin set for that caller (`config.json:outside.callers.gate.live_origin`;
  no other host), only while the handoff is open. It trades the phone token for the live view's cookie server-side and
  keeps that cookie in memory: the phone never sees a Gate token.
- Proxied: `GET frames` (server-sent JPEG frames, streamed through, never stored, logged or audited) and `POST tap`,
  `type` (500 characters), `key`, `scroll`, `done`, `abandon`, with the headers the live view demands (`x-gate-live`,
  its own Host and Origin).
- Once this works, Gate's live view can listen on 127.0.0.1 only, and the private-network link goes away.

## 6. CODEC uses the browser lane (extra 2)

A built-in skill `web_sites` (chat, voice, Auto; not MCP, since Claude already has Gate's own tools; not the bridges):

- "what sites can you use" -> Gate's site list (actions, read or write, runs left today).
- "check new rentals on pisos" -> runs that site's read action and summarises the JSON.
- A write -> Gate answers pending approval, the Inbox card appears, and after the passkey tap CODEC runs the same
  write again with the approval id. CODEC never approves its own write.
- Gate's command line with `--as codec`, a fixed argv (no shell), a time limit in `SLOW_SKILL_TIMEOUTS`. In Auto
  mode it is an acting skill: the Run card first.

## Gate side (private repo, own PR)

- One setting: `~/.gate/config.json` `{"broker_url": "http://127.0.0.1:8090/api/outside", "key_file":
  "~/.gate/codec-caller.key"}`, read when `GATE_BROKER_URL` / `GATE_KEY_FILE` are not set. Removing it goes back to
  the broker. `doctor` names which one is in use.
- Review fixes, the four medium ones and one cheap low one:
  - 8: `gate_connect` leaves MCP, and the command line opens a signed-in window only after an approval tap
    ("Open a signed-in <site> window for N minutes").
  - 15: adapters list their writes in code; the runner takes the stricter of code and policy, and reads
    `needsApproval`.
  - 20: recordings hide every typed value unless the field is on an allow-list; `--trace` is refused.
  - 21: job mail goes through CODEC with a fixed recipient list (the owner's own address only) and a daily cap, not
    straight through the Gmail token.
  - 23: human-click ignores clicks with `isTrusted` false.
- The live view may bind 127.0.0.1 once section 5 is live.

## Live test (the owner chose pisos)

pisos has only read actions and handoff is off for it, so:

1. pisos read through CODEC: "check new rentals on pisos" in CODEC chat (`web_sites`).
2. Handoff, the whole road on his phone: a run on Gate's own test site that always shows a captcha, through the real
   live view and CODEC's card, push and viewer. A real wall on pisos cannot be ordered.
3. Approval, the whole road: one harmless real write, a comment on an issue in his own private Gate repository
   (`github.comment`, already approved there), with the passkey tap on his phone. pisos has no write to test.

## Audit (metadata only: never the sentence, params, links or frames)

`outside_caller_added`, `outside_caller_removed`, `outside_approval_requested`, `outside_approval_approved`
(credential id), `outside_approval_declined`, `outside_approval_used`, `outside_approval_refused` (code),
`outside_handoff_opened`, `outside_handoff_closed` (how), `outside_live_opened`, `passkey_added`, `passkey_removed`.
Fields in docs/codec-architecture.md.

## Kill switches and rollback

- `OUTSIDE_APPROVALS_ENABLED=false`: every caller route answers 503 `unavailable` and every owner route 404; Gate refuses writes
  (as with the broker down) until its setting points back at the broker.
- Gate back to the broker: delete `broker_url` in `~/.gate/config.json`. The broker is not touched by this work.
- Code: revert the PR, fast-forward, restart codec-dashboard (the owner's action).

## Tests

- Contract: Gate's own test broker (`test/fixtures/broker.ts`) cases replayed against CODEC; the digest matches the
  broker's for unicode, nested and empty params.
- Approvals: request, status, use once, mismatch burns, expiry, burn, other caller's id, rate limits, Origin refused,
  non-loopback refused, wrong key refused, a caller key opens no other route, stores 0600 and bounded.
- Owner routes: refused with the internal token, the Bearer token or no session; approve refused without a passkey;
  a valid assertion approves once; a replayed assertion, a wrong challenge, origin or rpId, a missing UV flag or a
  lower sign count are refused. Software keys in tests, never a device.
- Inbox items and pushes: the push carries no site or sentence.
- Live view proxy: only the set origin, only an open handoff, closes with it, frames never written.
- `web_sites`: fixed argv, `--as codec`, unknown sites refused, time limit.

## Appendix: interfaces for the build (20 Dec 2026)

Fixed so the server, the pages and Gate can be built at the same time. Paths are on the dashboard (127.0.0.1:8090).

**Modules (server).** `codec_outside.py` (callers, approvals, handoffs, digest, limits, stores, mail),
`codec_passkeys.py` (challenges, register, verify), `codec_outside_live.py` (live-view proxy client),
`routes/outside.py` (every route below), `skills/web_sites.py`. Inbox items in `routes/inbox.py`, push kinds in
`codec_push.KINDS`. `/api/outside/v1/` is a public prefix in the auth middleware; each of its routes checks loopback,
no `Origin`, and the caller key itself.

**Caller routes** (section 2) plus `POST /api/outside/v1/mail` `{subject, text}` -> `{ok: true}`: plain text only,
subject 200 and text 20,000 characters, sent through the existing Gmail skill helpers to the one address in
`config.json:outside.callers.<name>.mail_to` (none set: 403 `refused`), 5 a day per caller.

**Inbox items** (`GET /api/inbox`, group `needs_you`):

```
{id: "outside_approval_<id>", kind: "outside_approval", approval_id, caller, site, action, asked_by,
 title, body (the sentence), created, at, expires_in}
{id: "outside_handoff_<id>", kind: "outside_handoff", handoff_id, caller, site, wall, title, created, at,
 expires_in, live: true|false}
```

**Owner routes** (session cookie checked in the route; internal token and Bearer refused with 403):

| Route | Body | Answer |
|---|---|---|
| `POST /api/outside/approvals/{id}/challenge` | `{}` | `{challenge, rp_id, allow_credentials: [{id, type: "public-key"}], timeout_ms, user_verification: "required"}` (base64url) |
| `POST /api/outside/approvals/{id}/approve` | `{credential_id, client_data_json, authenticator_data, signature}` (base64url) | `{status: "approved"}`; 400/403 `{error, code}` |
| `POST /api/outside/approvals/{id}/decline` | `{}` | `{status: "declined"}` |
| `POST /api/outside/handoffs/{id}/mac` | `{}` | `{ok: true}` |
| `GET /outside/live/{id}` | | the viewer page (`static/outside-live.html` + `static/outside-live.js`) |
| `GET /api/outside/live/{id}/frames` | | `text/event-stream`, the live view's frames passed through |
| `POST /api/outside/live/{id}/{tap,type,key,scroll,done,abandon}` | the live view's own bodies | the live view's answer |
| `GET /api/passkeys` | | `{passkeys: [{id, name, origin, added_at, last_used}], rp_id}` |
| `POST /api/passkeys/register/begin` | `{name, pin}` | `{challenge, rp: {id, name}, user: {id, name, displayName}, pub_key_cred_params: [{type, alg: -7}, {type, alg: -257}], exclude_credentials, timeout_ms}` |
| `POST /api/passkeys/register/finish` | `{credential_id, client_data_json, authenticator_data, public_key (SPKI), public_key_algorithm}` | `{ok: true, id}` |
| `DELETE /api/passkeys/{id}` | | `{ok: true}` |
| `GET /api/outside/callers` | | `{callers: [{name, added_at, key_file}], known: ["gate"]}` |
| `POST /api/outside/callers` | `{name}` | `{ok: true, key_file}` (known names only; writes the key file 0600, keeps the hash) |
| `DELETE /api/outside/callers/{name}` | | `{ok: true}` |

The rp id is the request's host name (`localhost` at the Mac; an IP address cannot hold a passkey, so the page at
127.0.0.1 says to open it at localhost). Registration needs a PIN set: with none, it is refused with code `no_pin` ("Set a PIN in Settings > Security first"). Sign counts: a stored count above 0 must grow; two zeros are accepted (synced passkeys report 0).

**Pages.** The shell's Inbox draws the two new cards. Approve asks `/challenge`, calls
`navigator.credentials.get({publicKey})`, posts `/approve`. On my phone opens `/outside/live/{id}`; At the Mac posts
`/mac`. Settings: Security > Passkeys (add, list, remove) and Connectors > Outside callers (add gate, list, remove).
Text goes in with `textContent`. No emoji. Tested with Node like the other shell scripts.

**Build notes (20 Dec 2026).** `/use` answers `{ok, site, action}` as the broker does. `/v1/mail` answers 400
`invalid` for a bad body (as Gate's test broker) and sends through the Gmail skill's service only while that skill
is on; one more audit event, `outside_mail_sent` (character counts only). The outside router is registered through
`routes/inbox.py` to keep `codec_dashboard.py` under its line cap. Kept in memory only: a pending `web_sites` write and
the live view's cookie; a dashboard restart drops both (the handoff then needs the Mac link or a new notice).
