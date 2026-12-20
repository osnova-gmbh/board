"""One run of a board thread in the cloud: a Claude Code cloud session on claude.ai, with every repository it needs.

Started detached by the board:  python -I cloud_runner.py <run.json>
run.json: {claude, name, repos: [https://github.com/owner/repo, ...], model, env_id, text, session, poll,
           skills_check: null | {skill, expect}, launch_file, end_on_limit, handover}

How (the route a board thread proved on 11 Dec 2026):
  start   a session is made from a one-off cloud scheduled task (Claude Code's RemoteTrigger tool, "create" with every
          repository as a source and run_once_at a minute ahead), so the session gets all of them cloned and never
          asks to add one. RemoteTrigger is a tool inside Claude Code, not a command: a short `claude -p` call in auto
          permission mode makes the call and the runner takes the tool's raw answer from the event stream.
          The task's own first message only says the task comes next; the board's message then goes in as below,
          unchanged (a model never copies it).
  message `claude -p <text> --cloud <session>` puts a message into the session (it answers on its own).
          A session the cloud says is archived takes no message again: with `handover` (the thread's goal and last
          report) a new session is started, told the handover first, and announced as {"type": "board.cloud"} so
          the board saves it for the thread's next runs; without `handover` the run ends with the cloud's words.
  watch   RemoteTrigger get_run_log every `poll` seconds: the session's replies after the message are written out
          as Claude's own stream-json lines (assistant text, then one "result"), which the board already reads.
          Each read goes back page by page to the last line already seen (a PC that slept missed many), and a
          read while the turn goes on ends with {"type": "board.alive"}: the session still works. A read that fails
          says so: {"type": "board.unread", "at": <epoch>, "said": <the helper's own words>}. When those words are
          the account's usage limit, the board waits for the reset instead of counting the silence; the reads go on,
          slower, until one gets through.
  launch  session creations are spaced out across all the board's cloud runs (launch_file holds when the next may
          go), and a create refused with HTTP 429 ("Try again in Ns") waits N seconds and tries again: 20 sessions at
          once got 429 for half of them (Dec 2026). A run waiting for its slot says so every WAIT_REPORT seconds
          ({"type": "board.waiting", "until": <epoch>, "why": "queue" | "rate limit", "slot", "file"}): it has no
          session yet and nothing else to say, and the board took that silence for a dead run (19 Dec: runs waiting
          up to 53 min for a slot were closed as silent and retried, each retry claiming one more slot).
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
  full    get_run_log trims every event, ends it with "… [+N chars]" and puts it on one line (its line breaks become
          spaces). The cut depends on the event's kind (LOG_CUTS, counted in a real session's log on 19 Dec 2026):
          assistant text 2,000 characters, a user message 1,000, a tool output 400, a tool call's input 300. RemoteTrigger
          has no other read of a session's events (its actions: list, get, create, update, run, list_runs, get_run_log;
          get_run_log takes only session_id and cursor, and its cursor pages through events, never through one event).
          So an answer whose last line is cut is read again from the session itself: one more message asks it to run
          FETCH_SCRIPT once per part, which finds the answer in its own Claude Code transcript, compresses it and prints
          one part of it per call, base64, small enough for a tool output's 400 characters, with the parts' count, the
          compressed length and the start of the answer's sha256. Parts the session left out, or the log showed cut,
          are asked for again (FETCH_ROUNDS). The runner reads the parts through get_run_log as usual and checks them.
          When that fails, the cut answer is never given as a whole one: its marker stays, a note says the rest could
          not be read, and the result line carries {"board_incomplete": {...}} (the board keeps it on the message as
          "incomplete"). (Until 19 Dec the parts were 1,400 characters of base64: the log kept 400 of each, so every
          long answer came back "part 1 came back unreadable", or wrong parts that broke later.)
  brief   the board's message goes in whole or the thread says it didn't. A message longer than a command line holds
          (ARG_LIMIT) goes in as several messages, one after the other: each but the last asks the session to keep it
          and reply "part k kept", and the next goes only after that reply. Every message's arrival is checked in the
          log: its user event shows how many characters the session got ("… [+N chars]" counts the rest), and a
          message that arrived shorter than it went is said in the thread and on the result ({"board_incomplete":
          {"brief": {...}}}). A send that fails on the way (19 Dec: "read ECONNRESET") is tried again, unless the log
          shows the message arrived after all: it never goes in twice.
  reads   every read of a session (get_run_log, list_runs) is a RemoteTrigger call, and RemoteTrigger exists only
          inside a model turn: one `claude -p` helper per read cost ~60 launches a minute with 47 cloud threads (19 Dec
          2026: 11k helper runs, 1.2B cache-read tokens a day). So a run with a launch file reads through one shared
          broker: it drops its request in <launch file's folder>/cloud-reads/ and waits for the answer file. The
          first run that finds no live broker (broker.lock: pid and heartbeat) starts it detached
          (`cloud_runner.py --broker <folder>`); it batches up to BATCH_MAX pending requests into ONE helper run that
          makes one RemoteTrigger call each, maps every answer back by the call's own input, and exits after
          BROKER_IDLE seconds without requests. A request whose call the helper left out gets an error, and the run's
          usual retry takes it. Creates and sends stay the run's own. Every run's session is still read every `poll`
          (never less often while quiet): a session that ended, failed or was archived shows up in the next round's
          batch, at the price of one more call in a shared helper run, not one more helper run.
          No model-free route: Claude Code documents no read of a cloud session's log or status outside a model turn
          (`claude -p --cloud <id>` only queues a message, `--teleport` takes the session over, the routines HTTP API
          only fires a run, local transcripts under ~/.claude/projects hold no cloud run and their format is internal),
          so the one shared helper stays the reader.
stdout: {"type": "board.cloud", "session", "url", "trigger", "model", "env"} once the session is known, then the
lines above.
There is no way to stop a cloud session from here: stopping the run stops watching it. The session goes on, and
the next message goes into it again.
"""
import base64
import collections
import datetime
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
import time
import uuid
import zlib

sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
# Windows: a process without a console (started detached, from an agent's shell, from a test) gives every console
# program it starts a window of its own (19 Dec: dozens popped up on the owner's desktop during test runs). A hidden
# console (CREATE_NO_WINDOW) is shared by the child's own children, so nothing shows. A call that chose flags keeps them.
if os.name == "nt" and not getattr(subprocess.Popen, "_board_no_window", False):
    _popen_init = subprocess.Popen.__init__

    def _quiet_init(self, *args, **kw):
        if len(args) < 13 and not kw.get("creationflags"):   # creationflags is Popen's 13th positional argument
            kw["creationflags"] = 0x08000000                # CREATE_NO_WINDOW
        _popen_init(self, *args, **kw)
    subprocess.Popen.__init__ = _quiet_init  # type: ignore[method-assign]
    subprocess.Popen._board_no_window = True  # type: ignore[attr-defined]
HELPER_MODEL = "claude-haiku-5-5"        # only makes one tool call per step
ARG_LIMIT = 30000                         # a Windows command line holds 32767 characters
LINE = re.compile(r"^\[(\d{4}-\d\d-\d\dT[\d:.]+)Z?\] ([^:]+): ?(.*)$")
CUT = re.compile(r"…\s*\[\+\d+ chars\]\s*$")
PAGES = 25                                # get_run_log pages read back at most (200 events each)
QUIET_FAILS = 3                           # failed reads in a row before one is said
# how long a session may show no event of its own and still be taken as working: past it the runner stops saying
# "board.alive", so a session that went idle or hung without a result is closed by the board's watchdog as usual
IDLE = float(os.environ.get("BOARD_CLOUD_IDLE_S") or 60 * 60)
# the cloud refuses a task while the account runs too many at once ("env[error] Too many tasks at once. Try again in a
# few minutes."): the session then sits idle with the task never begun, and nothing sends it again (19 Dec: 14 runs
# stood like that for 1.5 h after a burst of launches). The task goes in again after a short, growing, jittered wait.
BUSY = re.compile(r"too many tasks", re.I)
BUSY_TRIES = 12                           # refusals in a row before the run ends (then the board's continuity goes on)
BUSY_MAX = 600                            # longest wait before the task goes in again, seconds
BUSY_FIRST = float(os.environ.get("BOARD_CLOUD_BUSY_WAIT_S") or 60)   # the first such wait (it doubles, jittered)
# seconds between two session creations: burst smoothing only, never a queue (the owner: dispatch starts at once).
# A restart's relaunch is spread out where it starts, in board/app.py continue_cut_off
LAUNCH_GAP = float(os.environ.get("BOARD_CLOUD_LAUNCH_GAP") or 0.25)
START_POLL = float(os.environ.get("BOARD_CLOUD_START_POLL_S") or 20)   # how often a new session is looked for
READY_POLL = float(os.environ.get("BOARD_CLOUD_READY_POLL_S") or 10)   # how often its "ready" is looked for
MAX_WAIT = 600                            # longest wait after a 429, named or backed off
RETRY_429_MAX = 120                       # one run's longest back-off after a 429 naming no wait (jittered, its own)
CREATE_TRIES = 6                          # creates refused with HTTP 429 before the run gives up
RATE_LIMIT = re.compile(r"Try again in (\d+)\s*s", re.I)
WAIT_REPORT = float(os.environ.get("BOARD_CLOUD_WAIT_REPORT_S") or 60)   # a run waiting for its launch slot says so this often
STALE_LOCK = 180                          # a launch lock older than this was left by a run that died
SKILL_OPENER = ("Call the Skill tool once with skill {skill}, use no other tool, then reply with the first sentence "
                "of its body.")
# what the helper says when the account can't make the call: a usage limit, a spent quota, a sign-in that no longer
# holds (board/continuity.py SIGNATURES["claude"], the same words; tests/test_cloud_threads.py keeps the two together)
ACCOUNT_OUT = re.compile(r"(?i)(?:hit|reached)\s+(?:your|the)\s+(?:[\w-]+\s+){0,3}limit|"
                         r"(?:usage|session|weekly|[\w-]+-hour)\s+limit\s+(?:reached|hit|exceeded)|"
                         r"out of usage credits|credit balance is too low|"
                         r"(?:invalid api key|please run /login|oauth token (?:has )?expired|not logged in)")
# what `claude --cloud <session>` answers for a session that was archived: {"ok":false,...,"error":"cloud session
# session_... is archived and cannot accept new messages"} and "Error: failed to send message to cloud session ..."
ARCHIVED = re.compile(r"cloud session \S+ is archived|archived and cannot accept new messages", re.I)
ATTACH_IDLE = float(os.environ.get("BOARD_CLOUD_ATTACH_IDLE_S") or 15 * 60)   # quiet this long: not working any more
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
# get_run_log's cut of one event, by its kind: characters of the flattened text it keeps before "… [+N chars]"
# (counted in a real session's log on 19 Dec 2026, session_016igt9UYZSaUdfNtvXQgE2L: 115 events)
LOG_CUTS = {"assistant": 2000, "user": 1000, "result": 1000, "tool_result": 400, "tool_use": 300}
# an answer cut in the log is read again in parts (module docstring, "full"): each part is a tool output of its own,
# so a part's whole line has to fit in LOG_CUTS["tool_result"]: "BOARD_PART " nonce k/n sha16 length, then the part
# The limit: one part is 240 compressed bytes = 320 base64 characters (a line of about 375 with its header, under the
# 400 the log keeps of a tool output), and the session prints one part per Bash call, so an answer takes at most
# MAX_PARTS = 250 calls: 60,000 compressed bytes, about 190 kB of ordinary text. A longer one is not read again but
# marked incomplete. tests/test_cloud_answer_parts.py rebuilds a real answer from its parts byte for byte and
# checks these numbers against LOG_CUTS.
PART_BYTES = 240                           # compressed bytes per part: 320 characters of base64, a line under 380
MAX_PARTS = 250                            # longer answers (over 60 kB compressed) are not read again: marked incomplete
FETCH_ROUNDS = 3                           # asks for the parts still missing after the session's turn ended
HEAD_CHARS = 160                           # the start of the answer the session finds it by, as the log shows it
FETCH_WAIT = float(os.environ.get("BOARD_CLOUD_FETCH_S") or 15 * 60)   # longest wait for the parts, per ask
PART = re.compile(r"BOARD_PART ([0-9a-f]{16}) (?:(\d+)/(\d+) ([0-9a-f]{16}) (\d+) ([A-Za-z0-9+/=]*)(…)?|(none))")
FETCH_SCRIPT = r"""python3 - '{nonce}' 0 '{head}' <<'EOF'
import json,glob,os,sys,base64,hashlib,zlib
n,k,h=sys.argv[1],int(sys.argv[2]),base64.b64decode(sys.argv[3]).decode('utf-8','replace')
best=None
for f in glob.glob(os.path.expanduser('~/.claude/projects/**/*.jsonl'),recursive=True):
    for l in open(f,encoding='utf-8',errors='replace'):
        try:
            e=json.loads(l);c=e['message']['content']
            if e.get('type')!='assistant':
                continue
            t=c if isinstance(c,str) else ''.join(x.get('text','') for x in c if isinstance(x,dict) and x.get('type')=='text')
        except Exception:
            continue
        if t and ' '.join(t.split()).startswith(h):
            ts=str(e.get('timestamp') or '')
            if best is None or ts>=best[0]:
                best=(ts,t)
if best is None:
    print('BOARD_PART '+n+' none')
    sys.exit()
b=best[1].encode('utf-8');z=zlib.compress(b,9);m=max(1,-(-len(z)//{size}))
print('BOARD_PART %s %d/%d %s %d %s'%(n,k,m,hashlib.sha256(b).hexdigest()[:16],len(z),base64.b64encode(z[k*{size}:(k+1)*{size}]).decode()))
EOF"""
FETCH_ASK = ("(board relay: your last answer is longer than the board can read from this session's log, so the board "
             "reads it in parts. Run the command below in Bash, exactly as written. It prints one line, BOARD_PART, "
             "holding k/n: then run the same command once more for each k from 1 to n-1, changing only the 0 after "
             "the first quoted argument to k, one Bash call per part (never several parts in one call: the log keeps "
             "only the start of each call's output). Change no file and do no other work. When every part is printed, "
             "reply with exactly: parts sent.)\n{script}")
FETCH_MORE = ("(board relay: some parts of your last long answer did not come through the log. Run the command below "
              "in Bash once for each of these k values: {ks}, changing only the 0 after the first quoted argument to k, "
              "one Bash call per part. Change no file and do no other work. Then reply with exactly: parts sent.)\n"
              "{script}")
INCOMPLETE_NOTE = ("\n\n(the board could not read the rest of this answer from the cloud session: {why}. What is above "
                   "is cut where the marker shows; the whole answer is in the cloud session.)")
BRIEF_NOTE = ("\n\n(board: the cloud session got only {got} of the {sent} characters of the message it answered: the "
              "message was cut on its way in, so this answer may miss what the rest asked.)")
SEND_TRIES = 4                             # sends that failed on the way (ECONNRESET, a timeout) before the run gives up
SEND_RETRY = float(os.environ.get("BOARD_CLOUD_SEND_RETRY_S") or 10)   # first wait before a send is tried again
PART_KEEP = ("(board: this message is too long to go in at once, so it comes in {n} parts, one after the other. This "
             "is part {k} of {n}: keep it, do no work on it yet and use no tool, and reply with exactly: part {k} "
             "kept.)\n\n")
PART_LAST = ("(board: this is part {n} of {n}, the last. The message is parts 1 to {n} together, in order, with "
             "nothing between them: now work on the whole of it.)\n\n")
PART_WAIT = float(os.environ.get("BOARD_CLOUD_PART_WAIT_S") or 10 * 60)   # longest wait for "part k kept"
brief_cut: dict | None = None               # a message that reached the session shorter than it went: {got, sent}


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


def finish(text, error=False, incomplete=None):
    ev, extra = usage_events()
    if ev:
        emit(ev)
    if brief_cut:                             # the answer may be whole, the message it answered was not
        text += BRIEF_NOTE.format(**brief_cut)
        why = f"the message reached the cloud session cut ({brief_cut['got']} of {brief_cut['sent']} characters)"
        incomplete = {"why": why, **(incomplete or {}), "brief": dict(brief_cut)}
    cost = spent + (extra["board_usage"]["model_cost_usd"] if extra else 0.0)
    emit({"type": "result", "subtype": "error" if error else "success", "is_error": error, "result": text,
          "total_cost_usd": round(cost, 6), **extra, **({"board_incomplete": incomplete} if incomplete else {})})
    sys.exit(0)


class NotMade(RuntimeError):
    """The helper run made no RemoteTrigger call; `said` is its own answer (a usage-limit notice, say)."""

    def __init__(self, text, said=""):
        super().__init__(text)
        self.said = said


def remote(claude, inp, timeout=240):
    """One RemoteTrigger call, made by a short Claude Code run. Returns the API's JSON answer, or raises."""
    global spent
    # Claude Code may defer RemoteTrigger (no schema until ToolSearch loads it): the helper may load it, never anything
    # else. 19 Dec: after a restart, helpers that looked it up first ended with "done" and no call (ToolSearch denied)
    ask = ("Call the RemoteTrigger tool exactly once, with exactly this input (copy it unchanged, add or drop no "
           "field):\n" + json.dumps(inp) + "\nIf RemoteTrigger is not loaded yet, first load it with ToolSearch "
           "(query \"select:RemoteTrigger\"). Then reply with the single word done. Do nothing else.")
    call_id = uuid.uuid4().hex
    helper_facts = {"engine": "claude", "model": HELPER_MODEL, "effort": "low"}
    emit({"type": "board.call", "kind": "cloud-helper", "callId": call_id,  # the board's run ledger records this call too
          "facts": helper_facts})
    try:
        p = subprocess.run([claude, "-p", ask, "--allowedTools", "RemoteTrigger,ToolSearch", "--permission-mode", "auto",
                            "--model", HELPER_MODEL, "--effort", "low", "--output-format", "stream-json", "--verbose"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except Exception as exc:
        emit({"type": "board.call_end", "kind": "cloud-helper", "callId": call_id, "engine": "claude",
              "outcome": "error", "reason": type(exc).__name__})
        raise
    calls, body, said, emitted_usage = set(), None, "", False
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "result":
            if isinstance(ev.get("total_cost_usd"), (int, float)):
                spent += ev["total_cost_usd"]
            if isinstance(ev.get("modelUsage"), dict) and ev["modelUsage"]:  # the helper's own tokens, for the run ledger
                emit({"type": "board.usage", "kind": "cloud-helper", "callId": call_id, "engine": "claude",
                      "modelUsage": ev["modelUsage"]})
                emitted_usage = True
            elif isinstance(ev.get("usage"), dict) and ev["usage"]:
                emit({"type": "board.usage", "kind": "cloud-helper", "callId": call_id, "engine": "claude",
                      "model": HELPER_MODEL, "usage": ev["usage"]})
                emitted_usage = True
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
    if not emitted_usage:
        outcome = "limit" if ACCOUNT_OUT.search(said or p.stdout[-500:] or p.stderr[-500:]) else ("error" if body is None else "empty")
        emit({"type": "board.call_end", "kind": "cloud-helper", "callId": call_id, "engine": "claude", "outcome": outcome})
    if body is None:
        raise NotMade("the RemoteTrigger call was not made: " + (said[:300] or p.stdout[-300:] or p.stderr[-300:]).strip(),
                      said)
    return body


# ---- the shared read broker (module docstring, "reads") ---------------------------------------------------------------
READS_DIR = "cloud-reads"                  # next to the launch file: the runners' read requests and their answers
BROKER_LOCK = "broker.lock"                # {"pid", "beat"}: the one broker serving them
BROKER_STALE = 60                          # a lock whose heartbeat is older than this was left by a broker that died
BROKER_BEAT = 5                            # how often the broker renews its heartbeat
BROKER_IDLE = float(os.environ.get("BOARD_CLOUD_BROKER_IDLE_S") or 120)   # no request this long: the broker exits
BATCH_WAIT = float(os.environ.get("BOARD_CLOUD_BATCH_WAIT_S") or 2.5)     # a request waits this long for others
BATCH_MAX = 10                             # reads in one helper run at most
BATCH_HELPERS = 3                          # helper runs at once at most
READ_WAIT = float(os.environ.get("BOARD_CLOUD_READ_WAIT_S") or 600)       # a runner's longest wait for its answer
BROKER_SPAWN_GAP = 10                      # seconds a runner gives a broker it started to take the lock
OLD_FILES = 900                            # answers nobody took and claims nobody answered are cleared after this
# Windows process flags: the broker outlives the runner that started it
# CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP, never DETACHED_PROCESS: a process with no console at all gives every
# console program it starts (each claude helper) a new, visible console window on the owner's desktop; with a hidden
# console of its own, its helpers share that one and nothing shows (19 Dec: the first broker opened dozens of windows)
DETACHED = 0x08000000 | 0x00000200
NO_WINDOW = 0x08000000                     # CREATE_NO_WINDOW, for the broker's helper runs as well
BREAKAWAY = 0x01000000                     # CREATE_BREAKAWAY_FROM_JOB


def pid_alive(pid):
    """Process `pid` still runs. Never os.kill(pid, 0) on Windows: there it ends the process."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, pid)              # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return bool(ctypes.GetLastError() == 5)  # type: ignore[attr-defined]  # access denied: it exists
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return True
            return bool(code.value == 259)                   # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:                                                     # a zombie of our own (a broker this runner started)
        return os.waitpid(pid, os.WNOHANG)[0] != pid
    except ChildProcessError:
        return True


def reads_dir(cfg):
    """The shared folder of read requests, or "" when the run has no launch file (reads then go out one by one)."""
    path = cfg.get("launch_file")
    if not path or os.environ.get("BOARD_CLOUD_SHARED_READS", "1") == "0":
        return ""
    return os.path.join(os.path.dirname(os.path.abspath(path)), READS_DIR)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(path, value):
    """Write a file whole or not at all: a temporary file, then os.replace (atomic, also on Windows)."""
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f)
    for _ in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:                  # Windows: a reader has the target open this instant
            time.sleep(0.05)
    try:
        os.remove(tmp)
    except OSError:
        pass
    raise OSError(f"could not write {path}")


def broker_live(folder):
    """A broker serves `folder`: its lock holds a running pid and a heartbeat newer than BROKER_STALE."""
    lock = os.path.join(folder, BROKER_LOCK)
    got = _read_json(lock)
    if got is None:
        try:                                     # being written this instant: live while it is fresh
            return time.time() - os.path.getmtime(lock) < BROKER_STALE
        except OSError:
            return False
    try:
        beat = float(got.get("beat") or 0)
    except (TypeError, ValueError):
        beat = 0.0
    return time.time() - beat < BROKER_STALE and pid_alive(got.get("pid"))


def start_broker(folder):
    """Start the shared broker, detached: the same interpreter, isolated, this file with --broker <folder>."""
    os.makedirs(folder, exist_ok=True)
    # it serves every thread's runs, so it carries no one thread's mark (board/peers.py MARK, BOARD_RUN_THREAD): the
    # board never takes it for that thread's agent, nor clears it with that thread's leftovers
    env = {k: v for k, v in os.environ.items() if k not in ("BOARD_AGENT_RUN", "BOARD_RUN_THREAD")}
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                "close_fds": True, "cwd": os.path.dirname(os.path.abspath(__file__)), "env": env}
    cmd = [sys.executable, "-I", os.path.abspath(__file__), "--broker", folder]
    if sys.platform != "win32":
        subprocess.Popen(cmd, start_new_session=True, **kw)
        return
    try:                                         # out of the starting run's job where the job allows it
        subprocess.Popen(cmd, creationflags=DETACHED | BREAKAWAY, **kw)
    except OSError:                              # it doesn't (the board's run jobs): inside it, still detached
        subprocess.Popen(cmd, creationflags=DETACHED, **kw)


def broker_read(folder, claude, inp, wait=None):
    """One read through the shared broker: drop the request, start the broker when none serves, wait for the answer.
    Returns the broker's answer {"ok", "body" | "error", "said", "ledger"?, "cost"?}; raises RuntimeError when none
    came within READ_WAIT."""
    os.makedirs(folder, exist_ok=True)
    rid = uuid.uuid4().hex
    req, res, work = (os.path.join(folder, f"{p}-{rid}.json") for p in ("req", "res", "work"))
    ask = {"id": rid, "claude": claude, "input": inp, "at": time.time(), "pid": os.getpid()}
    _write_json(req, ask)
    end = time.time() + (READ_WAIT if wait is None else wait)
    spawned = -float(BROKER_SPAWN_GAP)
    checked = 0.0
    while time.time() < end:
        got = _read_json(res)
        if got is not None:
            try:
                os.remove(res)
            except OSError:
                pass
            return got
        if time.time() - checked >= 2:
            checked = time.time()
            if not broker_live(folder) and time.time() - spawned >= BROKER_SPAWN_GAP:
                if not os.path.exists(req) and not os.path.exists(res):
                    _write_json(req, ask)        # claimed by a broker that died before it answered: asked again
                    try:
                        os.remove(work)
                    except OSError:
                        pass
                start_broker(folder)
                spawned = time.time()
        time.sleep(0.2)
    for path in (req, work):
        try:
            os.remove(path)
        except OSError:
            pass
    raise RuntimeError(f"the shared cloud reader gave no answer within {int(end - ask['at'])} s")


def read(cfg, inp):
    """A read of the cloud (get_run_log, list_runs): through the shared broker when the run has a launch file, else
    one helper run of its own (remote). The run ledger gets the helper run once, from the runner it is counted to."""
    global spent
    folder = reads_dir(cfg)
    if not folder:
        return remote(cfg["claude"], inp)
    got = broker_read(folder, cfg["claude"], inp)
    ledger = got.get("ledger")
    if isinstance(ledger, dict):
        call_id = uuid.uuid4().hex
        emit({"type": "board.call", "kind": "cloud-helper", "callId": call_id,
              "facts": {"engine": "claude", "model": HELPER_MODEL, "effort": "low"}})
        if isinstance(ledger.get("modelUsage"), dict):
            emit({"type": "board.usage", "kind": "cloud-helper", "callId": call_id, "engine": "claude",
                  "modelUsage": ledger["modelUsage"]})
        elif isinstance(ledger.get("usage"), dict):
            emit({"type": "board.usage", "kind": "cloud-helper", "callId": call_id, "engine": "claude",
                  "model": HELPER_MODEL, "usage": ledger["usage"]})
        else:
            emit({"type": "board.call_end", "kind": "cloud-helper", "callId": call_id, "engine": "claude",
                  "outcome": str(ledger.get("outcome") or "error")})
    if isinstance(got.get("cost"), (int, float)):
        spent += got["cost"]
    if got.get("ok") and isinstance(got.get("body"), str):
        return got["body"]
    raise NotMade(str(got.get("error") or "the shared cloud reader gave no answer"), str(got.get("said") or ""))


# all calls in ONE assistant message, as parallel tool calls: every further turn re-reads the whole context (cache
# reads), so a batch costs about as many turns as one read, not one turn per read
BATCH_ASK = ("Call the RemoteTrigger tool once for each of the {n} inputs below, all of them in one single message as "
             "parallel tool calls, one JSON object per line, with exactly "
             "that input each time (skip none, call none twice; copy each unchanged, add or drop no field):\n{lines}\nIf RemoteTrigger is not "
             "loaded yet, first load it with ToolSearch (query \"select:RemoteTrigger\"). Then reply with the single word done. Do nothing else.")


def batch_call(claude, inputs, timeout=None):
    """One helper run making a RemoteTrigger call for each of `inputs` (distinct). Returns (answers: the API's answer
    per input index, said: the helper's own words, ledger: its usage for the run ledger, cost)."""
    ask = BATCH_ASK.format(n=len(inputs), lines="\n".join(json.dumps(i) for i in inputs))
    ledger: dict = {}
    try:
        p = subprocess.run([claude, "-p", ask, "--allowedTools", "RemoteTrigger,ToolSearch", "--permission-mode", "auto",
                            "--model", HELPER_MODEL, "--effort", "low", "--output-format", "stream-json", "--verbose"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout or min(120 + 30 * len(inputs), 540),
                           creationflags=NO_WINDOW if sys.platform == "win32" else 0)
    except Exception as exc:
        return {}, f"the helper run failed: {type(exc).__name__}", {"outcome": "error"}, 0.0
    calls: dict = {}                              # tool_use id -> the input it was made with
    answers: dict[int, str] = {}
    said, cost = "", 0.0
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "result":
            if isinstance(ev.get("total_cost_usd"), (int, float)):
                cost += ev["total_cost_usd"]
            if isinstance(ev.get("modelUsage"), dict) and ev["modelUsage"]:
                ledger = {"modelUsage": ev["modelUsage"]}
            elif isinstance(ev.get("usage"), dict) and ev["usage"]:
                ledger = {"usage": ev["usage"]}
            if isinstance(ev.get("result"), str):
                said = ev["result"]
        msg: dict = ev["message"] if isinstance(ev.get("message"), dict) else {}
        for c in msg.get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use" and c.get("name") == "RemoteTrigger":
                calls[c.get("id")] = c.get("input")
            elif c.get("type") == "tool_result" and c.get("tool_use_id") in calls:
                made = calls[c["tool_use_id"]]
                # by the call's own input, never by its place: the helper may make the calls in any order
                at = next((k for k, i in enumerate(inputs) if i == made and k not in answers), None)
                if at is None:
                    continue
                b = c.get("content")
                answers[at] = "".join(x.get("text", "") for x in b if isinstance(x, dict)) if isinstance(b, list) else str(b)
    if not said:
        said = (p.stdout[-300:] or p.stderr[-300:]).strip()
    if not ledger:
        ledger = {"outcome": "limit" if ACCOUNT_OUT.search(said or p.stderr[-500:]) else ("error" if not answers else "empty")}
    return answers, said, ledger, cost


def serve_batch(folder, claude, reqs):
    """Answer the claimed requests `reqs` [(id, input)] with one helper run; identical inputs share one call."""
    inputs: list = []
    for _, inp in reqs:
        if inp not in inputs:
            inputs.append(inp)
    try:
        answers, said, ledger, cost = batch_call(claude, inputs)
    except Exception as exc:                      # never a request left without an answer
        answers, said, ledger, cost = {}, f"the helper run failed: {type(exc).__name__}", {"outcome": "error"}, 0.0
    for n, (rid, inp) in enumerate(reqs):
        k = inputs.index(inp)
        out: dict = {"batch": len(inputs)}
        if k in answers:
            out.update(ok=True, body=answers[k])
        elif answers:                             # the helper left this one out: no words of its own about it
            out.update(ok=False, said="", error=f"the helper left this RemoteTrigger call out (it made {len(answers)} "
                                                 f"of {len(inputs)})")
        else:                                     # no call at all: its own words (a usage limit, say) are the reason
            out.update(ok=False, said=said, error="the RemoteTrigger call was not made: " + (said[:300] or "no call"))
        if n == 0:                                # the run's tokens and cost, counted once: to the first request's runner
            out.update(ledger=ledger, cost=cost)
        try:
            _write_json(os.path.join(folder, f"res-{rid}.json"), out)
        except OSError:
            pass
        try:
            os.remove(os.path.join(folder, f"work-{rid}.json"))
        except OSError:
            pass


def _take_lock(folder):
    lock = os.path.join(folder, BROKER_LOCK)
    for _ in range(3):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "beat": time.time()}, f)
            return True
        except FileExistsError:
            if broker_live(folder):
                return False
            gone = f"{lock}.stale-{os.getpid()}"   # a broker that died: its lock is taken over
            try:
                os.replace(lock, gone)
                os.remove(gone)
            except OSError:
                pass
        except OSError:
            return False
    return False


def _own_lock(folder):
    got = _read_json(os.path.join(folder, BROKER_LOCK))
    return got is None or str(got.get("pid")) == str(os.getpid())   # unreadable this instant: still ours


def broker(folder):
    """The shared reader: every few seconds the pending requests in `folder` go out in batches of BATCH_MAX, each one
    helper run, BATCH_HELPERS at once at most. It exits after BROKER_IDLE seconds with no request, or when another
    broker holds the lock."""
    import concurrent.futures
    os.makedirs(folder, exist_ok=True)
    if not _take_lock(folder):
        return
    lock = os.path.join(folder, BROKER_LOCK)
    pool = concurrent.futures.ThreadPoolExecutor(BATCH_HELPERS)
    running: set = set()
    last_req = beat = time.time()
    try:
        while os.path.isdir(folder):
            now = time.time()
            if now - beat >= BROKER_BEAT:
                if not _own_lock(folder):
                    break                         # another broker took over: it serves the requests from now on
                try:
                    _write_json(lock, {"pid": os.getpid(), "beat": now})
                except OSError:
                    pass
                beat = now
                for name in os.listdir(folder):  # answers nobody took, claims nobody answered
                    if name.startswith(("res-", "work-")):
                        try:
                            if now - os.path.getmtime(os.path.join(folder, name)) > OLD_FILES:
                                os.remove(os.path.join(folder, name))
                        except OSError:
                            pass
            running = {f for f in running if not f.done()}
            pending = []
            for name in os.listdir(folder):
                if name.startswith("req-") and name.endswith(".json"):
                    try:
                        pending.append((os.path.getmtime(os.path.join(folder, name)), name))
                    except OSError:
                        pass
            pending.sort()
            if pending:
                last_req = now
            free = BATCH_HELPERS - len(running)
            if pending and free > 0 and (len(pending) >= BATCH_MAX or now - pending[0][0] >= BATCH_WAIT):
                by_claude: dict[str, list] = {}
                for _, name in pending[:free * BATCH_MAX]:
                    rid = name[4:-5]
                    work = os.path.join(folder, f"work-{rid}.json")
                    try:
                        os.replace(os.path.join(folder, name), work)
                    except OSError:
                        continue
                    got = _read_json(work)
                    if not got or not isinstance(got.get("input"), dict) or not got.get("claude"):
                        try:
                            os.remove(work)
                        except OSError:
                            pass
                        continue
                    by_claude.setdefault(str(got["claude"]), []).append((rid, got["input"]))
                for claude, reqs in by_claude.items():
                    for k in range(0, len(reqs), BATCH_MAX):
                        running.add(pool.submit(serve_batch, folder, claude, reqs[k:k + BATCH_MAX]))
            if not running and not pending and now - last_req > BROKER_IDLE:
                break
            time.sleep(0.25)
    finally:
        pool.shutdown(wait=True)
        if _own_lock(folder):
            try:
                os.remove(lock)
            except OSError:
                pass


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


def now_utc():
    return datetime.datetime.now(datetime.UTC)


def _recount(state, now):
    """The launch file's queue, made whole again: "slots" holds every waiting run's claimed time (token: epoch
    seconds), "limited" the end of the last rate limit any run met, "next" when a new claim may go (kept for readers).
    A slot whose gap after it has passed is dropped. A file from before slots were kept counts its "next" as a limit."""
    slots = state.get("slots")
    limited = float(state.get("limited") or 0)
    if not isinstance(slots, dict):
        slots, limited = {}, max(limited, float(state.get("next") or 0))
    if limited > now + MAX_WAIT:                 # a stale far-future limit (an older board's queue): healed, not obeyed
        limited = 0.0
    slots = {str(k): float(v) for k, v in slots.items()
             if isinstance(v, (int, float)) and float(v) + LAUNCH_GAP >= now and float(v) <= now + MAX_WAIT}
    nxt = max([limited] + [at + LAUNCH_GAP for at in slots.values()])
    return {**state, "slots": slots, "limited": limited, "next": nxt}


def launch_slot(path):
    """Wait for this run's turn to create a session: no sooner than LAUNCH_GAP seconds after the one before, and not
    before a rate limit any run met has passed. The slot is taken under the lock, so two runs never get the same one.
    While it waits, the run says so every WAIT_REPORT seconds ({"type": "board.waiting", "until", "why", "slot",
    "file"}): the board takes a run waiting for its slot as alive until a little after that time, and frees the slot
    when it closes the run before then (board/cloud.py release_launch)."""
    if not path:
        return
    taken = {}
    token = uuid.uuid4().hex[:16]

    def take(state):
        now = clock()
        state = _recount(state, now)
        at = max(now, state["next"])
        taken["at"] = at
        taken["why"] = "rate limit" if state["limited"] >= at - 1 and state["limited"] > now else "queue"
        return _recount({**state, "slots": {**state["slots"], token: at}}, now)
    _launch_state(path, take)
    while True:
        wait = taken["at"] - clock()
        if wait <= 0:
            return
        emit({"type": "board.waiting", "for": "launch", "until": round(taken["at"], 3), "why": taken["why"],
              "slot": token, "file": path})
        nap(min(wait, WAIT_REPORT))


def rate_limited(path, seconds):
    """A create got HTTP 429: no run of the board creates a session again for `seconds`."""
    def limit(state):
        state = _recount(state, clock())
        return _recount({**state, "limited": max(state["limited"], clock() + seconds)}, clock())
    if path:
        _launch_state(path, limit)


def create(cfg, body):
    """Create the one-off cloud task, spaced out from the board's other launches and tried again after a 429."""
    for attempt in range(CREATE_TRIES):
        launch_slot(cfg.get("launch_file"))
        # the slot may have taken minutes: the run time is set only now, so it lies ahead when the create goes in
        body["run_once_at"] = (now_utc() + datetime.timedelta(seconds=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        answer = remote(cfg["claude"], {"action": "create", "body": body})
        if not answer.startswith("HTTP 429"):
            return api_json(answer)
        m = RATE_LIMIT.search(answer)
        # this run's own wait: a 429 never holds the board's other runs back. The wait the cloud names is a floor (a
        # create before it only burns one of this run's tries); otherwise a short, jittered, doubling back-off. Capped
        # at MAX_WAIT, so a bogus figure can't park the run.
        named = int(m.group(1)) + 1 if m else 0
        backoff = min(10 * 2 ** attempt, RETRY_429_MAX) * random.uniform(0.5, 1.0)  # noqa: S311 -- jitter, not crypto
        wait = min(max(named, backoff), MAX_WAIT)
        say(f"· the cloud refused a new session for now (rate limit); trying again in {round(wait)} s")
        until = clock() + wait
        while (left := until - clock()) > 0:     # reported, so the board never closes a run waiting here as silent
            emit({"type": "board.waiting", "for": "launch", "until": round(until, 3), "why": "rate limit"})
            nap(min(left, WAIT_REPORT))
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
    at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=90)
    body = {"name": cfg["name"][:90], "enabled": True, "clear_mcp_connections": True,
            "run_once_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "job_config": {"ccr": {"environment_id": cfg["env_id"],
                                   "events": [{"data": {"message": {"content": opener, "role": "user"},
                                                        "parent_tool_use_id": None, "session_id": "", "type": "user",
                                                        "uuid": str(uuid.uuid4())}}],
                                   "session_context": {"model": cfg["model"], "effort": cfg.get("effort", "medium"), "allowed_tools": tools,
                                                       "sources": [{"git_repository": {"url": u}} for u in cfg["repos"]]}}}}
    for busy in range(1, BUSY_TRIES + 1):
        body["job_config"]["ccr"]["events"][0]["data"]["uuid"] = str(uuid.uuid4())
        made = create(cfg, body)
        trig = (made.get("trigger") or {}).get("id")
        if not trig:
            raise RuntimeError("the cloud task was not created: " + json.dumps(made)[:300])
        refused, found = "", None
        for _ in range(40):                                   # it fires about 90 s from now
            time.sleep(START_POLL)
            runs = api_json(read(cfg, {"action": "list_runs", "trigger_id": trig})).get("data") or []
            if runs:
                found = runs[0]
                break
        if found is None:
            raise RuntimeError(f"the cloud task {trig} never started a session")
        sid = "session_" + found["id"].split("_", 1)[1]
        url = found.get("url") or f"https://claude.ai/code/{sid}"
        lines: list[tuple[str, str, str]] = []
        for _ in range(30):                       # its "ready" first, so it is never taken for the task's answer
            lines = log_lines(read(cfg, {"action": "get_run_log", "session_id": sid}))
            # a sandbox the cloud refused ("env[error] Too many tasks at once"): the session never runs and is
            # archived, so nothing may go into it
            refused = next((t for _, k, t in lines if k.startswith("env[error]") and BUSY.search(t)), "")
            if refused or any(k == "result" for _, k, _ in lines):
                break
            time.sleep(READY_POLL)
        if not refused:
            if check:
                why = skills_loaded(check, lines)
                if why:                               # the task never goes into a session without its skills
                    say(f"· {why} ({url})")
                    finish("core skills did not load", error=True)
                say("· the core skills loaded in the cloud session")
            return sid, url, trig
        wait = min(BUSY_FIRST * 2 ** (busy - 1), BUSY_MAX) * random.uniform(0.5, 1.0)  # noqa: S311 -- jitter, not crypto
        # this run's own wait: a refusal never holds the board's other runs back (as with a 429)
        say(f"· the cloud refused the new session ({refused[:120]}); a new one is made in {round(wait)} s")
        until = clock() + wait
        while (left := until - clock()) > 0:         # reported, so the board never takes this wait for silence
            emit({"type": "board.waiting", "for": "launch", "until": round(until, 3), "why": "too many tasks"})
            nap(min(left, WAIT_REPORT))
    finish(f"the cloud refused a new session {BUSY_TRIES} times: too many tasks at once", error=True)
    raise AssertionError("unreachable")              # finish() ends the run


class SessionArchived(RuntimeError):
    """The cloud refused a message because the thread's saved session is archived: it never takes a message again."""


def read_since(cfg, sid, since):
    """The session's log lines back to `since`, oldest first. get_run_log gives the newest 200 events a page, so after
    a long gap (the PC slept while the session worked on) the older pages are read too, back to where it stood."""
    lines: list[tuple[str, str, str]] = []
    cursor = None
    for _ in range(PAGES):
        inp = {"action": "get_run_log", "session_id": sid}
        if cursor:
            inp["cursor"] = cursor
        body = read(cfg, inp)
        page = log_lines(body)
        lines = page + lines
        try:
            cursor = api_json(body).get("next_cursor")
        except (RuntimeError, ValueError):
            cursor = None
        if not cursor or not page or page[0][0] <= since:
            break
    return lines


def flat(text):
    """Text as get_run_log shows it: on one line, every run of white space one space."""
    return " ".join(text.split())


def stamp():
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")


def received(text):
    """How many characters of a message the session got, from its user event in the log (flattened, maybe cut)."""
    m = CUT.search(text)
    if not m:
        return len(text)
    more = re.search(r"\+(\d+)", m.group(0))
    return len(text[:m.start()]) + (int(more.group(1)) if more else 0)


def same_message(text, sent):
    """A user event in the log is this message: its start, as the log shows it, is the message's start."""
    shown, want = flat(CUT.sub("", text)), flat(sent)
    n = min(len(shown), len(want), 200)
    return n > 0 and shown[:n] == want[:n]


def got_short(got, sent):
    """A message that arrived shorter than it went: a real cut, not a counting difference (an emoji counted twice)."""
    return got < sent - max(20, sent // 50)


def check_arrival(text, sent):
    """The session's user event `text` for the message `sent`: a cut is kept for the result and said in the thread."""
    global brief_cut
    got, want = received(text), len(flat(sent))
    if got_short(got, want) and not brief_cut:
        brief_cut = {"got": got, "sent": want}
        say(f"· the cloud session got only {got} of the {want} characters of the message: it was cut on its way in")


def arrived(cfg, sid, since, sent):
    """The session's user event for `sent` after `since`, from its log: the event's text, or None (not there yet,
    or the log can't be read)."""
    try:
        lines = read_since(cfg, sid, since)
    except (RuntimeError, subprocess.TimeoutExpired):
        return None
    return next((t for at, k, t in lines if at > since and k == "user" and same_message(t, sent)), None)


def send(cfg, sid, text):
    """Put `text` into the session as one message; returns the time just before it went in. A send that fails on the
    way is tried again, but never when the log shows the message arrived after all, and never on the account's limit."""
    if len(text) > ARG_LIMIT:                   # deliver() splits long messages: this never cuts one silently
        raise RuntimeError(f"a message of {len(text)} characters is longer than a command line holds")
    since = stamp()
    said = ""
    for attempt in range(SEND_TRIES):
        try:
            p = subprocess.run([cfg["claude"], "-p", text, "--cloud", sid, "--output-format", "json"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
            said = (p.stdout + p.stderr)[-300:].strip()
            try:
                ok = json.loads(p.stdout.strip().splitlines()[-1]).get("ok")
            except (ValueError, IndexError, AttributeError):
                ok = False
        except subprocess.TimeoutExpired:
            ok, said = False, "the send took longer than 180 s"
        if ok:
            return since
        if ARCHIVED.search(said):              # the session never takes a message again: no retry, a fresh session
            raise SessionArchived("the message did not reach the cloud session: " + said)
        if ACCOUNT_OUT.search(said) or attempt == SEND_TRIES - 1:
            break
        time.sleep(SEND_RETRY * 2 ** attempt)
        if arrived(cfg, sid, since, text) is not None:
            return since
        say(f"· the message did not reach the cloud session ({said[-120:]}); sending it again")
    raise RuntimeError("the message did not reach the cloud session: " + said)


def split_message(text, room):
    """`text` in pieces of at most `room` characters, cut at a line break where one is near."""
    out = []
    while len(text) > room:
        at = text.rfind("\n", room // 2, room)
        at = at + 1 if at > 0 else room
        out.append(text[:at])
        text = text[at:]
    return [*out, text]


def wait_kept(cfg, sid, since, k, sent):
    """Wait for the session's turn on part k of a long message to end; its arrival is checked on the way."""
    end, seen_user = time.time() + PART_WAIT, False
    while time.time() < end:
        time.sleep(cfg.get("poll", 45))
        try:
            lines = read_since(cfg, sid, since)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            emit({"type": "board.unread", "session": sid, "at": round(time.time(), 3), "said": str(e)[:300]})
            continue
        for at, kind, text in lines:
            if at <= since:
                continue
            if kind == "user" and not seen_user and same_message(text, sent):
                seen_user = True
                check_arrival(text, sent)
            elif kind == "result" and seen_user:
                return
        emit({"type": "board.alive", "session": sid})
    raise RuntimeError(f"the cloud session did not take part {k} of the message within {int(PART_WAIT)} s")


def deliver_whole(cfg, sid, text, tail=""):
    """The board's message (`text`, then `tail`) into the session, whole: in one message when it fits a command line,
    else in parts that each wait for the session's "part k kept". Returns (the time just before the last message
    went in, that message)."""
    whole = text + tail
    if len(whole) <= ARG_LIMIT:
        return send(cfg, sid, whole), whole
    room = ARG_LIMIT - len(tail) - max(len(PART_KEEP), len(PART_LAST)) - 20
    pieces = split_message(text, room)
    n = len(pieces)
    say(f"· the message is {len(whole)} characters, more than one send holds: it goes in as {n} parts")
    for k, piece in enumerate(pieces[:-1], 1):
        part = PART_KEEP.format(k=k, n=n) + piece
        wait_kept(cfg, sid, send(cfg, sid, part), k, part)
    last = PART_LAST.format(n=n) + pieces[-1] + tail
    return send(cfg, sid, last), last


def deliver(cfg, sid, text, since):
    """Put `text` (with the usage step) into the thread's session `sid`, whole (deliver_whole). When the cloud says that
    session is archived (it never takes a message again), a fresh session is started instead and gets the thread's
    handover (cfg["handover"]: its goal, its last report) in front of the message; the board learns the new session from
    "board.cloud". Returns (session id, the time just before the last message went in, that message, since, new)."""
    try:
        at, sent = deliver_whole(cfg, sid, text, with_usage_step("", since))
        return sid, at, sent, since, False
    except SessionArchived as e:
        if not cfg.get("handover"):
            raise
        say(f"· the thread's cloud session {sid} is archived and takes no more messages; starting a new session ({str(e)[-120:]})")
    new_sid, url, trig = start(cfg)
    emit({"type": "board.cloud", "session": new_sid, "url": url, "trigger": trig, "model": cfg["model"],
          "env": cfg.get("env_id"), **({"effort": cfg["effort"]} if cfg.get("effort") else {})})
    say(f"· the cloud session started: {url}")
    since = stamp()
    at, sent = deliver_whole(cfg, new_sid, cfg["handover"] + text, with_usage_step("", since))
    return new_sid, at, sent, since, True


def fetch_full(cfg, sid, shown):
    """The whole of an answer the log shows cut (`shown`, with its "… [+N chars]"), read again from the session in
    parts (module docstring, "full"). Returns (text, '') or (None, why not)."""
    head = flat(CUT.sub("", shown))[:HEAD_CHARS]
    if not head:
        return None, "the log showed nothing of it to find it by"
    nonce = uuid.uuid4().hex[:16]
    script = (FETCH_SCRIPT.replace("{nonce}", nonce).replace("{size}", str(PART_BYTES))
              .replace("{head}", base64.b64encode(head.encode("utf-8")).decode()))
    parts: dict[int, bytes] = {}
    trouble: dict[int, str] = {}                  # what was wrong with a part still missing: cut, unreadable
    crowded = False                               # parts printed together in one call, whose output the log cut
    total = size = 0
    digest, why = "", "the session printed no part of it"
    poll = cfg.get("poll", 45)
    for round_ in range(FETCH_ROUNDS + 1):
        if round_ and total:                      # no part yet (the first ask never reached the session): ask as at first
            missing = [k for k in range(total) if k not in parts]
            ask = FETCH_MORE.format(ks=", ".join(map(str, missing)), script=script)
        else:
            ask = FETCH_ASK.format(script=script)
        try:
            since = send(cfg, sid, ask)
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
            return None, "the request for the rest did not reach the session (" + str(e)[:200] + ")"
        end, ended, refused = time.time() + FETCH_WAIT, False, ""
        while time.time() < end and not ended:
            time.sleep(poll)
            try:
                lines = read_since(cfg, sid, since)
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                emit({"type": "board.unread", "session": sid, "at": round(time.time(), 3), "said": str(e)[:300]})
                why = "the session could not be read (" + (getattr(e, "said", "") or str(e))[:200] + ")"
                continue
            for at, kind, text in lines:
                if at <= since:
                    continue
                if kind == "result":
                    ended = True
                elif kind.startswith("env[error]"):       # the cloud refused the ask (sandbox): the session never ran it
                    refused = text[:120]
                elif kind.startswith("tool_result"):
                    if nonce in text and text.count("BOARD_PART") > 1 and CUT.search(text):
                        crowded = True
                    for m in PART.finditer(text):
                        if m.group(1) != nonce:
                            continue
                        if m.group(8):
                            return None, "the session did not find the answer in its own transcript"
                        k, n, d, b = int(m.group(2)), int(m.group(3)), m.group(4), int(m.group(5))
                        if n > MAX_PARTS:
                            return None, f"it is longer than the board reads again ({b} compressed bytes)"
                        if (total and (n, d, b) != (total, digest, size)) or k >= n:
                            return None, "the parts the session printed do not fit together"
                        total, digest, size = n, d, b
                        if k in parts:
                            continue
                        if m.group(7) or CUT.match(text[m.end(6):]):
                            trouble[k] = f"part {k + 1} was cut in the cloud log"
                            continue
                        try:
                            parts[k] = base64.b64decode(m.group(6), validate=True)
                            trouble.pop(k, None)
                        except ValueError:
                            trouble[k] = f"part {k + 1} came back unreadable"
            if total and len(parts) == total:
                break
            if refused:
                break
            if not ended:
                emit({"type": "board.alive", "session": sid})
        if total and len(parts) == total:
            break
        if not total:
            if ended:
                return None, "the session ended its turn without printing the parts"
            # the turn did not end and no part came (the ask was lost, or the cloud refused it): ask again
            why = ("the cloud refused the request for the rest (" + refused + ")" if refused else
                   f"the session printed no part of it within {int(FETCH_WAIT)} s")
            if round_ < FETCH_ROUNDS:
                say("· no part of the answer came through (" + why + "); asking the session again")
                continue
            return None, "the session printed no part of it" + (" (" + why + ")" if refused else "")
        missing = [k for k in range(total) if k not in parts]
        why = (f"the session printed {len(parts)} of its {total} parts" if ended else
               f"only {len(parts)} of {total} parts came within {int(FETCH_WAIT)} s")
        lost = "was cut in the cloud log (several parts printed in one call)" if crowded else "never came"
        why += " (" + "; ".join(trouble.get(k) or f"part {k + 1} {lost}" for k in missing[:3]) + \
               (", …" if len(missing) > 3 else "") + ")"
        if round_ < FETCH_ROUNDS:
            say(f"· {len(missing)} of the {total} parts did not come through; asking the session for them again")
    else:
        return None, why
    try:
        whole = zlib.decompress(b"".join(parts[k] for k in range(total)))
    except zlib.error:
        return None, "the parts did not add up to the answer the session holds (they do not decompress: checksum)"
    if len(b"".join(parts[k] for k in range(total))) != size or hashlib.sha256(whole).hexdigest()[:16] != digest:
        return None, "the parts did not add up to the answer the session holds (length or checksum)"
    text = whole.decode("utf-8", "replace")
    if not flat(text).startswith(head):
        return None, "the session gave back another answer"
    return text, ""


def complete(cfg, sid, shown):
    """The answer to give for `shown`, the turn's last line as the log has it: itself when whole, else read again in
    full; when that fails, the cut text with its marker and a note, and why (for the result's board_incomplete)."""
    m = CUT.search(shown)
    if not m:
        return shown, None
    say("· the answer is longer than the cloud log shows; reading the rest from the session")
    full, why = fetch_full(cfg, sid, shown)
    if full is not None:
        return full, None
    missing = re.search(r"\+(\d+)", m.group(0))
    say("· couldn't read the rest of the answer: " + why)
    return shown + INCOMPLETE_NOTE.format(why=why), {"why": why, "shown": len(CUT.sub("", shown)),
                                                       "missing": int(missing.group(1)) if missing else None}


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


def watch(cfg, sid, since, sent="", usage_since=""):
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
    started, busy = False, 0                     # the task began (the session answered or called a tool); refusals
    checked = not sent                          # the message's own user event: how much of it the session got
    while True:
        poll = cfg.get("poll", 45)
        # never slower while the session is quiet: an end, a failure or an archived session is seen in the next round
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
            if kind in ("init", "assistant", "result") or kind.startswith(("tool_use", "tool_result")):
                started = True
            if kind.startswith("env[error]") and BUSY.search(text) and not started:
                busy += 1
                if busy > BUSY_TRIES:
                    finish(f"the cloud refused the task {BUSY_TRIES} times: " + text[:200], error=True)
                wait = min(BUSY_FIRST * 2 ** (busy - 1), BUSY_MAX) * random.uniform(0.5, 1.0)  # noqa: S311 -- jitter, not crypto
                say(f"· the cloud runs too many tasks at once; the task goes in again in {round(wait)} s")
                until = clock() + wait
                while (left := until - clock()) > 0:     # reported, so the board never takes this wait for silence
                    emit({"type": "board.waiting", "for": "cloud", "until": round(until, 3), "why": "too many tasks"})
                    nap(min(left, WAIT_REPORT))
                since = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
                at, sent = deliver_whole(cfg, sid, cfg["text"], with_usage_step("", since))
                checked = False
                say("· the message went to the cloud session again")
                break
            if kind == "user" and not checked and same_message(text, sent):
                checked = True
                check_arrival(text, sent)
            elif kind == "assistant" and text and text != "[thinking]":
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
                waiting.append(usage_command(text, usage_since or since))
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
                answer, incomplete = complete(cfg, sid, last or text.split(" — ", 1)[-1])
                finish(answer, error="is_error=true" in text, incomplete=incomplete)
        if working(since, lines):
            emit({"type": "board.alive", "session": sid})


def attach_point(cfg, sid):
    """After a restart (cfg["attach_since"]: when the cut-off run began): the time to watch the session from when it
    worked on meanwhile, and still does or finished then; "" when it stands still (no event of its own since, or none
    for ATTACH_IDLE seconds and no result) or can't be read, so the continue goes in as before."""
    since = str(cfg["attach_since"]).rstrip("Z")
    try:
        lines = [x for x in read_since(cfg, sid, since) if x[0] > since]
    except (RuntimeError, subprocess.TimeoutExpired, OSError):
        return ""
    own = [x for x in lines if not x[1].startswith(("env[", "user"))]
    if any(k == "result" for _, k, _ in own):
        return since                                 # it finished while the board was down: its answer is read
    if any(k.startswith("env[error]") for _, k, _ in lines):
        return ""
    if own:
        try:
            newest = datetime.datetime.fromisoformat(own[-1][0]).replace(tzinfo=datetime.UTC)
        except ValueError:
            return ""
        if (datetime.datetime.now(datetime.UTC) - newest).total_seconds() < ATTACH_IDLE:
            return since                             # it still works: watched, nothing sent
    return ""


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--broker":
        broker(sys.argv[2])
        return
    cfg = json.load(open(sys.argv[1], encoding="utf-8"))
    sid = cfg.get("session") or ""
    try:
        if not sid:
            sid, url, trig = start(cfg)
            emit({"type": "board.cloud", "session": sid, "url": url, "trigger": trig, "model": cfg["model"],
                  "env": cfg.get("env_id"), **({"effort": cfg["effort"]} if cfg.get("effort") else {})})
            say(f"· the cloud session started: {url}")
        if cfg.get("attach_since") and cfg.get("session"):
            since = attach_point(cfg, sid)
            if since:
                say("· the board restarted while the cloud session worked; it is watched again, nothing was sent")
                watch(cfg, sid, since)
                return
        since = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
        sid, at, sent, since, _ = deliver(cfg, sid, cfg["text"], since)
        say("· the message went to the cloud session; its replies show here as they come")
        watch(cfg, sid, at, sent, since)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
        finish("the cloud run could not go on: " + str(e)[:500], error=True)


if __name__ == "__main__":
    main()
