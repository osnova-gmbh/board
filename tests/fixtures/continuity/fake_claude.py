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
  --output-format json (the decision engine, summaries): a short fixed answer; a walkthrough review (a message asking
      for "verdict" and "must_fix") gets control "video_review" (a verdict object) as JSON, else a PASS verdict, and
      the call's record says which API keys its environment had ("api_keys") and its --tools
  --allowedTools RemoteTrigger (cloud_runner.py's helper): the RemoteTrigger call it asks for, against a simulated
      cloud session (create, list_runs, get_run_log)
  mcp serve (cloud_helper.py's child): an MCP server on stdio that offers RemoteTrigger and answers the same three
      calls against the same simulated sessions, as Claude Code's own gives them ({"status", "json", "summary"}).
      It makes no model call, so the usage limit does not stop it. Control "mcp_no_tool": true leaves RemoteTrigger
      out of its tools, "mcp_hang": "<action>" keeps every such call without an answer, "mcp_slow": N answers every
      call N seconds late. Each start is recorded ("mcp-serve"), each call ("mcp-call"), and its end ("mcp-exit")
  --cloud <session> (cloud_runner.py's send): the message goes into the simulated session, which works on it as above
The simulated session's log reads like the real get_run_log: each event on one line (its white space one space each),
cut with "… [+N chars]" after as many characters as the real one keeps for its kind (LOG_CUTS: assistant text 2,000,
a user message 1,000, a tool output 400, a tool call 300; counted in a real session's log on 19 Dec 2026). A message
with FAKE-LONG N gets an answer of about N characters, in lines, that ends with a MERGE REQUEST line; the session
keeps its answers in a Claude Code transcript of its own (<dir>/home/person/projects), and a message holding
cloud_runner's BOARD_PART command is worked on as a model would: the command runs (this interpreter, that home) once
per part, or once per k a follow-up names. Control "fetch": "ignore" makes the session answer without running it,
"drop" leaves the last part out every time, "drop-once" only the first time, "garble" changes a character of the
first part, "loop" prints every part in one Bash call (one tool output), "lost-once" lets the first ask go unanswered (no event,
no result), "lost-always" never answers one, "env-once" answers the first with the cloud's "Too many tasks at once" sandbox error, the later asks as usual. A message that says it is part k of n of a
longer one is answered "part k kept.". Control "send_fail": N makes the first N sends fail on the way ("read
ECONNRESET"); with "send_fail_arrives": true the message still goes into the session. Control "arrive_cut": N keeps
only the first N characters of every message that goes into the session. Every message that went into a session is
in <dir>/inbox-<session>.jsonl, whole. Control "max_working": N refuses a new session (as "busy_creates" does) while N
sessions still work: made, not refused, not stopped, and not finished (their last turn's result already shown). A
message that is the board's stop order ("BOARD STOP: ...") ends the session's turn at once: it answers STOPPED and no
longer works.
"""
import datetime
import http.client
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import time
import uuid
from contextlib import nullcontext


def append_line(path, line):
    """Adds one line to a file several fake processes share. A plain open("a") + write is not one atomic step: on
    Windows the append is a seek and a write, so two processes lose or tear each other's lines, and a line over the
    buffer size is written in pieces anywhere. Here the processes take turns (a lock file made exclusively) and the
    whole line goes out in one write."""
    path = pathlib.Path(path)
    lock = path.with_name(path.name + ".lock")
    data = (line.rstrip("\n") + "\n").encode("utf-8")
    end = time.time() + 20
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 10:       # left by a process that died holding it
                    lock.unlink()
                    continue
            except OSError:
                pass
            if time.time() > end:
                break
            time.sleep(0.005)
        except OSError:
            time.sleep(0.005)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0))
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    finally:
        try:
            lock.unlink()
        except OSError:
            pass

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
        append_line(d / "calls.jsonl", json.dumps({"at": time.time(), "kind": kind, "limited": limited(c),
                                                   "cwd": os.getcwd(), "text": text, **extra}, ensure_ascii=False))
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
    keys = sorted(k for k in os.environ if k.endswith(("_API_KEY", "_AUTH_TOKEN")))
    record(c, "json", text[:4000], api_keys=keys, tools=arg("--tools") or "")
    if limited(c):
        out({"type": "result", "subtype": "success", "is_error": True, "result": c.get("notice") or "limit",
             "api_error": "usage_limit_reached", "total_cost_usd": 0.0})
        return
    answer = ("DECISION: park\nREASON: the end-to-end check decides nothing more\nWAITS FOR: your inspection of the result" if "DECISION" in text
              else "the agent finished its step.")
    if all(field in text for field in ('"title"', '"subtitle"', '"summary"', '"buttons"')):
        answer = json.dumps({"title": "Checked the result", "subtitle": "The controlled provider completed its step.",
                             "summary": "Task: check the result.\nDone.", "open": "", "buttons": []})
    if '"verdict"' in text and '"must_fix"' in text:
        answer = json.dumps(c.get("video_review") or {
            "verdict": "PASS", "summary": "All four Board surfaces render cleanly.",
            "areas": {"main_tabs": "ok", "settings": "ok", "screens": "ok", "messaging": "ok"},
            "must_fix": [], "should_fix": []})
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
    path = session_file(c, sid)
    temp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(s), encoding="utf-8")
        # Windows readers can briefly miss an entry during replacement. Serialize capped session updates
        # with capacity checks. A create already holding the lock passes max_working_locked instead.
        with cloud_lock(c) if c.get("max_working") is not None else nullcontext():
            deadline = time.monotonic() + 5
            while True:
                try:
                    temp.replace(path)
                    return
                except PermissionError:
                    # Windows can refuse replacement until a concurrent reader closes its handle.
                    if os.name != "nt" or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
    finally:
        temp.unlink(missing_ok=True)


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
    handover = re.search(r'subject line "([^"]+)".*?git push origin HEAD:(\S+?)\. ', text, re.S)
    if handover:                                  # the board's Red hand-over turn: one commit with its note, then the push
        ev.append([t + 1.2, "tool_use Bash", json.dumps({"command": f'git commit --allow-empty -m "{handover.group(1)}"'})])
        ev.append([t + 1.3, "tool_result", "[" + (c.get("branch") or "e2e/cloud-work") + " 1a2b3c4] " + handover.group(1)])
    revision = real_git(c, text, handover) if c.get("repo") else ""
    ev.append([t + 1.5, "tool_use Bash", json.dumps({"command": f"git push origin {c.get('branch') or 'e2e/cloud-work'}"})])
    ev.append([t + 1.6, "tool_result", "pushed"])
    done = "Done in the cloud session." + (f" Ticked for {slow.group(1)} s." if slow else "")
    if handover and revision:
        done = f"WIP-SHA: {revision}"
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


def real_git(c, text, handover):
    """With "repo" in the control file the session's work is real: a clone of a (disposable) remote where each turn
    commits and pushes. The hand-over turn makes the board's commit, with its subject and a note as its body, and
    pushes it to the branch the board named; "skip_push" leaves the push out (a session that never saved its work)."""
    import subprocess
    repo = c["repo"]
    branch = (handover.group(2) if handover else "") or c.get("branch") or "e2e/cloud-work"

    def git(*args):
        return subprocess.run(["git", "-C", repo, "-c", "user.name=cloud", "-c", "user.email=cloud@example.invalid", *args],
                              check=True, capture_output=True, text=True).stdout.strip()
    git("checkout", "-q", "-B", branch)
    work = pathlib.Path(repo) / "work.txt"
    with open(work, "a", encoding="utf-8") as f:
        f.write("half-finished parser change\n" if handover else "turn: " + text[:40] + "\n")
    git("add", "-A")
    if handover:
        trailer = re.search(r"Board-Handover: [0-9a-f]+", text).group()
        git("commit", "-q", "--allow-empty", "-m", handover.group(1), "-m",
            "done: the tokenizer\nleft: the parser's error paths\nnext: run tests/test_parser.py", "-m", trailer)
    else:
        git("commit", "-q", "-m", "work: " + text[:40])
    if not c.get("skip_push"):
        git("push", "-q", "origin", "HEAD:refs/heads/" + branch)
    return git("rev-parse", "HEAD")


def condensed(text, kind="assistant"):
    """One event as get_run_log shows it: on one line, cut after as many characters as its kind keeps."""
    flat = " ".join(str(text).split())
    cut = LOG_CUTS.get(kind.split(" ")[0], LOG_CUT)
    if kind == "result" and " — " in flat:          # a result keeps its own words, then 1,000 of the answer's
        head, _, said = flat.partition(" — ")
        return head + " — " + condensed(said, "result-text")
    return flat if len(flat) <= cut else flat[:cut] + f"… [+{len(flat) - cut} chars]"


def trigger_answer(c, inp, direct=False):
    """What the simulated cloud answers to one RemoteTrigger call: (HTTP status, the API's JSON, a log's lines or None).
    direct: asked with no model in between, so also while the account is out; a session shows nothing it did after
    the account ran out (it can't work either)."""
    action, now = inp.get("action"), time.time()
    if direct and limited(c):
        now = min(now, float(c.get("limit_from") or 0))
    if action == "create" and c.get("max_working") is not None:
        with cloud_lock(c):                               # one create at a time: a cap is counted, never raced past
            locked = {k: v for k, v in c.items() if k != "max_working"}
            return trigger_answer({**locked, "max_working_locked": c["max_working"]}, inp, direct)
    if action == "create":
        trig = "trig_" + uuid.uuid4().hex[:10]
        sid = "session_" + trig.split("_", 1)[1]
        made = pathlib.Path(c["dir"]) / "creates.txt"       # how many sessions were made so far
        made.parent.mkdir(parents=True, exist_ok=True)
        n = int(made.read_text() or 0) + 1 if made.exists() else 1
        made.write_text(str(n))
        append_line(made.parent / "triggers.txt", trig)                          # the triggers made, in order
        body = inp.get("body") or {}
        append_line(made.parent / "triggers.jsonl",                              # ... as "list" shows them
                    json.dumps({"id": trig, "name": body.get("name"), "run_once_at": body.get("run_once_at"),
                                "enabled": body.get("enabled", True)}))
        if n <= int(c.get("busy_creates") or 0) or full(c, now):   # the cloud refuses the sandbox: the session never runs
            save_session(c, sid, {"archived": True, "events": [[now + 1, "env[info]", "Allocating sandbox"],
                                                               [now + 2, "env[error]", "Too many tasks at once. Try again in a few minutes."]]})
        else:
            ready_file = (c.get("create_ready_files") or {}).get(body.get("name"))
            save_session(c, sid, {"events": [[now + 3, "assistant", "ready"], [now + 4, "result", "success is_error=false — ready"]],
                                  **({"ready_file": ready_file} if ready_file else {})})
        return 200, json.dumps({"trigger": {"id": trig}}), None
    if action == "list":
        # the account's triggers: the ones made here (switched off by "update"), then the control's "account": other
        # triggers {"id", "name", "run_once_at" | "cron_expression", "working": bool}, each with a session of its own
        d = pathlib.Path(c["dir"])
        made = [json.loads(x) for x in (d / "triggers.jsonl").read_text(encoding="utf-8").splitlines()] \
            if (d / "triggers.jsonl").exists() else []
        off = {json.loads(x)["trigger"] for x in (d / "updates.jsonl").read_text(encoding="utf-8").splitlines()} \
            if (d / "updates.jsonl").exists() else set()
        for t in made:
            t["enabled"] = t["id"] not in off
        extra = []
        for t in c.get("account") or []:
            sid = "session_" + t["id"].split("_", 1)[1]
            if not session_file(c, sid).exists():
                done = [] if t.get("working") else [[now - 50, "result", "success is_error=false — done"]]
                save_session(c, sid, {"events": [[now - 60, "assistant", "working on it"], *done]})
            extra.append({k: v for k, v in t.items() if k != "working"})
        return 200, json.dumps({"data": made + extra}), None
    if action == "update":
        calls = pathlib.Path(c["dir"]) / "updates.jsonl"
        calls.parent.mkdir(parents=True, exist_ok=True)
        append_line(calls, json.dumps({"trigger": inp.get("trigger_id"), "body": inp.get("body")}))
        return 200, json.dumps({"trigger": {"id": inp.get("trigger_id"), **(inp.get("body") or {})}}), None
    if action == "list_runs":
        rid = str(inp.get("trigger_id") or "").split("_", 1)[-1]
        return 200, json.dumps({"data": [{"id": "run_" + rid, "url": "https://claude.ai/code/session_" + rid}]}), None
    if action == "get_run_log":
        if c.get("log_port"):
            conn = http.client.HTTPConnection("127.0.0.1", c["log_port"], timeout=5)
            try:
                conn.request("GET", "/" + inp["session_id"])
                response = conn.getresponse()
                body = response.read().decode()
                if response.status != 200:
                    return response.status, body, None
                return 200, json.dumps({"next_cursor": None}), body
            finally:
                conn.close()
        session = load_session(c, inp.get("session_id"))
        if (ready_file := session.get("ready_file")) and not pathlib.Path(ready_file).exists():
            return 200, json.dumps({"next_cursor": None}), ""
        lines = [f"[{iso(at)}] {kind}: {condensed(text, kind)}" for at, kind, text in session.get("events", [])
                 if at <= now]
        return 200, json.dumps({"next_cursor": None}), "\n".join(lines)
    return 400, json.dumps({"error": f"unknown action {action}"}), None


class cloud_lock:
    """The simulated cloud's own lock (a file made exclusively), so concurrent creates count working sessions in turn."""
    def __init__(self, c):
        self.path = pathlib.Path(c["dir"]) / "cloud.lock"

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + 60
        while True:
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return self
            except FileExistsError:
                if time.time() > deadline:
                    self.path.unlink(missing_ok=True)
                time.sleep(0.02)

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


def working(c, now):
    """How many simulated sessions still hold a sandbox (control "max_working")."""
    n = 0
    for f in pathlib.Path(c["dir"]).glob("cloud-session_*.json"):
        try:
            s = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ev = s.get("events") or []
        if s.get("archived") or s.get("stopped"):
            continue
        last = max(ev, key=lambda e: e[0]) if ev else None
        if any(e[1] == "user" for e in ev) and last and last[1] == "result" and last[0] <= now:
            continue                                      # its turn ended: the sandbox is free again
        n += 1
    return n


def full(c, now):
    cap = c.get("max_working_locked")
    return cap is not None and working(c, now) >= int(cap)


def mcp_serve():
    """`claude mcp serve`: JSON-RPC on stdio, one message a line, until the input closes. The control file is read at
    every call, as everywhere here."""
    record(ctl(), "mcp-serve", "", pid=os.getpid())
    for raw in sys.stdin:
        try:
            m = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(m, dict) or "id" not in m:       # a notification: nothing to answer
            continue
        c, method, params = ctl(), m.get("method"), m.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
                      "serverInfo": {"name": "claude/tengu", "version": "2.9.0-fake"}}
        elif method == "tools/list":
            tools = [{"name": "Read", "inputSchema": {"type": "object"}}]
            if not c.get("mcp_no_tool"):
                tools.append({"name": "RemoteTrigger", "inputSchema": {"type": "object"}})
            result = {"tools": tools}
        elif method == "tools/call" and params.get("name") == "RemoteTrigger":
            inp = params.get("arguments") or {}
            record(c, "mcp-call", json.dumps(inp)[:2000], action=inp.get("action"), pid=os.getpid())
            if c.get("mcp_hang") == inp.get("action"):
                continue                                   # the call is kept and never answered
            if wait_file := c.get("mcp_wait_file"):
                deadline = time.monotonic() + 60
                while not pathlib.Path(wait_file).exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
            time.sleep(float(c.get("mcp_slow") or 0))
            status, answer, lines = trigger_answer(c, inp, direct=True)
            result = {"content": [{"type": "text", "text": json.dumps(
                {"status": status, "json": answer, **({"summary": lines} if lines else {})})}]}
        else:
            out({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": f"unknown: {method}"}})
            continue
        out({"jsonrpc": "2.0", "id": m["id"], "result": result})
    record(ctl(), "mcp-exit", "", pid=os.getpid())         # its input closed: it ends by itself


def helper_call(c):
    ask = arg("-p") or ""
    m = re.search(r"field\):\n(.*?)\n(?:If RemoteTrigger|Then reply)", ask, re.S)
    inp = json.loads(m.group(1)) if m else {}
    record(c, "cloud-helper", json.dumps(inp)[:2000], action=inp.get("action"))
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
    status, answer, lines = trigger_answer(c, inp)
    body = f"HTTP {status}\n{answer}" + ("" if lines is None else "\n" + lines)
    out({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_fake", "name": "RemoteTrigger", "input": inp}]}})
    out({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_fake", "content": [{"type": "text", "text": body}]}]}})
    out({"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0.0})


def cloud_send(c):
    sid, text = arg("--cloud"), arg("-p") or ""
    # as `claude -p` does: without a prompt argument the prompt is read from stdin (as bytes: Windows never turns
    # its line breaks into CRLF). "in_argv" says whether any of the text was on the command line
    if not text or text.startswith("--"):
        text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        in_argv = False
    else:
        in_argv = True
    record(c, "cloud-send", text[:4000], session=sid, in_argv=in_argv, chars=len(text),
           argv_chars=len(" ".join(sys.argv[1:])))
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
    append_line(pathlib.Path(c.get("dir") or ".") / f"inbox-{sid}.jsonl", json.dumps({"at": time.time(), "text": text}, ensure_ascii=False))
    if text.startswith("BOARD STOP:"):                    # the board's stop order: the turn ends now
        if release := c.get("stop_release_file"):
            deadline = time.monotonic() + 60
            while not pathlib.Path(release).exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("test did not release simulated cloud stops")
                time.sleep(0.05)
        now = time.time()
        s = load_session(c, sid)
        s["events"] = [e for e in s.get("events", []) if e[0] <= now] + [
            [now, "user", text], [now + 0.5, "assistant", "STOPPED"], [now + 0.6, "result", "success is_error=false — STOPPED"]]
        s["stopped"] = True
        save_session(c, sid, s)
        return
    s = load_session(c, sid)
    if s.pop("stopped", None):                            # a new turn after a stop: the session works again
        save_session(c, sid, s)
    plan_turn(c, sid, text, time.time())


def main():
    c = ctl()
    a = sys.argv[1:]
    if a[:2] == ["mcp", "serve"]:
        mcp_serve()
    elif "--cloud" in a:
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
