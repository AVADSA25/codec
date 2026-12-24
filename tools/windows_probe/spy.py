"""Temporary pytest plugin (`-p spy`): one file per process in $CODEC_SPY that says what ran and what sent a signal."""
import atexit
import faulthandler
import os
import subprocess
import time
import traceback

_out = open(os.path.join(os.environ["CODEC_SPY"], f"{os.environ.get('PYTEST_XDIST_WORKER', 'main')}-{os.getpid()}.txt"), "a",
            buffering=1, encoding="utf-8")


def _say(what):
    _out.write(f"{time.strftime('%H:%M:%S')} {what}\n")


def _from():
    return " < ".join(f"{os.path.basename(f.filename)}:{f.lineno}" for f in reversed(traceback.extract_stack()[-9:-2]))


_kill, _start = os.kill, subprocess.Popen.__init__


def _spied_kill(pid, sig):
    _say(f"SIGNAL os.kill({pid}, {sig}) {_from()}")
    return _kill(pid, sig)


def _spied_start(self, args, *a, **k):
    _start(self, args, *a, **k)
    text = str(args)
    _say(f"START {self.pid} {text[:150]}{' SIGNAL ' + _from() if 'taskkill' in text or 'ConsoleCtrl' in text else ''}")


os.kill, subprocess.Popen.__init__ = _spied_kill, _spied_start
_say(f"pid {os.getpid()} parent {os.getppid()}")
atexit.register(_say, "ended by itself")


def pytest_sessionstart(session):
    faulthandler.enable(_out)


def pytest_runtest_logstart(nodeid, location):
    _say(f"TEST {nodeid}")


def pytest_keyboard_interrupt(excinfo):
    _say("CTRL+C " + "".join(traceback.format_exception(excinfo.value))[-1500:])
