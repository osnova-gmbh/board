#!/usr/bin/env python3
"""A stand-in for the claude CLI on a test board (BOARD_CLAUDE). It answers the three kinds of call the board makes:
  thread runs   (--output-format stream-json): reads the message on stdin, acts on FAKE directives, ends with the
                board's closing lines
  decider       (--output-format json, prompt holds "DECISION ENGINE"): complete when the last answer says
                GOAL REACHED: yes, else ask-user
  anything else (--output-format json): an empty note
Directives in a thread's message:
  FAKE_SLEEP=<s>      work that long first
  FAKE_FAIL           the run crashes (exit 1, no result)
  FAKE_ADD=<n>        the result is VALUE=<previous VALUE + n>; the previous VALUE is the last "VALUE=<int>" the
                      run can see in its message (none: it says so and does not reach its goal)
Every call is logged to $FAKE_LOG (one JSON line)."""
import json
import os
import re
import sys
import time
import uuid

args = sys.argv[1:]
streaming = "--input-format" in sys.argv[1:]
stdin = "" if streaming else sys.stdin.read()
fmt = args[args.index("--output-format") + 1] if "--output-format" in args else ""
log = os.environ.get("FAKE_LOG")


def note(kind, **kw):
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.time(), "kind": kind, "cwd": os.getcwd(), **kw}) + "\n")


if "--version" in args:
    print("9.9.9 (fake claude)")
    sys.exit(0)

def answer(text):
    if "FAKE_NOTDONE" in text:
        return ("Reopened: the result is wrong and needs your choice.\n\nDONE: nothing yet\nLEFT: redo the result\n"
                "NEEDS YOU: which variant to use\nGOAL REACHED: no")
    add = re.search(r"FAKE_ADD=(\d+)", text)
    vals = re.findall(r"VALUE=(\d+)", text.split("FAKE_ADD")[0] if add else text)
    if add and vals:
        v = int(vals[-1]) + int(add.group(1))
        return (f"Took VALUE={vals[-1]} from the step before and added {add.group(1)}.\n\nDONE: VALUE={v}\n"
                "LEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes")
    if add:
        return ("I can't see the previous step's result anywhere in my message.\n\nDONE: nothing, no input value\n"
                "LEFT: the previous step's result\nNEEDS YOU: tell me the previous step's result\nGOAL REACHED: no")
    own = re.search(r"FAKE_RESULT=(\S+)", text)
    return (f"Did the step.\n\nDONE: {own.group(1) if own else 'the step'}\nLEFT: nothing\nNEEDS YOU: nothing\n"
            "GOAL REACHED: yes")


def turn(sid, text, uid=None):
    note("run-start", sid=sid, text=text[-3000:])
    if uid:
        print(json.dumps({"type": "user", "isReplay": True, "uuid": uid,
                          "message": {"content": [{"type": "text", "text": text}]}}), flush=True)
    m = re.search(r"FAKE_SLEEP=(\d+)", text)
    if m:
        time.sleep(int(m.group(1)))
    if "FAKE_FAIL" in text:
        note("run-fail", sid=sid)
        print("fake: the step failed", file=sys.stderr, flush=True)
        sys.exit(1)
    body = answer(text)
    note("run-end", sid=sid, answer=body)
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": body}]}}), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": body, "session_id": sid,
                      "total_cost_usd": 0.0, "user_message_uuids": [uid] if uid else []}), flush=True)


if fmt == "stream-json":
    sid = args[args.index("--resume") + 1] if "--resume" in args else str(uuid.uuid4())
    print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}), flush=True)
    if not streaming:
        turn(sid, stdin)
        sys.exit(0)
    for line in sys.stdin:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") != "user":
            continue
        text = "".join(c.get("text", "") for c in (ev.get("message") or {}).get("content") or [] if isinstance(c, dict))
        turn(sid, text, ev.get("uuid"))
    sys.exit(0)

if "DECISION ENGINE" in stdin:
    last = stdin.split("The agent's last answer:")[-1]
    if re.search(r"GOAL REACHED:\s*yes", last):
        out = "DECISION: complete\nREASON: the agent reports its goal reached\nIMPORTANCE: info"
    else:
        out = ("DECISION: ask-user\nREASON: the agent lacks its input\nASK USER: What was the previous result?\n"
               "IMPORTANCE: info")
    note("decider", out=out)
    print(json.dumps({"type": "result", "is_error": False, "result": out, "total_cost_usd": 0.0}))
    sys.exit(0)

note("other", args=args[:12], text=stdin[:300])
print(json.dumps({"type": "result", "is_error": False,
                  "result": json.dumps({"title": "fake note", "subtitle": "", "summary": "", "buttons": []}),
                  "total_cost_usd": 0.0}))
