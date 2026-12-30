"""Mouse control presses the app's own button by name (docs/MOUSE-APP-BUTTONS-DESIGN.md).

Everything macOS would answer is a fake here: no test looks at a real window or presses anything.
"""
import base64
import importlib.util
import io
import itertools
import logging
import sys
import types
from pathlib import Path

import pytest

import codec_ax_press as ax
import codec_config

REPO = Path(__file__).resolve().parent.parent
MISSING = object()  # macOS answers a missing attribute with an object of its own


class El:
    """One thing in the list macOS keeps of a window."""

    def __init__(self, role, title=MISSING, *children, description=MISSING, on=True, subrole=MISSING,
                 actions=("AXPress", "AXShowMenu"), err=0, answer=0, **more):
        self.attributes = {"AXRole": role, "AXTitle": title, "AXDescription": description, "AXEnabled": on,
                           "AXSubrole": subrole, "AXChildren": list(children), **more}
        self.actions, self.err, self.answer = actions, err, answer


def button(title, **more):
    return El("AXButton", title, **more)


class Mac:
    """A pretend Mac: one app called Mail in front, showing `inside`."""

    def __init__(self, monkeypatch, tmp_path):
        self.pressed, self.asked, self.windows = [], set(), [self.window()]
        self.app, self.bundle = None, tmp_path / "Mail.app"
        monkeypatch.setenv("APP_BUTTONS_ENABLED", "true")
        monkeypatch.setitem(sys.modules, "Quartz", types.SimpleNamespace(
            kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=16,
            CGWindowListCopyWindowInfo=lambda options, window: self.windows))
        monkeypatch.setitem(sys.modules, "ApplicationServices", types.SimpleNamespace(
            AXUIElementCreateSystemWide=object, AXUIElementSetMessagingTimeout=lambda element, seconds: 0,
            AXUIElementCreateApplication=lambda pid: self.app,
            AXUIElementCopyAttributeValue=self._one, AXUIElementCopyMultipleAttributeValues=self._many,
            AXUIElementCopyActionNames=lambda element, _: (0, element.actions),
            AXUIElementPerformAction=self._act))
        monkeypatch.setitem(sys.modules, "AppKit", types.SimpleNamespace(
            NSRunningApplication=types.SimpleNamespace(
                runningApplicationWithProcessIdentifier_=lambda pid: types.SimpleNamespace(
                    bundleURL=lambda: types.SimpleNamespace(path=lambda: str(self.bundle))))))

    @staticmethod
    def window(name="Mail", pid=7, layer=0, size=800, alpha=1):
        return {"kCGWindowLayer": layer, "kCGWindowOwnerPID": pid, "kCGWindowOwnerName": name,
                "kCGWindowAlpha": alpha, "kCGWindowBounds": {"Width": size, "Height": size}}

    def show(self, *inside, menus=()):
        self.app = El("AXApplication", "Mail", AXFocusedWindow=El("AXWindow", "Inbox", *inside),
                      AXMenuBar=El("AXMenuBar", MISSING, *menus))
        return self

    def _one(self, element, name, _):
        self.asked.add(name)
        value = element.attributes.get(name, MISSING)
        return (-25212, None) if value is MISSING else (0, value)

    def _many(self, element, names, options, _):
        self.asked.update(names)
        return (element.err, None) if element.err else (0, [element.attributes.get(n, MISSING) for n in names])

    def _act(self, element, action):
        self.pressed.append((element.attributes["AXTitle"], action))
        return element.answer


@pytest.fixture
def mac(monkeypatch, tmp_path):
    return Mac(monkeypatch, tmp_path)


# ── Which button ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("said, shown, pressed", [
    ("save", ["Save As…", "Save", "Save All"], "Save"),     # the exact name first
    ("SAVE button", ["Save", "Cancel"], "Save"),
    ("okay", ["OK", "Cancel"], "OK"),
    ("find & replace", ["Find and Replace"], "Find and Replace"),
    ("envoyer", ["Envoyer", "Répondre à tous"], "Envoyer"),
    ("send", ["Send message", "Cancel"], "Send message"),   # then a longer name that starts with it
    ("don't save", ["Save", "Don’t Save"], "Don’t Save"),
    ("save", ["Don’t Save", "Cancel"], None),
    ("save", ["Save As…"], None),
    ("delete", ["Delete All"], None),
    ("reply", ["Reply to All"], None),
    ("répondre", ["Répondre à tous"], None),
    ("click", ["Clicker"], None),
    ("send", ["Send message", "Send later"], None),         # two that fit: not sure
    ("ok", ["OK", "OK"], None),
    ("button", ["Button bar", "Save"], None),
    ("print", ["Save"], None),
])
def test_which_button(mac, said, shown, pressed):
    mac.show(*[button(name) for name in shown])
    answer = ax.press([said])
    assert mac.pressed == ([(pressed, "AXPress")] if pressed else [])
    assert answer == (f"Clicked '{pressed}' in Mail." if pressed else None)


def test_a_text_field_of_that_name_is_what_he_means(mac):
    mac.show(El("AXTextField", "Search"), button("Search settings"))
    assert ax.press(["search"]) is None
    assert ax.press(["search settings"]) == "Clicked 'Search settings' in Mail."


def test_the_owners_own_words_go_first(mac):
    """'click buy now': the cleaned-up target is only 'buy'."""
    mac.show(button("Buy"), button("Buy Now"))
    assert ax.press(["buy now", "buy"]) == "Clicked 'Buy Now' in Mail."


def test_a_name_in_the_description_counts(mac):
    mac.show(button(MISSING, description="Archive"))
    assert ax.press(["archive"]) == "Clicked 'Archive' in Mail."


def test_a_named_kind_must_fit(mac):
    mac.show(button("Drafts"), El("AXRadioButton", "Drafts"), El("AXCheckBox", "Drafts"), El("AXLink", "Drafts"))
    for word, role in (("tab", "AXRadioButton"), ("checkbox", "AXCheckBox"), ("link", "AXLink")):
        hits, whole = ax._find(7, [f"drafts {word}"])
        assert [c.element.attributes["AXRole"] for c, _name in hits] == [role] and whole


def test_a_greyed_out_button_is_told_not_pressed(mac):
    mac.show(button("Send", on=False))
    assert ax.press(["send"]) == "'Send' in Mail is greyed out, so I did not click it."
    assert mac.pressed == []


def test_an_open_sheet_hides_the_window_behind_it(mac):
    mac.show(button("Send"), El("AXSheet", MISSING, button("Cancel")))
    assert ax.press(["send"]) is None
    assert ax.press(["cancel"]) == "Clicked 'Cancel' in Mail."


def test_right_click_opens_the_menu_only_where_there_is_one(mac):
    mac.show(button("Report"), button("Send", actions=("AXPress",)))
    assert ax.press(["report"], "right") == "Right-clicked 'Report' in Mail."
    assert ax.press(["send"], "right") is None
    assert mac.pressed == [("Report", "AXShowMenu")]


def test_menus_only_when_he_says_menu(mac):
    entry = El("AXMenuItem", "Print…")
    mac.show(button("Reply"), menus=[
        El("AXMenuBarItem", "Apple", El("AXMenu", MISSING, El("AXMenuItem", "Restart…"))),
        El("AXMenuBarItem", "File", El("AXMenu", MISSING, entry)),
        El("AXMenuBarItem", "Edit", El("AXMenu", MISSING, El("AXMenuItem", "Copy")))])
    assert ax.press(["print"]) is None
    assert ax.press(["print in the edit menu"]) is None
    assert ax.press(["restart in the apple menu"]) is None
    assert ax.press(["restart in the menu"]) is None
    assert mac.pressed == []
    assert ax.press(["print in the file menu"]) == "Clicked 'Print…' in Mail."
    assert ax.press(["edit menu"]) == "Clicked 'Edit' in Mail."


# ── Not sure: nothing is pressed ─────────────────────────────────────────────

def test_a_list_that_was_cut_never_counts_as_the_only_one(mac, monkeypatch):
    mac.show(button("Send"), *[button(f"Row {n}") for n in range(30)])
    monkeypatch.setattr(ax, "MAX_ELEMENTS", 10)
    assert ax.press(["send"]) is None
    monkeypatch.setattr(ax, "MAX_ELEMENTS", 4000)
    monkeypatch.setattr(ax, "MAX_SECONDS", -1)
    assert ax.press(["send"]) is None
    assert mac.pressed == []


def test_an_element_that_does_not_answer_is_not_gone(mac):
    mac.show(button("Send"), button("Row", err=-25204))
    assert ax.press(["send"]) is None
    mac.show(button("Send"), button("Row", err=ax._GONE))
    assert ax.press(["send"]) == "Clicked 'Send' in Mail."


def test_a_web_page_that_is_not_listed(mac):
    """Chrome lists a page only for a screen reader; its own 'Close' must not stand in for the page's."""
    page = El("AXWebArea", "Shop", button("Pay"))
    mac.show(button("Close"), El("AXWebArea", "Shop"))
    assert ax.press(["close"]) is None
    engine = mac.bundle / "Contents/Frameworks/Engine.framework/Versions/1/Resources"
    engine.mkdir(parents=True)
    (engine / "icudtl.dat").touch()
    mac.show(button("Close"))
    assert ax.press(["close"]) is None
    assert mac.pressed == []
    mac.show(button("Close"), page)
    assert ax.press(["close"]) == "Clicked 'Close' in Mail."


@pytest.mark.parametrize("change", ["another app", "another name", "greyed out", "gone"])
def test_the_app_changed_before_the_press(mac, monkeypatch, change):
    target = button("Send")

    def last_question(pid):  # asked once the whole list is read
        if change == "another app":
            mac.windows = [mac.window("Notes", 8)]
        elif change == "gone":
            target.err = ax._GONE
        else:
            target.attributes.update({"another name": {"AXTitle": "Delete"}, "greyed out": {"AXEnabled": False}}[change])
        return False

    monkeypatch.setattr(ax, "_draws_pages", last_question)
    mac.show(target)
    assert ax.press(["send"]) is None
    assert mac.pressed == []


def test_a_press_is_never_sent_twice(mac):
    mac.show(button("Print", answer=-25204))
    assert ax.press(["print"]) == ("I clicked 'Print' in Mail. It did not confirm, which is normal when a menu "
                                   "or a dialog opens.")
    assert mac.pressed == [("Print", "AXPress")]


@pytest.mark.parametrize("windows, app", [
    ([Mac.window()], (7, "Mail")),
    ([Mac.window("CODEC", 9), Mac.window()], (7, "Mail")),               # he types in CODEC's own window
    ([Mac.window("Helper", 9, size=20), Mac.window()], (7, "Mail")),
    ([Mac.window("Ghost", 9, alpha=0), Mac.window()], (7, "Mail")),
    ([Mac.window("Overlay", 9, layer=25), Mac.window()], (7, "Mail")),
    ([Mac.window(layer=8, size=300), Mac.window()], (7, "Mail")),        # its own dialog
    ([Mac.window("Installer", 9, layer=8, size=300), Mac.window()], None),
    ([Mac.window(layer=101, size=300), Mac.window()], None),             # an open menu
    ([], None),
])
def test_the_app_in_front(mac, windows, app):
    mac.windows = windows
    assert ax.front_app() == app


def test_without_the_accessibility_calls_nothing_happens(mac, monkeypatch):
    mac.show(button("Send"))
    monkeypatch.setitem(sys.modules, "ApplicationServices", None)
    assert ax.press(["send"]) is None


# ── Privacy and the switch ───────────────────────────────────────────────────

def test_no_typed_text_is_read_and_no_name_reaches_the_log(mac, caplog):
    caplog.set_level(logging.DEBUG)
    mac.show(button("Send to Anna"), El("AXTextField", "Password", AXValue="hunter2"))
    assert ax.press(["send to anna"]) == "Clicked 'Send to Anna' in Mail."
    ax.press(["reply to anna"])
    assert mac.asked and "AXValue" not in mac.asked
    assert caplog.text and not {"anna", "password", "hunter2"} & set(ax._words(caplog.text))


def test_the_switch(mac, monkeypatch):
    mac.show(button("Send"))
    monkeypatch.setattr(codec_config, "load_config", lambda: {"mouse_control": {"app_buttons": False}})
    assert ax.press(["send"]) is None
    monkeypatch.setattr(codec_config, "load_config", lambda: {"mouse_control": {}})
    monkeypatch.setenv("APP_BUTTONS_ENABLED", "false")
    assert ax.press(["send"]) is None
    monkeypatch.setenv("APP_BUTTONS_ENABLED", "true")
    assert ax.press(["send"]) == "Clicked 'Send' in Mail."


# ── skills/mouse_control.py ──────────────────────────────────────────────────

def _picture(*spots):
    from PIL import Image
    image = Image.new("RGB", (800, 600), "white")
    for x, y in spots:
        image.paste("black", (x - 40, y - 20, x + 40, y + 20))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


@pytest.fixture
def mouse(monkeypatch):
    """The skill with a fake screen: 'send' is found at (200, 150), and clicks are only counted."""
    spec = importlib.util.spec_from_file_location("_t_mouse_buttons", REPO / "skills" / "mouse_control.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.asked, mod.clicks, mod.moves = [], [], []
    mod.pictures = itertools.repeat(_picture((200, 150)))
    clock = itertools.count()
    monkeypatch.setattr(mod, "time", types.SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda s: None))
    monkeypatch.setitem(sys.modules, "pyautogui", types.SimpleNamespace(
        moveTo=lambda *a, **k: mod.moves.append(a), scroll=lambda n: mod.moves.append(n)))
    monkeypatch.setattr(ax, "press", lambda names, kind="left": mod.asked.append((names, kind)))
    monkeypatch.setattr(ax, "front_app", lambda: (7, "Mail"))
    monkeypatch.setattr(ax, "mouse_idle", lambda: 60.0)
    monkeypatch.setattr(ax, "esc_down", lambda: False)
    monkeypatch.setattr(mod, "_vision_url", lambda: ("http://127.0.0.1:8087/v1/chat/completions", None))
    monkeypatch.setattr(mod, "_take_screenshot", lambda *a, **k: next(mod.pictures))
    monkeypatch.setattr(mod, "_find_element", lambda target, **k: ((200, 150), None))
    monkeypatch.setattr(mod, "_click_and_verify",
                        lambda x, y, target, kind="left": mod.clicks.append((x, y, kind)) or "clicked")
    return mod


def test_a_pressed_button_ends_the_run(mouse, monkeypatch):
    monkeypatch.setattr(ax, "press", lambda names, kind: "Clicked 'Send' in Mail.")
    monkeypatch.setattr(mouse, "_vision_url", lambda: pytest.fail("no model after a press"))
    monkeypatch.setattr(mouse, "_take_screenshot", lambda *a, **k: pytest.fail("no picture after a press"))
    assert mouse.run("click the send button") == "Clicked 'Send' in Mail."
    assert mouse.clicks == []


@pytest.mark.parametrize("said, asked, clicks", [
    ("click the send button", [(["send button", "send button"], "left")], [(200, 150, "left")]),
    ("Hey CODEC, click on Buy Now please.", [(["buy now", "buy"], "left")], [(200, 150, "left")]),
    ("right click the report", [(["report", "report"], "right")], [(200, 150, "right")]),
    ("double click the report", [], [(200, 150, "double")]),
    ("hover over the report", [], []),
    ("where is the save button", [], []),
    ("where's the open button?", [], []),
    ("find the report", [], []),
    ("find and click the report", [(["report", "report"], "left")], [(200, 150, "left")]),
])
def test_not_sure_goes_on_with_the_screenshot(mouse, said, asked, clicks):
    mouse.run(said)
    assert (mouse.asked, mouse.clicks) == (asked, clicks)


def test_a_question_shows_the_place(mouse):
    mouse.run("where is the save button")
    assert mouse.moves == [(200, 150)] and mouse.clicks == []


def test_without_pyautogui_the_apps_own_buttons_still_work(mouse, monkeypatch):
    """The Mac app ships without it (GPL)."""
    monkeypatch.setitem(sys.modules, "pyautogui", None)
    monkeypatch.setattr(ax, "not_found", lambda name: f"no {name}")
    assert mouse.run("click the send button") == "no send button"
    for said in ("scroll down", "click at 10, 20", "hover over the report", "double click the report"):
        assert mouse.run(said) == "pyautogui not installed. Run: pip3 install pyautogui"
    monkeypatch.setattr(ax, "press", lambda names, kind: "Clicked 'Send' in Mail.")
    assert mouse.run("click the send button") == "Clicked 'Send' in Mail."


def test_a_hand_on_the_mouse_stops_the_click(mouse, monkeypatch):
    # 1.0: what macOS answers at most while the mouse never stops (its clock is coarse).
    monkeypatch.setattr(ax, "mouse_idle", lambda: 1.0)
    assert mouse.run("click the send button") == "You are using the mouse, so I did not click 'send button'."
    idle = iter([0.1, 1.0, 1.6])
    monkeypatch.setattr(ax, "mouse_idle", lambda: next(idle))
    assert mouse.run("click the send button") == "clicked"


def test_escape_stops_the_click(mouse, monkeypatch):
    def find(target, **k):
        monkeypatch.setattr(ax, "esc_down", lambda: True)  # pressed while the picture is searched
        for thread in mouse.threading.enumerate():
            if getattr(thread, "_target", None) is mouse._watch_esc:
                thread.join(5)
        monkeypatch.setattr(ax, "esc_down", lambda: False)
        return (200, 150), None

    monkeypatch.setattr(mouse, "_find_element", find)
    assert mouse.run("click the send button") == "You pressed Escape, so I did not click 'send button'."
    assert mouse.clicks == []


def test_another_app_in_front_stops_the_click(mouse, monkeypatch):
    fronts = iter([(7, "Mail"), (8, "Notes")])
    monkeypatch.setattr(ax, "front_app", lambda: next(fronts))
    assert mouse.run("click the send button") == "Another window came to the front, so I did not click 'send button'."
    assert mouse.clicks == []


@pytest.mark.parametrize("after, goes_on", [
    (_picture((200, 150)), True),
    (_picture((200, 150), (600, 400)), True),  # something else on the screen moved
    (_picture((600, 400)), False),
    (None, True),                              # no second picture: as before
])
def test_a_changed_picture_stops_the_click(mouse, after, goes_on):
    mouse.pictures = iter([_picture((200, 150)), after])
    answer = mouse.run("click the send button")
    assert mouse.clicks == ([(200, 150, "left")] if goes_on else [])
    assert goes_on or answer == "The screen changed around 'send button' while I was looking for it, so I did not click."
