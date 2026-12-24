"""Stage 0 measurement: does Microsoft's MXC process container start here, and does it hold? Prints results only."""
import json
import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(sys.argv[1])
arm = platform.machine().lower().startswith("arm")
exes = sorted(root.rglob("wxc-exec.exe"), key=lambda p: ("arm" in str(p.relative_to(root)).lower()) != arm)
print("windows", platform.version(), platform.machine(), "admin" if __import__("ctypes").windll.shell32.IsUserAnAdmin() else "user")
print("programs", [str(p.relative_to(root)) for p in exes])
exe = str(exes[0])


def show(title, args, timeout=60):
    try:
        p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        print(f"--- {title}: exit {p.returncode}\nOUT {p.stdout[-1500:]}\nERR {p.stderr[-1500:]}", flush=True)
        return p
    except subprocess.TimeoutExpired:
        print(f"--- {title}: TIMEOUT", flush=True)


show("version", [exe, "--version"])
show("help", [exe, "--help"])
show("probe", [exe, "--probe"])
work = Path(tempfile.mkdtemp(prefix="codec-mxc-"))
allowed, secret = work / "allowed", work / "secret"
allowed.mkdir()
secret.mkdir()
(secret / "key.txt").write_text("SECRET-CONTENT")
(allowed / "in.txt").write_text("hello")
py = sys.executable
pyroot = os.path.dirname(py)


def run(title, command, **over):
    cfg = {"version": "1.0.0", "containment": "processcontainer",
           "process": {"commandLine": command, "timeout": 20000, "cwd": str(allowed)},
           "filesystem": {"readwritePaths": [str(allowed)], "readonlyPaths": [pyroot], "deniedPaths": []},
           "network": {"egress": {"default": "deny"}, "ingress": {"default": "deny", "hostLoopback": "deny"}}}
    cfg.update(over)
    f = work / "cfg.json"
    f.write_text(json.dumps(cfg))
    return show(title, [exe, str(f)])


run("cmd echo", 'cmd.exe /c echo inside')
run("python runs", f'"{py}" -I -c "print(40+2)"')
run("write allowed", f'"{py}" -I -c "open(r\'{allowed}\\out.txt\',\'w\').write(\'x\');print(\'wrote\')"')
run("delete allowed", f'"{py}" -I -c "import os;os.remove(r\'{allowed}\\out.txt\');print(\'deleted\')"')
run("read secret", f'"{py}" -I -c "print(open(r\'{secret}\\key.txt\').read())"')
run("read profile", f'"{py}" -I -c "import os;print(os.listdir(os.path.expanduser(\'~\')))"')
run("write temp root", f'"{py}" -I -c "open(r\'{work}\\esc.txt\',\'w\').write(\'x\');print(\'escaped\')"')
run("network", f'"{py}" -I -c "import socket;s=socket.create_connection((\'1.1.1.1\',443),5);print(\'connected\')"')
run("loopback", f'"{py}" -I -c "import socket;s=socket.create_connection((\'127.0.0.1\',445),5);print(\'connected\')"')
run("child process", f'"{py}" -I -c "import subprocess;print(subprocess.run([\'cmd\',\'/c\',\'echo child\'],capture_output=True,text=True))"')
run("read env", f'"{py}" -I -c "import os;print(sorted(os.environ))"')
run("own env", f'"{py}" -I -c "import os;print(sorted(os.environ))"',
    process={"commandLine": f'"{py}" -I -c "import os;print(sorted(os.environ))"', "timeout": 20000, "cwd": str(allowed),
             "env": [f"SYSTEMROOT={os.environ['SYSTEMROOT']}", f"LOCALAPPDATA={allowed}", f"TEMP={allowed}", f"TMP={allowed}"]})
run("powershell", 'powershell.exe -NoProfile -NonInteractive -Command "Write-Output ps-ok"')
run("start outside", 'cmd.exe /c start "" /b notepad.exe & echo started')
run("webclient", 'powershell.exe -NoProfile -NonInteractive -Command "Test-Path \\\\live.sysinternals.com@SSL\\DavWWWRoot"')
run("time limit", f'"{py}" -I -c "import time;print(1,flush=True);time.sleep(60)"',
    process={"commandLine": f'"{py}" -I -c "import time;time.sleep(60)"', "timeout": 3000, "cwd": str(allowed)})
print("escaped file exists:", (work / "esc.txt").exists())
