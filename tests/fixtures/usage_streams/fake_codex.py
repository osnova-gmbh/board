#!/usr/bin/env python3
"""A stand-in `codex app-server`: answers the runner's JSON-RPC and replays a captured notification stream (argv: none; env FIXTURE)."""
import json
import os
import sys
notes = [json.loads(x) for x in open(os.environ["FIXTURE"], encoding="utf-8") if x.strip()]
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    m = req.get("method")
    res = {}
    if m == "thread/start" or m == "thread/resume":
        res = {"thread": {"id": "thr-1"}, "model": os.environ.get("SERVED_MODEL", "")}
    elif m == "turn/start":
        res = {"turn": {"id": "turn-1"}}
    print(json.dumps({"id": req["id"], "result": res}), flush=True)
    if m == "turn/start":
        for n in notes:
            print(json.dumps(n), flush=True)
