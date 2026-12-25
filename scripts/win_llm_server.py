"""The service of the model that runs on a Windows PC itself: starts llama-server.exe and ends it with itself.

It has nothing to do, and ends, until the user downloads that model and chooses it (codec_win_llm.py).
"""
import contextlib
import os
import subprocess
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import codec_config
import codec_win
import codec_win_llm
import codec_win_supervisor


def main() -> int:
    if codec_win_llm.missing() or not codec_win_llm.chosen(codec_config.load_config()):
        print("The model of this PC is not in use.", flush=True)
        return 0                                     # the supervisor looks again later
    why = codec_win_llm.cannot()
    if why:
        print(why, flush=True)
        return 0
    end_with_me = codec_win_supervisor._job()        # however this program ends, llama-server ends with it
    proc = subprocess.Popen(codec_win_llm.command(), cwd=codec_win_llm.FOLDER, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=codec_win.NO_WINDOW)
    end_with_me(proc)
    print(f"[model] {codec_win_llm.MODEL_ID} on http://127.0.0.1:8083, llama-server is process {proc.pid}", flush=True)
    code = 0
    with contextlib.suppress(KeyboardInterrupt):
        code = proc.wait()
        print(f"[model] llama-server ended with code {code}", flush=True)
        code = 1
    proc.kill()
    return code


if __name__ == "__main__":
    sys.exit(main())
