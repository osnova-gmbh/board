"""One run of a board thread in the cloud: a Claude Code cloud session on claude.ai, with every repository it needs.

Started detached by the board:  python -I cloud_runner.py <run.json>
run.json: {claude, name, repos: [https://github.com/owner/repo, ...], model, env_id, text, session, poll,
           skills_check: null | {skill, expect}, launch_file}

How (the route a board thread proved on 11 Dec 2026):
  start   a session is made from a one-off cloud scheduled task (Claude Code's RemoteTrigger tool, "create" with every
          repository as a source and run_once_at a minute ahead), so the session gets all of them cloned and never
          asks to add one. RemoteTrigger is a tool inside Claude Code, not a command: a short `claude -p` call in auto
          permission mode makes the call and the runner takes the tool's raw answer from the event stream.
          The task's own first message only says the task comes next; the board's message then goes in as below,
          unchanged (a model never copies it).
  message `claude -p <text> --cloud <session>` puts a message into the session (it answers on its own).
  watch   RemoteTrigger get_run_log every `poll` seconds: the session's replies after the message are written out
          as Claude's own stream-json lines (assistant text, then one "result"), which the board already reads.
          Each read goes back page by page to the last line already seen (a PC that slept missed many), and a
          read while the turn goes on ends with {"type": "board.alive"}: the session still works. A read that fails
          says so: {"type": "board.unread", "at": <epoch>, "said": <the helper's own words>}. When those words are
          the account's usage limit, the board waits for the reset instead of counting the silence; the reads go on,
          slower, until one gets through.
  launch  session creations are spaced out across all the board's cloud runs (launch_file holds when the next may
          go), and a create refused with HTTP 429 ("Try again in Ns") waits N seconds and tries again: 20 sessions at
          once got 429 for half of them (Dec 2026).
  skills  a thread that asks for skills (skills_check) has its session opened with a check instead of "ready": one
          Skill call to skill_check.skill and a reply holding skill_check.expect, the first sentence of that skill's
          body. Anything else ends the run before the task is sent: the environment did not load the plugin (a plugin
          installed inside a running session is never loaded, so all ten skills runs of Dec 2026 got "Unknown skill").
stdout: {"type": "board.cloud", "session", "url", "trigger", "model", "env"} once the session is known, then the
lines above.
There is no way to stop a cloud session from here: stopping the run stops watching it. The session goes on, and
the next message goes into it again.
"""
import datetime
import json
import os
import re
import subprocess
import sys
import time
import uuid

sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
HELPER_MODEL = "claude-haiku-5-5"        # only makes one tool call per step
ARG_LIMIT = 30000                         # a Windows command line holds 32767 characters
LINE = re.compile(r"^\[(\d{4}-\d\d-\d\dT[\d:.]+)Z?\] ([^:]+): ?(.*)$")
CUT = re.compile(r"…\s*\[\+\d+ chars\]\s*$")
PAGES = 25                                # get_run_log pages read back at most (200 events each)
QUIET_FAILS = 3                           # failed reads in a row before one is said
# how long a session may show no event of its own and still be taken as working: past it the runner stops saying
# "board.alive", so a session that went idle or hung without a result is closed by the board's watchdog as usual
IDLE = float(os.environ.get("BOARD_CLOUD_IDLE_S") or 60 * 60)
LAUNCH_GAP = 30                           # seconds between two session creations, across the board's cloud runs
CREATE_TRIES = 6                          # creates refused with HTTP 429 before the run gives up
RATE_LIMIT = re.compile(r"Try again in (\d+)\s*s", re.I)
STALE_LOCK = 180                          # a launch lock older than this was left by a run that died
SKILL_OPENER = ("Call the Skill tool once with skill {skill}, use no other tool, then reply with the first sentence "
                "of its body.")
SLOW_POLL = 600                           # failed reads in a row are tried again ever slower, up to this
spent = 0.0
clock, nap = time.time, time.sleep          # the launch spacing's own clock (tests replace these, not the time module)


def emit(ev):
    sys.stdout.write(json.dumps(ev, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def say(text):
    emit({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})


def finish(text, error=False):
    emit({"type": "result", "subtype": "error" if error else "success", "is_error": error, "result": text,
          "total_cost_usd": round(spent, 6)})
    sys.exit(0)


class NotMade(RuntimeError):
    """The helper run made no RemoteTrigger call; `said` is its own answer (a usage-limit notice, say)."""

    def __init__(self, text, said=""):
        super().__init__(text)
        self.said = said


def remote(claude, inp, timeout=240):
    """One RemoteTrigger call, made by a short Claude Code run. Returns the API's JSON answer, or raises."""
    global spent
    ask = ("Call the RemoteTrigger tool exactly once, with exactly this input (copy it unchanged, add or drop no "
           "field):\n" + json.dumps(inp) + "\nThen reply with the single word done. Do nothing else.")
    p = subprocess.run([claude, "-p", ask, "--allowedTools", "RemoteTrigger", "--permission-mode", "auto",
                        "--model", HELPER_MODEL, "--output-format", "stream-json", "--verbose"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    calls, body, said = set(), None, ""
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "result" and isinstance(ev.get("total_cost_usd"), (int, float)):
            spent += ev["total_cost_usd"]
        if ev.get("type") == "result" and isinstance(ev.get("result"), str):
            said = ev["result"]
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        for c in msg.get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use" and c.get("name") == "RemoteTrigger":
                calls.add(c.get("id"))
            elif c.get("type") == "tool_result" and c.get("tool_use_id") in calls:
                b = c.get("content")
                body = "".join(x.get("text", "") for x in b if isinstance(x, dict)) if isinstance(b, list) else str(b)
    if body is None:
        raise NotMade("the RemoteTrigger call was not made: " + (said[:300] or p.stdout[-300:] or p.stderr[-300:]).strip(),
                      said)
    return body


def api_json(body):
    """The JSON in a RemoteTrigger answer ("HTTP 200\\n{...}\\n..."), or raises with the answer's start."""
    if not body.startswith("HTTP 2") or "{" not in body:
        raise RuntimeError(body[:300])
    return json.JSONDecoder().raw_decode(body[body.index("{"):])[0]


def log_lines(body):
    """get_run_log's condensed lines: (time, kind, text), oldest first."""
    out = []
    for ln in body.splitlines():
        m = LINE.match(ln)
        if m:
            out.append((m.group(1), m.group(2).strip(), m.group(3)))
    return out


def tool_input(text):
    """A tool call's input as the log gives it (JSON, maybe cut short): its own fields when they can be read."""
    try:
        v = json.loads(CUT.sub("", text))
        return v if isinstance(v, dict) else {"command": str(v)[:200]}
    except ValueError:
        m = re.match(r'\{"(?:command|file_path|pattern|url)":"((?:[^"\\]|\\.)*)', text)
        try:                                    # a line cut inside an escape (11 Dec: T114 and T116 broke off on one)
            return {"command": json.loads('"' + re.sub(r"\\u?[0-9a-fA-F]{0,3}$|\\$", "", m.group(1)) + '"')[:200]} if m else {"command": CUT.sub("", text)[:200]}
        except ValueError:
            return {"command": (m.group(1) if m else text)[:200]}


def _launch_state(path, change=None):
    """Read (and with `change`, rewrite) the shared launch file under its lock: {"next": epoch seconds}."""
    lock = path + ".lock"
    waited = 0.0
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            try:
                if clock() - os.path.getmtime(lock) > STALE_LOCK:
                    os.remove(lock)
                    continue
            except OSError:
                pass
            if waited > STALE_LOCK:              # never stuck behind a lock: go on without it
                break
            nap(0.5)
            waited += 0.5
        except OSError:
            break
    try:
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
            state = state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            state = {}
        if change:
            state = change(state)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(state, f)
        return state
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass


def launch_slot(path):
    """Wait for this run's turn to create a session: no sooner than LAUNCH_GAP seconds after the one before, and not
    before a rate limit any run met has passed. The slot is taken under the lock, so two runs never get the same one."""
    if not path:
        return
    taken = {}

    def take(state):
        now = clock()
        at = max(now, float(state.get("next") or 0))
        taken["at"] = at
        return {**state, "next": at + LAUNCH_GAP}
    _launch_state(path, take)
    wait = taken["at"] - clock()
    if wait > 0:
        nap(wait)


def rate_limited(path, seconds):
    """A create got HTTP 429: no run of the board creates a session again for `seconds`."""
    if path:
        _launch_state(path, lambda s: {**s, "next": max(float(s.get("next") or 0), clock() + seconds)})


def create(cfg, body):
    """Create the one-off cloud task, spaced out from the board's other launches and tried again after a 429."""
    for attempt in range(CREATE_TRIES):
        launch_slot(cfg.get("launch_file"))
        answer = remote(cfg["claude"], {"action": "create", "body": body})
        if not answer.startswith("HTTP 429"):
            return api_json(answer)
        m = RATE_LIMIT.search(answer)
        wait = int(m.group(1)) + 1 if m else min(30 * 2 ** attempt, 600)
        say(f"· the cloud refused a new session for now (rate limit); trying again in {wait} s")
        rate_limited(cfg.get("launch_file"), wait)
        # the body's run time must still lie ahead when the create finally goes in
        body["run_once_at"] = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=90 + wait)
                               ).strftime("%Y-%m-%dT%H:%M:%SZ")
    raise RuntimeError(f"the cloud refused a new session {CREATE_TRIES} times (rate limit)")


def first_turn(lines):
    """The session's first turn from its log: (tool names called, reply text, whether it ended)."""
    tools, reply = [], []
    for _, kind, text in lines:
        head, _, name = kind.partition(" ")
        if head == "tool_use":
            tools.append(name.strip())
        elif kind == "assistant" and text and text != "[thinking]":
            reply.append(CUT.sub("", text))
        elif kind == "result":
            reply.append(CUT.sub("", text.split(" — ", 1)[-1]))
            return tools, " ".join(reply), True
    return tools, " ".join(reply), False


def skills_loaded(check, lines):
    """'' when the opener's turn made exactly one tool call, Skill, and its reply holds the expected sentence; else why
    not."""
    expect = " ".join(str(check.get("expect") or "").split())
    if not expect:
        return "the first sentence of " + str(check.get("skill")) + " was not found on this PC (BOARD_CORE_PLUGIN)"
    tools, reply, ended = first_turn(lines)
    if not ended:
        return "the session's first turn never ended"
    if tools != ["Skill"]:
        return "its first turn called " + (", ".join(tools) or "no tool") + ", not the Skill tool once"
    if expect not in " ".join(reply.split()):
        return "its reply did not hold the skill's first sentence: " + reply[:200]
    return ""


def start(cfg):
    """A new cloud session with every repository: returns (session id, url, trigger id)."""
    check = cfg.get("skills_check")
    if check and not str(check.get("expect") or "").strip():
        say("· " + skills_loaded(check, []))
        finish("core skills did not load", error=True)
    opener = ("This cloud session is a thread of the user's board. The task arrives as the next message: wait for it. "
              "Until then reply with exactly: ready.")
    tools = ["Bash", "Read", "Write", "Edit", "MultiEdit", "Glob", "Grep", "WebFetch", "WebSearch", "TodoWrite"]
    if check:
        opener = SKILL_OPENER.format(skill=check["skill"])
        tools.append("Skill")
    at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=90)
    body = {"name": cfg["name"][:90], "enabled": True, "clear_mcp_connections": True,
            "run_once_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "job_config": {"ccr": {"environment_id": cfg["env_id"],
                                   "events": [{"data": {"message": {"content": opener, "role": "user"},
                                                        "parent_tool_use_id": None, "session_id": "", "type": "user",
                                                        "uuid": str(uuid.uuid4())}}],
                                   "session_context": {"model": cfg["model"], "allowed_tools": tools,
                                                       "sources": [{"git_repository": {"url": u}} for u in cfg["repos"]]}}}}
    made = create(cfg, body)
    trig = (made.get("trigger") or {}).get("id")
    if not trig:
        raise RuntimeError("the cloud task was not created: " + json.dumps(made)[:300])
    for _ in range(40):                                   # it fires about 90 s from now
        time.sleep(20)
        runs = api_json(remote(cfg["claude"], {"action": "list_runs", "trigger_id": trig})).get("data") or []
        if runs:
            sid = "session_" + runs[0]["id"].split("_", 1)[1]
            url = runs[0].get("url") or f"https://claude.ai/code/{sid}"
            lines: list[tuple[str, str, str]] = []
            for _ in range(30):                       # its "ready" first, so it is never taken for the task's answer
                lines = log_lines(remote(cfg["claude"], {"action": "get_run_log", "session_id": sid}))
                if any(k == "result" for _, k, _ in lines):
                    break
                time.sleep(10)
            if check:
                why = skills_loaded(check, lines)
                if why:                               # the task never goes into a session without its skills
                    say(f"· {why} ({url})")
                    finish("core skills did not load", error=True)
                say("· the core skills loaded in the cloud session")
            return sid, url, trig
    raise RuntimeError(f"the cloud task {trig} never started a session")


def send(cfg, sid, text):
    if len(text) > ARG_LIMIT:
        text = text[:ARG_LIMIT] + "\n\n(the message was cut here: it was longer than a command line holds)"
    p = subprocess.run([cfg["claude"], "-p", text, "--cloud", sid, "--output-format", "json"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    try:
        ok = json.loads(p.stdout.strip().splitlines()[-1]).get("ok")
    except (ValueError, IndexError, AttributeError):
        ok = False
    if not ok:
        raise RuntimeError("the message did not reach the cloud session: " + (p.stdout + p.stderr)[-300:].strip())


def read_since(cfg, sid, since):
    """The session's log lines back to `since`, oldest first. get_run_log gives the newest 200 events a page, so after
    a long gap (the PC slept while the session worked on) the older pages are read too, back to where it stood."""
    lines: list[tuple[str, str, str]] = []
    cursor = None
    for _ in range(PAGES):
        inp = {"action": "get_run_log", "session_id": sid}
        if cursor:
            inp["cursor"] = cursor
        body = remote(cfg["claude"], inp)
        page = log_lines(body)
        lines = page + lines
        try:
            cursor = api_json(body).get("next_cursor")
        except (RuntimeError, ValueError):
            cursor = None
        if not cursor or not page or page[0][0] <= since:
            break
    return lines


def working(since, lines, idle=None):
    """The session still works: its newest event (or the message, `since`) is less than IDLE old, by the session's
    own clock. Times are the cloud's, so a PC that slept meanwhile counts nothing of it against the session."""
    newest = max([since, *(at for at, _, _ in lines)])
    try:
        t = datetime.datetime.fromisoformat(newest).replace(tzinfo=datetime.UTC)
    except ValueError:
        return False
    age = (datetime.datetime.now(datetime.UTC) - t).total_seconds()
    return age < (IDLE if idle is None else idle)


def watch(cfg, sid, since):
    """Write out the session's replies after `since` until its turn ends. While the turn goes on, every read says so
    ("board.alive"): the board never closes a cloud run for silence while its session still works, also when the PC
    slept meanwhile. A session with no event of its own for IDLE is not working: no "board.alive" then. A read that fails is tried again, ever slower (a usage limit lasts hours); each one is told to
    the board ("board.unread"), and only a few in a row are said (waking up, the network comes back late)."""
    seen: set[tuple[str, str]] = set()
    last, failed = "", 0
    while True:
        poll = cfg.get("poll", 45)
        time.sleep(min(max(poll, SLOW_POLL), poll * 2 ** min(failed, 4)) if failed else poll)
        try:
            lines = read_since(cfg, sid, max([since, *(a for a, _ in seen)]))
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            emit({"type": "board.unread", "session": sid, "at": round(time.time(), 3),
                  "said": (getattr(e, "said", "") or str(e))[:300]})
            failed += 1
            if failed == QUIET_FAILS:
                say(f"· couldn't read the cloud session just now ({str(e)[:120]}); trying again")
            continue
        failed = 0
        for at, kind, text in lines:
            if at <= since or (at, kind) in seen:
                continue
            seen.add((at, kind))
            if kind == "assistant" and text and text != "[thinking]":
                last = text
                say(text)
            elif kind.startswith("tool_use"):
                try:                            # one unreadable line never ends the run
                    shown = tool_input(text)
                except Exception:
                    shown = {"command": text[:200]}
                emit({"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "name": kind.split(" ", 1)[-1], "input": shown}]}})
            elif kind == "result":
                answer = last or CUT.sub("", text.split(" — ", 1)[-1])
                finish(answer, error="is_error=true" in text)
        if working(since, lines):
            emit({"type": "board.alive", "session": sid})


def main():
    cfg = json.load(open(sys.argv[1], encoding="utf-8"))
    sid = cfg.get("session") or ""
    try:
        if not sid:
            sid, url, trig = start(cfg)
            emit({"type": "board.cloud", "session": sid, "url": url, "trigger": trig, "model": cfg["model"],
                  "env": cfg.get("env_id")})
            say(f"· the cloud session started: {url}")
        since = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
        send(cfg, sid, cfg["text"])
        say("· the message went to the cloud session; its replies show here as they come")
        watch(cfg, sid, since)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
        finish("the cloud run could not go on: " + str(e)[:500], error=True)


if __name__ == "__main__":
    main()
