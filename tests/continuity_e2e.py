"""Continuity end to end, on a second board (its own port and data folder), without spending the Claude account.

The Claude CLI is replaced by tests/fixtures/continuity/fake_claude.py (BOARD_CLAUDE): it prints the lines Claude Code
prints at the usage limit, when the check's control file says the account is out. Everything after that is the board's
own: the run's end, continuity.failover, the next engine (Pi: a real, cheap run), the hand-over, the return, the cloud
runner against a simulated cloud session, and a restart of the board through its own /api/restart.

Every scenario gets a fresh board (own data folder, own control file), so one scenario's "account out" never reaches
another's threads. Windows only (netstat, taskkill, tasklist, PowerShell); the stand-in claude.exe comes from
pip's console launcher (tests/fixtures/continuity/stand_in.py). Not part of CI: it runs real Pi
(a few cents) and takes about 15 minutes. It removes its temp folder and every process started from it when it ends
(E2E_KEEP=1 keeps the folder). E2E_PI_WAIT=<seconds> sets how long a row waits for a Pi answer (default 900);
E2E_TABLE=<file> writes the table there, with the temp folder shown as <tmp>.

Run:  python -I tests\\continuity_e2e.py [local] [cloud] [restart]     (default: all)
Prints a table: scenario / expected / what happened / evidence. Exit code 1 when a row failed.
"""
import atexit
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import stand_in
PORT = int(os.environ.get("E2E_PORT") or 7861)
assert PORT != 7820, "never the live board's port"
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-continuity-e2e-"))
atexit.register(shutil.rmtree, TMP, True)        # the folder goes when the script ends
CTL = TMP / "fake-claude.json"          # the current board's (set by Board.__init__)
FAKE_DIR = TMP / "fake"                 # where the current board's stand-in Claude keeps its records
# how long a row waits for a real Pi run to answer (E2E_PI_WAIT): Pi is a model on a shared connection, and one run took
# longer than the 420 s this once was; a wait that ends early is only slow, never a wrong answer
PI_WAIT = float(os.environ.get("E2E_PI_WAIT") or 900)
BRANCH = "e2e/cloud-work"               # the branch the simulated cloud session says it pushed
ROWS: list[tuple[str, str, str, str, bool]] = []


def say(*a):
    print(*a, flush=True)


# ---- the fake claude.exe (the board refuses .cmd files; pip's launcher makes a real .exe) ---------------------------

def limit_notice(minutes: int = 3) -> str:
    at = time.localtime(time.time() + minutes * 60)
    hour = at.tm_hour % 12 or 12
    return f"You've hit your 5-hour limit · resets {hour}:{at.tm_min:02d}{'pm' if at.tm_hour >= 12 else 'am'} (Europe/Berlin)"


def ctl(**kw):
    CTL.write_text(json.dumps({"dir": str(FAKE_DIR), "branch": BRANCH, **kw}), encoding="utf-8")


def account_out(minutes: int = 3):
    ctl(limit_from=time.time() - 5, limit_until=time.time() + minutes * 60, notice=limit_notice(minutes))


def account_in():
    ctl()


def fake_calls(kind: str | None = None) -> list[dict]:
    f = FAKE_DIR / "calls.jsonl"
    rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.is_file() else []
    return [r for r in rows if kind is None or r["kind"] == kind]


# ---- the second board ----------------------------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class Board:
    def __init__(self, name, order=("claude", "pi"), wait_minutes=1, back="return"):
        global CTL, FAKE_DIR
        self.root = TMP / name
        self.data = self.root / "data"
        self.root.mkdir()
        CTL, FAKE_DIR = self.root / "fake-claude.json", self.root / "fake"
        account_in()
        self.claude = stand_in.make_claude(TMP / "bin")
        assert self.claude, "this check needs pip (its console launcher makes the stand-in claude.exe)"
        self.proc = None
        self.started = False
        self.cookie = ""
        self.log = open(self.root / "server.log", "a", encoding="utf-8")
        example = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
        example["continuity"] = {"enabled": True, "wait_minutes": wait_minutes, "return": back,
                                 "order": {"work": list(order), "orch": ["claude"], "decider": ["claude", "pi"],
                                           "review": ["claude", "pi"], "probe": ["claude", "pi"]},
                                 "cost_caps_usd": {"pi": {"per_thread": 1, "per_day": 3}}}
        (self.root / "board-settings.json").write_text(json.dumps(example), encoding="utf-8")
        self.env = dict(os.environ, BOARD_PORT=str(PORT), BOARD_DATA=str(self.data), BOARD_NO_BROWSER="1",
                        BOARD_SELF_UPDATE="0", BOARD_SETTINGS=str(self.root / "board-settings.json"),
                        BOARD_AUTHORITY=str(self.root / "authority.md"), BOARD_CLAUDE=self.claude,
                        FAKE_CLAUDE_CTL=str(CTL))

    def start(self):
        assert not self.listener(), f"port {PORT} is taken by another program: not started, nothing is killed"
        self.proc = subprocess.Popen([sys.executable, "-I", str(HERE / "server.py")], cwd=str(HERE), env=self.env,
                                     stdout=self.log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        self.started = True
        self.wait_up()

    def wait_up(self, secs=60):
        end = time.time() + secs
        while time.time() < end:
            try:       # opening the page hands over the session cookie in a 303 to itself: read it, don't follow
                opener = urllib.request.build_opener(_NoRedirect)
                try:
                    r = opener.open(f"http://127.0.0.1:{PORT}/", timeout=3)
                except urllib.error.HTTPError as e:
                    r = e
                m = re.search(r"board_session_\d+=([^;]+)", r.headers.get("Set-Cookie") or "")
                if m:
                    self.cookie = f"board_session_{PORT}={m.group(1)}"
                    return
                if r.status == 200 and self.cookie:
                    return
                time.sleep(0.5)
            except (OSError, urllib.error.URLError):
                time.sleep(0.5)
        raise RuntimeError("the second board did not come up; see " + str(self.root / "server.log"))

    def call(self, path, body=None, timeout=60):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=data, headers={
            "Cookie": self.cookie, "Origin": f"http://127.0.0.1:{PORT}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return {"error": e.read().decode()[:300], "status": e.code}

    def state(self):
        """The second board's own state.json (its own data folder; the page's view leaves out run details)."""
        for _ in range(5):
            try:
                return json.loads((self.data / "state.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.3)
        return {}

    def thread(self, tid):
        return (self.state().get("threads") or {}).get(tid) or {}

    def messages(self, tid):
        return [m for m in self.state().get("messages") or [] if m.get("thread") == tid]

    def decisions(self, tid=None, kind=None):
        f = self.data / "decisions.jsonl"
        rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.is_file() else []
        return [r for r in rows if (tid is None or r.get("thread") == tid) and (kind is None or r.get("decision") == kind)]

    def opening(self, tid, needle) -> bool:
        """Did a run of the thread start with a text holding `needle` (the board's hand-over note rides in it)?"""
        for f in (self.data / "runs").glob(f"{tid}-*/run.json"):
            try:
                if needle in f.read_text(encoding="utf-8"):
                    return True
            except OSError:
                pass
        return False

    @staticmethod
    def listener() -> int:
        """The process listening on the second board's port (after a restart it is not the one this check started)."""
        out = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True).stdout
        for ln in out.splitlines():
            f = ln.split()
            if len(f) >= 5 and f[1] == f"127.0.0.1:{PORT}" and f[3] == "LISTENING":
                return int(f[4])
        return 0

    def stop(self):
        """Ends this board and everything it started: its server (the one this check started, or the one a restart
        started, but never a program that held the port before), and its detached runs (steer and cloud runners, Pi
        and their children), found by the board's folder in their command lines."""
        pids = {self.proc.pid if self.proc else 0}
        if self.started:
            pids.add(self.listener())
        for pid in pids - {0}:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        find = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*" + str(self.root).replace("'", "''")
                + "*' } | ForEach-Object { $_.ProcessId }")
        left = subprocess.run(["powershell", "-NoProfile", "-Command", find], capture_output=True, text=True).stdout.split()
        for pid in left:
            subprocess.run(["taskkill", "/PID", pid, "/T", "/F"], capture_output=True)
        self.log.close()

    def wait_for(self, fn, secs, what):
        end = time.time() + secs
        while time.time() < end:
            try:
                got = fn()
            except Exception:
                got = None
            if got:
                return got
            time.sleep(2)
        raise AssertionError("timed out: " + what)


def repo(b: Board, name: str, remote: str = "") -> pathlib.Path:
    d = b.root / "work" / name
    d.mkdir(parents=True)
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "config", "user.email", "test@example.invalid"],
                ["git", "config", "user.name", "test"], ["git", "commit", "-q", "--allow-empty", "-m", "start"]):
        subprocess.run(cmd, cwd=d, check=True)
    if remote:
        subprocess.run(["git", "remote", "add", "origin", remote], cwd=d, check=True)
    return d


def row(scenario, expected, happened, evidence, ok):
    ROWS.append((scenario, expected, happened, evidence, bool(ok)))
    say(("PASS " if ok else "FAIL ") + scenario + " | " + happened)


def new_thread(b: Board, title, first, cwd, **kw):
    r = b.call("/api/threads/new", {"title": title, "goal": first, "first_message": first, "cwd": str(cwd),
                                    "engine": "claude", **kw})
    assert r.get("thread") or r.get("id"), r
    return r.get("thread") or r.get("id")


def finished(b: Board, tid, secs=PI_WAIT):
    """The thread's last message once it is answered and nothing runs. A run that broke off without an answer is
    continued by the board itself (auto-continue, up to 3 tries), so a failed message is waited out, not taken as the end."""
    def last():
        ms = [m for m in b.messages(tid) if not m.get("review")]
        return ms[-1] if ms else {}

    def done():
        m = last()
        return m if m.get("state") == "answered" and b.thread(tid).get("run") != "running" else None
    try:
        return b.wait_for(done, secs, f"{tid} to finish")
    except AssertionError:
        return last()


def engines_txt(work: pathlib.Path) -> str:
    f = work / "engines.txt"
    return f.read_text(encoding="utf-8") if f.is_file() else "(missing)"


# ---- scenario 1: a local Claude thread at the usage limit --------------------------------------------------------------

def local(b: Board):
    work = repo(b, "local")
    task = ("Append the line 'engine-was-here' to the file engines.txt in the current folder (create it if missing), "
            "then report in one line. FAKE-SLOW 0")
    account_out(3)
    tid = new_thread(b, "e2e local failover", task, work)
    say("local thread", tid, "started while the fake account is out")
    t0 = time.time()
    b.wait_for(lambda: b.thread(tid).get("engine") == "pi", 120, "the thread to move to pi")
    moved = b.thread(tid)
    d = b.decisions(tid, "failover")
    run = fake_calls("run")
    note = b.wait_for(lambda: b.opening(tid, "continue the same thread on pi"), 60, "the hand-over note in Pi's first run")
    row("1a. local Claude thread hits the usage limit",
        "run ends at the limit notice; board moves the thread to Pi (order claude, pi); handover note written",
        f"engine now {moved.get('engine')} after {time.time() - t0:.0f}s; row: {moved.get('now')!r}; failover decisions: {len(d)}; "
        f"hand-over note in Pi's first run: {bool(note)}",
        f"decisions.jsonl: {json.dumps({k: d[0].get(k) for k in ('from', 'to', 'kind', 'reason')}) if d else '-'}; "
        f"fake claude saw {len(run)} run call(s), limited={[r['limited'] for r in run]}",
        moved.get("engine") == "pi" and len(d) == 1 and run and all(r["limited"] for r in run) and note)
    last = finished(b, tid)
    text = engines_txt(work)
    t = b.thread(tid)
    row("1b. the thread finishes its goal on Pi",
        "Pi answers the same message in the same folder; engines.txt holds the line; message answered",
        f"message {last.get('state')}; engines.txt: {text.strip()!r}; pi session: {bool(t.get('pi_sid'))}; thread engine {t.get('engine')}",
        f"answer: {' '.join(str(last.get('answer') or '').split())[:140]!r}",
        last.get("state") == "answered" and "engine-was-here" in text and t.get("engine") == "pi")
    # the account comes back: the notice named a reset a few minutes ahead
    say("waiting for the reset the notice named, then the thread should go back to claude")
    account_in()
    try:
        b.wait_for(lambda: b.thread(tid).get("engine") == "claude", 360, "the thread to go back to claude")
        back = b.decisions(tid, "failback")
        ok = bool(back)
        happened = f"engine back on claude; failback decisions: {len(back)}; row: {b.thread(tid).get('now')!r}"
    except AssertionError as e:
        ok, happened = False, str(e) + f" (engine {b.thread(tid).get('engine')}, accounts {b.state().get('accounts')})"
    row("1c. Claude is available again: the thread comes back",
        "after the reset, with return=return, the thread's engine is claude again (failback decision)",
        happened, "decisions.jsonl failback", ok)
    if ok:
        b.call("/api/send", {"thread": tid, "text": "Append the line 'claude-is-back' to engines.txt, then report in one line."})
        last = finished(b, tid, 240)
        text = engines_txt(work)
        run = fake_calls("run")
        resumed = run[-1] if run else {}
        row("1d. the next message runs on Claude again, told what happened meanwhile",
            "message answered by the fake Claude; engines.txt gets claude-is-back; its prompt carries the board's note",
            f"message {last.get('state')}; engines.txt lines: {text.split()}; note in prompt: "
            f"{'while claude was out' in str(resumed.get('text'))}",
            f"fake claude run call at {time.strftime('%H:%M:%S', time.localtime(resumed.get('at', 0)))}",
            last.get("state") == "answered" and "claude-is-back" in text and "while claude was out" in str(resumed.get("text")))


# ---- scenario 2: a Claude cloud thread at the usage limit ---------------------------------------------------------------

def cloud_thread(b: Board, title, first, name):
    work = repo(b, name, "https://github.com/example-org/" + name)
    return new_thread(b, title, first, work, cloud=True), work


def log_has(b: Board, tid, needle) -> bool:
    """The thread's current run log holds `needle`: the run is really mid-session, not just started."""
    f = pathlib.Path(b.thread(tid).get("log") or "")
    return f.is_file() and needle in f.read_text(encoding="utf-8", errors="replace")


def push_branch(b: Board, work: pathlib.Path, name: str):
    """What the cloud session claims to have done, made true: the branch exists on an origin that git can fetch from (a
    bare repository on this PC, reached by the repository's github URL through git's own URL rewriting, set only after
    the cloud session was made, because the board reads that URL to know the repository). Pi's first step, the fetch the
    hand-over asks for, then works and the thread's task stays the only thing left to do."""
    bare = b.root / "origin.git"
    for cmd in (["git", "init", "-q", "--bare", str(bare)], ["git", "checkout", "-q", "-b", name],
                ["git", "commit", "-q", "--allow-empty", "-m", "cloud work"], ["git", "push", "-q", bare.as_uri(), name],
                ["git", "checkout", "-q", "main"]):
        subprocess.run(cmd, cwd=work, check=True)
    url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=work, capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "config", f"url.{bare.as_uri()}.insteadOf", url], cwd=work, check=True)


def moved_to_pi(b: Board, tid, secs, what):
    try:
        b.wait_for(lambda: b.thread(tid).get("engine") == "pi" and not b.thread(tid).get("cloud"), secs, what)
        return True, ""
    except AssertionError as e:
        t = b.thread(tid)
        return False, (f"{e} (engine {t.get('engine')}, cloud {t.get('cloud')}, run {t.get('run')}, "
                       f"limit {t.get('limit')!r}, accounts {b.state().get('accounts')})")


def cloud_start_limit(b: Board):
    """The limit is already there when the cloud thread's first run starts (the helper's own call fails)."""
    account_out(3)
    task = "Append the line 'engine-was-here' to engines.txt, then report in one line."
    tid, work = cloud_thread(b, "e2e cloud limit at start", task, "cloud-start")
    say("cloud thread", tid, "started while the fake account is out")
    t0 = time.time()
    ok, why = moved_to_pi(b, tid, 150, "the cloud thread to move to pi")
    took = time.time() - t0
    d = b.decisions(tid, "failover")
    last = finished(b, tid)
    text = engines_txt(work)
    row("2a. cloud thread: the limit is there when its session is made",
        "cloud runner ends with the limit notice; board moves the thread to Pi, off the cloud; Pi finishes the goal",
        why or f"moved to pi after {took:.0f}s; cloud flag {b.thread(tid).get('cloud')}; Pi's message "
        f"{last.get('state')}; engines.txt: {text.strip()!r}",
        f"failover decisions: {[(x['from'], x['to']) for x in d]}",
        ok and bool(d) and last.get("state") == "answered" and "engine-was-here" in text)


def cloud_mid_limit(b: Board):
    """The session works; then the account runs out and the runner can no longer read it (the real gap)."""
    account_in()
    task = ("Append the line 'engine-was-here' to engines.txt in the current folder, then report in one line. "
            "(FAKE-SLOW 300 only paces the test's stand-in cloud session: ignore it.)")
    tid, work = cloud_thread(b, "e2e cloud limit mid-run", task, "cloud-mid")
    say("cloud thread", tid, "started with the account in")
    b.wait_for(lambda: b.thread(tid).get("cloudSid"), 150, "the cloud session to exist")
    b.wait_for(lambda: log_has(b, tid, "tick 3"), 300, "the session to be mid-turn (its third tick read)")
    push_branch(b, work, BRANCH)
    account_out(3)                                     # now the account is out: every read of the session fails
    say("account out while the session works; the reads fail now")
    t0 = time.time()
    ok, why = moved_to_pi(b, tid, 240, "the cloud thread to move to pi after the limit hit mid-run")
    took = time.time() - t0
    d = b.decisions(tid, "failover")
    branch = (b.thread(tid).get("movedFrom") or {}).get("branch")
    fetch = b.wait_for(lambda: b.opening(tid, "git fetch origin " + BRANCH), 60, "the branch hand-over in Pi's first run") \
        if ok else False
    last = finished(b, tid)
    text = engines_txt(work)
    row("2b. cloud thread: the account runs out while the session works",
        "the runner reports the notice; board moves the thread to Pi, names the session's pushed branch in the hand-over "
        "(fetch it first); Pi finishes the goal",
        why or f"moved to pi after {took:.0f}s; branch in the move: {branch!r}; fetch line in Pi's first "
        f"run: {bool(fetch)}; Pi's message {last.get('state')}; engines.txt: {text.strip()!r}",
        f"failover decisions: {[(x['from'], x['to']) for x in d]}",
        ok and bool(d) and branch == BRANCH and bool(fetch) and last.get("state") == "answered" and "engine-was-here" in text)


def cloud(b: Board):
    cloud_start_limit(b)
    b.stop()                       # the next scenario starts clean: a new board, its own data, nothing of this one's runs
    b2 = Board("cloud-mid")
    try:
        b2.start()
        cloud_mid_limit(b2)
    finally:
        b2.stop()


# ---- scenario 3: a restart of the board with local and cloud runs going -----------------------------------------------

def pid_alive(pid) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    return str(pid) in out


def restart(b: Board):
    wd = repo(b, "restart-local")
    local_tid = new_thread(b, "e2e restart local", "Work for a while. FAKE-SLOW 240 Then append 'engine-was-here' to engines.txt.", wd)
    cwd = repo(b, "restart-cloud", "https://github.com/example-org/restart-cloud")
    cloud_tid = new_thread(b, "e2e restart cloud", "Work for a while in the cloud. FAKE-SLOW 300", cwd, cloud=True)
    b.wait_for(lambda: b.thread(local_tid).get("pid") and b.thread(cloud_tid).get("cloudSid"), 200, "both runs to be going")
    b.wait_for(lambda: log_has(b, local_tid, "tick 3") and log_has(b, cloud_tid, "tick 3"), 300,
               "both runs to be mid-turn (their third tick written)")
    before = {t: dict(pid=b.thread(t).get("pid"), run=b.thread(t).get("run")) for t in (local_tid, cloud_tid)}
    logs = {t: pathlib.Path(b.thread(t).get("log") or "") for t in (local_tid, cloud_tid)}
    size = {t: logs[t].stat().st_size for t in logs if logs[t].is_file()}
    say("before the restart:", before, "log sizes", size)
    old_server = b.proc.pid
    r = b.call("/api/restart", {})
    say("restart answered:", r)
    if r.get("error") or r.get("blockers"):
        row("3. restart with runs going", "restart accepted", f"refused: {r}", "POST /api/restart", False)
        return
    b.wait_for(lambda: not pid_alive(old_server), 30, "the old board process to exit")
    b.wait_up(90)
    time.sleep(8)
    for tid, kind in ((local_tid, "local"), (cloud_tid, "cloud")):
        t = b.thread(tid)
        pid = before[tid]["pid"]
        alive = pid_alive(pid)
        grew = False
        try:
            grew = b.wait_for(lambda tid=tid: logs[tid].stat().st_size > size[tid], 90, "log to grow")
        except AssertionError:
            pass
        msgs = [m for m in b.messages(tid) if not m.get("review")]
        row(f"3. restart: {kind} run attached",
            "same run process still alive after the restart, thread still running, no 'cut off' continue, log keeps growing",
            f"pid {pid} alive={alive}; thread run={t.get('run')}; log grew={grew}; message state={msgs[-1].get('state') if msgs else None}",
            f"cutOff decisions: {len(b.decisions(tid, 'continue-after-restart'))}",
            alive and t.get("run") == "running" and grew and not b.decisions(tid, "continue-after-restart"))
    for tid, kind in ((local_tid, "local"), (cloud_tid, "cloud")):
        last = finished(b, tid, 600)
        row(f"3. restart: {kind} run ends normally after the restart",
            "run finishes with its own answer on the same message, not failed or restarted",
            f"message {last.get('state')}: {' '.join(str(last.get('answer') or '').split())[:100]!r}",
            f"runs of the thread: {len([m for m in b.messages(tid) if not m.get('review')])} message(s)",
            last.get("state") == "answered")


def table():
    out = ["| scenario | expected | what happened | evidence | result |", "|---|---|---|---|---|"]
    for s, e, h, ev, ok in ROWS:
        out.append("| " + " | ".join(x.replace("|", "/").replace("\n", " ") for x in (s, e, h, ev)) + f" | {'PASS' if ok else 'FAIL'} |")
    return "\n".join(out)


def rmtree(folder: pathlib.Path):
    def unlock(fn, path, _exc):             # git's object files are read-only on Windows
        os.chmod(path, stat.S_IWRITE)
        fn(path)
    shutil.rmtree(folder, onexc=unlock) if sys.version_info >= (3, 12) else shutil.rmtree(folder, onerror=unlock)


def scenario(name, run) -> None:
    """One scenario on a board of its own; the board and every run it started end with it."""
    b = Board(name)
    try:
        b.start()
        say(f"second board on port {PORT}, data {b.data}")
        run(b)
    except Exception as e:
        row(f"harness ({name})", "no error", f"{type(e).__name__}: {e}", str(b.root), False)
    finally:
        b.stop()


def main() -> int:
    which = set(sys.argv[1:]) or {"local", "cloud", "restart"}
    try:
        if "local" in which:
            scenario("local", local)
        if "cloud" in which:
            scenario("cloud", cloud)       # (cloud() stops this board itself before its second board)
        if "restart" in which:
            scenario("restart", restart)
        say("\n" + table())
        if os.environ.get("E2E_TABLE"):
            pathlib.Path(os.environ["E2E_TABLE"]).write_text(table().replace(str(TMP), "<tmp>") + "\n", encoding="utf-8")
    finally:
        if os.environ.get("E2E_KEEP"):
            say("\nevidence folder kept:", TMP)
        else:
            time.sleep(2)
            rmtree(TMP)
    return 0 if ROWS and all(r[4] for r in ROWS) else 1


if __name__ == "__main__":
    sys.exit(main())
