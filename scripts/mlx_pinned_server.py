"""Start mlx_vlm.server with its model pinned (docs/MODEL-MEMORY-GUARD-DESIGN.md, option B).

mlx_vlm.server loads whatever model a request names. A request naming another model
unloads the loaded one and loads (or downloads) the other in place, and that memory is
not given back: on 17 Nov 2026 eight such swaps took the server from 20 GB to 88 GB.
This wrapper makes the server refuse those requests with HTTP 409 instead. The model it
serves is the --model the launcher passes; every other argument goes to mlx_vlm as is.

It relies on mlx_vlm 0.6.13 internals: the routes reach get_cached_model through the
mlx_vlm.server package attribute (app._protocol_deps). It proves that at start with a
probe that loads nothing. If the probe fails (a newer mlx_vlm), it runs mlx_vlm unpinned
and says so on stderr: refusing to start would leave CODEC with no local model.

Model sleep (docs/MODEL-SLEEP-DESIGN.md): with env MODEL_IDLE_UNLOAD_MIN set above 0, the
model leaves memory after that many minutes with no request, and the next request loads it
again. The process keeps running and keeps answering GET /health and GET /v1/models. Only
POST requests count as use. POST /codec/sleep (this Mac only) unloads at once once nothing is
in flight, for an image job. Unset or 0: none of this is installed.

Run by scripts/start_model_server.sh with the model server's own Python. Standard
library only, apart from mlx_vlm and the FastAPI it brings.
"""
import asyncio
import os
import sys
import threading
import time

# Model kinds the pinned model may be asked for. Any other kind (image, audio, embedding)
# would load a second model, or a second copy of this one, in another cache group.
ALLOWED_KINDS = ("auto", "text_generation")
REFUSAL = ("This server holds one model and does not load another. Ask for the model "
           "it serves (GET /v1/models).")
_PROBE_ID = "codec-pin-probe"
_PROTOCOL_MODULES = ("openai", "anthropic", "audio")


def model_arg(argv):
    """The value of --model in an argv list, or None."""
    for i, arg in enumerate(argv):
        if arg == "--model" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--model="):
            return arg.split("=", 1)[1]
    return None


def make_pinned(original, pinned, http_error):
    """get_cached_model that serves only `pinned` as a text model and refuses the rest."""
    def pinned_get_cached_model(model_path, *args, **kwargs):
        if model_path != pinned or kwargs.get("model_kind", "auto") not in ALLOWED_KINDS:
            raise http_error(status_code=409, detail=REFUSAL)
        return original(model_path, *args, **kwargs)
    pinned_get_cached_model.codec_pinned = True
    return pinned_get_cached_model


def install(package, app_module, pinned, http_error, protocol_modules=()):
    """Pin `package.get_cached_model` to `pinned`. Returns "" when the pin is active,
    else a reason code, with the package left exactly as it was."""
    if not pinned:
        return "no_model"
    original = getattr(package, "get_cached_model", None)
    via = getattr(getattr(app_module, "_protocol_deps", None), "get_cached_model", None)
    if not callable(original) or not callable(via):
        return "internals_changed"
    # The routes hold deps.get_cached_model; it must be the lambda that looks the
    # package attribute up on every call, or a patch of the package would not reach them.
    for mod in protocol_modules:
        held = getattr(mod, "get_cached_model", via)
        if held is not via:
            return "internals_changed"
    seen = []

    def probe(*args, **kwargs):
        seen.append(args[:1])
        return None, None, None

    package.get_cached_model = probe
    try:
        via(_PROBE_ID)
    except Exception:
        seen.append("error")
    finally:
        package.get_cached_model = original
    if seen != [(_PROBE_ID,)]:
        return "internals_changed"
    package.get_cached_model = make_pinned(original, pinned, http_error)
    return ""


# -- model sleep (docs/MODEL-SLEEP-DESIGN.md) ------------------------------------------
IDLE_ENV = "MODEL_IDLE_UNLOAD_MIN"
SLEEP_PATH = "/codec/sleep"
CHECK_EVERY_S = 30.0
_NOT_USE = ("/unload", SLEEP_PATH)       # POSTs that never count as use
_LOOPBACK = ("127.0.0.1", "::1", "localhost")


def _say(msg):
    print(f"mlx_pinned_server: {msg}", file=sys.stderr, flush=True)


def idle_minutes(env=None):
    """Minutes of no use before the model sleeps, from MODEL_IDLE_UNLOAD_MIN.
    0 = off (unset, empty, 0, negative or not a number). Clamped to 1..1440."""
    raw = (os.environ if env is None else env).get(IDLE_ENV, "")
    try:
        value = float(str(raw).strip() or 0)
    except ValueError:
        return 0.0
    if value != value or value <= 0:     # NaN or off
        return 0.0
    return min(max(value, 1.0), 1440.0)


class Sleeper:
    """When to drop the model. Callers give it the server's own functions:
    loaded() -> bool, unload() -> bool, busy() -> bool (a start-up preload runs),
    and load_lock (mlx_vlm's model load lock: held while a model loads)."""

    def __init__(self, idle_s, loaded, unload, busy, load_lock, clock=time.monotonic, say=_say):
        self.idle_s = float(idle_s)
        self._loaded, self._unload, self._busy = loaded, unload, busy
        self._load_lock, self._clock, self._say = load_lock, clock, say
        self._lock = threading.Lock()
        self._awake = threading.Event()  # clear while an unload runs
        self._awake.set()
        self.in_flight = 0
        self.last_use = clock()

    # requests -------------------------------------------------------------------------
    def begin(self):
        """A request starts. True when it must wait for an unload in progress."""
        with self._lock:
            self.in_flight += 1
            self.last_use = self._clock()
            return not self._awake.is_set()

    def wait_awake(self, timeout=120.0):
        return self._awake.wait(timeout)

    def end(self):
        with self._lock:
            self.in_flight = max(0, self.in_flight - 1)
            self.last_use = self._clock()

    # unloading ------------------------------------------------------------------------
    def _try_unload(self, why):
        """Unload now if nothing is in flight and no load runs. Returns a status code."""
        with self._lock:
            if self.in_flight:
                return "busy"
            if self._busy() or not self._load_lock.acquire(blocking=False):
                return "loading"
            self._awake.clear()
        try:
            if not self._loaded():
                return "not_loaded"
            t0 = self._clock()
            done = bool(self._unload())
            if done:
                self._say(f"model unloaded ({why}) in {self._clock() - t0:.1f}s")
            return "unloaded" if done else "not_loaded"
        except Exception as e:  # never take the server down over a sleep
            self._say(f"model unload failed ({type(e).__name__})")
            return "error"
        finally:
            self._load_lock.release()
            self._awake.set()

    def tick(self):
        """One check of the idle timer. Returns a status code, "" when not due."""
        with self._lock:
            idle = self._clock() - self.last_use
            due = self.in_flight == 0 and idle >= self.idle_s
        if not due or not self._loaded():
            return ""
        return self._try_unload(f"{idle / 60:.0f} min idle")

    def sleep_now(self, wait_s=30.0, step=0.25):
        """Unload as soon as nothing is in flight, waiting at most wait_s."""
        deadline = self._clock() + max(0.0, float(wait_s))
        while True:
            status = self._try_unload("asked")
            if status not in ("busy", "loading") or self._clock() >= deadline:
                return status
            time.sleep(step)

    def run(self, every=CHECK_EVERY_S):
        while True:
            time.sleep(every)
            try:
                self.tick()
            except Exception as e:
                self._say(f"idle check failed ({type(e).__name__})")


class ActivityMiddleware:
    """Pure ASGI: counts POST requests in flight (a stream counts until it ends) and makes
    a request that arrives during an unload wait for it, then go on (mlx_vlm reloads)."""

    def __init__(self, app, sleeper):
        self.app = app
        self.sleeper = sleeper

    async def __call__(self, scope, receive, send):
        if (scope.get("type") != "http" or scope.get("method") != "POST"
                or scope.get("path") in _NOT_USE):
            return await self.app(scope, receive, send)
        if self.sleeper.begin():
            await asyncio.to_thread(self.sleeper.wait_awake)
        try:
            await self.app(scope, receive, send)
        finally:
            self.sleeper.end()


def install_sleep(app_module, minutes, json_response=None):
    """Install the idle sleep on mlx_vlm's app. Returns (sleeper, "") when active,
    else (None, reason code) with nothing installed."""
    if minutes <= 0:
        return None, "off"
    app = getattr(app_module, "app", None)
    unload = getattr(app_module, "unload_model_sync", None)
    registry = getattr(app_module, "_model_cache_registry", None)
    load_lock = getattr(app_module, "_model_load_lock", None)
    runtime = getattr(app_module, "runtime", None)
    if (not callable(getattr(app, "add_middleware", None))
            or not callable(getattr(app, "add_api_route", None))
            or not callable(unload) or not callable(registry)
            or not callable(getattr(load_lock, "acquire", None))
            or not hasattr(runtime, "preload_in_progress")):
        return None, "internals_changed"

    def loaded():
        return bool(list(registry().items()))

    sleeper = Sleeper(minutes * 60.0, loaded, unload,
                      lambda: bool(getattr(runtime, "preload_in_progress", False)), load_lock)

    async def sleep_route(request):
        client = getattr(getattr(request, "client", None), "host", "")
        if client not in _LOOPBACK:
            body, code = {"status": "refused"}, 403
        else:
            status = await asyncio.to_thread(sleeper.sleep_now)
            body, code = {"status": status}, 200
        return json_response(body, status_code=code) if json_response else body

    try:  # FastAPI reads the annotation to pass the request object
        from fastapi import Request
        sleep_route.__annotations__["request"] = Request
    except ImportError:
        pass
    app.add_middleware(ActivityMiddleware, sleeper=sleeper)
    app.add_api_route(SLEEP_PATH, sleep_route, methods=["POST"], include_in_schema=False)
    threading.Thread(target=sleeper.run, daemon=True, name="codec-model-sleep").start()
    return sleeper, ""


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    reason = "import_failed"
    try:
        import importlib

        import mlx_vlm.server as package
        from fastapi import HTTPException
        # The module, not `mlx_vlm.server.app`'s attribute: the package re-exports the
        # FastAPI object under that name.
        app_module = importlib.import_module("mlx_vlm.server.app")
        mods = []
        for name in _PROTOCOL_MODULES:
            try:
                mods.append(importlib.import_module(f"mlx_vlm.server.{name}"))
            except ImportError:
                pass
        reason = install(package, app_module, model_arg(argv), HTTPException, mods)
    except Exception as e:  # never refuse to start over the pin
        reason = f"import_failed ({type(e).__name__})"
    if reason:
        print(f"mlx_pinned_server: model pin NOT active ({reason}); running mlx_vlm unpinned",
              file=sys.stderr, flush=True)
    else:
        print("mlx_pinned_server: model pinned; a request naming another model gets 409",
              file=sys.stderr, flush=True)
    minutes = idle_minutes()
    if minutes > 0:
        try:
            import importlib

            from fastapi.responses import JSONResponse
            _, why = install_sleep(importlib.import_module("mlx_vlm.server.app"), minutes,
                                   JSONResponse)
        except Exception as e:  # never refuse to start over the sleep
            why = f"import_failed ({type(e).__name__})"
        _say(f"model sleeps after {minutes:g} min with no request" if not why
             else f"model sleep NOT active ({why})")
    from mlx_vlm.server.cli import main as cli_main
    sys.argv = ["mlx_vlm.server"] + argv
    cli_main()


if __name__ == "__main__":
    main()
