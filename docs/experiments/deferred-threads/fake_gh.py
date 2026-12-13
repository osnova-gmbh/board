#!/usr/bin/env python3
"""A stand-in for gh on the test board: `gh pr view N --repo o/r --json ...` answers from prs.json
({"o/r#N": {"state": "OPEN|MERGED|CLOSED", "checks": "SUCCESS|FAILURE|PENDING"}}); everything else fails."""
import json, os, sys
a = sys.argv[1:]
f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "prs.json")
if a[:2] == ["pr", "view"]:
    key = f"{a[a.index('--repo') + 1]}#{a[2]}"
    prs = json.load(open(f)) if os.path.exists(f) else {}
    p = prs.get(key)
    if not p:
        print("no such PR", file=sys.stderr); sys.exit(1)
    roll = [{"conclusion": p["checks"]}] if p.get("checks") not in (None, "PENDING") else [{"status": "IN_PROGRESS"}]
    print(json.dumps({"state": p["state"], "statusCheckRollup": roll})); sys.exit(0)
print("fake gh: not supported", file=sys.stderr); sys.exit(1)
