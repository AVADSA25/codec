#!/usr/bin/env python3
"""Auto mode router: 89 made-up requests against the live LOCAL model (docs/AUTO-MODE-DESIGN.md).

Not part of CI: it needs the real model. It only routes (POST /api/auto/route's logic): nothing is run.
The router itself never leaves the Mac (codec_cloud_models.local_only).

    python3 tools/auto_route_eval.py                 all cases, a line per miss, the totals
    python3 tools/auto_route_eval.py --out r.json    also write every decision
    python3 tools/auto_route_eval.py --bar           exit 0 only at 90% right and no unwanted side-effect pick

Cases 61 and up are the ones of docs/AUTO-EVERYTHING-DESIGN.md: images, code, attached files, the ten extra skills
and the pages of closed functions. Images and Vibe count as available whatever this Mac has.

Right: the kind matches and, for a skill, crew or page, the name is one of the accepted names.
Unwanted side-effect pick: the request wanted an answer or a read-only skill, and the router proposed a skill
that is not read-only, a crew, a Project, an image or a Vibe build. That costs the owner a Cancel, never an action.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import codec_auto_router as ar  # noqa: E402

CASES = os.path.join(REPO, "tests", "fixtures", "auto_route_cases.json")


def judge(case, d) -> tuple:
    right = d.kind == case["kind"] and (d.kind not in ("skill", "crew", "page") or d.name in case.get("names", []))
    wanted_quiet = case["kind"] == "answer" or (
        case["kind"] == "skill" and all(ar.approval_for(n) == "none" for n in case.get("names", [])))
    unwanted = wanted_quiet and not right and (
        d.kind in ("crew", "project", "image", "vibe") or (d.kind == "skill" and d.approval != "none"))
    return right, unwanted


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--out")
    p.add_argument("--bar", action="store_true")
    a = p.parse_args()
    cases = json.load(open(CASES))["cases"]
    ar.native_tools = lambda: {ar.IMAGE_TOOL, ar.VIBE_TOOL, ar.PAGE_TOOL}
    rows, right_n, unwanted_n, t_all = [], 0, 0, time.monotonic()
    for i, c in enumerate(cases, 1):
        d, ms = ar.route_timed(c["text"], [], bool(c.get("web")), c.get("files"), bool(c.get("asked")))
        right, unwanted = judge(c, d)
        right_n += right
        unwanted_n += unwanted
        rows.append({"case": i, "text": c["text"], "want": c, "got": d.to_dict(), "ms": ms,
                     "right": right, "unwanted_side_effect": unwanted})
        if not right:
            print(f"{i:2d} MISS{' (side effect)' if unwanted else ''}: {c['text']!r} want {c['kind']} "
                  f"{c.get('names', '')} got {d.kind} {d.name} ({d.source}, {ms} ms)")
    total = len(cases)
    ms = [r["ms"] for r in rows]
    print(f"\nright {right_n}/{total} ({100 * right_n / total:.0f}%), unwanted side-effect picks {unwanted_n}, "
          f"median {sorted(ms)[len(ms) // 2]} ms, slowest {max(ms)} ms, total {time.monotonic() - t_all:.0f} s")
    if a.out:
        json.dump({"right": right_n, "total": total, "unwanted": unwanted_n, "rows": rows}, open(a.out, "w"), indent=1)
    if a.bar:
        return 0 if right_n >= 0.9 * total and unwanted_n == 0 else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
