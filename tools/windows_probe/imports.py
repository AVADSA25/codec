"""Stage 0 measurement: load every engine file on this machine, each in its own process. Prints what fails."""
import concurrent.futures as cf
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CODE = ("import importlib.util,sys;sys.path.insert(0,sys.argv[1]);sys.path.insert(1,sys.argv[1]+'/skills');"
        "s=importlib.util.spec_from_file_location(sys.argv[3],sys.argv[2]);m=importlib.util.module_from_spec(s);"
        "sys.modules[sys.argv[3]]=m;s.loader.exec_module(m)")


def load(rel):
    name = rel.with_suffix("").as_posix().replace("/", ".")
    name = name.removesuffix(".__init__")
    try:
        p = subprocess.run([sys.executable, "-c", CODE, str(REPO), str(REPO / rel), name], cwd=REPO, timeout=90,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return rel, "TIMEOUT"
    err = (p.stderr.strip().splitlines() or [""])[-1]
    return rel, "" if p.returncode == 0 else f"exit {p.returncode}: {err[:300]}"


files = [p.relative_to(REPO) for p in sorted(REPO.rglob("*.py"))
         if p.relative_to(REPO).parts[0] not in {"tests", "packaging"} and not p.relative_to(REPO).parts[0].startswith(".")
         and "windows_probe" not in p.parts]
with cf.ThreadPoolExecutor(4) as ex:
    res = list(ex.map(load, files))
bad = [(r, e) for r, e in res if e]
print(f"{len(res) - len(bad)} of {len(res)} files load")
for r, e in bad:
    print("FAIL", r.as_posix(), "|", e)
