"""scripts/mlx_pinned_server.py model sleep (docs/MODEL-SLEEP-DESIGN.md): the model leaves
memory after MODEL_IDLE_UNLOAD_MIN minutes with no POST request. A fake runtime stands in for
mlx_vlm; nothing here imports mlx_vlm or starts a server."""
import asyncio
import importlib.util
import threading
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("mlx_pinned_server_sleep", REPO / "scripts" / "mlx_pinned_server.py")
pin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pin)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Runtime:
    def __init__(self):
        self.models = {"text": "qwen"}
        self.unloads = 0
        self.preload_in_progress = False
        self.lock = threading.RLock()
        self.said = []

    def loaded(self):
        return bool(self.models)

    def unload(self):
        if not self.models:
            return False
        self.models.clear()
        self.unloads += 1
        return True


def _sleeper(minutes=15):
    rt, clock = Runtime(), Clock()
    s = pin.Sleeper(minutes * 60, rt.loaded, rt.unload, lambda: rt.preload_in_progress,
                    rt.lock, clock=clock, say=rt.said.append)
    return s, rt, clock


def test_unloads_after_the_idle_time_and_says_so():
    s, rt, clock = _sleeper()
    clock.t += 14 * 60
    assert s.tick() == ""
    clock.t += 61
    assert s.tick() == "unloaded"
    assert rt.unloads == 1 and not rt.models
    assert any("unloaded" in line for line in rt.said)
    clock.t += 3600
    assert s.tick() == ""          # nothing loaded: nothing to do
    assert rt.unloads == 1


def test_not_while_a_request_is_in_flight():
    s, rt, clock = _sleeper()
    s.begin()
    clock.t += 3600
    assert s.tick() == ""
    assert rt.unloads == 0
    s.end()
    assert s.tick() == ""          # the end of the request resets the timer
    clock.t += 15 * 60
    assert s.tick() == "unloaded"


def test_not_while_a_model_loads():
    s, rt, clock = _sleeper()
    clock.t += 3600
    held, done = threading.Event(), threading.Event()

    def hold():
        with rt.lock:
            held.set()
            done.wait()
    holder = threading.Thread(target=hold)
    holder.start()
    try:
        held.wait()
        assert s.tick() == "loading"
        assert rt.unloads == 0
    finally:
        done.set()
        holder.join()
    assert s.tick() == "unloaded"


def test_not_during_the_start_up_preload():
    s, rt, clock = _sleeper()
    rt.preload_in_progress = True
    clock.t += 3600
    assert s.tick() == "loading"
    assert rt.unloads == 0


def test_a_failing_unload_never_raises():
    s, rt, clock = _sleeper()

    def boom():
        raise RuntimeError("metal")
    s._unload = boom
    clock.t += 3600
    assert s.tick() == "error"
    assert s._awake.is_set()
    assert rt.lock.acquire(blocking=False)
    rt.lock.release()


def test_sleep_now_waits_for_the_request_in_flight():
    s, rt, clock = _sleeper()
    s.begin()
    assert s.sleep_now(wait_s=0) == "busy"
    assert rt.unloads == 0
    s.end()
    assert s.sleep_now(wait_s=0) == "unloaded"
    assert s.sleep_now(wait_s=0) == "not_loaded"


@pytest.mark.parametrize("raw, want", [("", 0), ("0", 0), ("-5", 0), ("abc", 0), ("nan", 0),
                                       ("15", 15), ("0.2", 1), ("99999", 1440), (" 2 ", 2)])
def test_idle_minutes_from_the_env(raw, want):
    assert pin.idle_minutes({pin.IDLE_ENV: raw}) == want
    assert pin.idle_minutes({}) == 0


# -- the middleware ---------------------------------------------------------------------

def _call(mw, method, path):
    seen = []

    async def receive():
        return {"type": "http.request"}

    async def send(msg):
        seen.append(msg)
    asyncio.run(mw({"type": "http", "method": method, "path": path}, receive, send))
    return seen


def test_gets_and_unload_posts_do_not_count_as_use():
    s, rt, clock = _sleeper()
    counts = []

    async def inner(scope, receive, send):
        counts.append(s.in_flight)
    mw = pin.ActivityMiddleware(inner, s)
    start = s.last_use
    clock.t += 600
    for method, path in [("GET", "/health"), ("GET", "/v1/models"), ("POST", "/unload"),
                         ("POST", pin.SLEEP_PATH)]:
        _call(mw, method, path)
    assert s.last_use == start
    assert counts == [0, 0, 0, 0]
    _call(mw, "POST", "/v1/chat/completions")
    assert counts[-1] == 1 and s.in_flight == 0
    assert s.last_use == clock.t


def test_a_post_that_raises_still_ends():
    s, rt, clock = _sleeper()

    async def inner(scope, receive, send):
        raise ValueError("boom")
    with pytest.raises(ValueError):
        _call(pin.ActivityMiddleware(inner, s), "POST", "/v1/chat/completions")
    assert s.in_flight == 0


def test_a_request_during_an_unload_waits_for_it():
    s, rt, clock = _sleeper()
    s._awake.clear()                       # an unload is running
    order = []

    async def inner(scope, receive, send):
        order.append("app")

    def finish():
        order.append("unload done")
        s._awake.set()
    threading.Timer(0.1, finish).start()
    _call(pin.ActivityMiddleware(inner, s), "POST", "/v1/chat/completions")
    assert order == ["unload done", "app"]


# -- installing on the app ---------------------------------------------------------------

class FakeApp:
    def __init__(self):
        self.middleware, self.routes = [], []

    def add_middleware(self, cls, **kw):
        self.middleware.append((cls, kw))

    def add_api_route(self, path, fn, methods=None, include_in_schema=True):
        self.routes.append((path, fn, methods))


def _app_module(**drop):
    rt = Runtime()
    mod = types.SimpleNamespace(
        app=FakeApp(), unload_model_sync=rt.unload,
        _model_cache_registry=lambda: types.SimpleNamespace(items=lambda: list(rt.models.items())),
        _model_load_lock=rt.lock, runtime=types.SimpleNamespace(preload_in_progress=False))
    for name in drop:
        delattr(mod, name)
    return mod, rt


def test_off_installs_nothing():
    mod, _ = _app_module()
    assert pin.install_sleep(mod, 0) == (None, "off")
    assert mod.app.middleware == [] and mod.app.routes == []


@pytest.mark.parametrize("missing", ["unload_model_sync", "_model_load_lock", "_model_cache_registry", "runtime"])
def test_changed_internals_install_nothing(missing):
    mod, _ = _app_module(**{missing: True})
    assert pin.install_sleep(mod, 15) == (None, "internals_changed")
    assert mod.app.middleware == [] and mod.app.routes == []


def test_install_adds_the_middleware_and_the_sleep_route():
    mod, rt = _app_module()
    sleeper, why = pin.install_sleep(mod, 15)
    assert why == "" and sleeper.idle_s == 900
    assert mod.app.middleware == [(pin.ActivityMiddleware, {"sleeper": sleeper})]
    path, fn, methods = mod.app.routes[0]
    assert path == pin.SLEEP_PATH and methods == ["POST"]
    other = types.SimpleNamespace(client=types.SimpleNamespace(host="192.168.1.9"))
    assert asyncio.run(fn(other)) == {"status": "refused"}
    assert rt.unloads == 0
    local = types.SimpleNamespace(client=types.SimpleNamespace(host="127.0.0.1"))
    assert asyncio.run(fn(local)) == {"status": "unloaded"}
    assert rt.unloads == 1


# -- part 3: warm start from the chat page ----------------------------------------------

import sys  # noqa: E402

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
import codec_cloud_models  # noqa: E402
import codec_image  # noqa: E402
import codec_models  # noqa: E402


@pytest.fixture
def warm_env(monkeypatch):
    probes = []
    started = threading.Event()
    release = threading.Event()

    def fake_probe(model, timeout=240.0, base_url=None):
        probes.append((model, base_url))
        started.set()
        release.wait(5)
        return True, "loaded"
    state = {"loaded": None}
    monkeypatch.setattr(codec_cloud_models, "active_entry", lambda c=None: None)
    monkeypatch.setattr(codec_models, "local_server_model",
                        lambda c=None: ("http://localhost:8083/v1", "lmstudio-community/Qwen4"))
    monkeypatch.setattr(codec_models, "pause_live", lambda *a, **k: False)
    monkeypatch.setattr(codec_image, "busy_message", lambda: None)
    monkeypatch.setattr(codec_models, "health_model", lambda base=None, timeout=2.0: state["loaded"])
    monkeypatch.setattr(codec_models, "probe", fake_probe)
    yield types.SimpleNamespace(probes=probes, started=started, release=release, state=state)
    release.set()


def test_warm_loads_a_sleeping_model_once(warm_env):
    assert codec_models.warm_local_model({}) == "warming"
    assert warm_env.started.wait(2)
    assert codec_models.warm_local_model({}) == "warming"     # one probe at a time
    warm_env.release.set()
    end = time.time() + 2
    while not codec_models._WARM_LOCK.acquire(blocking=False):
        assert time.time() < end
    codec_models._WARM_LOCK.release()
    assert warm_env.probes == [("lmstudio-community/Qwen4", "http://localhost:8083/v1")]


def test_warm_does_nothing_when_loaded_cloud_or_image(warm_env, monkeypatch):
    warm_env.state["loaded"] = "lmstudio-community/Qwen4"
    assert codec_models.warm_local_model({}) == "loaded"
    warm_env.state["loaded"] = None
    monkeypatch.setattr(codec_image, "busy_message", lambda: "an image is being made")
    assert codec_models.warm_local_model({}) == "image_job"
    monkeypatch.setattr(codec_models, "pause_live", lambda *a, **k: True)
    assert codec_models.warm_local_model({}) == "paused"
    monkeypatch.setattr(codec_cloud_models, "active_entry", lambda c=None: {"id": "mimo"})
    assert codec_models.warm_local_model({}) == "cloud"
    assert warm_env.probes == []


def test_the_chat_page_asks_for_the_warm_start():
    page = (REPO / "codec_chat.html").read_text()
    assert "fetch('/api/chat/warm',{method:'POST'})" in page
    route = (REPO / "routes" / "chat.py").read_text()
    assert '@router.post("/api/chat/warm")' in route
    assert "asyncio.to_thread(codec_models.warm_local_model)" in route
