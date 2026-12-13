"""A restart on a copy of the data, with live fake runs (docs/plans/restarts-never-hurt.md, part 4).

What happens, all on a throwaway board (its own data folder and port, BOARD_SELF_UPDATE=0, BOARD_NO_BROWSER=1):
  1. the data folder is a copy of a state (tests/fixtures/restart/state.json, or a state.json named on the command
     line), with K threads added whose agent runs are going: each is a separate process (tests/fixtures/restart/
     fake_agent.py) that writes Claude Code's stream-json lines into its log and asks its steps through the real
     permission bridge (perm_mcp.py) after the real command hook (policy_hook.py). They carry what the board gives
     its runs: BOARD_THREAD, BOARD_RUN, BOARD_PORT, BOARD_DIR and this board's mark (peers.mark_env), and they are
     in the state as the board leaves a run it started: run "running", pid, pidStarted, runId, log, and the thread's
     message "running". (Started by this check, not by the board: so nothing but the fakes runs, and the board's
     only part is to follow them, which is what a restart must not break.)
  2. the board starts and follows them; their first questions are answered on the page route (/api/permission)
  3. a snapshot of the state before: each thread's run, status, pid; messages; permission cards
  4. the restart, the page's own (POST /api/restart with the page's cookie), while every run's second question waits
     for its card; each run asks a third one in the restart window, a fourth after it
  5. startup measured: from the old process's exit to the new board answering GET /api/update
  6. after: the cards answered on the page, the runs finish, the board records their results
The board's own engine calls (summaries, the decider, anything the orchestrator would run) go to the stand-in Claude
of tests/fixtures/continuity/fake_claude.py, and `gh` is a stub that fails: nothing reaches an account or GitHub.

Checks (each a row: name / PASS or FAIL / evidence):
  harness           the check itself worked: the board started, the fakes ran, the restart happened, questions
                    were asked in the restart window
  startup < 10 s    old process gone -> new board answers
  runs kept         every run still going is the thread's run after the restart: same pid, same runId, "running"
  one run           no second run of a thread: no run started by the board for it, never two "running" messages,
                    no "continue" message, no start-skipped
  no refusals       every bridge answer is the page's allow: no refusal, no "no answer", no "ask again", no restart
                    text; no card expired or unanswered; no "agent-refused" in the decision log; no hook failed
  go-ahead kept     the command hook's peek lets a step with its go-ahead through, also in the restart window (the
                    hook waits for the board instead of saying "ask")
  all answered      no question went unanswered (hung)
  no re-read        the log is followed from where the old board stopped: each board.call mark in usage.jsonl once,
                    t["logOffset"] saved (> 0) when the new board starts
  live text         the running message's live text has each of its lines once
  results once      every run's result is recorded once, as the answer of its own message
Linux only (peers' marks and pidStarted come from /proc). About 10 s (K = 8 by default).
Run:  python -I tests/restart_e2e.py [K] [path to a state.json to copy]      (E2E_KEEP=1 keeps the folder)
Exit code 1 when a row failed.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent.parent
FIX = HERE / "tests" / "fixtures" / "restart"
FAKE_AGENT = FIX / "fake_agent.py"
FAKE_CLAUDE = HERE / "tests" / "fixtures" / "continuity" / "fake_claude.py"
MARK = "BOARD_AGENT_RUN"                 # board/peers.py
STARTUP_LIMIT = 10.0                     # seconds, the plan's


def window_delay(i: int, k: int) -> float:
    """When run i of k asks its third question, in seconds after the restart's POST. The old board goes 0.5 s after
    the POST (runs.restart_board's timer) and the new one answers well under a second later. Half the runs ask close
    to the old board's end (their hook first takes about 0.2 s): a question the old board takes as it goes, whose
    answer never reaches the bridge, is the case that hurt on 13 Dec. The others spread over no board and the new one."""
    half = k // 2
    return round(0.1 + 0.05 * i, 2) if i < half else round(0.5 + 0.8 * (i - half) / max(1, k - half - 1), 2)
BAD_WORDS = re.compile(r"(?i)restart|ask again|nobody answered|no answer|did not take|not from|refus|failed|bridge")


def say(*a):
    print(*a, flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port != 7820, "never the live board's port"
    return port


def started(pid: int) -> int | None:
    """When pid started, in clock ticks since boot: what peers.started says on Linux (pidStarted in the state)."""
    try:
        raw = pathlib.Path(f"/proc/{pid}/stat").read_text()
        return int(raw[raw.rfind(")") + 2:].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def read_json(path: pathlib.Path, default):
    for _ in range(10):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except (OSError, ValueError):
            time.sleep(0.1)
    return default


def read_lines(path: pathlib.Path) -> list[dict]:
    rows = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return rows
    for ln in text.splitlines():
        try:
            rows.append(json.loads(ln))
        except ValueError:
            pass
    return rows


class Check:
    """One restart on a copy of the data. run() does it all; .rows holds the checks, .facts what was measured."""

    def __init__(self, k: int = 8, state: pathlib.Path | None = None):
        self.k = k
        self.src = state or FIX / "state.json"
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="board-restart-e2e-"))
        self.data = self.root / "data"
        self.work = self.root / "work"
        self.port = free_port()
        self.cookie = ""
        self.board: subprocess.Popen | None = None
        self.agents: dict[str, subprocess.Popen] = {}
        self.runs: dict[str, dict] = {}          # thread -> its run (id, pid, log, record, cwd)
        self.unknown = f"T{950 + k - 1}"         # the run the state doesn't know (T461): adopted, not refused
        self.control = self.root / "control.json"
        self.rows: list[tuple[str, bool, str]] = []
        self.facts: dict = {}
        self.max_running: dict[str, int] = {}    # the most "running" messages a thread had at one look
        self._stop = threading.Event()

    # ---- setting up ------------------------------------------------------------------------------------------------

    def set_phase(self, name: str) -> None:
        tmp = self.control.with_suffix(".tmp")
        tmp.write_text(json.dumps({"phase": name}), encoding="utf-8")
        tmp.replace(self.control)
        self.facts.setdefault("phases", {})[name] = time.time()

    def prepare(self) -> None:
        """The data folder (the copied state, this board's mark), the stand-in Claude and gh, the board's env."""
        for d in (self.data / "logs", self.data / "runtime", self.work, self.root / "bin", self.root / "fake"):
            d.mkdir(parents=True, exist_ok=True)
        text = self.src.read_text(encoding="utf-8").replace("{WORK}", str(self.work).replace("\\", "\\\\"))
        self.state0 = json.loads(text)
        self.state0.setdefault("permissions", [])
        self.token = secrets.token_hex(8)
        (self.data / "runtime" / "agent-mark").write_text(self.token, encoding="utf-8")   # peers._token reads it
        claude = self.root / "bin" / "claude"
        claude.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{FAKE_CLAUDE}" "$@"\n', encoding="utf-8")
        gh = self.root / "bin" / "gh"
        gh.write_text("#!/bin/sh\necho 'gh is not reachable from the restart check' >&2\nexit 1\n", encoding="utf-8")
        for f in (claude, gh):
            f.chmod(0o755)
        (self.root / "fake-claude.json").write_text(json.dumps({"dir": str(self.root / "fake")}), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("BOARD_SESSION", MARK) and not k.startswith("CLAUDE")}
        self.env = dict(env, BOARD_PORT=str(self.port), BOARD_DATA=str(self.data), BOARD_NO_BROWSER="1",
                        BOARD_SELF_UPDATE="0", BOARD_POLICY="strict", BOARD_SETTINGS=str(self.root / "board-settings.json"),
                        BOARD_AUTHORITY=str(self.root / "authority.md"), BOARD_CLAUDE=str(claude),
                        FAKE_CLAUDE_CTL=str(self.root / "fake-claude.json"),
                        PATH=str(self.root / "bin") + os.pathsep + os.environ.get("PATH", ""))

    def start_agents(self) -> None:
        """K fake runs, each with the env and mark a board run gets, then written into the state as the board's runs."""
        self.set_phase("wait")                            # "start" once the first board is up and reads their logs
        for i in range(self.k):
            tid = f"T{950 + i}"
            run_id = secrets.token_hex(4)
            cwd = self.work / tid
            cwd.mkdir()
            log = self.data / "logs" / f"{tid}-{run_id}.jsonl"
            log.write_text("", encoding="utf-8")
            cfg = {"thread": tid, "run": run_id, "log": str(log), "record": str(self.root / f"{tid}.record.jsonl"),
                   "control": str(self.control), "data": str(self.data), "home": str(HERE),
                   "bridge_err": str(self.root / f"{tid}.bridge.err"), "history": 40,
                   "window_delay": window_delay(i, self.k), "deadline_s": 75}
            (self.root / f"{tid}.run.json").write_text(json.dumps(cfg), encoding="utf-8")
            env = dict(self.env, BOARD_THREAD=tid, BOARD_RUN=run_id, BOARD_DIR=str(self.data),
                       **{MARK: f"{self.token}:{tid}"})               # agents.mcp_config and peers.mark_env
            env.pop("FAKE_CLAUDE_CTL", None)
            p = subprocess.Popen([sys.executable, "-I", str(FAKE_AGENT), str(self.root / f"{tid}.run.json")],
                                 cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                                 stdout=open(log, "ab"), stderr=open(self.root / f"{tid}.out", "w"),
                                 start_new_session=True)
            self.agents[tid] = p
            self.runs[tid] = {"id": run_id, "pid": p.pid, "log": log, "record": pathlib.Path(cfg["record"]), "cwd": cwd,
                              "delay": cfg["window_delay"]}
        threading.Thread(target=self._reap, daemon=True).start()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for tid, r in self.runs.items():
            self.state0["threads"][tid] = {
                "id": tid, "title": f"fake run {tid}", "goal": "go on through a restart", "cwd": str(r["cwd"]),
                "driver": "board", "status": "working", "engine": "claude", "run": "running", "runId": r["id"],
                "pid": r["pid"], "pidStarted": started(r["pid"]), "log": str(r["log"]), "bridge": "http",
                "runner": False, "options": []}
            if tid == self.unknown:
                # T461: the state doesn't know this run (its start was being saved when the board went down: no
                # process id, an older run's id). It must be found by its mark and kept, never refused or run twice
                t = self.state0["threads"][tid]
                t["runId"] = "0bad" + r["id"][4:]
                for k in ("pid", "pidStarted", "log"):
                    t.pop(k)
            self.state0["messages"].append({"id": f"m{tid}", "thread": tid, "text": "go on through the restart",
                                            "at": now, "state": "running", "startedAt": now, "live": ""})
        (self.data / "state.json").write_text(json.dumps(self.state0, indent=1), encoding="utf-8")

    def _reap(self) -> None:
        """Reap the fakes as they end: a run that ended must not stay a zombie, which a kill(pid, 0) takes for alive
        (a real run's parent, the board that started it, is gone after a restart; init reaps it)."""
        while not self._stop.is_set():
            for p in list(self.agents.values()):
                p.poll()
            time.sleep(0.1)

    # ---- the board -------------------------------------------------------------------------------------------------

    def start_board(self) -> None:
        self.server_log = open(self.root / "server.log", "a", encoding="utf-8")
        self.board = subprocess.Popen([sys.executable, "-I", str(HERE / "server.py")], cwd=str(HERE), env=self.env,
                                      stdout=self.server_log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                      start_new_session=True)
        self.facts["board_pgid"] = self.board.pid
        if not self.wait_up(60):
            raise RuntimeError("the board did not come up; see " + str(self.root / "server.log"))

    def request(self, method: str, path: str, body=None, timeout: float = 10):
        """(status, headers, parsed body) or (None, {}, error) while nothing answers."""
        try:
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
            headers = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"}
            if self.cookie:
                headers["Cookie"] = self.cookie
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            c.request(method, path, body=data, headers=headers)
            r = c.getresponse()
            raw = r.read()
            hdrs = dict(r.getheaders())
            c.close()
        except OSError as e:
            return None, {}, str(e)
        try:
            out = json.loads(raw) if raw else {}
        except ValueError:
            out = raw[:300].decode(errors="replace")
        return r.status, hdrs, out

    def wait_up(self, secs: float) -> bool:
        """The page's cookie (opening the page hands it over in a 303), then GET /api/update answering 200."""
        end = time.time() + secs
        while time.time() < end:
            if not self.cookie:
                code, hdrs, _ = self.request("GET", "/", timeout=3)
                m = re.search(r"(board_session_\d+=[^;]+)", hdrs.get("Set-Cookie") or "")
                if m:
                    self.cookie = m.group(1)
            if self.cookie:
                code, _, _ = self.request("GET", "/api/update", timeout=3)
                if code == 200:
                    return True
            time.sleep(0.05)
        return False

    def state(self) -> dict:
        st = read_json(self.data / "state.json", {})
        for tid in self.runs:
            n = sum(1 for m in st.get("messages") or [] if m.get("thread") == tid and m.get("state") == "running")
            self.max_running[tid] = max(self.max_running.get(tid, 0), n)
        return st

    def cards(self, st: dict, states=("waiting",)) -> list[dict]:
        return [p for p in st.get("permissions") or [] if p.get("thread") in self.runs and p.get("state") in states]

    def answer_cards(self, only_q: set[int] | None = None) -> int:
        """Allow the waiting cards of the fake runs on the page route (only those of the questions named)."""
        n = 0
        for p in self.cards(self.state()):
            q = re.search(r"q(\d+)$", str((p.get("input") or {}).get("description") or ""))
            if only_q is not None and (not q or int(q.group(1)) not in only_q):
                continue
            code, _, out = self.request("POST", "/api/permission", {"id": p["id"], "allow": True})
            self.facts.setdefault("page_answers", []).append({"id": p["id"], "thread": p["thread"], "code": code,
                                                              "out": out, "at": time.time()})
            n += code == 200
        return n

    def records(self, tid: str) -> list[dict]:
        return read_lines(self.runs[tid]["record"])

    def all_have(self, kind: str, q: int | None = None) -> bool:
        return all(any(r["kind"] == kind and (q is None or r.get("q") == q) for r in self.records(tid))
                   for tid in self.runs)

    def until(self, what, secs: float, pump=None) -> bool:
        end = time.time() + secs
        while time.time() < end:
            if pump:
                pump()
            if what():
                return True
            time.sleep(0.2)
        return what()

    # ---- the check -------------------------------------------------------------------------------------------------

    def run(self) -> bool:
        try:
            self.prepare()
            self.start_agents()
            self.start_board()
            self.facts["board_up"] = True
            self.set_phase("start")
            # every run's first question is answered on the page; its second one then waits for its card
            ok1 = self.until(lambda: self.all_have("answer", 1), 30, pump=lambda: self.answer_cards({1}))
            ok2 = self.until(lambda: len({p["thread"] for p in self.cards(self.state())
                                          if str((p.get("input") or {}).get("description", "")).endswith("q2")}) == self.k,
                             20, pump=lambda: None)
            self.facts["q1_answered_before"], self.facts["q2_waiting_before"] = ok1, ok2
            self.before = self.snapshot()
            self.restart()
            self.after_up = self.snapshot()
            # the cards of questions 2 and 3, on the new board
            self.until(lambda: all(any(r["kind"] in ("answer", "hung") and r.get("q") == q for r in self.records(tid))
                                   for tid in self.runs for q in (2, 3)), 35, pump=self.answer_cards)
            self.set_phase("after")
            self.until(lambda: self.all_have("post"), 30, pump=self.answer_cards)
            time.sleep(1.5)                                   # the board reads the lines after the restart
            self.before_finish = self.snapshot()
            self.set_phase("finish")
            self.until(lambda: all(p.poll() is not None for p in self.agents.values()), 30, pump=self.answer_cards)
            self.until(self._results_in, 20)
            self.end = self.snapshot()
            self.facts["finish_at"] = self.facts["phases"]["finish"]
        except Exception as e:
            self.rows.append(("harness", False, f"{type(e).__name__}: {e}"))
        finally:
            self._stop.set()
            self.stop_all()
        if not any(r[0] == "harness" for r in self.rows):
            try:
                self.judge()
            except Exception as e:
                self.rows.append(("harness", False, f"judging failed: {type(e).__name__}: {e}"))
        ok = all(ok for _, ok, _ in self.rows)
        if ok and os.environ.get("E2E_KEEP") != "1":
            shutil.rmtree(self.root, ignore_errors=True)
        return ok

    def _results_in(self) -> bool:
        st = self.state()
        return all(any(m.get("thread") == tid and m.get("state") in ("answered", "failed", "stopped")
                       for m in st.get("messages") or []) for tid in self.runs)

    def restart(self) -> None:
        """The page's restart, while every second question waits; the third ones go out in the window."""
        old = self.board
        assert old is not None
        self.set_phase("restart")
        t_post = time.time()
        code, _, out = self.request("POST", "/api/restart", {})
        self.facts["restart_reply"] = (code, out)
        if code != 200:
            raise RuntimeError(f"POST /api/restart answered {code}: {out}")
        try:
            old.wait(40)
        except subprocess.TimeoutExpired:
            raise RuntimeError("the old board process did not exit within 40 s of POST /api/restart") from None
        t_exit = time.time()
        up = self.wait_up(60)
        t_up = time.time()
        self.facts.update(t_post=t_post, t_exit=t_exit, t_up=t_up, new_up=up, startup=t_up - t_exit)
        if not up:
            raise RuntimeError("the new board did not answer GET /api/update within 60 s of the old one's exit")

    def snapshot(self) -> dict:
        st = self.state()
        th = {tid: {k: (st.get("threads") or {}).get(tid, {}).get(k)
                    for k in ("run", "status", "pid", "runId", "logOffset")} for tid in self.runs}
        msgs = {tid: [(m.get("id"), m.get("state")) for m in st.get("messages") or [] if m.get("thread") == tid]
                for tid in self.runs}
        perms = {tid: [(p.get("id"), p.get("state")) for p in st.get("permissions") or [] if p.get("thread") == tid]
                 for tid in self.runs}
        live = {tid: next((m.get("live") or "" for m in st.get("messages") or []
                           if m.get("thread") == tid and m.get("id") == f"m{tid}"), "") for tid in self.runs}
        return {"at": time.time(), "threads": th, "messages": msgs, "permissions": perms, "live": live, "raw": st}

    # ---- judging ---------------------------------------------------------------------------------------------------

    def row(self, name: str, ok: bool, evidence: str) -> None:
        self.rows.append((name, bool(ok), evidence))

    def judge(self) -> None:
        f, recs = self.facts, {tid: self.records(tid) for tid in self.runs}
        # harness: the scenario happened as designed
        window = []
        for rs in recs.values():
            for r in rs:
                if r["kind"] == "asked" and r.get("q") == 3:
                    at = r["at"]
                    window.append(self.when(at))
        harness_ok = f.get("q1_answered_before") and f.get("q2_waiting_before") and f.get("new_up") and len(window) == self.k
        self.row("harness", harness_ok,
                 f"board up; {self.k} fake runs; q1 answered before the restart: {f.get('q1_answered_before')}; "
                 f"q2 waiting at the restart: {f.get('q2_waiting_before')}; restart reply {f.get('restart_reply')}; "
                 f"q3 asked to: " + ", ".join(f"{w} x{window.count(w)}" for w in ("before the restart", "old board", "no board", "new board")))
        self.row(f"startup < {STARTUP_LIMIT:.0f} s", f["startup"] < STARTUP_LIMIT,
                 f"old process exit -> GET /api/update 200: {f['startup']:.2f} s "
                 f"(POST -> exit {f['t_exit'] - f['t_post']:.2f} s)")
        # runs kept
        bad = []
        for tid in self.runs:
            b, a = self.before["threads"][tid], self.after_up["threads"][tid]
            if a["run"] != "running" or a["pid"] != b["pid"] or a["runId"] != b["runId"]:
                bad.append(f"{tid}: before {b['run']}/{b['pid']}/{b['runId']} after {a['run']}/{a['pid']}/{a['runId']}")
        self.row("runs kept", not bad, "; ".join(bad) or f"all {self.k}: same pid and runId, run 'running' after the restart")
        # one run per thread
        calls = [c for c in read_lines(self.root / "fake" / "calls.jsonl")
                 if c.get("kind") == "run" and c.get("at", 0) < f["finish_at"]
                 and any(str(r["cwd"]) == c.get("cwd") for r in self.runs.values())]
        dup = {tid: n for tid, n in self.max_running.items() if n > 1}
        extra = {tid: [m for m in ms if m[0] != f"m{tid}"] for tid, ms in self.before_finish["messages"].items()}
        extra = {tid: ms for tid, ms in extra.items() if ms}
        decs = self.decisions()
        skipped = [d for d in decs if d.get("thread") in self.runs and d.get("decision") == "start-skipped"]
        self.row("one run per thread", not (calls or dup or extra or skipped),
                 f"runs the board started for these threads: {len(calls)}; threads with two 'running' messages: {dup or 'none'}; "
                 f"new messages before the finish: {extra or 'none'}; start-skipped: {len(skipped)}")
        # no refusals
        answers = [(tid, r) for tid, rs in recs.items() for r in rs if r["kind"] == "answer"]
        not_allow = [f"{tid} q{r['q']}: {r['result'].get('behavior')} '{str(r['result'].get('message') or '')[:120]}'"
                     for tid, r in answers if r["result"].get("behavior") != "allow"]
        wording = [f"{tid} q{r['q']}: {r['result']}" for tid, r in answers
                   if r["result"].get("behavior") == "allow" and BAD_WORDS.search(json.dumps(r["result"]))]
        gone_cards = [(p.get("thread"), p.get("id"), p.get("state")) for p in self.cards(self.end["raw"],
                      ("expired", "unanswered", "denied"))]
        refused = [d for d in decs if d.get("decision") == "agent-refused" and d.get("thread") in self.runs]
        hooks = [(tid, r) for tid, rs in recs.items() for r in rs if r["kind"] == "hook"]
        bad_hooks = [f"{tid} q{r['q']}: rc={r['rc']} {r['out'][:160]} {r['err'][-160:]}" for tid, r in hooks
                     if r["rc"] != 0 or "failed" in r["out"] or r["err"] == "timeout"]
        self.row("no refusals", not (not_allow or wording or gone_cards or refused or bad_hooks),
                 f"{len(answers)} bridge answers, not allow: {not_allow or 'none'}; odd words: {wording or 'none'}; "
                 f"cards expired/unanswered/denied: {gone_cards or 'none'}; agent-refused in the log: "
                 f"{[d.get('thread') + ' ' + str(d.get('message'))[:100] for d in refused] or 'none'}; "
                 f"{len(hooks)} hook runs, failed: {bad_hooks or 'none'}")
        # the hook's peek at the board: a step with its go-ahead is let through, also across the restart
        granted = [(tid, r) for tid, r in hooks if r.get("granted")]
        not_let = [f"{tid} q{r['q']} at {self.when(r['asked'])}: {self.decision(r['out'])}" for tid, r in granted
                   if self.decision(r["out"]) != "allow"]
        where = [self.when(r["asked"]) for _, r in granted]
        self.row("go-ahead kept", granted and not not_let,
                 f"{len(granted)} hook looks at a step with its go-ahead ("
                 + ", ".join(f"{w} x{where.count(w)}" for w in ("before the restart", "old board", "no board", "new board"))
                 + f"), not allowed: {not_let or 'none'}")
        hung = [f"{tid} q{r['q']}" for tid, rs in recs.items() for r in rs if r["kind"] == "hung"]
        errors = [f"{tid}: {r.get('error')}" for tid, rs in recs.items() for r in rs if r["kind"] == "error"]
        asked = sum(1 for rs in recs.values() for r in rs if r["kind"] == "asked")
        self.row("all answered", not hung and not errors and len(answers) == 4 * self.k,
                 f"{asked} asked, {len(answers)} answered of {4 * self.k}; hung: {hung or 'none'}; fake run errors: {errors or 'none'}")
        # no re-read from byte 0
        marks: dict[str, int] = {}
        for row in read_lines(self.data / "usage.jsonl"):
            if row.get("ev") == "call" and str(row.get("kind", "")).startswith("rnh-"):
                marks[row["kind"]] = marks.get(row["kind"], 0) + 1
        want = [f"rnh-{tid}-{n}" for tid in self.runs for n in ("before0", "before1", "before2", "after")]
        twice = {k: n for k, n in marks.items() if n != 1}
        missing = [k for k in want if k not in marks]
        offsets = {tid: self.after_up["threads"][tid]["logOffset"] for tid in self.runs}
        no_offset = {tid: o for tid, o in offsets.items() if not (isinstance(o, int) and o > 0)}
        self.row("no re-read from byte 0", not (twice or missing or no_offset),
                 f"board.call marks booked other than once: {twice or 'none'}; never booked: {missing or 'none'}; "
                 f"logOffset when the new board started: {offsets}")
        dups = {}
        for tid, live in self.before_finish["live"].items():
            lines = [ln for ln in live.splitlines() if ln.startswith("rnh ")]
            d = sorted({ln for ln in lines if lines.count(ln) > 1})
            if d:
                dups[tid] = d[:3]
        self.row("live text once", not dups, f"lines twice in the live text: {dups or 'none'}")
        # results recorded once
        res = {}
        for tid in self.runs:
            ms = [m for m in self.end["raw"].get("messages") or [] if m.get("thread") == tid
                  and f"rnh-final-{tid}" in str(m.get("answer") or "")]
            res[tid] = [(m.get("id"), m.get("state")) for m in ms]
        bad_res = {tid: r for tid, r in res.items() if r != [(f"m{tid}", "answered")]}
        self.row("results once", not bad_res,
                 f"not answered once on its own message: {bad_res or 'none'}")

    def when(self, at: float) -> str:
        f = self.facts
        return ("before the restart" if at < f["t_post"] else "old board" if at < f["t_exit"]
                else "no board" if at < f["t_up"] else "new board")

    @staticmethod
    def decision(out: str) -> str:
        try:
            return json.loads(out)["hookSpecificOutput"]["permissionDecision"]
        except (ValueError, KeyError, TypeError):
            return "nothing" if not out else "?"

    def decisions(self) -> list[dict]:
        rows: list[dict] = []
        for p in sorted(self.data.glob("decisions*.jsonl")):
            rows += read_lines(p)
        return rows

    # ---- cleaning up -----------------------------------------------------------------------------------------------

    def stop_all(self) -> None:
        """Every process this check started or that a board of this check started: the fakes (their own groups, so
        their bridges too), the board and the board the restart started, found by this check's folder in their env."""
        for p in self.agents.values():
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
        mine = str(self.root).encode()
        for d in pathlib.Path("/proc").iterdir():
            if not d.name.isdigit() or int(d.name) == os.getpid():
                continue
            try:
                if mine in (d / "environ").read_bytes() or mine in (d / "cmdline").read_bytes():
                    os.kill(int(d.name), signal.SIGKILL)
            except OSError:
                pass
        for p in [*self.agents.values(), *([self.board] if self.board else [])]:
            try:
                p.wait(5)
            except (subprocess.TimeoutExpired, OSError):
                pass

    def table(self) -> str:
        out = [f"restart check on {self.src} with {self.k} fake runs (folder {self.root})"]
        for name, ok, ev in self.rows:
            out.append(f"{'PASS' if ok else 'FAIL'}  {name:<24} {ev}")
        return "\n".join(out)


def main(argv: list[str]) -> int:
    if not sys.platform.startswith("linux"):
        say("Linux only: the runs' marks and start times are read from /proc")
        return 0
    k = int(argv[0]) if argv and argv[0].isdigit() else 8
    src = next((pathlib.Path(a) for a in argv if not a.isdigit()), None)
    check = Check(k, src)
    ok = check.run()
    say(check.table())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
