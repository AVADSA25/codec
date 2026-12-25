# Log in to CODEC with a passkey

Status: built, 25 Dec 2026, on the owner's go the same day (AGENTS.md section 11).

## Why

Touch ID login runs a helper program on the Mac that hosts CODEC, so its prompt always appears on that Mac. With
`auth_touchid_remote` on, a phone or a second Mac can ask for it, but somebody must touch the host Mac's keyboard.
A session lasts 24 hours, so this happens every day, on every device.

A passkey uses the sensor of the device in hand: the phone's fingerprint, or Touch ID on the laptop. CODEC already
has a passkey engine (`codec_passkeys.py`, docs/GATE-HANDSHAKE-DESIGN.md section 3) that approves website actions.
This design lets the same engine log in.

## What changes for the owner

- The login page gets a button, **Log in with a passkey**, above Touch ID and the PIN.
- Each device needs one passkey: log in with the PIN once, then Settings > Security > Passkeys > Add.
- The PIN stays on every device. Touch ID at the host Mac (localhost) stays as it is and needs no passkey.

## Decisions

### 1. Two routes, one engine

| Route | Body | Answer |
|---|---|---|
| `POST /api/auth/passkey/begin` | none | `{challenge, rp_id, allow_credentials: [], timeout_ms, user_verification: "required"}` |
| `POST /api/auth/passkey/finish` | `{credential_id, client_data_json, authenticator_data, signature}` | the PIN login's answer, with `method: "passkey"` |

- Both live in `routes/auth.py`. `finish` calls `codec_passkeys.verify("login", "", rp_id, origin, body)`, makes a
  session id with `secrets.token_hex(32)`, and answers through `_login_response` (HttpOnly cookie, CSRF cookie).
- `verify` already checks the ceremony type, the challenge, the origin, the rp id, user presence and user
  verification, the signature and the sign count. Nothing there is written again. No new dependency.
- The purpose `login` keeps the uses apart: a login assertion cannot approve a website action, and an approval
  assertion cannot log in.
- `/api/auth/` is already a public prefix, so `AuthMiddleware` does not change. A POST from another website gains
  nothing: it cannot read the challenge, and the browser signs its own origin into the assertion.
- A wrong passkey answer returns one sentence for every reason. The reason code goes to the audit log only.

### 2. Limits for visitors without a session

**A stranger cannot push out the owner's challenge.** Today's challenges sit in one list of 64, and a new one pushes
out the oldest. That is safe while only a signed-in owner can ask. For login anyone can ask, and even a separate list
could be filled by a visitor who changes address. So a login challenge is not stored at all:

- It is `expiry (8 bytes) + random (16 bytes) + HMAC-SHA256` over the purpose, rp id, origin, expiry and random part,
  with a key made in memory when the dashboard starts. `begin` leaves nothing behind.
- It lasts 120 seconds, like the others. A dashboard restart makes open ones invalid; the owner taps again.
- It works once. A `finish` that names a stored passkey records the challenge as used until it expires, whether the
  answer is good or bad. A `finish` that names an unknown passkey is refused and records nothing.
- The code goes into `issue` and `_take` in `codec_passkeys.py`. Approval and add-a-passkey challenges stay as today.

**Rate limit.** 20 requests per visitor in 10 minutes, `begin` and `finish` together (ten logins), then 429. The
visitor is `_client_key` (Cloudflare's address through the tunnel, the peer address otherwise). The table keeps at
most 1,000 visitors. The body limit is 32 KB, as on the owner routes.

**The shared failed-attempt counter does not apply, in either direction.** It exists because a PIN and a TOTP code can
be guessed; a signature cannot.

- Refused passkeys do not count toward it. Otherwise a stranger could lock the PIN by posting rubbish.
- A locked PIN does not stop a passkey. Today 30 wrong PINs an hour from anywhere lock the owner out too; a passkey
  then still lets him in.

**The page learns one bit.** `begin` never lists credential ids, so a stranger cannot collect them. The browser finds
the passkey itself, which needs a passkey stored *with* its name on the device (a discoverable one). Adding a passkey
asks for that as "preferred" today; it becomes "required" (`createOptions` in `static/codec-shell.js`). No passkey is
stored yet, so nothing needs to be redone. `GET /api/auth/check` gains `passkey_available`: true when the switch is on
and at least one passkey exists for this address. It says no more than `pin_available` does today. It also gains `passkey_login`, the switch alone, because the setup link shows
before the first passkey exists.

**Audit.** `auth_success` with method `passkey` and the credential id's first 16 characters. `auth_failed` with method
`passkey` and the reason code, at most 30 lines an hour, so a stranger cannot fill the log. No new event names.

### 3. Two-step login (TOTP)

With TOTP on, a passkey login still asks for the code, exactly as Touch ID and the PIN do. A passkey is already two
factors (the device and the finger), so skipping the code would be defensible, but a protection the owner switched on
should not stop applying because of a new button. It also needs no code: the session starts without `totp_verified`,
and the page's existing step follows. TOTP is off today, so he will not see it.

### 4. Adding a device

- The passkey belongs to one address (host name and port). It needs a name, and HTTPS or localhost. An IP address
  cannot hold one, so the button is hidden at `127.0.0.1` or a network address.
- Adding keeps today's rule: a session plus the PIN typed again. Every add or remove notifies his devices.
- **No pop-up after a PIN login.** A question at every login would nag. Instead the login page has one quiet link,
  "Set up this device's fingerprint". It opens the same page with `?redirect=/#security`, so after the PIN he lands on
  the Passkeys screen. It shows wherever the browser can make a passkey and the switch is on.
- A device with no passkey at an address that has one still shows the button, because no page can know what a device
  holds. The browser then finds nothing, and the page says: use your PIN, then set up this device.
- Password managers may sync a passkey (iCloud Keychain, Google Password Manager). Then a second device needs no
  setup, and Add answers "This device already has a CODEC passkey for this address".

### 5. One passkey, two powers

A passkey added for approvals also logs in, and the reverse. Settings says so:

- Intro: "A passkey is this device's own fingerprint or face check. It does two things: it logs you in to CODEC on this
  device, and it approves a website action when a program such as Gate asks. Each address has its own passkeys."
- Empty list: "No passkey yet. Until you add one, log in with your PIN; no website action can be approved."
- Remove: "'Phone' can no longer log in or approve website actions."

An approval still needs its own fresh tap after the login.

Listing, adding and removing passkeys answer 404 today when `OUTSIDE_APPROVALS_ENABLED=false`. With login in place that
would leave a lost phone's passkey working and impossible to remove, so these four routes stop following that switch.

### 6. The way back

`config.json:auth_passkey_login`, on by default, as a switch in Settings > Authentication ("Log in with a passkey").
Off: `begin` and `finish` answer 404, `passkey_available` is false, the button and link are gone. Approvals keep
working. It is read at each request, so no restart. If the file cannot be read, passkey login is off and the PIN
decides. Like the other login settings it changes only at the host Mac (`_MAC_ONLY_KEYS`). On by default is safe: until
a passkey is added for an address, nothing there changes.

## The login page

- `codec_auth.html` loads `static/codec-shell.js` for its tested helpers (`window.CodecOutside`: `getOptions`,
  `assertionBody`, `hostProblem`, `passkeyError`) instead of a second copy. The shell must not draw its header there, so
  its second half stops when the script tag has `data-helpers-only` (one line).
- The button shows when all are true: `passkey_available`, a secure page, a browser with `PublicKeyCredential`, and an
  address that is a name. If the shell file fails to load, the page works as today with the PIN and Touch ID.
- It is a real button with a line icon, and the result goes to the existing status line. No emoji. When it shows, the
  page does not put the cursor in the PIN box, so the phone's keyboard does not cover it.

## Risks, said plainly

- User verification is the device's own check. On a phone or Mac that also accepts the screen-lock PIN or password, so
  whoever can unlock the device can log in from it. The daily login on that device was already open for 24 hours.
- Code running as the owner on the host Mac can edit `~/.codec/passkeys.json` and add a key that then logs in from
  outside. The same code can already read the session file or replace the PIN in `config.json`, so this is no new power.
  Settings lists every passkey with its date.
- A lost device: remove its passkey in Settings from any other device. That stops new logins and approvals at once. A
  session already open on it lasts until its 24 hours end, as today.

## Not included

- Ending open sessions when a passkey is removed. Worth its own small change, for PIN sessions too.
- Starting the passkey prompt without a tap, and passkeys offered inside the PIN box.
- Any change to the 24 hours, to TOTP, to the MCP sign-in page, or to `auth_touchid_remote`.

## Files

`codec_passkeys.py`, `routes/auth.py`, `routes/outside.py` (the switch on the passkey routes), `routes/config.py` (one
key), `codec_auth.html`, `codec_dashboard.html` (texts, one switch), `static/codec-shell.js`,
`static/outside-settings.js`. `codec_dashboard.py` does not change. Docs: `AGENTS.md`, `docs/API.md`,
`docs/codec-architecture.md`, `docs/SECURITY-HARDENING-2026-09.md`. Then `python3 tools/stamp_static.py`.

The Windows port edits some lines in `routes/auth.py`, `codec_auth.html` and `routes/outside.py`. The new code goes in
separate blocks away from those lines. Whichever lands second runs the stamp tool again.

## Tests

- **Server** (`tests/test_passkey_login.py`, software keys, temporary stores): a good login sets both cookies and opens
  a protected route; wrong origin, wrong rp id, wrong purpose both ways, reused, expired, forged or changed challenge,
  missing user verification, removed passkey, passkey of another address, counter going back, forged signature, large
  body; each refusal has the same text and sets no cookie.
- **Limits:** the 21st request gets 429 and another visitor does not; 1,000 `begin` calls leave an open approval
  challenge and an open login challenge working; refused passkeys leave the PIN counter alone; a locked PIN does not
  stop a passkey; at most 30 audit lines an hour; no credential id in `begin` or `check`.
- **Switch and TOTP:** off gives 404 and no button, approvals still work; an unreadable config is off; the key is
  refused through the tunnel; with TOTP on, the session is not valid until the code.
- **Page** (Node): the shell draws nothing with `data-helpers-only`; `residentKey` is `required`; the login wording.
- **Browser:** Chrome with a virtual authenticator, temporary profile and stores, on a spare port at `localhost`: add,
  log out, log in, cancel, remove, try again. At 360, 390 and 412 px and on desktop, light and dark, with a read of the
  console for errors.
- Full suite and `ruff check .`. Never with a fake HOME.

## Rollout and rollback

1. Merge on the owner's word. He restarts the dashboard; the page and the routes must arrive together.
2. On the phone and the laptop: "Set up this device's fingerprint", PIN, Add. Then log out and log in with it.
3. When every device he uses works, he can turn `auth_touchid_remote` off, so a remote login page no longer makes a
   prompt appear on the host Mac. That setting is his to change.

Rollback: the switch (no restart), or revert the PR. `passkeys.json` keeps its format, so stored passkeys still approve
website actions after a revert.
