"""Press a button of the app in front by its name (docs/MOUSE-APP-BUTTONS-DESIGN.md).

macOS keeps a list of the buttons in every window, for screen readers. press() finds the
one that was named and presses it: no picture, no model, and the pointer stays where it is.
Its answer is a sentence for the owner, or None for "not sure", and then the caller goes on
with the screenshot way.

Not sure means: no such name, more than one, a list that could not be read to the end, a web
page the browser does not list, or another program's dialog on top.
"""
import collections
import glob
import logging
import os
import re
import time
from collections.abc import Sequence

log = logging.getLogger("codec.ax_press")

MAX_ELEMENTS = 4000
MAX_SECONDS = 1.5
ASK_TIMEOUT_S = 0.5    # one question to an app that does not answer
PRESS_TIMEOUT_S = 2.0  # a button that opens a dialog may answer only when the dialog closes
MIN_WINDOW = 40        # points; smaller windows are helpers nobody looks at
_DIALOG, _OPEN_MENU = 8, 101  # window levels

# Never AXValue: that is what is typed in a field, a password included.
_ASKED = ("AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXEnabled", "AXChildren")
_GONE = -25202         # the element left the screen while the list was read

_CONTROLS = frozenset({"AXButton", "AXMenuButton", "AXPopUpButton", "AXCheckBox", "AXRadioButton",
                       "AXLink", "AXDisclosureTriangle", "AXMenuItem"})
# A last word that says what kind of thing is meant, and the roles that fit it.
_KINDS = {
    "button": _CONTROLS, "icon": _CONTROLS, "link": {"AXLink"}, "tab": {"AXRadioButton", "AXTabButton"},
    "checkbox": {"AXCheckBox"}, "switch": {"AXCheckBox"}, "toggle": {"AXCheckBox"},
    "menu": {"AXMenuButton", "AXPopUpButton"},
}
# Too little to complete a name from, and words that make a longer name another button.
_VAGUE = {"it", "that", "this", "them", "there", "here", "one", "page", "screen", *_KINDS}
_ANOTHER = {"as", "all", "and", "without", "everyone", "everything", "forever", "permanently", "sous", "tous", "tout"}
_IN_MENU = re.compile(r"(.+?) (?:in|from|under) the (?:(.+) )?menu")

Control = collections.namedtuple("Control", "element kinds names enabled")


def enabled() -> bool:
    """config.json:mouse_control.app_buttons (default on); APP_BUTTONS_ENABLED=false wins."""
    if os.environ.get("APP_BUTTONS_ENABLED", "true").strip().lower() in ("false", "0", "no", "off"):
        return False
    from codec_config import load_config
    block = load_config().get("mouse_control")
    return not (isinstance(block, dict) and block.get("app_buttons") is False)


# ── What macOS says ──────────────────────────────────────────────────────────

def front_app():
    """(process id, name) of the app in front. CODEC's own window does not count: he types the
    request there, and CODEC never answers its own approval cards. None when nothing is open,
    a menu is open, or another program's dialog lies on top."""
    try:
        import Quartz
        windows = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, 0) or ()
    except Exception:
        return None
    on_top = set()
    for w in windows:  # front to back
        layer, pid, name = w.get("kCGWindowLayer"), w.get("kCGWindowOwnerPID"), w.get("kCGWindowOwnerName")
        box = w.get("kCGWindowBounds") or {}
        if (name == "CODEC" or not w.get("kCGWindowAlpha")
                or min(box.get("Width", 0), box.get("Height", 0)) < MIN_WINDOW):
            continue
        if layer in (_DIALOG, _OPEN_MENU):
            on_top.add((layer, pid))
        elif layer == 0:
            return None if on_top - {(_DIALOG, pid)} else (pid, str(name or "the app"))
    return None


def mouse_idle() -> float:
    """Seconds since the owner's hand last moved, clicked or scrolled."""
    try:
        import Quartz
        return min(Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState, kind)
                   for kind in (Quartz.kCGEventMouseMoved, Quartz.kCGEventLeftMouseDown,
                                Quartz.kCGEventLeftMouseDragged, Quartz.kCGEventScrollWheel))
    except Exception:
        return float("inf")


def esc_down() -> bool:
    try:
        import Quartz
        return bool(Quartz.CGEventSourceKeyState(Quartz.kCGEventSourceStateHIDSystemState, 53))
    except Exception:
        return False


def _app(pid):
    import ApplicationServices as AS
    AS.AXUIElementSetMessagingTimeout(AS.AXUIElementCreateSystemWide(), ASK_TIMEOUT_S)
    return AS.AXUIElementCreateApplication(pid)


def _get(element, attribute):
    import ApplicationServices as AS
    err, value = AS.AXUIElementCopyAttributeValue(element, attribute, None)
    return None if err else value


def _read(element):
    """(error, role, subrole, names, enabled, children); a missing answer is '' or empty."""
    import ApplicationServices as AS
    err, got = AS.AXUIElementCopyMultipleAttributeValues(element, _ASKED, 0, None)
    if err or not got:
        return err or -1, "", "", (), False, ()
    role, subrole, title, description, on, children = got
    names = tuple(n for n in (title, description) if isinstance(n, str) and n.strip())
    return (0, role if isinstance(role, str) else "", subrole if isinstance(subrole, str) else "", names,
            bool(on) if isinstance(on, (bool, int)) else True,
            tuple(children) if isinstance(children, Sequence) else ())


def _actions(element):
    import ApplicationServices as AS
    err, names = AS.AXUIElementCopyActionNames(element, None)
    return () if err else tuple(names or ())


def _act(element, action) -> int:
    import ApplicationServices as AS
    AS.AXUIElementSetMessagingTimeout(element, PRESS_TIMEOUT_S)
    return AS.AXUIElementPerformAction(element, action)


def _draws_pages(pid) -> bool:
    """True for a program built on Chrome's or Firefox's engine: it lists a web page only for a
    screen reader, so a page that is not in the list may hold a second button of that name."""
    from AppKit import NSRunningApplication
    program = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    url = program.bundleURL() if program else None
    if not url:
        return False
    inside = os.path.join(glob.escape(str(url.path())), "Contents")
    return bool(glob.glob(os.path.join(inside, "Frameworks/*.framework/Versions/*/Resources/icudtl.dat"))
                or glob.glob(os.path.join(inside, "MacOS/XUL")))


# ── Finding the one button ───────────────────────────────────────────────────

def _words(text) -> tuple:
    """The words of a name: 'Save As…' and 'save as' are the same, and so are 'Okay' and 'OK'."""
    words = re.findall(r"[^\W_]+", str(text).casefold().replace("&", " and "))
    return tuple("ok" if w == "okay" else w for w in words)


def _fitting(controls, words, kinds=None, start=False):
    """[(control, the name that fits)]. With start, a longer name that begins with the words
    fits too ('send' for 'Send message'), but not one that is another button ('save' is not
    'Save As', 'reply' is not 'Reply to All')."""
    def fits(name):
        name = _words(name)
        return bool(words) and (name == words or (
            start and name[:len(words)] == words and not _ANOTHER & set(name[len(words):])))
    found = [(c, next(filter(fits, c.names), None)) for c in controls if kinds is None or c.kinds & kinds]
    return [hit for hit in found if hit[1]]


def _in_window(controls, words, start=False):
    """'save button': a control called that, else one called 'save' that is a button."""
    hits = _fitting(controls, words, _CONTROLS, start)
    if not hits and words[-1] in _KINDS:
        hits = _fitting(controls, words[:-1], _KINDS[words[-1]], start)
    return hits


def _in_menu_bar(app, words, deadline):
    """'file menu' and 'print in the file menu', and whether all of it was read. Only when the
    owner says 'menu': a closed menu is not something he sees. Never the Apple menu, which
    restarts and shuts down the Mac."""
    bar = _get(app, "AXMenuBar")
    titles = []
    for element in _read(bar)[5] if bar is not None else ():
        _err, role, subrole, names, on, _children = _read(element)
        if role == "AXMenuBarItem" and names and names[0] != "Apple":
            titles.append(Control(element, {role, subrole}, names, on))
    item = _IN_MENU.fullmatch(" ".join(words))
    if not item:
        return _fitting(titles, words[:-1]), True
    if item[2]:
        titles = [title for title, _name in _fitting(titles, _words(item[2]))]
    found, whole = [], True
    for title in titles:
        items, read_all, _page = _controls(title.element, deadline)
        found, whole = found + _fitting(items, _words(item[1]), {"AXMenuItem"}), whole and read_all
    return found, whole


def _front_window(app):
    """The app's front window, or its sheet when one is open: a sheet blocks what lies behind it."""
    for attribute in ("AXFocusedWindow", "AXMainWindow"):
        window = _get(app, attribute)
        if window is None:
            continue
        _err, role, _subrole, _names, _on, children = _read(window)
        if role in ("AXWindow", "AXSheet"):
            sheets = [c for c in children if _read(c)[1] == "AXSheet"]
            return sheets[-1] if sheets else window
    return None


def _controls(root, deadline):
    """(everything under root that has a name, True when all of it was read, True when it holds a page)."""
    todo, seen, found, whole, page = collections.deque([root]), set(), [], True, False
    while todo:
        if len(seen) >= MAX_ELEMENTS or time.monotonic() > deadline:
            return found, False, page
        element = todo.popleft()
        if element in seen:
            continue
        seen.add(element)
        err, role, subrole, names, on, children = _read(element)
        if err:
            whole = whole and err == _GONE
        if role == "AXWebArea":
            page = page or bool(children)
            whole = whole and bool(children)
        if names:
            found.append(Control(element, {role, subrole}, names, on))
        todo.extend(children)
    return found, whole, page


def _find(pid, names):
    """([(control, its name)] for what was said, True when nothing was missed)."""
    app, deadline = _app(pid), time.monotonic() + MAX_SECONDS
    window = _front_window(app)
    if window is None:
        return [], False
    controls, whole, page = _controls(window, deadline)
    whole = whole and (page or not _draws_pages(pid))
    log.info("app buttons: %d names, whole list: %s", len(controls), whole)
    said = [words for words in map(_words, names) if words]
    for words in said:
        if hits := _in_window(controls, words):
            return hits, whole
    for words in said:
        if words[-1] == "menu":
            hits, read_all = _in_menu_bar(app, words, deadline)
            if hits:
                return hits, read_all
    for words in said:
        # A text field called 'Search' is what he means, not the button 'Search settings'.
        if set(words) <= _VAGUE or _fitting(controls, words):
            continue
        if hits := _in_window(controls, words, start=True):
            return hits, whole
    return [], whole


def press(names, kind="left"):
    """Press the one control in front that carries a name from `names`, the owner's own words
    first: the first name that fits anything decides. kind: 'left' or 'right'."""
    if not enabled():
        return None
    started = time.monotonic()
    try:
        front = front_app()
        if front is None:
            return None
        pid, app = front
        hits, whole = _find(pid, names)
        if len(hits) != 1 or not whole:
            log.info("app buttons: %d matches, not pressed", len(hits))
            return None
        control, name = hits[0]
        name = " ".join(name.split())[:60]
        if not control.enabled:
            return f"'{name}' in {app} is greyed out, so I did not click it."
        # The app may have changed while its list was read: ask again right before the press.
        _err, _role, _subrole, now, on, _children = _read(control.element)
        action = "AXShowMenu" if kind == "right" else "AXPress"
        if now != control.names or not on or action not in _actions(control.element) or front_app() != front:
            log.info("app buttons: changed before the press, not pressed")
            return None
    except Exception as e:
        log.warning("app buttons: %s, not pressed", type(e).__name__)
        return None
    # From here on nothing else is tried: a button that opens a dialog often answers with an
    # error although the press worked, and a second way would press it twice.
    try:
        err = _act(control.element, action)
    except Exception:
        err = -1
    log.info("app buttons: pressed after %d ms, answer %s", 1000 * (time.monotonic() - started), err)
    verb = "right-clicked" if kind == "right" else "clicked"
    if err:
        return f"I {verb} '{name}' in {app}. It did not confirm, which is normal when a menu or a dialog opens."
    return f"{verb.capitalize()} '{name}' in {app}."


def not_found(name):
    """The answer where there is no screenshot way (the Mac app)."""
    from codec_doctor import accessibility_ok
    if accessibility_ok() is False:
        return ("CODEC may not press buttons yet. Turn it on in System Settings > Privacy & Security > "
                "Accessibility.")
    front = front_app()
    return (f"I could not find one clear button called '{name}'{f' in {front[1]}' if front else ''}, so I clicked "
            "nothing. For something in a menu, say 'click print in the file menu'.")
