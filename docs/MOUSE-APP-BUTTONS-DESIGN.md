# Mouse control: use the app's own buttons first

Status: design, waiting for the owner's word. Date: 29 Dec 2026.

The idea comes from reading how Freefall (github.com/walidboulanouar/freefall, MIT) does it.
Ideas only: no code is copied and nothing is installed.

## What is wrong today

"Click the Save button" goes one way only: `mouse_control` takes a screenshot, asks the
UI-TARS model where the button is, moves the pointer there and clicks.

- **Slow and heavy.** The first click loads a 6.4 GB model and may wait up to 120 s for it.
- **Blind.** Nothing looks again right before the click. If the screen changed while the
  model was thinking, the click lands on whatever is there now.
- **Nothing stops it.** Once asked, the click comes, also when the owner is using the mouse.
- **Not in the Mac app.** The skill needs `pyautogui`, which the app may not ship (GPL), and
  UI-TARS, which it does not ship. There it only answers "pyautogui not installed".

macOS already keeps a list of the buttons in every window, for screen readers. CODEC can
read it and press a button by name, with no picture, no model and no pointer.

## Facts measured on 29 Dec 2026 (Mac Studio, read-only, plus one test window)

| Fact | Value |
|---|---|
| Reading one browser window | 63 elements, 25 buttons, 0.03 s |
| Reading one large Electron window | 905 elements, 181 buttons, 0.16 s; 134 have a name of their own, 47 share one |
| Find and press by name in the test window | 0.1 to 0.2 s, the window received it, the pointer did not move |
| Greyed-out button, two buttons called "OK", a name that is not there | none was pressed |
| Library | `pyobjc-framework-applicationservices` 12.2.2, already in the buyer lock |
| Front app through `AXFocusedApplication` | failed (-25204); the window list names it reliably |
| `mouse_control` runs in the audit log since 21 Oct | 0 |

## The change

### 1. New module `codec_ax_press.py` (one public function, about 150 lines)

`press(target, kind)` returns a sentence for the owner, or `None` for "not sure, use the
screenshot way". `kind` is `left` or `right`.

1. Front app: the owner of the first normal window in `CGWindowListCopyWindowInfo`.
2. Walk its front window and menu bar. Stop at 4,000 elements or 1.5 s; each question to the
   app waits at most 0.5 s. A walk that was cut short never counts as "only one match".
3. Match on the button's title or description, ignoring case: the exact name first, then
   every word of the target as whole words. A type the owner named ("tab", "checkbox",
   "link", "menu") must fit.
4. **One match only.** None or several: return `None`. One match that is greyed out: say so
   and stop, because the screenshot way would click a dead button and report a click.
5. Right before pressing, ask again: same app in front, element still there, same name,
   still enabled. Otherwise return `None`.
6. Press through `AXPress` (right click: `AXShowMenu`). An element that does not offer the
   action returns `None`.
7. **Once a press is sent, nothing else is tried.** Apps often answer "cannot complete"
   (-25204) when the button opens a dialog although the press worked, so a second way could
   press twice. The sentence then says the app did not confirm it.

It reads role, name, enabled and children. It never reads a value, so no text field and no
password is touched. Names stay in memory; the log gets counts and the time, never a name.

### 2. `skills/mouse_control.py`

- After `_extract_target`, for a plain or right click, call `press()` first. A sentence ends
  the run; `None` goes on exactly as today. Double click, hover, scroll and fixed
  coordinates are unchanged.
- `import pyautogui` moves to the ways that need it, so the button way works in the Mac app.
  Without UI-TARS the answer there is: "I could not find a button called X in <app>."
- On the screenshot way, one check right before the click. No click, and one line why, when:
  - another app came to the front since the screenshot,
  - the picture around the target changed since the screenshot (`_region_changed`),
  - the mouse is being moved by hand (hardware event under 0.5 s ago; it waits up to 5 s),
  - Esc was pressed since the request.

One Esc is enough: CODEC does one click per request, so there is one thing to cancel. It is
read from the key state, so no new listener and no new macOS permission.

### 3. Setting

`config.json:mouse_control.app_buttons`, default `true`. `false` is today's behaviour for
finding the target; the checks before a click stay.

## What does not change

- **Approvals.** `mouse_control` stays in `_LOCAL_CONSENT_REQUIRED` and
  `_HTTP_CONSENT_REQUIRED`: every click by wake word, call, crew or claude.ai still asks the
  owner first. The chat allowlist still leaves it out.
- Windows: `mouse_control` stays off there.
- The UI-TARS server, its memory rules and its port.
- Web pages: browsers do not list page content here, only their own buttons. Pages keep
  `chrome_click_cdp` and the screenshot way. CODEC does not switch on a browser's
  accessibility mode, because that changes how the browser behaves.

## Tests

- `tests/test_ax_press.py`, on a fake tree: exact before partial, several matches, greyed
  out, named type, cut walk, app changed before the press, element gone, -25204 presses
  once, no value attribute is ever asked for, no name in the log.
- `mouse_control`: `press()` sentence ends the run without a screenshot; `None` runs today's
  way; the switch; the module imports without `pyautogui`; each of the four stops.
- By hand, once: the invisible test window used for the facts above, then twenty named
  buttons through both ways, with right button and seconds for each. The result goes in this file.

## Rollback

Set the switch to `false`, or revert the one pull request. No data, no port, no service, no
new package. `open-codec`, `codec-dashboard`, `codec-mcp-http` and `codec-agent-runner` load
the skill, so they need a restart on the owner's word.

## Left out

- Typing, dragging and chains of clicks.
- Fewer approval questions for harmless buttons: a separate decision, once this works.
- `skills/ax_control.py` and its compiled helper: they press the first match and cut a name
  at the first space. Written down in `docs/known-issues.md`; this module could replace them.
