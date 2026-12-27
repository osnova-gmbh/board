"""Pool cycling's cloud hand-over, live: a real board (server.py on its own port and data folder), a Claude cloud
thread whose session is the stand-in Claude (tests/fixtures/continuity/fake_claude.py) doing real git in a clone of a
local bare origin, and a stand-in Codex cloud client.

Both cases start alike:
1. The board runs the cloud thread's first turn on Claude (a real session id, a branch pushed to origin).
2. With the board stopped, its store gets usage readings (Claude at 78 %: kept for supervision by a 70 % reserve; Codex
   Red at 97 %, resetting in about a minute) and one queued message of the board's own. Restarted, the board parks the
   thread: every build provider is spent.
3. Codex resets: the park's own rest timer (limits.resume_due) and the round's wake (quota.wake_parked_work) come due
   in the same round. The wake asks the Claude session for its hand-over push turn; the session commits the hand-over
   but does not push it.

collision  The two entry points are made to overlap: the first provider check after the reset (the Codex client's
           --help) is slow, so the timer's start reads the pool while the wake hands the thread over. The launcher
           records every pool read with its callers, start and end: a read of the timer's start and one of the round's
           wake must have run at the same time (E2E_SERIAL_POOL_READS=1 runs them one at a time: a control run in which
           that check fails). The parked message must stay queued; after 45 s the commit is pushed to origin, and the
           thread must move once to Codex, where its parked message runs once, with the checked commit in its
           hand-over note.
giveup     The push never reaches origin. The parked message must stay queued for the whole wait (30 minutes from the
           push turn's end) while the page shows the thread as working. Claude is still kept for supervision, so the
           parked build message must not run there afterwards either: the thread keeps its session and its park, and
           the page never puts it under needs you. 30 minutes after the give-up the session is asked for one more
           push, which this time reaches origin: the thread must move once to Codex and its parked message run there
           once, never on Claude.

A sampler reads the parked message's state from the board's SQLite store every second; the checks compare that trace
with the board's decision log (decisions.jsonl). Every git remote is local; GitHub, the gh CLI and any outside HTTPS
are blocked for the scratch board.
Run:  python -I tests/pool_handover_live.py [collision|giveup]    (Linux or macOS; collision about 7 minutes, giveup
      about 75; E2E_KEEP=1 keeps the temp folder). Prints each check with its evidence; exit code 1 when one failed.
"""
import calendar
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.client import HTTPConnection

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import stand_in

from board.db import SqliteBoardStore

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-pool-handover-live-"))
BIN, DATA, FAKE = TMP / "bin", TMP / "data", TMP / "fake"
BRANCH = "feature/parser"
CASE = (sys.argv[1:] or ["collision"])[0]
assert CASE in ("collision", "giveup"), "the case is collision or giveup"
CHECKS: list[tuple[str, bool, str]] = []
POOL_PUSH_WAIT = 30 * 60                       # board/quota.py: how long a woken thread waits for its push


def say(*a):
    print(*a, flush=True)


def check(name, ok, evidence):
    CHECKS.append((name, bool(ok), str(evidence)))
    say(("PASS " if ok else "FAIL ") + name + " | " + str(evidence))


def stamp(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def git(*args, cwd=None):
    return subprocess.run(["git", *(["-C", str(cwd)] if cwd else []), *args], check=True, capture_output=True,
                          text=True, env=ENV).stdout.strip()


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ---- stand-ins and the scratch board's environment ---------------------------------------------------------------------

CLAUDE = stand_in.make_claude(BIN)
CODEX_LOG = TMP / "codex-runs.jsonl"
(TMP / "fake_codex_exec.py").write_text(f"""import json, os, sys, time, uuid
args = sys.argv[1:]
if "--help" in args:                  # the board's provider check; armed delays slow the first ones after arming
    slot, delay = -1, 0.0
    armed = json.load(open({str(TMP / "probe-delays.json")!r}, encoding="utf-8")) \\
        if os.path.isfile({str(TMP / "probe-delays.json")!r}) else {{}}
    if time.time() >= armed.get("from", float("inf")):
        for i, d in enumerate(armed["delays"]):
            try:
                os.mkdir(os.path.join({str(TMP / "probe-claims")!r}, str(i)))
            except FileExistsError:
                continue
            slot, delay = i, float(d)
            break
    with open({str(TMP / "probes.jsonl")!r}, "a", encoding="utf-8") as f:
        f.write(json.dumps({{"at": time.time(), "slot": slot, "delay": delay}}) + "\\n")
    time.sleep(delay)
    print("Usage: codex-exec [--cloud] [--json] [--skip-git-repo-check] [resume SESSION] -")
    sys.exit(0)
if "--board-observe" in args:
    sys.exit(1)
text = sys.stdin.read()
sid = args[args.index("resume") + 1] if "resume" in args else "codex-" + uuid.uuid4().hex[:8]
with open({str(CODEX_LOG)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"at": time.time(), "args": args, "cwd": os.getcwd(), "text": text}}) + "\\n")
answer = ("Built the second part on Codex.\\n\\nDONE: second part built\\nLEFT: nothing\\nNEEDS YOU: nothing\\n"
          "GOAL REACHED: no\\nCHECKPOINT: none")
for ev in ({{"type": "thread.started", "thread_id": sid}},
           {{"type": "item.completed", "item": {{"type": "agent_message", "text": answer}}}},
           {{"type": "turn.completed", "usage": {{"input_tokens": 5, "output_tokens": 7}}}}):
    print(json.dumps(ev), flush=True)
""", encoding="utf-8")
CODEX = stand_in.make_python_cli(BIN, TMP / "fake_codex_exec.py", name="codex-exec")
# The scratch board runs the real server.py through this launcher, which records every read of the provider pool
# (board.cloud.available_providers): when it started and ended, and the functions it was called from. That is how the
# collision case tells the timer's start from the round's wake and proves their reads overlapped. With
# E2E_SERIAL_POOL_READS=1 the reads run one at a time: a control run in which that check must fail. It also records
# every line the board hands ORCH (board.events.record_event): ORCH's pending box merges a repeated line into the
# one already there, so only this record counts each line the board sent.
POOL_READS = TMP / "pool-reads.jsonl"
ORCH_SENT = TMP / "orch-lines.jsonl"
LAUNCHER = TMP / "launch_server.py"
LAUNCHER.write_text(f"""import json, os, runpy, sys, threading, time, traceback
sys.path.insert(0, {str(HERE)!r})
from board import cloud, events
real = cloud.available_providers
real_event = events.record_event
one_at_a_time = threading.Lock() if os.environ.get("E2E_SERIAL_POOL_READS") == "1" else None


def record_event(tid, kind, line, *args, **kwargs):
    with open({str(ORCH_SENT)!r}, "a", encoding="utf-8") as f:
        f.write(json.dumps({{"at": time.time(), "thread": tid, "kind": kind, "line": line}}) + "\\n")
    return real_event(tid, kind, line, *args, **kwargs)


def available_providers():
    called_from = [f.name for f in traceback.extract_stack()[:-1]]
    if one_at_a_time:
        one_at_a_time.acquire()
    start = time.time()
    try:
        return real()
    finally:
        end = time.time()
        if one_at_a_time:
            one_at_a_time.release()
        with open({str(POOL_READS)!r}, "a", encoding="utf-8") as f:
            f.write(json.dumps({{"start": start, "end": end, "from": called_from}}) + "\\n")


cloud.available_providers = available_providers
events.record_event = record_event
sys.argv = [{str(HERE / "server.py")!r}]
runpy.run_path({str(HERE / "server.py")!r}, run_name="__main__")
""", encoding="utf-8")
gh = BIN / "gh"
gh.write_text("#!/bin/sh\necho 'gh is not available on this scratch board' >&2\nexit 1\n", encoding="utf-8")
gh.chmod(0o755)
(TMP / "home").mkdir()
(TMP / "codex-home").mkdir()
(TMP / "gitconfig").write_text(
    "[user]\n\tname = test\n\temail = test@example.invalid\n"
    "[url \"file:///nonexistent-github/\"]\n\tinsteadOf = https://github.com/\n\tinsteadOf = git@github.com:\n",
    encoding="utf-8")
CTL = TMP / "fake-claude.json"
SESSION_REPO, BOARD_REPO = TMP / "session", TMP / "work" / "parser"
ORIGIN = TMP / "github.com" / "o" / "r.git"     # a local bare repository; the board names it o/r

user_bins = {str(pathlib.Path.home() / ".local" / "bin"), str(pathlib.Path.home() / ".npm-global" / "bin")}
PORT = free_port()
assert PORT not in (7820, 7821)
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("BOARD_", "FAKE_", "CLAUDE", "CODEX", "GIT_"))}
ENV.update({
    "PATH": os.pathsep.join([str(BIN), *[p for p in os.environ.get("PATH", "").split(os.pathsep) if p not in user_bins]]),
    "HOME": str(TMP / "home"), "CODEX_HOME": str(TMP / "codex-home"), "GIT_CONFIG_GLOBAL": str(TMP / "gitconfig"),
    "GIT_TERMINAL_PROMPT": "0",
    "HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
    "http_proxy": "http://127.0.0.1:9", "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
    "BOARD_DATA": str(DATA), "BOARD_PORT": str(PORT), "BOARD_SETTINGS": str(TMP / "board-settings.json"),
    "BOARD_AUTHORITY": str(TMP / "authority.md"), "BOARD_POLICY": "strict", "BOARD_SELF_UPDATE": "0",
    "BOARD_CANARY": "0", "BOARD_NO_BROWSER": "1", "BOARD_CLAUDE": CLAUDE, "BOARD_CODEX_CLOUD": CODEX,
    "BOARD_AUTO_PROVISION_CODEX_CLOUD": "0", "FAKE_CLAUDE_CTL": str(CTL)})
(TMP / "board-settings.json").write_text(json.dumps({
    "self_update": {"mode": "off"}, "review_gate": False, "ci_watch": False, "default_where": "cloud",
    "continuity": {"enabled": True, "order": {"work": ["claude", "codex"]}, "pool_cycling": True,
                   "supervisor_reserve_pct": 70, "supervisor_engine": "claude", "quota_probes": False}}),
    encoding="utf-8")
(TMP / "authority.md").write_text((HERE / "authority.example.md").read_text(encoding="utf-8"), encoding="utf-8")


def control(**extra):
    CTL.write_text(json.dumps({"dir": str(FAKE), "branch": BRANCH, "repo": str(SESSION_REPO), **extra}), encoding="utf-8")


# ---- the scratch board -------------------------------------------------------------------------------------------------

class Board:
    def __init__(self):
        self.proc = None
        self.cookie = ""
        self.log = open(TMP / "server.log", "a", encoding="utf-8")

    def start(self):
        self.proc = subprocess.Popen([sys.executable, "-I", str(LAUNCHER)], cwd=str(HERE), env=ENV,
                                     stdout=self.log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        end = time.monotonic() + 60
        self.cookie = ""
        while time.monotonic() < end and not self.cookie:
            try:
                _, headers, _ = self.call("GET", "/login")
                self.cookie = str(headers.get("Set-Cookie") or "").split(";", 1)[0]
            except OSError:
                time.sleep(0.3)
        assert self.cookie, "the scratch board did not come up; see " + str(TMP / "server.log")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=40)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)

    def call(self, method, path, body=None):
        headers = {"Host": f"127.0.0.1:{PORT}", "Cookie": self.cookie}
        raw = None
        if body is not None:
            headers.update({"Origin": f"http://127.0.0.1:{PORT}", "Content-Type": "application/json"})
            raw = json.dumps(body).encode()
        c = HTTPConnection("127.0.0.1", PORT, timeout=30)
        try:
            c.request(method, path, raw, headers)
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            c.close()

    def api(self, path, body=None):
        status, _, data = self.call("POST" if body is not None else "GET", path, body)
        try:
            return status, json.loads(data or b"{}")
        except ValueError:
            return status, {"raw": data[:300].decode(errors="replace")}


def state():
    for _ in range(10):
        try:
            got = SqliteBoardStore(DATA / "board.db").read_state()
        except Exception:                        # (the board's writer may hold the file for a moment)
            got = None
        if got is not None:
            return got
        time.sleep(0.3)
    return {}


def thread(tid, st=None):
    return ((st or state()).get("threads") or {}).get(tid) or {}


def messages(tid, st=None):
    return [m for m in (st or state()).get("messages") or [] if m.get("thread") == tid]


def decisions(tid, kind):
    f = DATA / "decisions.jsonl"
    rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.is_file() else []
    return [r for r in rows if r.get("thread") == tid and r.get("decision") == kind]


def codex_runs():
    return [json.loads(x) for x in CODEX_LOG.read_text(encoding="utf-8").splitlines()] if CODEX_LOG.is_file() else []


def session_turns(sid):
    f = FAKE / f"cloud-{sid}.json"
    events = json.loads(f.read_text(encoding="utf-8")).get("events", []) if f.is_file() else []
    return [e for e in events if e[1] == "user"]


PAGE_VIEW = """
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
from board.db import SqliteBoardStore
from board import settle, status
st = SqliteBoardStore(pathlib.Path(sys.argv[2])).read_state()
t, tid = st["threads"][sys.argv[3]], sys.argv[3]
own = [m for m in st["messages"] if m.get("thread") == tid]
perms = st.get("permissions") or []
print(json.dumps([status.board_tab(t, st["messages"], perms), settle.classify(tid, t, own, perms)]))
"""


def page_view(tid):
    """(page tab, settle class) of the thread as the board's own code reads its store: "working" and "" mean nothing
    is shown to the user under "needs you" and the needs-you routine leaves it alone. Runs in a process of its own
    whose board modules load an empty data folder of their own."""
    env = {**ENV, "BOARD_DATA": str(TMP / "page-view")}
    out = subprocess.run([sys.executable, "-I", "-c", PAGE_VIEW, str(HERE), str(DATA / "board.db"), tid],
                         capture_output=True, text=True, env=env, timeout=60)
    return tuple(json.loads(out.stdout.strip().splitlines()[-1])) if out.returncode == 0 else ("error", out.stderr[-200:])


def orch_sent(word):
    """(time, line) of every line containing `word` the board handed ORCH, repeats included (LAUNCHER's record)."""
    rows = [json.loads(x) for x in ORCH_SENT.read_text(encoding="utf-8").splitlines()] if ORCH_SENT.is_file() else []
    return [(r["at"], str(r["line"])) for r in rows if word in str(r["line"])]


def wait_for(fn, secs, what):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        try:
            got = fn()
        except Exception:
            got = None
        if got:
            return got
        time.sleep(2)
    raise AssertionError(f"timed out after {secs}s: {what}")


# ---- the trace: the parked message's state in the board's store, every second -------------------------------------------

class Sampler(threading.Thread):
    """(time, message state, provider, session, park, hand-over waiting) of the thread, whenever one of them changes."""

    def __init__(self, tid, msg_id):
        super().__init__(daemon=True)
        self.tid, self.msg_id, self.rows, self.done = tid, msg_id, [], threading.Event()

    def run(self):
        while not self.done.wait(1.0):
            st = state()
            t = thread(self.tid, st)
            m = next((x for x in messages(self.tid, st) if x["id"] == self.msg_id), {})
            row = (m.get("state"), t.get("cloudProvider"), t.get("cloudSid"), (t.get("parked") or {}).get("on"),
                   bool((t.get("redHandover") or {}).get("awaiting")))
            if not self.rows or self.rows[-1][1:] != row:
                self.rows.append((time.time(), *row))

    def before(self, at):
        return [r for r in self.rows if r[0] < at]

    def after(self, at):
        return [r for r in self.rows if r[0] >= at]


def secs(stamp_text):
    return calendar.timegm(time.strptime(stamp_text, "%Y-%m-%dT%H:%M:%SZ"))


def overlap(a, b):
    """Seconds two pool reads ran at the same time (0 when one ended before the other started)."""
    return max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))


assert overlap({"start": 0, "end": 6}, {"start": 1, "end": 1.3}) > 0, "overlap: a read inside another"
assert overlap({"start": 0, "end": 6}, {"start": 6.0, "end": 6.3}) == 0, "overlap: one right after the other"
assert overlap({"start": 6.0, "end": 6.3}, {"start": 0, "end": 6}) == 0, "overlap: one right before the other"


def pool_reads(since, until):
    """The scratch board's reads of the provider pool that started in [since, until] (LAUNCHER)."""
    rows = [json.loads(x) for x in POOL_READS.read_text(encoding="utf-8").splitlines()] if POOL_READS.is_file() else []
    return [r for r in rows if since <= r["start"] <= until]


def clock_ms(t):
    return time.strftime("%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}"


def span(r):
    return f"{clock_ms(r['start'])}-{clock_ms(r['end'])}"


def trace_text(sampler, tid):
    rows = [f"   {stamp(r[0])} message {r[1]}, provider {r[2]}, parked {r[4]}, waiting {r[5]}" for r in sampler.rows]
    f = DATA / "decisions.jsonl"
    kinds = ("quota-reset-park", "limit-over", "quota-reset-wake", "red-handover-push", "start-skipped",
             "red-handover-waiting", "red-handover", "red-handover-unverified", "red-handover-retry",
             "red-handover-refused", "queue-start-refused")
    for line in f.read_text(encoding="utf-8").splitlines() if f.is_file() else []:
        d = json.loads(line)
        if d.get("thread") == tid and d.get("decision") in kinds:
            rows.append(f"   {d.get('at')} decision {d.get('decision')}")
    return "\n".join(sorted(rows, key=lambda x: x[3:23]))


def runs_of(sampler):
    """How often the message went from waiting to running or answered in the trace."""
    n, prev = 0, "queued"
    for r in sampler.rows:
        if r[1] in ("running", "answered") and prev not in ("running", "answered"):
            n += 1
        prev = r[1]
    return n


# ---- the trial ---------------------------------------------------------------------------------------------------------

def parked_thread(board):
    """Steps 1 and 2: the thread's first Claude turn, then the restart that parks its queued message."""
    ORIGIN.parent.mkdir(parents=True)
    git("init", "-q", "--bare", "-b", "main", str(ORIGIN))
    seed = TMP / "seed"
    git("clone", "-q", str(ORIGIN), str(seed))
    (seed / "README").write_text("parser project\n", encoding="utf-8")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "base", cwd=seed)
    git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=seed)
    git("clone", "-q", str(ORIGIN), str(SESSION_REPO))
    BOARD_REPO.parent.mkdir(parents=True)
    git("clone", "-q", str(ORIGIN), str(BOARD_REPO))
    control()

    # The cloud thread as a new one is stored (threads.new_thread, placed in the cloud on Claude), written into the
    # scratch board's store before its first start: creating a cloud thread over HTTP is the page's or the
    # orchestrator's, and this script is neither. Its queued first message starts from the board's own queue.
    tid, now = "T01", time.time()
    DATA.mkdir()
    SqliteBoardStore(DATA / "board.db").write_state({"threads": {tid: {
        "id": tid, "title": "parser in two parts", "goal": "Build the parser in two parts.", "where": str(BOARD_REPO),
        "whereShort": BOARD_REPO.name, "status": "working", "done": "", "left": "", "needs": "", "now": "",
        "options": [], "ccid": "", "cwd": str(BOARD_REPO), "driver": "board", "driverNote": "", "run": "idle",
        "updated": stamp(now - 60), "mode": "default", "allowed": [], "engine": "claude", "model": "", "effort": "",
        "steering": True, "created": stamp(now - 60), "uuid": str(uuid.uuid4()), "displayId": tid,
        "requestedAt": now - 60, "requestedBy": "board", "entryChannel": "board", "receivedAt": now - 60,
        "outcome": "open", "sizeEstimate": "small", "cloud": True, "cloudProvider": "claude"}},
        "messages": [{"id": uuid.uuid4().hex[:10], "thread": tid, "text": "Build the first part.",
                      "at": stamp(now - 60), "state": "queued", "requestedAt": now - 60, "receivedAt": now - 60,
                      "requestedBy": "board", "entryChannel": "board", "lifecycleEpisode": tid, "principal": "board"}],
        "permissions": []})
    say(f"[{CASE}] scratch board on 127.0.0.1:{PORT}, data {DATA}")
    board.start()
    say("1. cloud thread", tid, "stored; its first turn runs on a new Claude session")
    first = wait_for(lambda: next((m for m in messages(tid) if m.get("state") == "answered"), None), 300,
                     "the first turn to be answered")
    t = wait_for(lambda: (lambda x: x if x.get("cloudSid") and x.get("run") != "running" else None)(thread(tid)), 120,
                 "the session id to be kept and the run to end")
    sid = t["cloudSid"]

    def settled():
        ms = messages(tid)
        return not [m for m in ms if m.get("state") in ("queued", "running", "steering")] and thread(tid).get("run") != "running"
    wait_for(settled, 240, "nothing queued or running on the thread")
    time.sleep(15)
    wait_for(settled, 240, "nothing queued or running on the thread (after the board's own follow-ups)")
    first_tip = git("rev-parse", f"refs/heads/{BRANCH}", cwd=ORIGIN)
    check("first turn ran on the Claude session and pushed its branch",
          t.get("cloudProvider") == "claude" and first.get("state") == "answered" and first_tip,
          f"provider {t.get('cloudProvider')}, session {sid}, origin/{BRANCH} at {first_tip[:12]}")
    turns_before = len(session_turns(sid))

    board.stop()
    now = time.time()
    codex_reset = now + 75
    st = SqliteBoardStore(DATA / "board.db").read_state()
    st.setdefault("quota", {})
    st["quota"]["claude"] = {"five_hour": {"window": "five_hour", "used": 78.0, "resets": stamp(now + 4 * 3600),
                                           "status": "", "at": stamp(now), "source": "live-trial",
                                           "basis": "subscription_allowance"}}
    st["quota"]["codex"] = {"300m": {"window": "300m", "used": 97.0, "resets": stamp(codex_reset), "status": "",
                                     "at": stamp(now), "source": "live-trial", "basis": "subscription_allowance"}}
    parked_id = uuid.uuid4().hex[:10]
    st["messages"].append({"id": parked_id, "thread": tid, "text": "Build the second part.", "state": "queued",
                           "principal": "board", "at": stamp(now - 60)})
    SqliteBoardStore(DATA / "board.db").write_state(st)
    control(skip_push=True)                      # the session's hand-over commit will not reach origin by itself
    say("2. board stopped; Claude 78 % (reserve 70 %), Codex 97 % resetting at", stamp(codex_reset),
        "; message", parked_id, "queued; restarting")
    board.start()
    sampler = Sampler(tid, parked_id)
    sampler.start()

    t = wait_for(lambda: (lambda x: x if (x.get("parked") or {}).get("on") == "quota-reset" else None)(thread(tid)), 120,
                 "the thread to park on quota-reset")
    _, q = board.api("/api/quota")
    check("restarted board parks the thread while every build provider is spent",
          (t.get("parked") or {}).get("on") == "quota-reset" and decisions(tid, "quota-reset-park"),
          f"parked {t.get('parked', {}).get('on')}, poolExhausted {q.get('poolExhausted')}, parkedWorkCount "
          f"{q.get('parkedWorkCount')}, nextBuildReset {(q.get('nextBuildReset') or {}).get('engine')}, "
          f"supervisor {json.dumps(q.get('supervisor'))[:160]}")
    return {"tid": tid, "sid": sid, "parked": parked_id, "reset": codex_reset, "turns": turns_before,
            "first": first["id"], "sampler": sampler}


def push_turn_ran(c):
    """Step 3: the wake's push turn ran on the Claude session and its commit is not on origin."""
    tid = c["tid"]
    t = wait_for(lambda: (lambda x: x if (x.get("redHandover") or {}).get("awaiting") else None)(thread(tid)), 420,
                 "the hand-over to wait for origin")
    head = git("rev-parse", "HEAD", cwd=SESSION_REPO)
    branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=SESSION_REPO)
    on_origin = git("rev-parse", f"refs/heads/{branch}", cwd=ORIGIN)
    body = git("log", "-1", "--format=%B", head, cwd=SESSION_REPO)
    pushes = [m for m in messages(tid) if m.get("redHandover")]
    check("push turn ran once on the Claude session; its commit is not on origin",
          len(pushes) == 1 and pushes[0].get("state") == "answered" and head != on_origin
          and f"Board-Handover: {t['redHandover'].get('token')}" in body,
          f"push turns {len(pushes)}, session HEAD {head[:12]} '{body.splitlines()[0]}' on {branch}, origin at "
          f"{on_origin[:12]}")
    both = decisions(tid, "limit-over"), decisions(tid, "quota-reset-wake")
    check("the park's timer and the reset wake both came due in the same round",
          both[0] and both[1] and abs(secs(both[0][0]["at"]) - secs(both[1][0]["at"])) <= 10,
          f"limit-over at {(both[0] or [{}])[0].get('at')}, quota-reset-wake at {(both[1] or [{}])[0].get('at')}")
    waiting = decisions(tid, "red-handover-waiting")
    check("board recorded that it waits for origin",
          len(waiting) == 1, f"{len(waiting)} red-handover-waiting: {(waiting or [{}])[0].get('reason', '')[:140]}")
    return head, branch, waiting[0]["at"] if waiting else ""


def path_taken(tid):
    skipped = [d for d in decisions(tid, "start-skipped") if "already going" in str(d.get("reason"))]
    return ("the wake handed the thread over while the timer's start read the pool; the push turn's own start was "
            "skipped and the queue sweep started it" if skipped else
            "the push turn started at once (the timer's start ran the wake, or found the wake busy and stayed queued)")


def collision(board, c):
    tid, sampler = c["tid"], c["sampler"]
    due = c["reset"] + 90                         # both come due: the reset and its 90 s margin
    (TMP / "probe-claims").mkdir()
    (TMP / "probe-delays.json").write_text(json.dumps({"from": due, "delays": [6, 0.3]}), encoding="utf-8")
    time.sleep(max(0.0, due - 3 - time.time()))
    end = due + 30
    while time.time() < end and not (TMP / "probe-claims" / "1").exists():
        os.utime(CODEX)                           # (the board caches the client check by the program's mtime: every
        time.sleep(0.1)                           # check around the due round asks the client again)
    say("3. armed: from", stamp(due), "the first provider check takes 6 s, the next 0.3 s")
    head, branch, _ = push_turn_ran(c)
    probes = [json.loads(x) for x in (TMP / "probes.jsonl").read_text(encoding="utf-8").splitlines()]
    slow = [p for p in probes if p["slot"] >= 0]
    reads = pool_reads(due - 5, due + 30)
    # the timer's start: limits.resume_due -> runs.start_run -> hold_for_reset (not the wake it may run itself)
    timer = [r for r in reads if "resume_due" in r["from"] and "hold_for_reset" in r["from"]
             and "_timer_wake" not in r["from"]]
    wake = [r for r in reads if "wake_parked_work" in r["from"] and "_wake" in r["from"]]     # the round's wake
    both = max(((overlap(a, b), a, b) for a in timer for b in wake), default=(0.0, None, None), key=lambda x: x[0])
    check("the timer's start and the round's wake read the pool at the same time (their reads overlap)",
          both[0] > 0,
          f"timer start's reads {[span(r) for r in timer]}, round wake's reads {[span(r) for r in wake]}: overlapping "
          f"{both[0]:.2f} s; slowed client checks {[(stamp(p['at']), p['delay']) for p in slow]}")

    say("   holding for 45 s (about four rounds) with the commit still off origin")
    time.sleep(45)
    st = state()
    t, parked = thread(tid, st), next(m for m in messages(tid, st) if m["id"] == c["parked"])
    check("before the push reaches origin the thread stays put",
          t.get("cloudProvider") == "claude" and t.get("cloudSid") == c["sid"] and (t.get("parked") or {}).get("on") ==
          "quota-reset" and parked.get("state") == "queued" and not codex_runs()
          and len([m for m in messages(tid, st) if m.get("redHandover")]) == 1
          and not decisions(tid, "red-handover") and not decisions(tid, "red-handover-unverified"),
          f"provider {t.get('cloudProvider')}, session {t.get('cloudSid')}, parked {t.get('parked', {}).get('on')}, "
          f"message {parked.get('state')}, codex runs {len(codex_runs())}, Claude turns "
          f"{len(session_turns(c['sid'])) - c['turns']} since the first turn")

    pushed_at = time.time()
    git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=SESSION_REPO)
    say(f"4. pushed {head[:12]} to origin/{branch} at {stamp(pushed_at)}; waiting for the move")
    wait_for(lambda: next((m for m in messages(tid) if m["id"] == c["parked"] and m.get("state") == "answered"), None),
             240, "the parked message to be answered")
    time.sleep(30)                               # anything that would run twice has its chance
    sampler.done.set()
    sampler.join(5)
    st = state()
    t = thread(tid, st)
    runs = codex_runs()
    mine = [r for r in runs if "Build the second part." in r["text"]]
    moved = decisions(tid, "red-handover")
    confirmed = secs(moved[0]["at"]) if moved else time.time()
    early = [r for r in sampler.before(confirmed) if r[1] != "queued"]
    check("trace: the message stayed queued until origin held the push",
          moved and not early and sampler.before(confirmed),
          f"{len(sampler.before(confirmed))} samples before the move at {stamp(confirmed)}, not queued: {early[:3]}")
    check("thread moved once to Codex with the checked commit",
          t.get("cloudProvider") == "codex" and len(moved) == 1 and moved[0].get("to") == "codex"
          and moved[0].get("wip") == head and (t.get("movedFrom") or {}).get("wip") == head and not t.get("parked")
          and "redHandover" not in t,
          f"provider {t.get('cloudProvider')}, red-handover {[(d.get('to'), str(d.get('wip'))[:12]) for d in moved]}, "
          f"movedFrom {t.get('movedFrom', {}).get('kind')} {str(t.get('movedFrom', {}).get('wip'))[:12]}")
    check("parked message ran exactly once, after the move, on Codex, with the hand-over note",
          len(mine) == 1 and mine[0]["at"] >= confirmed - 1 and head[:12] in mine[0]["text"] and branch in mine[0]["text"]
          and runs_of(sampler) == 1,
          f"codex runs {len(runs)}, runs of the parked message {len(mine)} (trace: {runs_of(sampler)}), started "
          f"{stamp(mine[0]['at']) if mine else '-'}, note names {head[:12]}: {bool(mine) and head[:12] in mine[0]['text']}")
    check("Claude session got no turn after the push turn",
          len(session_turns(c["sid"])) - c["turns"] == 1, f"Claude turns since the first turn: "
          f"{len(session_turns(c['sid'])) - c['turns']} (the push turn)")
    wakes, woke = decisions(tid, "quota-reset-wake"), orch_sent("woke")
    check("one wake and one reset line for the orchestrator",
          len(wakes) == 1 and len(woke) == 1,
          f"quota-reset-wake {len(wakes)}; wake lines the board sent ORCH: {[x for _, x in woke]}")
    refused = decisions(tid, "queue-start-refused")
    check("queue sweep never tried the held message", not refused, f"{len(refused)} queue-start-refused")
    say("   path:", path_taken(tid))
    say("   trace:\n" + trace_text(sampler, tid))


def giveup(board, c):
    tid, sampler = c["tid"], c["sampler"]
    _, _, waited_at = push_turn_ran(c)
    say("   path:", path_taken(tid))
    say(f"3. the push never reaches origin; waiting for the board to stop waiting ({POOL_PUSH_WAIT // 60} minutes "
        f"from {waited_at})")
    views, look = [], [0.0]

    def gave_up():
        got = decisions(tid, "red-handover-unverified")
        if not got and time.monotonic() - look[0] >= 60:           # how the page and the needs-you routine see it
            look[0] = time.monotonic()
            views.append((stamp(time.time()), *page_view(tid)))
        return got

    gave = wait_for(gave_up, POOL_PUSH_WAIT + 600, "the hand-over wait to end")[0]
    gave_at = secs(gave["at"])
    # (the decision line is written before the store is saved: read the thread once the give-up is in the store)
    end = time.monotonic() + 30
    while True:
        st = state()
        t_gave = thread(tid, st)
        if ("redHandover" not in t_gave and (t_gave.get("parked") or {}).get("pushTries")) or time.monotonic() > end:
            break
        time.sleep(0.5)
    seen = sorted({v[1:] for v in views})
    check("the page showed the waiting thread as working, nothing for the user",
          len(views) >= POOL_PUSH_WAIT // 60 - 2 and seen == [("working", "")],
          f"{len(views)} looks from {views[0][0] if views else '-'} to {views[-1][0] if views else '-'}: "
          f"(page tab, needs-you class) {seen}")
    early = [r for r in sampler.before(gave_at) if r[1] != "queued"]
    check("trace: the message stayed queued for the whole wait",
          not early and len(sampler.before(gave_at)) >= 1 and not codex_runs(),
          f"{len(sampler.before(gave_at))} state changes before {gave['at']}, not queued: {early[:3]}, codex runs "
          f"{len(codex_runs())}")
    waited = gave_at - secs(waited_at) if waited_at else 0
    check("board stopped waiting only after the full 30 minutes",
          POOL_PUSH_WAIT <= waited <= POOL_PUSH_WAIT + 120,
          f"waiting since {waited_at}, gave up at {gave['at']} ({waited:.0f} s): {str(gave.get('reason'))[:140]}")
    pushes_waiting = [m for m in messages(tid, st) if m.get("redHandover") and secs(m["at"]) < gave_at]
    turns_waiting = [e for e in session_turns(c["sid"])[c["turns"]:] if e[0] < gave_at]
    check("no second push turn while it waited",
          len(pushes_waiting) == 1 and len(turns_waiting) == 1,
          f"push turns queued before the give-up {len(pushes_waiting)}, Claude turns before it since the first "
          f"turn {len(turns_waiting)}")

    # Claude is still kept for supervision: the parked build message must not run there. The thread keeps its session
    # and its park, and the session is asked for one more push POOL_PUSH_WAIT later; this time the push goes through.
    control()                                    # the stand-in session's next push reaches origin
    say(f"4. the park stays; watching it until the next push ({POOL_PUSH_WAIT // 60} minutes after the give-up)")
    later_views, look[0] = [], 0.0

    def retried():
        got = decisions(tid, "red-handover-retry")
        if not got and time.monotonic() - look[0] >= 60:
            look[0] = time.monotonic()
            later_views.append((stamp(time.time()), *page_view(tid)))
        return got

    retry = wait_for(retried, POOL_PUSH_WAIT + 600, "the next hand-over push")[0]
    retry_at = secs(retry["at"])
    st_retry = state()
    park = t_gave.get("parked") or {}
    between = [r for r in sampler.rows if gave_at <= r[0] < retry_at]
    check("after the wait the message stayed parked off the kept Claude; the thread kept its session",
          (park.get("on") == "quota-reset" and park.get("pushTries") == 1 and t_gave.get("cloudSid") == c["sid"]
           and "redHandover" not in t_gave and all(r[1] == "queued" and r[4] == "quota-reset" for r in between)
           and not [e for e in session_turns(c["sid"]) if "Build the second part." in e[2]] and not codex_runs()),
          f"parked {park.get('on')}, pushTries {park.get('pushTries')}, next push {park.get('pushRetry')}, ORCH reads "
          f"it waits for: {park.get('note')!r}, session "
          f"{t_gave.get('cloudSid')}, trace between give-up and retry {[(stamp(r[0]), r[1], r[4]) for r in between]}, "
          f"no turn with the message on Claude, codex runs {len(codex_runs())}; decision: {str(gave.get('reason'))[:160]}")
    seen_later = sorted({v[1:] for v in later_views})
    check("meanwhile the page never put it under needs you",
          len(later_views) >= POOL_PUSH_WAIT // 60 - 2 and all(v[1] != "need" and v[2] == "" for v in later_views),
          f"{len(later_views)} looks: (page tab, needs-you class) {seen_later}")
    gap = retry_at - gave_at
    check("the next push came 30 minutes after the give-up, as one more push turn on the session",
          POOL_PUSH_WAIT <= gap <= POOL_PUSH_WAIT + 120 and retry.get("tries") == 1
          and len(decisions(tid, "red-handover-push")) == 2 and decisions(tid, "red-handover-push")[1].get("pool"),
          f"gave up at {gave['at']}, retry at {retry['at']} ({gap:.0f} s), tries {retry.get('tries')}, push decisions "
          f"{len(decisions(tid, 'red-handover-push'))}; now: {thread(tid, st_retry).get('now')}")

    wait_for(lambda: next((m for m in messages(tid) if m["id"] == c["parked"] and m.get("state") == "answered"), None),
             420, "the parked message to be answered")
    time.sleep(60)                               # anything that would run twice has its chance
    sampler.done.set()
    sampler.join(5)
    st = state()
    t = thread(tid, st)
    head = git("rev-parse", "HEAD", cwd=SESSION_REPO)
    branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=SESSION_REPO)
    on_origin = git("rev-parse", f"refs/heads/{branch}", cwd=ORIGIN)
    moved = decisions(tid, "red-handover")
    moved_at = secs(moved[0]["at"]) if moved else time.time()
    mine = [r for r in codex_runs() if "Build the second part." in r["text"]]
    early = [r for r in sampler.before(moved_at) if r[1] != "queued"]
    check("trace: the message stayed queued until origin held the second push",
          moved and not early and moved_at >= retry_at,
          f"{len(sampler.before(moved_at))} samples before the move at {stamp(moved_at)}, not queued: {early[:3]}")
    check("thread moved once to Codex with the second push's commit",
          t.get("cloudProvider") == "codex" and len(moved) == 1 and moved[0].get("wip") == head == on_origin
          and not t.get("parked") and "redHandover" not in t,
          f"provider {t.get('cloudProvider')}, red-handover {[(d.get('to'), str(d.get('wip'))[:12]) for d in moved]}, "
          f"session HEAD {head[:12]}, origin/{branch} {on_origin[:12]}")
    check("parked message ran exactly once, after the move, on Codex; never on the kept Claude",
          len(mine) == 1 and mine[0]["at"] >= moved_at - 1 and runs_of(sampler) == 1
          and not [e for e in session_turns(c["sid"]) if "Build the second part." in e[2]]
          and len(session_turns(c["sid"])) - c["turns"] == 2,
          f"codex runs with it {len(mine)} (trace: {runs_of(sampler)}), Claude turns since the first turn "
          f"{len(session_turns(c['sid'])) - c['turns']} (the two push turns)")
    woke = orch_sent("woke")
    check("one wake line for the orchestrator (the retry is no second reset)",
          len(woke) == 1 and len(decisions(tid, "quota-reset-wake")) == 1
          and len(decisions(tid, "red-handover-retry")) == 1,
          f"wake lines the board sent ORCH {[(stamp(a), x) for a, x in woke]}, quota-reset-wake "
          f"{len(decisions(tid, 'quota-reset-wake'))}, red-handover-retry {len(decisions(tid, 'red-handover-retry'))}")
    refused = decisions(tid, "queue-start-refused")
    check("queue sweep never tried the held message", not refused, f"{len(refused)} queue-start-refused")
    say("   trace:\n" + trace_text(sampler, tid))


if __name__ == "__main__":
    board = Board()
    failed = None
    try:
        ctx = parked_thread(board)
        (collision if CASE == "collision" else giveup)(board, ctx)
    except AssertionError as e:
        failed = str(e)
        say("FAIL", failed)
    finally:
        board.stop()
        for line in subprocess.run(["pgrep", "-f", str(TMP)], capture_output=True, text=True).stdout.split():
            try:
                os.kill(int(line), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass
        board.log.close()
        if failed or not all(ok for _, ok, _ in CHECKS):
            say("server log tail:\n" + "".join((TMP / "server.log").read_text(encoding="utf-8").splitlines(True)[-40:]))
        if os.environ.get("E2E_KEEP"):
            say("kept", TMP)
        else:
            shutil.rmtree(TMP, ignore_errors=True)
    say(f"\n[{CASE}] {sum(ok for _, ok, _ in CHECKS)}/{len(CHECKS)} checks passed"
        + (f"; stopped: {failed}" if failed else ""))
    sys.exit(0 if CHECKS and not failed and all(ok for _, ok, _ in CHECKS) else 1)
