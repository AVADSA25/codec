"""The log check of the Windows end-to-end run (packaging/windows/verify/end_to_end.py): what counts as an error."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "_t_end_to_end", Path(__file__).resolve().parents[1] / "packaging" / "windows" / "verify" / "end_to_end.py")
e2e = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(e2e)

START, STOP = "INFO:     Started server process [2]", "INFO:     Shutting down"
CLOSED = ["Traceback (most recent call last):", '  File "h11/_state.py", line 309, in _fire', "    raise LocalProtocolError(",
          "h11._util.LocalProtocolError: can't handle event type Response when role=SERVER and state=CLOSED"]
OTHER = ["Traceback (most recent call last):", '  File "routes/chat.py", line 1, in x', "KeyError: 'answer'"]


def test_a_page_that_still_waits_while_the_server_closes_is_no_error():
    assert e2e.faults([START, STOP, "ERROR:    Exception in ASGI application", *CLOSED, "INFO:     Waiting", START]) == []


@pytest.mark.parametrize("lines, error", [
    ([START, *CLOSED], CLOSED),                  # while the server runs
    ([STOP, START, *CLOSED], CLOSED),            # after it has started again
    ([START, STOP, *OTHER], OTHER),              # any other error while it closes
    ([START, STOP, *OTHER[:2]], OTHER[:2]),      # a trace that is cut off
    ([START, STOP, "OSError: [WinError 5] Access is denied"], ["OSError: [WinError 5] Access is denied"]),
    ([START, "ModuleNotFoundError: No module named 'x'"], ["ModuleNotFoundError: No module named 'x'"]),
])
def test_everything_else_counts_with_its_whole_trace(lines, error):
    assert e2e.faults(lines) == [error]


def test_two_errors_are_two():
    assert e2e.faults([START, *OTHER, "INFO: fine", STOP, *CLOSED, *OTHER]) == [OTHER, OTHER]
