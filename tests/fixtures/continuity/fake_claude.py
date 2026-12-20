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
  --allowedTools RemoteTrigger (cloud_runner.py's helper): the RemoteTrigger call(s) it asks for (one JSON input per
      line: the shared read broker asks for several in one run), against a simulated cloud session (create, list_runs,
      get_run_log); every call is a "cloud-helper" record, with the helper run's id as "batch". Control "drop_read":
      {"session", "after", "times"} leaves out `times` get_run_log calls for that session after the first `after`; several calls come as one message of parallel tool_use
      blocks
  --cloud <session> (cloud_runner.py's send): the message goes into the simulated session, which works on it as above
The simulated session's log reads like the real get_run_log: each event on one line (its white space one space each),
cut with "… [+N chars]" after as many characters as the real one keeps for its kind (LOG_CUTS: assistant text 2,000,
a user message 1,000, a tool output 400, a tool call 300; counted in a real session's log on 19 Dec 2026). A message
with FAKE-LONG N gets an answer of about N characters, in lines, that ends with a MERGE REQUEST line; the session
keeps its answers in a Claude Code transcript of its own (<dir>/home/.claude/projects), and a message holding
cloud_runner's BOARD_PART command is worked on as a model would: the command runs (this interpreter, that home) once
per part, or once per k a follow-up names. Control "fetch": "ignore" makes the session answer without running it,
"drop" leaves the last part out every time, "drop-once" only the first time, "garble" changes a character of the
first part, "loop" prints every part in one Bash call (one tool output), "lost-once" lets the first ask go unanswered (no event,
no result), "lost-always" never answers one, "env-once" answers the first with the cloud's "Too many tasks at once" sandbox error, the later asks as usual. A message that says it is part k of n of a
longer one is answered "part k kept.". Control "send_fail": N makes the first N sends fail on the way ("read
ECONNRESET"); with "send_fail_arrives": true the message still goes into the session. Control "arrive_cut": N keeps
only the first N characters of every message that goes into the session. Every message that went into a session is
in <dir>/inbox-<session>.jsonl, whole.
"""
import datetime
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import time
import uuid

sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
CTL = pathlib.Path(os.environ.get("FAKE_CLAUDE_CTL") or "fake-claude.json")
LOG_CUT = 2000                    # get_run_log's cut of assistant text (Dec 2026: answers end at 2,013-2,049 characters)
LOG_CUTS = {"assistant": LOG_CUT, "user": 1000, "result-text": 1000, "tool_result": 400, "tool_use": 300}
CUT_MARK = re.compile(r"… \[\+\d+ chars\]$")
MERGE_LINE = "MERGE REQUEST: osnova-gmbh/board#42 " + "0123456789abcdef" * 2 + "01234567"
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
    if "DECISION" in text:
        answer = "DECISION: park\nREASON: the end-to-end check decides nothing more\nWAITS FOR: your inspection of the result"
    elif "Reply with JSON only" in text:
        answer = json.dumps({"title": "Done", "subtitle": "The agent finished its step.",
                             "summary": "Task: complete the test request.\nThe agent finished its step.",
                             "open": "", "buttons": []})
    else:
        answer = "the agent finished its step."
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


def home(c):
    return pathlib.Path(c.get("dir") or ".") / "home"


def transcribe(c, sid, at, text):
    """The session's own Claude Code transcript: one assistant entry, as Claude Code writes it."""
    d = home(c) / ".claude" / "projects" / "-home-user-repo"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{sid}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "assistant", "timestamp": iso(at), "sessionId": sid, "uuid": str(uuid.uuid4()),
                            "message": {"id": "msg_" + uuid.uuid4().hex[:12], "role": "assistant", "model": "claude-opus-5-5",
                                        "content": [{"type": "text", "text": text}]}}) + "\n")


def long_answer(n):
    """An answer of about n characters in paragraphs and lines, ending with a MERGE REQUEST line."""
    paras, i = [], 0
    while sum(len(p) + 2 for p in paras) < n - len(MERGE_LINE) - 60:
        i += 1
        paras.append(f"Part {i}: checked the store module, step {i} of the plan.\n- tests for step {i} pass\n- "
                     f"nothing left for step {i}; the next one ü starts from its own branch.")
    return "\n\n".join(paras) + "\n\nDONE: the work above.\n" + MERGE_LINE


def noisy_answer(n):
    """An answer of about n characters that compresses little (checksums in lines), ending with a MERGE REQUEST line."""
    import hashlib
    rows, i = [], 0
    while sum(len(r) + 1 for r in rows) < n - len(MERGE_LINE) - 1:
        i += 1
        rows.append(f"{i:04d} {hashlib.sha256(str(i).encode()).hexdigest()} ok")
    return "\n".join(rows) + "\n" + MERGE_LINE


def run_part(c, command, k):
    """What one Bash call of the BOARD_PART command prints, with k for its 0: the script runs here, in the home."""
    first, _, rest = command.partition("\n")
    script = rest.rsplit("\nEOF", 1)[0]
    args = shlex.split(first.split("<<", 1)[0])[2:]
    args[1] = str(k)
    env = dict(os.environ, HOME=str(home(c)), USERPROFILE=str(home(c)))
    p = subprocess.run([sys.executable, "-I", "-", *args], input=script, capture_output=True, text=True,
                       encoding="utf-8", env=env, timeout=60)
    return (p.stdout + p.stderr).strip()


def plan_fetch(c, sid, text, start):
    """The session's turn on cloud_runner's request for the rest of an answer: the command once per part (or once per
    k the follow-up names)."""
    s = load_session(c, sid)
    ev = s["events"]
    ev.append([start, "user", text])
    command = text[text.index("python3 - "):]
    t = start + 1
    mode = c.get("fetch")
    if mode == "lost-always" or (mode in ("lost-once", "env-once") and not s.get("lost")):
        s["lost"] = True                            # the first ask never runs: the session says nothing (lost-once),
        if mode == "env-once":                      # or the cloud refuses the sandbox for it (env-once); no result
            ev.append([t, "env[error]", "Too many tasks at once. Try again in a few minutes."])
        save_session(c, sid, s)
        return
    named = re.search(r"these k values: ([\d, ]+)", text)
    if mode != "ignore":
        if named:
            ks = [int(x) for x in named.group(1).replace(",", " ").split()]
        else:
            out0 = run_part(c, command, 0)
            m = re.search(r" 0/(\d+) ", out0)
            ks = list(range(int(m.group(1)) if m else 1))
        if mode == "drop" and not named and len(ks) > 1:
            s["never"] = ks.pop()                   # this part never comes, however often it is asked for
        elif mode == "drop":
            ks = [k for k in ks if k != s.get("never")]
        elif mode == "drop-once" and not s.get("dropped") and len(ks) > 1:
            ks = ks[:-1]
            s["dropped"] = True
        outs = [run_part(c, command, k) for k in ks]
        if mode == "garble" and outs and not named:
            g = outs[0]
            outs[0] = g[:-10] + ("A" if g[-10] != "A" else "B") + g[-9:]
        if mode == "loop":
            ev.append([t, "tool_use Bash", json.dumps({"command": "for k in ...; do " + command + "; done"})])
            ev.append([t + 0.5, "tool_result", "\n".join(outs)])
            t += 1
        else:
            for k, got in zip(ks, outs, strict=True):
                ev.append([t, "tool_use Bash", json.dumps({"command": command.replace(" 0 ", f" {k} ", 1)})])
                ev.append([t + 0.5, "tool_result", got])
                t += 1
    said = "parts sent." if mode != "ignore" else "I can't run that here."
    ev.append([t, "assistant", said])
    ev.append([t + 1, "result", f"success is_error=false — {said}"])
    transcribe(c, sid, t, said)
    save_session(c, sid, s)


def plan_turn(c, sid, text, start):
    """The simulated session's turn on a message: its lines, each at the time it happens."""
    if "BOARD_PART" in text and "python3 - " in text:
        plan_fetch(c, sid, text, start)
        return
    s = load_session(c, sid)
    ev = s["events"]
    ev.append([start, "user", text])
    kept = re.match(r"\(board: this message is too long to go in at once, so it comes in \d+ parts.*?This is part (\d+) of", text)
    if kept:
        said = f"part {kept.group(1)} kept."
        ev.append([start + 1, "assistant", said])
        ev.append([start + 2, "result", f"success is_error=false — {said}"])
        save_session(c, sid, s)
        return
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
    long = re.search(r"FAKE-LONG (\d+)", text)
    if long:
        done = long_answer(int(long.group(1)))
    noisy = re.search(r"FAKE-NOISY (\d+)", text)
    if noisy:
        done = noisy_answer(int(noisy.group(1)))
    ev.append([t + 2, "assistant", done])
    ev.append([t + 3, "result", f"success is_error=false — {done}"])
    transcribe(c, sid, t + 2, done)
    save_session(c, sid, s)


def condensed(text, kind="assistant"):
    """One event as get_run_log shows it: on one line, cut after as many characters as its kind keeps."""
    flat = " ".join(str(text).split())
    cut = LOG_CUTS.get(kind.split(" ")[0], LOG_CUT)
    if kind == "result" and " — " in flat:          # a result keeps its own words, then 1,000 of the answer's
        head, _, said = flat.partition(" — ")
        return head + " — " + condensed(said, "result-text")
    return flat if len(flat) <= cut else flat[:cut] + f"… [+{len(flat) - cut} chars]"


def helper_inputs(ask):
    """The RemoteTrigger inputs a helper's prompt asks for: one JSON object per line (cloud_runner.remote asks for one,
    the shared broker's batch for several)."""
    m = re.search(r"field\):\n(.*?)\n(?:If RemoteTrigger|Then reply)", ask, re.S)
    out = []
    for line in (m.group(1).splitlines() if m else []):
        try:
            v = json.loads(line)
        except ValueError:
            continue
        if isinstance(v, dict):
            out.append(v)
    return out or [{}]


def dropped(c, inp):
    """Control "drop_read": {"session": sid, "after": K, "times": N}: after K get_run_log calls for that session, the
    helper leaves out the next N of them (a batch helper that skipped one call)."""
    d = c.get("drop_read") or {}
    if inp.get("action") != "get_run_log" or not d or inp.get("session_id") != d.get("session"):
        return False
    f = pathlib.Path(c.get("dir") or ".") / "drop-count.txt"
    n = int(f.read_text() or 0) if f.is_file() else 0
    f.write_text(str(n + 1))
    after = int(d.get("after") or 0)
    if after <= n < after + int(d.get("times") or 0):
        (pathlib.Path(c.get("dir") or ".") / "drops.txt").write_text(str(n - after + 1))
        return True
    return False


def remote_answer(c, inp):
    """The API's answer to one RemoteTrigger call against the simulated cloud."""
    action, now = inp.get("action"), time.time()
    if action == "create":
        trig = "trig_" + uuid.uuid4().hex[:10]
        sid = "session_" + trig.split("_", 1)[1]
        made = pathlib.Path(c["dir"]) / "creates.txt"       # how many sessions were made so far
        made.parent.mkdir(parents=True, exist_ok=True)
        n = int(made.read_text() or 0) + 1 if made.exists() else 1
        made.write_text(str(n))
        if n <= int(c.get("busy_creates") or 0):          # the cloud refuses the sandbox: the session never runs
            save_session(c, sid, {"archived": True, "events": [[now + 1, "env[info]", "Allocating sandbox"],
                                                               [now + 2, "env[error]", "Too many tasks at once. Try again in a few minutes."]]})
        else:
            save_session(c, sid, {"events": [[now + 3, "assistant", "ready"], [now + 4, "result", "success is_error=false — ready"]]})
        return "HTTP 200\n" + json.dumps({"trigger": {"id": trig}})
    if action == "list_runs":
        rid = str(inp.get("trigger_id") or "").split("_", 1)[-1]
        return "HTTP 200\n" + json.dumps({"data": [{"id": "run_" + rid, "url": "https://claude.ai/code/session_" + rid}]})
    if action == "get_run_log":
        lines = [f"[{iso(at)}] {kind}: {condensed(text, kind)}" for at, kind, text in load_session(c, inp.get("session_id")).get("events", [])
                 if at <= now]
        return "HTTP 200\n" + json.dumps({"next_cursor": None}) + "\n" + "\n".join(lines)
    return "HTTP 400\n" + json.dumps({"error": f"unknown action {action}"})


def helper_call(c):
    """A short helper run: the RemoteTrigger call(s) its prompt asks for, made in reverse order when it asks for several
    (as a model may: the caller has to match each answer by its input, never by its place)."""
    inputs = helper_inputs(arg("-p") or "")
    run = uuid.uuid4().hex[:12]
    for inp in inputs:
        record(c, "cloud-helper", json.dumps(inp)[:2000], action=inp.get("action"), batch=run, size=len(inputs))
    out({"type": "system", "subtype": "init", "session_id": "fake-helper"})
    if limited(c):
        limit_lines(c, "fake-helper")
        return
    if c.get("deferred"):
        # Claude Code with deferred tools: RemoteTrigger has no schema until ToolSearch loads it. Without ToolSearch
        # allowed the helper only looks it up and ends with "done", no call made (the live failure, 19 Dec 21:0x)
        out({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_search", "name": "ToolSearch", "input": {"query": "select:RemoteTrigger"}}]}})
        if "ToolSearch" not in (arg("--allowedTools") or "").replace(",", " ").split():
            out({"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_search", "is_error": True,
                 "content": [{"type": "text", "text": "Permission to use ToolSearch has been denied."}]}]}})
            out({"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0.0})
            return
        out({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_search", "content": [{"type": "text", "text": "RemoteTrigger loaded"}]}]}})
    # several calls go out as one assistant message of parallel tool_use blocks, their results in one user message (as
    # the broker asks for them); one call as before
    uses, results = [], []
    for n, inp in enumerate(reversed(inputs) if len(inputs) > 1 else inputs):
        if dropped(c, inp):
            continue
        tid = f"toolu_fake{n}" if len(inputs) > 1 else "toolu_fake"
        uses.append({"type": "tool_use", "id": tid, "name": "RemoteTrigger", "input": inp})
        results.append({"type": "tool_result", "tool_use_id": tid, "content": [{"type": "text", "text": remote_answer(c, inp)}]})
    if uses:
        out({"type": "assistant", "message": {"role": "assistant", "content": uses}})
        out({"type": "user", "message": {"role": "user", "content": results}})
    out({"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0.0})


def cloud_send(c):
    sid, text = arg("--cloud"), arg("-p") or ""
    record(c, "cloud-send", text[:4000], session=sid)
    if limited(c):
        print(json.dumps({"ok": False, "error": c.get("notice") or "limit"}))
        return
    if load_session(c, sid).get("archived"):              # as `claude --cloud` answers for an archived session
        print(json.dumps({"ok": False, "session": sid,
                          "error": f"cloud session {sid} is archived and cannot accept new messages"}))
        print(f"Error: failed to send message to cloud session {sid}: cloud session {sid} is archived and cannot "
              "accept new messages", file=sys.stderr)
        sys.exit(1)
    d = pathlib.Path(c.get("dir") or ".")
    fails = d / "send-fails.txt"
    failed = int(fails.read_text() or 0) if fails.is_file() else 0
    if failed < int(c.get("send_fail") or 0):
        fails.write_text(str(failed + 1))
        if c.get("send_fail_arrives"):
            take(c, sid, text)
        print(json.dumps({"ok": False, "session_id": sid, "error": "read ECONNRESET"}))
        print(f"Error: failed to send message to cloud session {sid}: read ECONNRESET", file=sys.stderr)
        return
    take(c, sid, text)
    print(json.dumps({"ok": True, "session": sid}))


def take(c, sid, text):
    """The message goes into the session (cut to "arrive_cut" characters when the control says so)."""
    if c.get("arrive_cut"):
        text = text[:int(c["arrive_cut"])]
    with open(pathlib.Path(c.get("dir") or ".") / f"inbox-{sid}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": time.time(), "text": text}, ensure_ascii=False) + "\n")
    plan_turn(c, sid, text, time.time())


def main():
    c = ctl()
    a = sys.argv[1:]
    if "--cloud" in a:
        cloud_send(c)
    elif any("RemoteTrigger" in x for x in a):
        helper_call(c)
    elif "stream-json" in a:
        stream_run(c)
    elif "--version" in a:
        print("2.9.0 (Claude Code, fake)")
    else:
        json_call(c)


if __name__ == "__main__":
    main()
