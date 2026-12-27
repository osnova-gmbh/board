"""Pool cycling's cloud hand-over, live: a real board (server.py on its own port and data folder), a Claude cloud
thread whose session is the stand-in Claude (tests/fixtures/continuity/fake_claude.py) doing real git in a clone of a
local bare origin, and a stand-in Codex cloud client.

1. The board creates the cloud thread and runs its first turn on Claude (a real session id, a branch pushed to origin).
2. With the board stopped, its store gets usage readings (Claude at 78 %: kept for supervision by a 70 % reserve; Codex
   Red at 97 %, resetting in about a minute) and one queued message of the board's own. Restarted, the board parks the
   thread: every build provider is spent.
3. Codex resets. The wake asks the Claude session for its hand-over push turn; the session commits the hand-over but
   does not push it. The thread must stay on its session, its parked message queued, with no second push turn.
4. The commit is pushed to origin. The thread must move once to Codex, and its parked message must run there once,
   with the checked commit in its hand-over note.

Every git remote is local; GitHub, the gh CLI and any outside HTTPS are blocked for the scratch board.
Run:  python -I tests/pool_handover_live.py      (Linux or macOS; about 8 minutes; E2E_KEEP=1 keeps the temp folder)
Prints each check with its evidence; exit code 1 when a check failed.
"""
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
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
CHECKS: list[tuple[str, bool, str]] = []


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
if "--help" in args:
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
        self.proc = subprocess.Popen([sys.executable, "-I", str(HERE / "server.py")], cwd=str(HERE), env=ENV,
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


def orch_lines():
    st = state()
    box = st.get("orchEvents") or {}
    return [str(e.get("line") or "") for k in ("pending", "sent") for e in box.get(k) or [] if isinstance(e, dict)]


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


# ---- the trial ---------------------------------------------------------------------------------------------------------

def main(board):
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
    say(f"scratch board on 127.0.0.1:{PORT}, data {DATA}")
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

    t = wait_for(lambda: (lambda x: x if (x.get("parked") or {}).get("on") == "quota-reset" else None)(thread(tid)), 120,
                 "the thread to park on quota-reset")
    _, q = board.api("/api/quota")
    check("restarted board parks the thread while every build provider is spent",
          (t.get("parked") or {}).get("on") == "quota-reset" and decisions(tid, "quota-reset-park"),
          f"parked {t.get('parked', {}).get('on')}, poolExhausted {q.get('poolExhausted')}, parkedWorkCount "
          f"{q.get('parkedWorkCount')}, nextBuildReset {(q.get('nextBuildReset') or {}).get('engine')}, "
          f"supervisor {json.dumps(q.get('supervisor'))[:160]}")

    say("3. waiting for Codex's reset (+90 s margin) and the wake's push turn on the Claude session")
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
    waiting = decisions(tid, "red-handover-waiting")
    check("board recorded that it waits for origin",
          len(waiting) == 1, f"{len(waiting)} red-handover-waiting: {(waiting or [{}])[0].get('reason', '')[:140]}")

    say("   holding for 45 s (about four rounds) with the commit still off origin")
    time.sleep(45)
    st = state()
    t, parked = thread(tid, st), next(m for m in messages(tid, st) if m["id"] == parked_id)
    check("before the push reaches origin the thread stays put",
          t.get("cloudProvider") == "claude" and t.get("cloudSid") == sid and (t.get("parked") or {}).get("on") ==
          "quota-reset" and parked.get("state") == "queued" and not codex_runs()
          and len([m for m in messages(tid, st) if m.get("redHandover")]) == 1
          and not decisions(tid, "red-handover") and not decisions(tid, "red-handover-unverified"),
          f"provider {t.get('cloudProvider')}, session {t.get('cloudSid')}, parked {t.get('parked', {}).get('on')}, "
          f"message {parked.get('state')}, codex runs {len(codex_runs())}, Claude turns "
          f"{len(session_turns(sid)) - turns_before} since the first turn, now: {t.get('now')}")

    git("push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=SESSION_REPO)
    say(f"4. pushed {head[:12]} to origin/{branch}; waiting for the move")
    wait_for(lambda: next((m for m in messages(tid) if m["id"] == parked_id and m.get("state") == "answered"), None),
             240, "the parked message to be answered")
    time.sleep(30)                               # anything that would run twice has its chance
    st = state()
    t = thread(tid, st)
    runs = codex_runs()
    mine = [r for r in runs if "Build the second part." in r["text"]]
    moved = decisions(tid, "red-handover")
    check("thread moved once to Codex with the checked commit",
          t.get("cloudProvider") == "codex" and len(moved) == 1 and moved[0].get("to") == "codex"
          and moved[0].get("wip") == head and (t.get("movedFrom") or {}).get("wip") == head and not t.get("parked")
          and "redHandover" not in t,
          f"provider {t.get('cloudProvider')}, red-handover {[(d.get('to'), str(d.get('wip'))[:12]) for d in moved]}, "
          f"movedFrom {t.get('movedFrom', {}).get('kind')} {str(t.get('movedFrom', {}).get('wip'))[:12]}")
    check("parked message ran exactly once, on Codex, with the hand-over note",
          len(mine) == 1 and head[:12] in mine[0]["text"] and branch in mine[0]["text"],
          f"codex runs {len(runs)}, runs of the parked message {len(mine)}, note names {head[:12]}: "
          f"{bool(mine) and head[:12] in mine[0]['text']}")
    check("Claude session got no turn after the push turn",
          len(session_turns(sid)) - turns_before == 1, f"Claude turns since the first turn: "
          f"{len(session_turns(sid)) - turns_before} (the push turn)")
    woke = [x for x in orch_lines() if "woke" in x]
    wakes = decisions(tid, "quota-reset-wake")
    check("one wake and one reset line for the orchestrator",
          len(wakes) == 1 and len(woke) == 1, f"quota-reset-wake {len(wakes)}; line: {woke}")
    refused = decisions(tid, "queue-start-refused")
    check("queue sweep never tried the held message", not refused, f"{len(refused)} queue-start-refused")
    skipped = [d for d in decisions(tid, "start-skipped") if "already going" in str(d.get("reason"))]
    say("   push turn started", "by the queue sweep after its first start met the parked message's start" if skipped
        else "by the wake directly")
    others = [(m.get("text") or "")[:50] for m in messages(tid, st) if m["id"] not in (parked_id, first["id"])
              and not m.get("redHandover")]
    say("   other messages of the thread (the board's own):", others or "none")


if __name__ == "__main__":
    board = Board()
    failed = None
    try:
        main(board)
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
    say(f"\n{sum(ok for _, ok, _ in CHECKS)}/{len(CHECKS)} checks passed" + (f"; stopped: {failed}" if failed else ""))
    sys.exit(0 if CHECKS and not failed and all(ok for _, ok, _ in CHECKS) else 1)
