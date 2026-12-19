"""A stand-in for the Claude Code CLI, for end-to-end checks of continuity on a test board (tests/continuity_e2e.py).
No Claude account is used: the usage limit is faked here, at the CLI's own output, with the lines Claude Code prints
when the account is out (taken from a real run on 12 Dec 2026, ids and costs left out).

Control file: env FAKE_CLAUDE_CTL, JSON, read at every call (the check changes it while the board runs):
  limit_from, limit_until   epoch seconds: between them every call ends at the usage limit, as Claude Code does
  notice                    the limit's text ("You've hit your 5-hour limit · resets 4:37pm (Europe/Berlin)")
  dir                       where the fake keeps its records: calls.jsonl (every call, its prompt) and the
                            simulated cloud sessions (cloud-<trigger>.json)
What a call does when the account is in:
  stream-json run (the board's agent run, via steer_runner.py): appends "claude" to engines.txt in its folder when the
      message names engines.txt, says "tick n" every 3 s for N seconds when the message says FAKE-SLOW N, and answers
      with the board's closing lines
  --output-format json (the decision engine, summaries): a short fixed answer
  --allowedTools RemoteTrigger (cloud_runner.py's helper): the RemoteTrigger call it asks for, against a simulated
      cloud session (create, list_runs, get_run_log)
  --cloud <session> (cloud_runner.py's send): the message goes into the simulated session, which works on it as above
"""
import datetime
import json
import os
import pathlib
import re
import sys
import time
import uuid

sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
CTL = pathlib.Path(os.environ.get("FAKE_CLAUDE_CTL") or "fake-claude.json")
CLOSING = ("DONE: {done}\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes\nCHECKPOINT: none\n"
           "OPTION: Check the file | Show me engines.txt")


def ctl():
    try:
        return json.loads(CTL.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def limited(c):
    return float(c.get("limit_from") or 0) <= time.time() < float(c.get("limit_until") or 0)


def out(ev):
    sys.stdout.write(json.dumps(ev, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def record(c, kind, text, **extra):
    d = pathlib.Path(c.get("dir") or ".")
    try:
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "calls.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.time(), "kind": kind, "limited": limited(c), "cwd": os.getcwd(),
                                "text": text, **extra}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def arg(name):
    a = sys.argv[1:]
    return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else None


def limit_lines(c, sid, mid=""):
    """What Claude Code prints when the account is out: a synthetic assistant message and an error result (12 Dec)."""
    notice = c.get("notice") or "You've hit your 5-hour limit · resets 4:30am (Europe/Berlin)"
    api = {"error": "rate_limit", "is_api_error_message": True, "api_error_status": 429, "api_error": "usage_limit_reached"}
    out({"type": "assistant", "message": {"model": "<synthetic>", "role": "assistant", "stop_reason": "stop_sequence",
                                          "type": "message", "content": [{"type": "text", "text": notice}]},
         "parent_tool_use_id": None, "session_id": sid, **api})
    out({"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "duration_ms": 900,
         "stop_reason": "stop_sequence", "terminal_reason": "api_error", "api_error_status": 429,
         "api_error_type": "rate_limit_error", "api_error": "usage_limit_reached", "result": notice,
         "session_id": sid, "total_cost_usd": 0.0, "user_message_uuids": [mid] if mid else []})


def work(text, cwd, say):
    """The fake's own work on a message: engines.txt, FAKE-SLOW. Returns the answer's first line."""
    slow = re.search(r"FAKE-SLOW (\d+)", text)
    if slow:
        end, n = time.time() + int(slow.group(1)), 0
        while time.time() < end:
            n += 1
            say(f"tick {n}")
            time.sleep(3)
    if "engines.txt" in text:
        line = re.search(r"line '([^']+)'", text)
        with open(pathlib.Path(cwd) / "engines.txt", "a", encoding="utf-8") as f:
            f.write((line.group(1) if line else "claude") + "\n")
        return "Appended the line to engines.txt."
    return "Done." + (f" Ticked for {slow.group(1)} s." if slow else "")


# ---- the board's agent run: stream-json in and out ------------------------------------------------------------------

def stream_run(c):
    sid = arg("--resume") or "fake-" + uuid.uuid4().hex[:12]
    streamed = "--input-format" in sys.argv
    first = sys.stdin.readline() if streamed else sys.stdin.read()
    m: dict = {}
    try:
        m = json.loads(first) if streamed else {}
        text = "".join(x.get("text", "") for x in m["message"]["content"] if isinstance(x, dict))
        mid = m.get("uuid") or ""
    except (ValueError, KeyError, TypeError):
        text, mid = first, ""
    record(c, "run", text, resume=arg("--resume") or "", model=arg("--model") or "")
    out({"type": "system", "subtype": "init", "session_id": sid, "pid": os.getpid(), "model": arg("--model") or ""})
    if limited(c):
        limit_lines(c, sid, mid)
    else:
        if mid:
            out({"type": "user", "isReplay": True, "uuid": mid, "message": m.get("message")})

        def say(s):
            out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": s}]},
                 "session_id": sid})
        done = work(text, os.getcwd(), say)
        out({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "session_id": sid,
             "result": done + "\n\n" + CLOSING.format(done=done), "total_cost_usd": 0.0,
             "user_message_uuids": [mid] if mid else []})
    for _ in sys.stdin:          # like Claude Code: after its result it waits until the runner closes stdin
        pass


# ---- one-shot calls: --output-format json ---------------------------------------------------------------------------

def json_call(c):
    text = arg("-p") or ""
    if not text or text.startswith("-"):
        text = sys.stdin.read() if not sys.stdin.isatty() else ""
    record(c, "json", text[:4000])
    if limited(c):
        out({"type": "result", "subtype": "success", "is_error": True, "result": c.get("notice") or "limit",
             "api_error": "usage_limit_reached", "total_cost_usd": 0.0})
        return
    answer = ("DECISION: park\nREASON: the end-to-end check decides nothing more\nWAITS FOR: your inspection of the result" if "DECISION" in text
              else "the agent finished its step.")
    if all(field in text for field in ('"title"', '"subtitle"', '"summary"', '"buttons"')):
        answer = json.dumps({"title": "Checked the result", "subtitle": "The controlled provider completed its step.",
                             "summary": "Task: check the result.\nDone.", "open": "", "buttons": []})
    out({"type": "result", "subtype": "success", "is_error": False, "result": answer, "total_cost_usd": 0.0,
         "session_id": "fake-json"})


# ---- the cloud: a simulated session behind RemoteTrigger and --cloud -------------------------------------------------

def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def session_file(c, sid):
    return pathlib.Path(c.get("dir") or ".") / f"cloud-{sid}.json"


def load_session(c, sid):
    try:
        return json.loads(session_file(c, sid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"events": []}


def save_session(c, sid, s):
    session_file(c, sid).write_text(json.dumps(s), encoding="utf-8")


def plan_turn(c, sid, text, start):
    """The simulated session's turn on a message: its lines, each at the time it happens."""
    s = load_session(c, sid)
    ev = s["events"]
    ev.append([start, "user", text.splitlines()[0][:200] if text else ""])
    t = start + 2
    slow = re.search(r"FAKE-SLOW (\d+)", text)
    n = 0
    while slow and t < start + 2 + int(slow.group(1)):
        n += 1
        ev.append([t, "assistant", f"tick {n}"])
        t += 3
    ev.append([start + 1, "tool_use Bash", json.dumps({"command": f"git checkout -b {c.get('branch') or 'e2e/cloud-work'}"})])
    ev.append([start + 1.1, "tool_result", "Switched to a new branch"])
    ev.append([t, "tool_use Bash", json.dumps({"command": "echo working"})])
    ev.append([t + 1, "tool_result", "working"])
    ev.append([t + 1.5, "tool_use Bash", json.dumps({"command": f"git push origin {c.get('branch') or 'e2e/cloud-work'}"})])
    ev.append([t + 1.6, "tool_result", "pushed"])
    done = "Done in the cloud session." + (f" Ticked for {slow.group(1)} s." if slow else "")
    ev.append([t + 2, "assistant", done])
    ev.append([t + 3, "result", f"success is_error=false — {done}"])
    save_session(c, sid, s)


def helper_call(c):
    ask = arg("-p") or ""
    m = re.search(r"field\):\n(.*)\nThen reply", ask, re.S)
    inp = json.loads(m.group(1)) if m else {}
    record(c, "cloud-helper", json.dumps(inp)[:2000], action=inp.get("action"))
    out({"type": "system", "subtype": "init", "session_id": "fake-helper"})
    if limited(c):
        limit_lines(c, "fake-helper")
        return
    action, now = inp.get("action"), time.time()
    if action == "create":
        trig = "trig_" + uuid.uuid4().hex[:10]
        sid = "session_" + trig.split("_", 1)[1]
        save_session(c, sid, {"events": [[now + 3, "assistant", "ready"], [now + 4, "result", "success is_error=false — ready"]]})
        body = "HTTP 200\n" + json.dumps({"trigger": {"id": trig}})
    elif action == "list_runs":
        rid = str(inp.get("trigger_id") or "").split("_", 1)[-1]
        body = "HTTP 200\n" + json.dumps({"data": [{"id": "run_" + rid, "url": "https://claude.ai/code/session_" + rid}]})
    elif action == "get_run_log":
        lines = [f"[{iso(at)}] {kind}: {text}" for at, kind, text in load_session(c, inp.get("session_id")).get("events", [])
                 if at <= now]
        body = "HTTP 200\n" + json.dumps({"next_cursor": None}) + "\n" + "\n".join(lines)
    else:
        body = "HTTP 400\n" + json.dumps({"error": f"unknown action {action}"})
    out({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_fake", "name": "RemoteTrigger", "input": inp}]}})
    out({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_fake", "content": [{"type": "text", "text": body}]}]}})
    out({"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0.0})


def cloud_send(c):
    sid, text = arg("--cloud"), arg("-p") or ""
    record(c, "cloud-send", text[:4000], session=sid)
    if limited(c):
        print(json.dumps({"ok": False, "error": c.get("notice") or "limit"}))
        return
    plan_turn(c, sid, text, time.time())
    print(json.dumps({"ok": True, "session": sid}))


def main():
    c = ctl()
    a = sys.argv[1:]
    if "--cloud" in a:
        cloud_send(c)
    elif "RemoteTrigger" in a:
        helper_call(c)
    elif "stream-json" in a:
        stream_run(c)
    elif "--version" in a:
        print("2.9.0 (Claude Code, fake)")
    else:
        json_call(c)


if __name__ == "__main__":
    main()
