"""One run of a board thread in the cloud: a Claude Code cloud session on claude.ai, with every repository it needs.

Started detached by the board:  python -I cloud_runner.py <run.json>
run.json: {claude, name, repos: [https://github.com/owner/repo, ...], model, env_id, text, session, poll,
           skills_check: null | {skill, expect}, launch_file, helper_file, end_on_limit, handover, overflow}

How (the route a board thread proved on 11 Dec 2026):
  start   a session is made from a one-off cloud scheduled task (Claude Code's RemoteTrigger tool, "create" with every
          repository as a source and run_once_at a minute ahead), so the session gets all of them cloned and never
          asks to add one. RemoteTrigger is a tool inside Claude Code, not a command. The board keeps one process
          that makes these calls for all its cloud runs (cloud_helper.py: `claude mcp serve`, no model in between);
          the run finds it through run.json's helper_file. Without it, or when it gives no answer, a short
          `claude -p` call in auto permission mode makes the call and the runner takes the tool's raw answer from
          the event stream, as every call was made until 20 Dec 2026.
          The task's own first message only says the task comes next; the board's message then goes in as below,
          unchanged (a model never copies it).
  message `claude -p <text> --cloud <session>` puts a message into the session (it answers on its own).
          A session the cloud says is archived takes no message again: with `handover` (the thread's goal and last
          report) a new session is started, told the handover first, and announced as {"type": "board.cloud"} so
          the board saves it for the thread's next runs; without `handover` the run ends with the cloud's words.
  watch   RemoteTrigger get_run_log every `poll` seconds: the session's replies after the message are written out
          as Claude's own stream-json lines (assistant text, then one "result"), which the board already reads.
          Each read goes back page by page to the last line already seen (a PC that slept missed many), and a
          read while the turn goes on ends with {"type": "board.alive"}: the read worked. A read that fails
          says so: {"type": "board.unread", "at": <epoch>, "said": <the helper's own words>}. When those words are
          the account's usage limit, the board waits for the reset instead of counting the silence; the reads go on,
          slower, until one gets through. A read through the board's helper costs no model call and still works at
          the limit, so it no longer tells: a session with nothing new for PROBE_QUIET has the helper ask the account
          (one small model call for all runs together), and a limit notice there is told the same way.
  answer  a result is the task's only when the log shows it after the task's own user event (class Turns), never by its
          time alone: the PC's clock may be seconds off the cloud's, and after a board restart the log is read from
          before the opener. (20 Dec 2026: 9 of 67 new Opus sessions came back with "ready." as the answer.) A task whose
          own turn says only "ready." goes in once more; the second time the run fails.
  launch  session creations are spaced out across all the board's cloud runs (launch_file holds when the next may
          go), and a create refused with HTTP 429 ("Try again in Ns") waits N seconds and tries again: 20 sessions at
          once got 429 for half of them (Dec 2026). A run waiting for its slot says so every WAIT_REPORT seconds
          ({"type": "board.waiting", "until": <epoch>, "why": "queue" | "rate limit", "slot", "file"}): it has no
          session yet and nothing else to say, and the board took that silence for a dead run (19 Dec: runs waiting
          up to 53 min for a slot were closed as silent and retried, each retry claiming one more slot).
  queue   a launch the cloud refuses as busy ("Too many tasks at once") pauses the board's launches: the launch file's
          "queue" holds that launch and every later new launch or retry, oldest first, instead of each run trying again
          on its own clock (22 Dec: ~250 refused sessions from runs retrying by themselves). While paused, only one
          launch goes out at a time, the oldest, as a probe after a doubling wait (BUSY_FIRST .. BUSY_MAX), and a cloud
          turn that ends anywhere on the board (a slot frees) lets the oldest queued launch go at once. The first start
          the cloud accepts (a probe or any launch that gets through, or a task that begins) resumes the queue: every
          held launch goes at once (spaced by LAUNCH_GAP like any launch), and a refusal pauses it again. No fixed number: logs of 19-22 Dec showed
          refusals from about 20 open board runs, starts accepted up to 53 on one day and refused from 30 on another,
          with 17-33 slots held outside the board's own runs (the refusal census logs what the account shows). A queued run never ends for waiting: it says so ({"type": "board.waiting", "why":
          "too many tasks", "queue": launches ahead}) every WAIT_REPORT seconds, and beats its entry; an entry whose run
          stopped beating for QUEUE_STALE is dropped, and a run started again for the same thread (queue_key, after a
          board restart) takes its old place. No cap on running sessions: the queue only holds while the cloud refuses.
  census  at a busy refusal the run counts what holds the account's cloud tasks, as far as RemoteTrigger shows it (one
          census for the whole board every CENSUS_GAP, through the launch file): every trigger ("list"), and for each
          one that fired within CENSUS_HOURS, or runs on a schedule, its latest session's log ("list_runs",
          "get_run_log"): working when its last event is not a result. It goes out as {"type": "board.refusal",
          "census": {...}}, and the board splits it into its own runs, its sessions no run watches, other boards and
          routines (board/cloudcensus.py), and logs it as a decision. A census never holds or ends the run.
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
stdout: {"type": "board.cloud", "session", "url", "trigger", "model", "env"} once the session is known, then the
lines above.
Stopping the run stops watching the session; the CLI has no call that interrupts or archives one. So the board's stop
(runs.stop_run) also sends a stop order into the session at once (board/cloud.py stop_session), which its model reads at
its next step (tried 22 Dec 2026: a stop sent during a 45-second command ended the turn 3 s later, no further
command started). The next message goes into the same session again.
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

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))  # started with -I: the board's folder
from board.runners import cloud_helper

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
# Bound read heartbeats independently of the board's provider silence watchdog.
IDLE = float(os.environ.get("BOARD_CLOUD_IDLE_S") or 60 * 60)
# the cloud refuses a task while the account runs too many at once ("env[error] Too many tasks at once. Try again in a
# few minutes."): the session then sits idle with the task never begun, and nothing sends it again (19 Dec: 14 runs
# stood like that for 1.5 h after a burst of launches). With the board's launch file the launch waits in its queue
# (module docstring, queue) and the probes go out after a growing wait; without one (a run started by hand) the task
# goes in again after a short, growing, jittered wait of this run's own.
BUSY = re.compile(r"too many tasks", re.I)
BUSY_TRIES = 12                           # without a launch file: refusals in a row before the run ends
BUSY_MAX = 600                            # longest wait before the task goes in again, seconds
BUSY_FIRST = float(os.environ.get("BOARD_CLOUD_BUSY_WAIT_S") or 60)   # the first such wait (it doubles, jittered)
# with cfg["overflow"] the first such refusal ends the run with this text: the board starts the thread on its other
# subscription cloud (board/cloudoverflow.py) instead of the run waiting here
OVERFLOW_TEXT = "the cloud refused the task: too many tasks at once (it goes to another cloud)"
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
QUEUE_POLL = float(os.environ.get("BOARD_CLOUD_QUEUE_POLL_S") or 3)      # how often a queued launch looks at its turn
QUEUE_STALE = float(os.environ.get("BOARD_CLOUD_QUEUE_STALE_S") or 300)  # a queue entry not beaten this long: its run died
CENSUS_GAP = float(os.environ.get("BOARD_CLOUD_CENSUS_GAP_S") or 120)    # one refusal census per this many seconds
CENSUS_HOURS = 24                         # a trigger that fired this recently may still hold a cloud task
CENSUS_READS = 80                         # session logs read at most by one census
queue_key = ""                            # this run's place in the board's launch queue (run.json queue_key: the thread)
queued = ""                               # the launch file this run holds a queue entry in ('' none)
slot_held = False                         # this run's task began in the cloud: its end frees a slot for the queue
run_cfg: dict = {}                        # run.json, for finish()
OPENER = ("This cloud session is a thread of the user's board. The task arrives as the next message: wait for it. "
          "Until then reply with exactly: ready.")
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
ATTACH_READS = 4                          # tries to read the log after a restart before the continue goes in unseen
SLOW_POLL = 600                           # failed reads in a row are tried again ever slower, up to this
spent = 0.0
helper_file = ""                          # run.json's helper_file: the board's shared helper; '' = every call the old way
HELPER_WAIT = float(os.environ.get("BOARD_CLOUD_HELPER_WAIT_S") or 5)    # a run started just before its board's helper
# a session with nothing new for this long has the helper ask whether the account can still make a model call
PROBE_QUIET = float(os.environ.get("BOARD_CLOUD_PROBE_QUIET_S") or 300)
usage_seen: dict | None = None              # the session's last BOARD_USAGE line in this run
usage_nonce = ""                           # this run's own usage command carries it: only its output is read
MAX_TOKENS = 10 ** 12                       # a count at or above this is not a real one and is dropped
# $ per million tokens: input, output, cache write (5 min), cache read. A model not listed is counted in tokens, at no cost.
# (platform.claude.com/docs/en/about-claude/pricing, read on 22 Dec 2026)
PRICES = {"claude-fable-5-2": (8.0, 40.0, 10.0, 0.20),
          "claude-opus-5-6": (4.0, 20.0, 5.0, 0.20), "claude-opus-5-5": (4.0, 20.0, 5.0, 0.20),
          "claude-sonnet-5-6": (2.0, 10.0, 2.5, 0.10), "claude-sonnet-5-5": (2.0, 10.0, 2.5, 0.10),
          "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01)}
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
READY = re.compile(r"\W*ready\W*", re.I)    # an answer that says nothing but the opener's "ready."
# an answer that is nothing but the board's own bookkeeping line: the session repeated its usage command's output as
# its reply, so the task's report never came; it is asked for once
USAGE_ONLY = re.compile(r"\s*BOARD_USAGE\s+\{.*\}\s*", re.S)
ASK_ANSWER = ("Your last reply was only the board's bookkeeping line (BOARD_USAGE), not your answer. Reply now with your "
              "complete answer to the task above, as you would have written it, without running any command.")
# the runner's own messages, by their first words: none of them is the task, so no result of theirs is its answer
BOARD_MESSAGES = {"opener": re.compile(r"This cloud session is a thread of the user's board\."),
                  "skills": re.compile(r"Call the Skill tool once with skill \S+, use no other tool, then reply "),
                  "part": re.compile(r"\(board: this message is too long to go in at once, so it comes in "),
                  "relay": re.compile(r"\(board relay: ")}
brief_cut: dict | None = None               # a message that reached the session shorter than it went: {got, sent}


def emit(ev):
    sys.stdout.write(json.dumps(ev, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def resumed_attempts(cfg, kind):
    """Consume the interrupted operation’s budget once, including before session creation."""
    saved = cfg.get("relay_retry") or {}
    if saved.get("failure") == kind:
        cfg.pop("relay_retry", None)
        return saved["attempt"]
    return 0


def retry(kind, attempt, delay):
    emit({"type": "board.retry", "failure": kind, "attempt": attempt, "until": clock() + delay})


def say(text, *, provider=False):
    emit({"type": "assistant", **({} if provider else {"board_note": True}), "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}})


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
    queue_leave(run_cfg, slot_held)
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
    """One RemoteTrigger call: through the board's helper where the run has one (no Claude Code start, no model), else
    made by a short Claude Code run. Returns the API's answer as a model is shown it, or raises."""
    global spent
    if helper_file:
        if inp.get("action") == "create":
            # the helper's create gets through at the usage limit too, and would leave a session that can't work:
            # as before, no session is made while the account is out (the helper asks it, once for all runs)
            said = cloud_helper.account(helper_file, claude=claude)[:300]
            if ACCOUNT_OUT.search(said):
                raise NotMade("the RemoteTrigger call was not made: " + said, said)
        try:
            return cloud_helper.call(helper_file, inp, timeout, claude)
        except cloud_helper.Unavailable:
            pass                                 # nothing went out: the call is made the old way
        except cloud_helper.Lost as e:
            if inp.get("action") == "create":    # it may have reached the cloud: a second create is a second session
                raise RuntimeError(f"no answer to the new cloud task, which may exist all the same: {e}") from e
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


def api_json(body):
    """The JSON in a RemoteTrigger answer ("HTTP 200\\n{...}\\n..."), or raises with the answer's start."""
    if not body.startswith("HTTP 2") or "{" not in body:
        raise RuntimeError(body[:300])
    return json.JSONDecoder().raw_decode(body[body.index("{"):])[0]


def read_log(body):
    """get_run_log's lines from an answer that says it worked. An answer that does not start with a 2xx status (HTTP 500,
    a refusal, text with no status) is no log: it is never an empty one, and never a sign that the session is alive."""
    status = re.match(r"\s*HTTP (\d{3})\b", body)
    if not status or not status[1].startswith("2"):
        raise RuntimeError(status[0].strip() if status else "no HTTP status in the answer: " + body[:100])
    return log_lines(body)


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


def _queue(state, now):
    """The launch file's queue made whole: entries whose run stopped beating are dropped; an empty queue is plain mode
    again (no refusals counted, no probe wait, no freed slots)."""
    q = state.get("queue")
    q = {str(k): v for k, v in q.items() if isinstance(v, dict) and isinstance(v.get("seen"), (int, float))
         and isinstance(v.get("since"), (int, float)) and now - float(v["seen"]) <= QUEUE_STALE} if isinstance(q, dict) else {}
    if not q:
        return {**state, "queue": {}, "refusals": 0, "free": 0, "probe_at": 0, "paused": False}
    # a queue from a board before "paused" was kept was always paused while it held launches
    return {**state, "queue": q, "refusals": int(state.get("refusals") or 0), "free": min(int(state.get("free") or 0), len(q)),
            "probe_at": float(state.get("probe_at") or 0), "paused": state.get("paused", True) is not False}


def _queue_change(path, change):
    """Run `change(state, now)` on the launch file's queue under its lock; returns what `change` returns."""
    got = {}

    def apply(state):
        now = clock()
        state = _queue(state, now)
        got["v"] = change(state, now)
        return state
    _launch_state(path, apply)
    return got.get("v")


def queue_held(path):
    """The board holds launches: the cloud refused one and accepted no start since."""
    return bool(path) and bool(_queue_change(path, lambda state, now: bool(state["queue"]) and state["paused"]))


def queue_wait(cfg, since):
    """Wait in the board's launch queue until this run's launch may go: the queue was resumed (the cloud accepted a start),
    or it is the oldest launch waiting and a freed slot is there, or no launch is out and the probe's wait has passed.
    Never ends for waiting (module docstring, queue)."""
    global queued
    path, key = cfg.get("launch_file"), queue_key or cfg.get("name") or "run"
    queued = path
    told = 0.0
    while True:
        def turn(state, now):
            q = state["queue"]
            mine = q.get(key) or {}
            q[key] = {"since": min(float(mine.get("since") or since), since), "seen": now, "out": False}
            order = sorted((v["since"], k) for k, v in q.items() if not v.get("out"))
            ahead = sum(1 for v in q.values() if v["since"] < q[key]["since"])
            if not state["paused"]:
                q[key]["out"] = True             # resumed: every held launch goes
            elif order[0][1] == key:
                if state["free"] > 0:
                    state["free"] -= 1
                    q[key]["out"] = True
                elif not any(v.get("out") for k, v in q.items() if k != key) and now >= state["probe_at"]:
                    q[key].update(out=True, probe=True)   # the one probe: only its refusal doubles the wait
            return (bool(q[key]["out"]), ahead)
        go, ahead = _queue_change(path, turn) or (True, 0)
        if go:
            return
        if clock() - told >= WAIT_REPORT:
            told = clock()
            emit({"type": "board.waiting", "for": "launch", "until": round(told + WAIT_REPORT, 3), "why": "too many tasks",
                  "queue": ahead})
        nap(QUEUE_POLL)


def queue_beat(cfg):
    """A launch out of the queue still goes on (it beats its entry, so no other run takes it for a dead one)."""
    if queued:
        key = queue_key or cfg.get("name") or "run"
        _queue_change(queued, lambda state, now: state["queue"].get(key, {}).update(seen=now))


def queue_refused(cfg, since):
    """The cloud refused this run's launch as busy: it waits in the queue (keeping its place), the next probe only after a
    doubling wait, and freed slots counted so far are spent. Returns the seconds until that probe."""
    global queued
    path, key = cfg.get("launch_file"), queue_key or cfg.get("name") or "run"
    queued = path

    def refuse(state, now):
        mine = state["queue"].get(key) or {}
        state["queue"][key] = {"since": min(float(mine.get("since") or since), since), "seen": now, "out": False}
        # the wait doubles with each refused probe, never with each launch of one burst (a live trial on 22 Dec: five
        # launches refused together counted as five refusals in a row, so the first probe waited 16 times BUSY_FIRST)
        if not state["paused"]:
            state["refusals"] = 1                # the first refusal of a wave
        elif mine.get("probe"):
            state["refusals"] += 1
        state["refusals"] = max(state["refusals"], 1)
        wait = min(BUSY_FIRST * 2 ** (state["refusals"] - 1), BUSY_MAX)
        # another launch of the burst refused while the wave's wait runs: that wait stands
        state["probe_at"] = now + wait if (mine.get("probe") or not state["paused"]) else max(state["probe_at"], now + wait)
        state["free"], state["paused"] = 0, True
        return state["probe_at"] - now
    return _queue_change(path, refuse) or 0.0


def queue_done(cfg):
    """This run's launch got through (or its task began): its entry goes and the queue resumes, every held launch goes."""
    global queued
    path, key = cfg.get("launch_file"), queue_key or cfg.get("name") or "run"
    if not path:
        return

    def done(state, now):
        state["queue"].pop(key, None)
        state["refusals"], state["probe_at"], state["paused"] = 0, now, False
        if not state["queue"]:
            state.update(free=0, probe_at=0)
    if queued or queue_held(path):
        _queue_change(path, done)
    queued = ""


def queue_leave(cfg, freed):
    """The run ends: its queue entry goes (a launch out of the queue no longer is), and a run whose task began frees a
    slot, so the next queued launch goes at once. Best effort: the run ends whatever this does."""
    path, key = cfg.get("launch_file"), queue_key or cfg.get("name") or "run"
    if not path or not (queued or freed):
        return

    def leave(state, now):
        mine = state["queue"].pop(key, None)
        if mine and mine.get("out"):
            state["probe_at"] = min(state["probe_at"], now)
        if freed and state["queue"]:
            state["free"] = min(state["free"] + 1, len(state["queue"]))
        if not state["queue"]:
            state.update(refusals=0, free=0, probe_at=0)
    try:
        _queue_change(path, leave)
    except Exception:                            # noqa: S110 -- the run ends anyway
        pass


def _when(v):
    """An API time ("2026-12-22T14:00:00Z") as epoch seconds, or None."""
    try:
        return datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() if v else None
    except ValueError:
        return None


def _census(cfg):
    """What holds the account's cloud tasks, as far as RemoteTrigger shows it (module docstring, census)."""
    got = api_json(remote(cfg["claude"], {"action": "list"}))
    items = [t for t in (got.get("data") or got.get("triggers") or []) if isinstance(t, dict)]
    now = time.time()
    c: dict = {"triggers": len(items), "enabled": 0, "scheduled": 0, "pending": 0, "fired": 0, "sessions": [], "unread": 0}
    reads = 0
    for t in items:
        on = t.get("enabled") is not False
        cron = bool(t.get("cron_expression") or t.get("cron"))
        once = _when(t.get("run_once_at"))
        c["enabled"] += on
        c["scheduled"] += cron and on
        if once and once > now and on:
            c["pending"] += 1
            continue
        if not (cron or (once and 0 <= now - once <= CENSUS_HOURS * 3600)):
            continue
        c["fired"] += 1
        if reads >= CENSUS_READS:
            c["unread"] += 1
            continue
        reads += 1
        queue_beat(cfg)                          # a census can take minutes: this run's queue entry stays alive
        state, sid = "unread", ""
        try:
            runs = api_json(remote(cfg["claude"], {"action": "list_runs", "trigger_id": t.get("id")})).get("data") or []
            if not runs:
                state = "no session"
            else:
                sid = "session_" + str(runs[0]["id"]).split("_", 1)[1]
                lines = read_log(remote(cfg["claude"], {"action": "get_run_log", "session_id": sid}))
                last = lines[-1][1] if lines else ""
                state = "idle" if last == "result" or last.startswith("env[error]") else "working" if lines else "empty"
        except Exception:                        # one unreadable session never ends the census
            c["unread"] += 1
        c["sessions"].append({"name": str(t.get("name") or "")[:90], "kind": "scheduled" if cron else "once", "state": state,
                              **({"session": sid} if sid else {})})
    return c


def census(cfg, where):
    """At a busy refusal: what holds the account's cloud tasks, said once for the board every CENSUS_GAP. Best effort."""
    path = cfg.get("launch_file")
    try:
        if path and not _queue_change(path, lambda st, now: (now - float(st.get("census_at") or 0) >= CENSUS_GAP
                                                            and st.update(census_at=now) is None)):
            return
        c = _census(cfg)
    except Exception as e:                       # the run goes on whatever the census does
        c = {"error": str(e)[:200]}
    c["where"] = where
    if path:
        try:
            c["queue"] = _queue_change(path, lambda st, now: {"waiting": sum(not v.get("out") for v in st["queue"].values()),
                                                              "out": sum(bool(v.get("out")) for v in st["queue"].values())})
        except Exception:                        # noqa: S110 -- the queue's numbers only
            pass
    emit({"type": "board.refusal", "at": round(clock(), 3), "census": c})


def create(cfg, body):
    """Create the one-off cloud task, spaced out from the board's other launches and tried again after a 429."""
    for attempt in range(resumed_attempts(cfg, "rate-limit"), CREATE_TRIES):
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
        retry("rate-limit", attempt + 1, wait)
        say(f"· the cloud refused a new session for now (rate limit); trying again in {round(wait)} s")
        until = clock() + wait
        while (left := until - clock()) > 0:     # reported, so the board never closes a run waiting here as silent
            emit({"type": "board.waiting", "for": "launch", "until": round(until, 3), "why": "rate limit"})
            nap(min(left, WAIT_REPORT))
    raise RuntimeError(f"the cloud refused a new session {CREATE_TRIES} times (rate limit)")


def task_fires(body):
    """When the cloud runs the one-off task (its run_once_at, epoch seconds); a minute and a half from now if unreadable."""
    try:
        return datetime.datetime.strptime(body["run_once_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC).timestamp()
    except (KeyError, TypeError, ValueError):
        return time.time() + 90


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


def switch_off(cfg, trig, why):
    """Switch off a cloud task (trigger) this run gives up on, so the cloud never fires it again. 22 Dec: a launch the
    cloud refused ("too many tasks") or that never showed a session left its trigger enabled; the cloud kept firing it
    (its next run time moved on), so each refusal added a launch that competed for the very slots the board waited for.
    Only triggers whose session never started come here: a started session's trigger is the thread's own and stays.
    Best effort: a failed call is said and never ends the run."""
    try:
        api_json(remote(cfg["claude"], {"action": "update", "trigger_id": trig, "body": {"enabled": False}}))
        say(f"· the cloud task {trig} is switched off ({why}): the cloud does not fire it again")
    except Exception as e:                       # the run goes on whatever this call does
        say(f"· the cloud task {trig} could not be switched off ({str(e)[:120]}); the cloud may fire it again")


def start(cfg):
    """A new cloud session with every repository: returns (session id, url, trigger id)."""
    check = cfg.get("skills_check")
    if check and not str(check.get("expect") or "").strip():
        say("· " + skills_loaded(check, []))
        finish("core skills did not load", error=True)
    opener = OPENER
    tools = ["Bash", "Read", "Write", "Edit", "MultiEdit", "Glob", "Grep", "WebFetch", "WebSearch", "TodoWrite"]
    if check:
        opener = SKILL_OPENER.format(skill=check["skill"])
        tools.append("Skill")
    context = {"model": cfg["model"], "effort": cfg.get("effort", "medium"), "allowed_tools": tools,
               "sources": [{"git_repository": {"url": u}} for u in cfg["repos"]]}
    if cfg.get("ultracode"):
        # a brief's ultracode: xhigh and the Workflow tool; the "ultracode" key only where the board's setting says the
        # cloud takes it (not documented for cloud sessions), else the session runs at xhigh
        tools.append("Workflow")
        context["effort"] = "max" if context["effort"] == "max" else "xhigh"
        if cfg.get("ultracode_context"):
            context["ultracode"] = True
    at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=90)
    body = {"name": cfg["name"][:90], "enabled": True, "clear_mcp_connections": True,
            "run_once_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "job_config": {"ccr": {"environment_id": cfg["env_id"],
                                   "events": [{"data": {"message": {"content": opener, "role": "user"},
                                                        "parent_tool_use_id": None, "session_id": "", "type": "user",
                                                        "uuid": str(uuid.uuid4())}}],
                                   "session_context": context}}}
    launch = cfg.get("launch_file")
    first = clock()                              # this launch's place in the board's queue: when it was first asked for
    busy = resumed_attempts(cfg, "session-refused")
    while True:
        busy += 1
        if not launch and busy > BUSY_TRIES:
            break
        if launch and queue_held(launch):
            if cfg.get("overflow"):
                # the cloud refuses launches now: the board starts the thread on its other subscription cloud instead
                say("· the cloud runs too many tasks at once (the board holds its launches); the board starts the thread on another cloud")
                finish(OVERFLOW_TEXT, error=True)
            say("· waiting for a cloud slot: the cloud runs too many tasks at once, the board's launches go one by one")
            queue_wait(cfg, first)
        body["job_config"]["ccr"]["events"][0]["data"]["uuid"] = str(uuid.uuid4())
        made = create(cfg, body)
        trig = (made.get("trigger") or {}).get("id")
        if not trig:
            raise RuntimeError("the cloud task was not created: " + json.dumps(made)[:300])
        refused, found = "", None
        fires = task_fires(body)
        for _ in range(40):                                   # it fires about 90 s from now
            # reported, so the board never closes a run whose task has not fired yet as silent (22 Dec: the 20 s
            # before the first look were the run's only quiet stretch after its launch slot, and a slow look closed it)
            emit({"type": "board.waiting", "for": "start", "until": round(fires, 3), "why": "task start"})
            time.sleep(START_POLL)
            queue_beat(cfg)
            runs = api_json(remote(cfg["claude"], {"action": "list_runs", "trigger_id": trig})).get("data") or []
            if runs:
                found = runs[0]
                break
        if found is None:
            queue_leave(cfg, False)
            switch_off(cfg, trig, "no session")
            raise RuntimeError(f"the cloud task {trig} never started a session")
        sid = "session_" + found["id"].split("_", 1)[1]
        url = found.get("url") or f"https://claude.ai/code/{sid}"
        lines: list[tuple[str, str, str]] = []
        unread = ""
        for _ in range(30):                       # its "ready" first, so it is never taken for the task's answer
            queue_beat(cfg)
            try:
                lines = read_log(remote(cfg["claude"], {"action": "get_run_log", "session_id": sid}))
            except RuntimeError as e:             # a log that can't be read is not an empty one: ask again
                unread, lines = str(e)[:200], []
                time.sleep(READY_POLL)
                continue
            unread = ""
            # a sandbox the cloud refused ("env[error] Too many tasks at once"): the session never runs and is
            # archived, so nothing may go into it
            refused = next((t for _, k, t in lines if k.startswith("env[error]") and BUSY.search(t)), "")
            if refused or any(k == "result" for _, k, _ in lines):
                break
            time.sleep(READY_POLL)
        if unread:                                # the last read failed: nothing is known of the session's opening
            raise RuntimeError(f"the new cloud session {sid} could not be read ({unread})")
        if not refused:
            if check:
                why = skills_loaded(check, lines)
                if why:                               # the task never goes into a session without its skills
                    say(f"· {why} ({url})")
                    finish("core skills did not load", error=True)
                say("· the core skills loaded in the cloud session")
            queue_done(cfg)                       # a launch got through: the next queued one goes at once
            return sid, url, trig
        switch_off(cfg, trig, "refused")              # its session was refused: the next try is a new trigger
        census(cfg, "launch")
        if cfg.get("overflow"):
            # the board starts the thread on its other subscription cloud instead of waiting here (board/cloudoverflow.py)
            say(f"· the cloud refused the new session ({refused[:120]}); the board starts the thread on another cloud")
            finish(OVERFLOW_TEXT, error=True)
        if launch:
            # held in the board's queue with every other launch, never tried again on this run's own clock
            wait = queue_refused(cfg, first)
            retry("session-refused", busy, wait)
            say(f"· the cloud refused the new session ({refused[:120]}); it waits for a cloud slot in the board's launch queue")
            continue
        if busy >= BUSY_TRIES:
            break
        wait = min(BUSY_FIRST * 2 ** (busy - 1), BUSY_MAX) * random.uniform(0.5, 1.0)  # noqa: S311 -- jitter, not crypto
        # this run's own wait: a refusal never holds the board's other runs back (as with a 429)
        retry("session-refused", busy, wait)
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
        body = remote(cfg["claude"], inp)
        # Only trust an explicit refusal. Normal log events can quote an archive error.
        if body.startswith(("HTTP 4", "HTTP 5")) and re.search(rf"cloud session {re.escape(sid)} is archived\b", body[:500], re.I):
            raise SessionArchived(f"cloud session {sid} is archived")
        # A failed page is not an empty log. Retry the whole read without relaying the error body.
        page = read_log(body)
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


def board_message(text):
    """Which of the runner's own messages a user event is (BOARD_MESSAGES), or "" for any other."""
    return next((k for k, words in BOARD_MESSAGES.items() if words.match(flat(text))), "")


class Turns:
    """Whose turn the session's log is in, by the last user event before each line. `whose` is one of:
      "task"     this run's message (`sent`, or after a restart the message of the run that was cut)
      "likely"   that message as far as the log tells: its event is not later than `since` (the clocks differ, or after
                 a restart the message went in before the run that was cut), or the turn before ended and none is shown
      "earlier"  a message before this run's
      a key of BOARD_MESSAGES  one of the runner's own messages
      ""         no user event seen yet"""

    def __init__(self, since, sent):
        self.since, self.sent = since, sent
        self.whose = "" if sent else "likely"
        self.at = ""                             # the last user event's time
        self.ended = False                       # another message's turn ended with the line before
        self.opening = False                     # the opener's turn goes on
        self.owed = False                        # the task went in before the opener's turn ended: its reply comes first

    def last_ask(self, lines):
        """Where in `lines` this run's message last went in, or -1."""
        return max((i for i, (at, kind, text) in enumerate(lines)
                    if kind == "user" and at > self.since and not board_message(text)), default=-1)

    def take(self, at, kind, text):
        if self.ended:
            self.whose, self.ended = "likely", False
        if kind == "result":
            self.opening, self.ended = False, self.whose in ("", "earlier", "opener", "skills")
        elif kind == "user" and at >= self.at:   # an older event that shows up late changes nothing
            own = board_message(text)
            if not own and self.opening and self.whose == "skills":
                return                           # the skill's own text: the task only goes in after that turn
            self.at = at
            if own:
                self.whose, self.opening = own, own in ("opener", "skills")
                return
            self.whose = ("task" if at > self.since else
                          "likely" if not self.sent or same_message(text, self.sent) else "earlier")
            self.owed, self.opening = self.opening, False

    def board(self):
        """The turn is one of the runner's own messages: nothing in it belongs to the task."""
        return self.whose in BOARD_MESSAGES

    def ours(self, asked_later):
        """The turn is the task's. `asked_later`: this run's message went in after this line."""
        return self.whose == "task" or (self.whose == "likely" and not asked_later)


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
    for attempt in range(resumed_attempts(cfg, "send"), SEND_TRIES):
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
        retry("send", attempt + 1, SEND_RETRY * 2 ** attempt)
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


def with_handover(cfg, text):
    """`text` with the thread's handover (cfg["handover"]) in front, once."""
    lead = cfg.get("handover") or ""
    return text if text.startswith(lead) else lead + text


def deliver(cfg, sid, text, since):
    """Put `text` (with the usage step) into the thread's session `sid`, whole (deliver_whole). When the cloud says that
    session is archived (it never takes a message again), a fresh session is started instead and gets the thread's
    handover (cfg["handover"]: its goal, its last report) in front of the message; the board learns the new session from
    "board.cloud". Returns (session id, the time just before the last message went in, that message, since, new)."""
    try:
        at, sent = deliver_whole(cfg, sid, text, with_usage_step("", since))
        return sid, at, sent, since, False
    except SessionArchived as e:
        if not cfg.get("handover") or resumed_attempts(cfg, "archived"):
            raise
        retry("archived", 1, 0)
        say(f"· the thread's cloud session {sid} is archived and takes no more messages; starting a new session ({str(e)[-120:]})")
    new_sid, url, trig = start(cfg)
    emit({"type": "board.cloud", "session": new_sid, "url": url, "trigger": trig, "model": cfg["model"],
          "env": cfg.get("env_id"), **({"effort": cfg["effort"]} if cfg.get("effort") else {})})
    say(f"· the cloud session started: {url}")
    since = stamp()
    at, sent = deliver_whole(cfg, new_sid, with_handover(cfg, text), with_usage_step("", since))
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
    for round_ in range(resumed_attempts(cfg, "fetch"), FETCH_ROUNDS + 1):
        if round_:
            retry("fetch", round_, 0)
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
            asked = "relay"                       # whose turn it is: the answer's own result doesn't end this one
            for at, kind, text in lines:
                if kind == "user":
                    asked = board_message(text)
                if at <= since:
                    continue
                if kind == "result":
                    ended = ended or asked == "relay"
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
    """Write out the session's replies after `since` until its turn ends. A successful poll before IDLE
    emits board.alive to clear read failures. Only provider events count as progress. Failed reads retry
    with backoff and report board.unread so the board can wait for an account reset. Only a result of the task's own
    turn ends the run (Turns); a task answered with nothing but "ready." goes in once more."""
    global usage_seen, slot_held
    seen: set[tuple[str, str]] = set()
    refused_at = 0.0                            # when the cloud first refused this task as busy: its place in the queue
    turns, readies = Turns(since, sent), resumed_attempts(cfg, "ready")
    usage_only = resumed_attempts(cfg, "usage-only")
    last, failed = "", resumed_attempts(cfg, "read")
    # the calls still waiting for their result, oldest first: True for this run's own usage command. The log names no
    # call ids, and a turn's results come back in the order its calls were made, so each result belongs to the oldest
    # call still waiting, never simply to the line above it
    waiting: collections.deque[bool] = collections.deque()
    tool_ids: collections.deque[str] = collections.deque()
    tool_seq = 0
    started, busy = False, resumed_attempts(cfg, "task-refused")                     # the task began (the session answered or called a tool); refusals
    checked = not sent                          # the message's own user event: how much of it the session got
    quiet_from = time.time()                    # when the session last showed something new

    def again():
        """The task goes into the session once more: it is watched from there."""
        nonlocal since, usage_since, sent, checked, turns, last
        usage_since = stamp()
        since, sent = deliver_whole(cfg, sid, cfg["text"], with_usage_step("", usage_since))
        checked, turns, last = False, Turns(since, sent), ""
        say("· the message went to the cloud session again")

    def ask_answer():
        """Only the answer is asked for: the work is done, so the task does not go in again."""
        nonlocal since, sent, checked, turns, last
        since, sent = deliver_whole(cfg, sid, ASK_ANSWER)
        checked, turns, last = False, Turns(since, sent), ""
        say("· the session answered with only its usage line; asking it for its answer")

    while True:
        poll = cfg.get("poll", 45)
        time.sleep(min(max(poll, SLOW_POLL), poll * 2 ** min(failed, 4)) if failed else poll)
        queue_beat(cfg)
        try:
            lines = read_since(cfg, sid, max([since, *(a for a, _ in seen)]))
        except SessionArchived as e:
            finish(str(e), error=True)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            said = (getattr(e, "said", "") or str(e))[:300]
            emit({"type": "board.unread", "session": sid, "at": round(time.time(), 3), "said": said})
            if cfg.get("end_on_limit") and ACCOUNT_OUT.search(said):
                # the account is out: no read gets through until it is in again. The run ends with the notice, as a
                # local Claude run does, and the board's continuity moves the thread on (or waits for a near reset)
                say("· the account is out, the cloud session can't be read: " + said[:200])
                finish(said, error=True)
            failed += 1
            retry("read", min(failed, 100), min(max(poll, SLOW_POLL), poll * 2 ** min(failed, 4)))
            if failed == QUIET_FAILS:
                say(f"· couldn't read the cloud session just now ({str(e)[:120]}); trying again")
            continue
        failed = 0
        fresh = False
        last_ask = turns.last_ask(lines)
        for i, (at, kind, text) in enumerate(lines):
            if (at, kind) in seen:
                continue
            seen.add((at, kind))
            turns.take(at, kind, text)              # lines before `since` too: they tell whose turn is under way
            if at <= since:
                continue
            fresh = True
            if turns.board():                       # the opener's "ready.", "part 1 kept": not the task's
                continue
            task = turns.ours(last_ask > i)
            if task and (kind in ("init", "assistant", "result") or kind.startswith(("tool_use", "tool_result"))):
                started = True
                if not slot_held:
                    slot_held = True             # the task runs: its end frees a slot for the board's queue
                    queue_done(cfg)
            if kind.startswith("env[error]") and last_ask > i:
                continue                            # the message went in again after that (before a board restart)
            if kind.startswith("env[error]") and BUSY.search(text) and not started:
                busy += 1
                census(cfg, "task")
                if cfg.get("overflow"):
                    say("· the cloud runs too many tasks at once; the board starts the thread on another cloud")
                    finish(OVERFLOW_TEXT, error=True)
                if cfg.get("launch_file"):
                    refused_at = refused_at or clock()
                    # held in the board's queue with every launch, never sent again on this run's own clock
                    wait = queue_refused(cfg, refused_at)
                    retry("task-refused", busy, wait)
                    say("· the cloud runs too many tasks at once; the task waits for a cloud slot in the board's launch queue")
                    queue_wait(cfg, refused_at)
                    again()
                    break
                if busy > BUSY_TRIES:
                    finish(f"the cloud refused the task {BUSY_TRIES} times: " + text[:200], error=True)
                wait = min(BUSY_FIRST * 2 ** (busy - 1), BUSY_MAX) * random.uniform(0.5, 1.0)  # noqa: S311 -- jitter, not crypto
                retry("task-refused", busy, wait)
                say(f"· the cloud runs too many tasks at once; the task goes in again in {round(wait)} s")
                until = clock() + wait
                while (left := until - clock()) > 0:     # reported, so the board never takes this wait for silence
                    emit({"type": "board.waiting", "for": "cloud", "until": round(until, 3), "why": "too many tasks"})
                    nap(min(left, WAIT_REPORT))
                again()
                break
            if kind.startswith("env[error]"):
                finish(text or "the cloud session failed", error=True)
            if kind == "user" and not checked and same_message(text, sent):
                checked = True
                check_arrival(text, sent)
            elif kind == "assistant" and text and text != "[thinking]":
                last = text
                say(text, provider=True)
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
            elif kind == "result" and not task:
                last = ""                           # the answer to an earlier message
            elif kind == "result":
                header, _, detail = text.partition(" — ")
                if re.match(r"(?i)^error(?:\b|_)", header) or "is_error=true" in header.lower():
                    finish(detail or text, error=True)
                if READY.fullmatch(last or detail or text):
                    last = ""
                    if turns.owed:                  # the opener's reply, after the task had gone in
                        turns.owed = False
                        continue
                    readies += 1
                    if last_ask > i:
                        continue                    # it went in again already, before a board restart
                    if readies > 1:
                        finish("the cloud session answered the task only with \"ready.\", also when it was sent again: "
                               "nothing was done", error=True)
                    say("· the session answered the task only with \"ready.\"; sending the task again")
                    again()
                    retry("ready", readies, 0)
                    break
                if USAGE_ONLY.fullmatch(last or detail or text):
                    last = ""
                    usage_only += 1
                    if last_ask > i:
                        continue                    # it was asked already, before a board restart
                    if usage_only > 1:
                        finish("the cloud session answered only with the board's usage line, also when asked for its "
                               "answer again: no report came", error=True)
                    ask_answer()
                    retry("usage-only", usage_only, 0)
                    break
                answer, incomplete = complete(cfg, sid, last or detail or text)
                finish(answer, incomplete=incomplete)
        if fresh:
            quiet_from = time.time()
        elif helper_file and time.time() - quiet_from >= PROBE_QUIET:
            # the helper's reads get through at the usage limit too, so a read that works says nothing about the
            # account: a session gone quiet has the helper ask it (at most one model call in a while, for all runs)
            said = cloud_helper.account(helper_file, claude=cfg["claude"])[:300]
            if ACCOUNT_OUT.search(said):
                emit({"type": "board.unread", "session": sid, "at": round(time.time(), 3), "said": said})
                if cfg.get("end_on_limit"):
                    say("· the account is out and the cloud session has gone quiet: " + said[:200])
                    finish(said, error=True)
                continue                         # not working while the account is out: no "board.alive"
        if working(since, lines):
            emit({"type": "board.alive", "session": sid})


def attach_lines(cfg, sid, since):
    """The session's log after a board restart, or None when it stays unreadable: a read that fails is tried again
    before anything goes into the session, which may still be at work."""
    poll = cfg.get("poll", 45)
    for n in range(1, ATTACH_READS + 1):
        try:
            return read_since(cfg, sid, since)
        except SessionArchived:
            return None                              # it takes no message either: deliver() starts a new session
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
            said = (getattr(e, "said", "") or str(e))[:300]
            emit({"type": "board.unread", "session": sid, "at": round(time.time(), 3), "said": said})
            if cfg.get("end_on_limit") and ACCOUNT_OUT.search(said):
                finish(said, error=True)             # as in watch(): the board moves the thread on
        if n < ATTACH_READS:
            time.sleep(min(SLOW_POLL, poll * 2 ** (n - 1)))
    say("· couldn't read the cloud session after the restart; sending the continue")
    return None


def attach_point(cfg, sid):
    """After a restart (cfg["attach_since"]: when the cut-off run began): (the time to watch the session from, whether
    it has its task). The time is there when the session finished the task meanwhile or still works on it; "" when it
    stands still (nothing on the task for ATTACH_IDLE seconds and no result) or can't be read: then a message goes in."""
    since = str(cfg["attach_since"]).rstrip("Z")
    lines = attach_lines(cfg, sid, since)
    if lines is None:
        return "", True
    turns, told, begun, failed, newest = Turns(since, ""), True, False, False, ""
    last_ask = turns.last_ask(lines)
    for i, (at, kind, text) in enumerate(lines):
        turns.take(at, kind, text)
        if kind == "user" and turns.whose != "relay":
            told, begun, failed, newest = not turns.board(), False, False, at     # the opener alone gave it no task
        if turns.board() or kind == "user" or at <= since:
            continue
        if kind == "result" and turns.ours(last_ask > i):
            return since, True                       # it finished while the board was down: its answer is read
        if kind.startswith("env[error]"):
            told, failed = told and begun, True      # refused before it began: it goes in whole again
        elif not kind.startswith("env["):
            told, begun, newest = True, True, at
    if told and not failed and newest > since:
        try:
            t = datetime.datetime.fromisoformat(newest).replace(tzinfo=datetime.UTC)
        except ValueError:
            return "", told
        if (datetime.datetime.now(datetime.UTC) - t).total_seconds() < ATTACH_IDLE:
            return since, True                       # it still works: watched, nothing sent
    return "", told


def main():
    global helper_file, queue_key, run_cfg
    cfg = json.load(open(sys.argv[1], encoding="utf-8"))
    run_cfg, queue_key = cfg, str(cfg.get("queue_key") or cfg.get("name") or "")[:120]
    helper_file = str(cfg.get("helper_file") or "")
    if helper_file:
        cloud_helper.await_helper(helper_file, HELPER_WAIT)
    sid = cfg.get("session") or ""
    try:
        if not sid:
            sid, url, trig = start(cfg)
            emit({"type": "board.cloud", "session": sid, "url": url, "trigger": trig, "model": cfg["model"],
                  "env": cfg.get("env_id"), **({"effort": cfg["effort"]} if cfg.get("effort") else {})})
            say(f"· the cloud session started: {url}")
        text, attached = cfg["text"], bool(cfg.get("attach_since") and cfg.get("session"))
        if attached:
            # this run's text is only the "continue": the task itself, should the session need it, is in the handover
            since, told = attach_point(cfg, sid)
            cfg["text"] = with_handover(cfg, text)
            if since:
                say("· the board restarted while the cloud session worked; it is watched again, nothing was sent")
                watch(cfg, sid, since)
                return
            if not told:
                text = cfg["text"]
        since = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
        sid, at, sent, since, new = deliver(cfg, sid, text, since)
        if new:
            cfg["text"] = with_handover(cfg, text)
        say("· the message went to the cloud session; its replies show here as they come")
        watch(cfg, sid, at, sent, since)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
        finish("the cloud run could not go on: " + str(e)[:500], error=True)


if __name__ == "__main__":
    main()
