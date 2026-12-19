"""One run of a board thread in the cloud: a Claude Code cloud session on claude.ai, with every repository it needs.

Started detached by the board:  python -I cloud_runner.py <run.json>
run.json: {claude, name, repos: [https://github.com/owner/repo, ...], model, env_id, text, session, poll,
           skills_check: null | {skill, expect}, launch_file, end_on_limit}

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
  launch  session creations are spaced out across all the board's cloud runs (launch_file holds the queue, and when the next may
          go), and a create refused with HTTP 429 ("Try again in Ns") waits N seconds and tries again: 20 sessions at
          once got 429 for half of them (Dec 2026).
  skills  a thread that asks for skills (skills_check) has its session opened with a check instead of "ready": one
          Skill call to skill_check.skill and a reply holding skill_check.expect, the first sentence of that skill's
          body. Anything else ends the run before the task is sent: the environment did not load the plugin (a plugin
          installed inside a running session is never loaded, so all ten skills runs of Dec 2026 got "Unknown skill").
  usage   the session's log has no token counts (its result lines give turns and duration only), so every message
          ends with one bookkeeping step: the session runs USAGE_SCRIPT, which adds up the token usage in its own
          Claude Code transcript and prints one BOARD_USAGE line (per model: input, output, cache writes, cache reads;
          for this turn and for the whole session). The runner reads that line from the tool output and reports the
          turn as {"type": "turn.completed", "usage": ...} (the board's run ledger and stats count it as Codex's) and
          the result's total_cost_usd as the relay's cost plus the turn's model cost at PRICES.
stdout: {"type": "board.cloud", "session", "url", "trigger", "model", "env"} once the session is known, then the
lines above.
There is no way to stop a cloud session from here: stopping the run stops watching it. The session goes on, and
the next message goes into it again.
"""
import collections
import datetime
import json
import math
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
MAX_WAIT = 600                            # longest wait after a 429, named or backed off
WAIT_BEAT = 60                            # seconds between two signs of life while a run waits for its launch slot
QUEUE_MAX = 20                            # runs that may wait for a launch slot at once: 20 x LAUNCH_GAP, under the silence limit
QUEUE_STALE = 3 * WAIT_BEAT               # a waiting run that did not renew its place for this long is dead: its place goes
RUN_AHEAD = 90                            # seconds a new cloud task's run time lies ahead when the create goes in
CREATE_TRIES = 6                          # creates refused with HTTP 429 before the run gives up
RATE_LIMIT = re.compile(r"Try again in (\d+)\s*s", re.I)
STALE_LOCK = 180                          # a launch lock older than this was left by a run that died
SKILL_OPENER = ("Call the Skill tool once with skill {skill}, use no other tool, then reply with the first sentence "
                "of its body.")
# what the helper says when the account can't make the call: a usage limit, a spent quota, a sign-in that no longer
# holds (board/continuity.py SIGNATURES["claude"], the same words; tests/test_cloud_threads.py keeps the two together)
ACCOUNT_OUT = re.compile(r"(?i)(?:hit|reached)\s+(?:your|the)\s+(?:[\w-]+\s+){0,3}limit|"
                         r"(?:usage|session|weekly|[\w-]+-hour)\s+limit\s+(?:reached|hit|exceeded)|"
                         r"out of usage credits|credit balance is too low|"
                         r"(?:invalid api key|please run /login|oauth token (?:has )?expired|not logged in)")
SLOW_POLL = 600                           # failed reads in a row are tried again ever slower, up to this
spent = 0.0
usage_seen: dict | None = None              # the session's last BOARD_USAGE line in this run
usage_nonce = ""                           # this run's own usage command carries it: only its output is read
MAX_TOKENS = 10 ** 12                       # a count at or above this is not a real one and is dropped
# $ per million tokens: input, output, cache write (5 min), cache read. A model not listed is counted in tokens, at no cost.
PRICES = {"claude-fable-5-2": (8.0, 40.0, 10.0, 0.20), "claude-opus-5-5": (4.0, 20.0, 5.0, 0.20),
          "claude-sonnet-5-5": (2.0, 10.0, 2.5, 0.10), "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01)}
USAGE_MARK = "BOARD_USAGE "
USAGE_SCRIPT = r"""python3 - '{since}' '{nonce}' <<'EOF'
import json,glob,os,sys
s=sys.argv[1];a={{}};t={{}};seen={{}}
for f in glob.glob(os.path.expanduser('~/.claude/projects/**/*.jsonl'),recursive=True):
    for l in open(f,errors='replace'):
        try:
            e=json.loads(l);g=e['message'];u=g['usage'];m=g.get('model') or '?'
        except Exception:
            continue
        if isinstance(u,dict) and m!='<synthetic>':
            seen[g.get('id') or l]=(m,u,str(e.get('timestamp') or ''))
for m,u,ts in seen.values():
    for d in [a]+([t] if ts>=s else []):
        r=d.setdefault(m,[0,0,0,0])
        for i,k in enumerate(('input_tokens','output_tokens','cache_creation_input_tokens','cache_read_input_tokens')):
            r[i]+=int(u.get(k) or 0)
print('BOARD_USAGE '+json.dumps({{'turn':t,'all':a}},separators=(',',':')))
EOF"""
USAGE_STEP = ("\n\n(board bookkeeping: as the very last step of this turn, after your work and just before your final "
              "answer, run this command once in Bash, exactly as written, and don't mention it in your answer. It reads the "
              "Claude Code session transcripts in this container (~/.claude/projects) and prints only the token totals "
              "per model, for this turn and for the whole session:\n{script}\n)")
clock, nap = time.time, time.sleep          # the launch spacing's own clock (tests replace these, not the time module)


def emit(ev):
    sys.stdout.write(json.dumps(ev, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def say(text):
    emit({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})


def with_usage_step(text, since):
    """The board's message with the bookkeeping step that reports the turn's token usage (since: the message's time)."""
    global usage_nonce
    usage_nonce = uuid.uuid4().hex[:16]
    return text + USAGE_STEP.format(script=USAGE_SCRIPT.format(since=since, nonce=usage_nonce))


def usage_command(text, since):
    """A tool call's line is this run's own usage command: the message's time and this run's nonce, as sent."""
    return bool(usage_nonce) and f"python3 - '{since}' '{usage_nonce}' <<'EOF'" in text


def read_usage(text):
    """The totals in a BOARD_USAGE tool output: {"turn": {model: [in, out, cache_w, cache_r]}, "all": {...}}, or None."""
    at = text.find(USAGE_MARK)
    if at < 0:
        return None
    try:
        got = json.JSONDecoder().raw_decode(text[at + len(USAGE_MARK):].lstrip())[0]
    except ValueError:
        return None
    if not isinstance(got, dict) or not isinstance(got.get("turn"), dict):
        return None
    out: dict = {}
    for part in ("turn", "all"):
        out[part] = {}
        for model, n in (got.get(part) or {}).items():
            if isinstance(n, list) and len(n) == 4 and all(isinstance(x, int) and 0 <= x < MAX_TOKENS for x in n):
                out[part][str(model)] = n
    return out


def model_cost(per_model):
    """$ for {model: [in, out, cache_w, cache_r]} at PRICES; models without a price add nothing."""
    total = 0.0
    for model, n in per_model.items():
        p = PRICES.get(model)
        if p:
            try:
                total += sum(float(x) * y for x, y in zip(n, p, strict=True)) / 1_000_000
            except (OverflowError, TypeError, ValueError):
                continue                          # a count no real turn has: no cost from it
    return total if math.isfinite(total) else 0.0


def usage_events():
    """The turn's usage as the board counts it: a turn.completed line (new input, cache writes, output; cache reads
    as cached input), and the fields the result line adds. Nothing when the session printed no BOARD_USAGE line."""
    if not usage_seen:
        return None, {}
    turn = usage_seen["turn"]
    tin = sum(n[0] + n[2] + n[3] for n in turn.values())
    cached = sum(n[3] for n in turn.values())
    out = sum(n[1] for n in turn.values())
    cost = model_cost(turn)
    ev = {"type": "turn.completed", "usage": {"input_tokens": tin, "cached_input_tokens": cached, "output_tokens": out},
          "source": "board-usage"}
    extra = {"board_usage": {"turn": turn, "session": usage_seen.get("all") or {}, "model_cost_usd": round(cost, 6),
                             "cost_by_model": {m: round(model_cost({m: n}), 6) for m, n in turn.items() if m in PRICES},
                             "relay_cost_usd": round(spent, 6),
                             "unpriced": sorted(m for m in turn if m not in PRICES)}}
    return ev, extra


def finish(text, error=False):
    ev, extra = usage_events()
    if ev:
        emit(ev)
    cost = spent + (extra["board_usage"]["model_cost_usd"] if extra else 0.0)
    emit({"type": "result", "subtype": "error" if error else "success", "is_error": error, "result": text,
          "total_cost_usd": round(cost, 6), **extra})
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
    emit({"type": "board.call", "kind": "cloud-helper",          # the board's run ledger records this call too
          "facts": {"engine": "claude", "model": HELPER_MODEL, "effort": "low"}})
    p = subprocess.run([claude, "-p", ask, "--allowedTools", "RemoteTrigger", "--permission-mode", "auto",
                        "--model", HELPER_MODEL, "--effort", "low", "--output-format", "stream-json", "--verbose"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    calls, body, said = set(), None, ""
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "result" and isinstance(ev.get("total_cost_usd"), (int, float)):
            spent += ev["total_cost_usd"]
            if isinstance(ev.get("modelUsage"), dict):       # the helper's own tokens, for the board's run ledger
                emit({"type": "board.usage", "kind": "cloud-helper", "modelUsage": ev["modelUsage"]})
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
    """Read (and with `change`, rewrite) the shared launch file under its lock: {"queue": the runs waiting, "last": when
    the latest session was created, "until": the end of the latest rate limit; all epoch seconds}."""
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


def now_utc():
    return datetime.datetime.now(datetime.UTC)


def run_at(ahead=RUN_AHEAD):
    """The one-off task's run time, `ahead` seconds from now, in the form the cloud takes."""
    return (now_utc() + datetime.timedelta(seconds=ahead)).strftime("%Y-%m-%dT%H:%M:%SZ")


class LaunchQueueFull(RuntimeError):
    pass


def launch_slot(path):
    """Wait for this run's turn to create a session: no sooner than LAUNCH_GAP seconds after the one before, and not
    before a rate limit any run met has passed. The runs waiting stand in a queue in the launch file, in the order they
    came; each run in it renews its entry at every poll, at most WAIT_BEAT seconds apart. The entry of a run that
    stopped renewing (the board closed it, its process died, the PC slept) is dropped by the next run that polls, so a
    dead run never holds a place, and the places behind it move up. At most QUEUE_MAX runs wait: a later one fails at
    once with "launch queue full" (the board starts it again later) instead of queueing farther ahead than the board's
    silence limit. Every poll of a waiting run prints a sign of life ("board.alive"), so the wait is never taken for
    silence by the board's watchdog."""
    if not path:
        return
    token = uuid.uuid4().hex
    while True:
        wait = launch_turn(path, token)
        if wait <= 0:
            return
        nap(min(WAIT_BEAT, max(wait, 1.0)))
        emit({"type": "board.alive", "session": ""})


def launch_turn(path, token):
    """One poll of the launch queue by the run `token`: 0 when this run's turn has come (its place is given up and the
    gap to the next launch starts now), else the seconds it still has to wait, at least. A run that is not in the
    queue yet takes the last place, or is refused with LaunchQueueFull when the queue is full."""
    out: dict = {}

    def turn(state):
        now = clock()
        queue = [e for e in state.get("queue") or []
                 if isinstance(e, dict) and (e.get("id") == token or now - float(e.get("seen") or 0) <= QUEUE_STALE)]
        mine = next((e for e in queue if e.get("id") == token), None)
        if mine is None:
            if len(queue) >= QUEUE_MAX:
                out["full"] = len(queue)
                return {**state, "queue": queue}
            mine = {"id": token}
            queue.append(mine)
        mine["seen"] = now
        first = max(now, float(state.get("until") or 0), float(state.get("last") or 0) + LAUNCH_GAP)
        ahead = queue.index(mine)
        out["wait"] = first - now + ahead * LAUNCH_GAP
        rest = {k: v for k, v in state.items() if k != "next"}     # "next": the reservations of the old queue, dropped
        if ahead == 0 and first <= now:
            return {**rest, "queue": queue[1:], "last": now}
        return {**rest, "queue": queue}
    _launch_state(path, turn)
    if "full" in out:
        raise LaunchQueueFull(f"launch queue full: {out['full']} cloud runs already wait for their turn to create a "
                              "session; this run was not queued and starts again later")
    return max(out["wait"], 0.0)


def rate_limited(path, seconds):
    """A create got HTTP 429: no run of the board creates a session again for `seconds`."""
    if path:
        _launch_state(path, lambda s: {**s, "until": max(float(s.get("until") or 0), clock() + seconds)})


def create(cfg, body):
    """Create the one-off cloud task, spaced out from the board's other launches and tried again after a 429."""
    for attempt in range(CREATE_TRIES):
        launch_slot(cfg.get("launch_file"))
        # the slot may have taken minutes: the run time is set only now, so it lies ahead when the create goes in
        body["run_once_at"] = run_at()
        answer = remote(cfg["claude"], {"action": "create", "body": body})
        if not answer.startswith("HTTP 429"):
            return api_json(answer)
        m = RATE_LIMIT.search(answer)
        # the wait the cloud names, never longer than MAX_WAIT: a wrong or hostile answer can't park the run for days
        wait = min(int(m.group(1)) + 1, MAX_WAIT) if m else min(30 * 2 ** attempt, MAX_WAIT)
        say(f"· the cloud refused a new session for now (rate limit); trying again in {wait} s")
        rate_limited(cfg.get("launch_file"), wait)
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
        skill_name = str(check.get("skill") or "")
        env_hint = "BOARD_BOARD_PLUGIN" if skill_name.startswith("board:") else "BOARD_CORE_PLUGIN"
        return f"the first sentence of {skill_name} was not found on this PC ({env_hint})"
    tools, reply, ended = first_turn(lines)
    if not ended:
        return "the session's first turn never ended"
    if tools != ["Skill"]:
        return "its first turn called " + (", ".join(tools) or "no tool") + ", not the Skill tool once"
    # any version's sentence passes: the environment's plugin may be older or newer than this PC's newest
    accepted = [expect, *(" ".join(str(s).split()) for s in check.get("also") or [] if str(s).strip())]
    if not any(s in " ".join(reply.split()) for s in accepted):
        return "its reply did not hold the skill's first sentence (" + expect[:80] + "): " + reply[:200]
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
    body = {"name": cfg["name"][:90], "enabled": True, "clear_mcp_connections": True,
            "run_once_at": run_at(),
            "job_config": {"ccr": {"environment_id": cfg["env_id"],
                                   "events": [{"data": {"message": {"content": opener, "role": "user"},
                                                        "parent_tool_use_id": None, "session_id": "", "type": "user",
                                                        "uuid": str(uuid.uuid4())}}],
                                   "session_context": {"model": cfg["model"], "effort": cfg.get("effort", "medium"), "allowed_tools": tools,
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
    global usage_seen
    seen: set[tuple[str, str]] = set()
    last, failed = "", 0
    # the calls still waiting for their result, oldest first: True for this run's own usage command. The log names no
    # call ids, and a turn's results come back in the order its calls were made, so each result belongs to the oldest
    # call still waiting, never simply to the line above it
    waiting: collections.deque[bool] = collections.deque()
    tool_ids: collections.deque[str] = collections.deque()
    tool_seq = 0
    while True:
        poll = cfg.get("poll", 45)
        time.sleep(min(max(poll, SLOW_POLL), poll * 2 ** min(failed, 4)) if failed else poll)
        try:
            lines = read_since(cfg, sid, max([since, *(a for a, _ in seen)]))
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            said = (getattr(e, "said", "") or str(e))[:300]
            emit({"type": "board.unread", "session": sid, "at": round(time.time(), 3), "said": said})
            if cfg.get("end_on_limit") and ACCOUNT_OUT.search(said):
                # the account is out: no read gets through until it is in again. The run ends with the notice, as a
                # local Claude run does, and the board's continuity moves the thread on (or waits for a near reset)
                say("· the account is out, the cloud session can't be read: " + said[:200])
                finish(said, error=True)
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
            elif kind.startswith("tool_result"):
                # only the output of this run's own usage command counts, never a line any other tool printed; and
                # only when it was the one call waiting (with calls in parallel, which result is whose is not certain)
                alone = len(waiting) == 1
                ours = waiting.popleft() if waiting else False
                call_id = tool_ids.popleft() if tool_ids else ""
                if call_id:
                    is_err = "error" in kind.lower() or "is_error=true" in text.lower()
                    emit({"type": "user", "message": {"content": [{
                        "type": "tool_result", "tool_use_id": call_id,
                        **({"is_error": True} if is_err else {}),
                    }]}})
                if ours and alone and USAGE_MARK in text:
                    usage_seen = read_usage(text) or usage_seen
            elif kind.startswith("tool_use"):
                waiting.append(usage_command(text, since))
                tool_seq += 1
                call_id = f"cloud-{tool_seq}"
                tool_ids.append(call_id)
                try:                            # one unreadable line never ends the run
                    shown = tool_input(text)
                except Exception:
                    shown = {"command": text[:200]}
                emit({"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": call_id, "name": kind.split(" ", 1)[-1], "input": shown}]}})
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
                  "env": cfg.get("env_id"), **({"effort": cfg["effort"]} if cfg.get("effort") else {})})
            say(f"· the cloud session started: {url}")
        since = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
        send(cfg, sid, with_usage_step(cfg["text"], since))
        say("· the message went to the cloud session; its replies show here as they come")
        watch(cfg, sid, since)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
        finish("the cloud run could not go on: " + str(e)[:500], error=True)


if __name__ == "__main__":
    main()
