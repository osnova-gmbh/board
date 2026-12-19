#!/usr/bin/env python3
"""A stand-in `agy acp --stdio`: answers the cloud runner's requests and replays a captured turn (env FIXTURE: a usage_update
notification line, then the session/prompt result line)."""
import json
import os
import sys
note, result = [json.loads(x) for x in open(os.environ["FIXTURE"], encoding="utf-8") if x.strip()]
sid = os.environ["SID"]
note["params"]["sessionId"] = sid
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    res = {}
    if req["method"] == "session/load":
        res = {"configOptions": []}
    elif req["method"] == "session/prompt":
        print(json.dumps({"method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "done"}}}}), flush=True)
        print(json.dumps(note), flush=True)
        res = result
    print(json.dumps({"id": req["id"], "result": res}), flush=True)
