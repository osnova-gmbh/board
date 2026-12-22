"""Red on a cloud thread (board/quota.py, section 7 phase 4: one guarded hand-over push turn). A real cloud runner
(cloud_runner.py, a process) drives the stand-in Claude cloud session (tests/fixtures/continuity/fake_claude.py), whose
turns create a branch, work and push it, and the board reads each run's log as it does a live one.

When a turn ends while the Claude account is Red (97 % of its five-hour window, read from the account's stream), the
same session gets one more turn first in line: one commit with the subject "wip: hand-over to codex" and a hand-over
note as its body, pushed to its branch. The session's work is real git in a clone of a disposable bare remote. When
that turn ends the board fetches the branch from origin in its own clone (the cloud runner reports no exit status, so
the session's word is not proof) and only when the hand-over commit and its note are there does the thread leave the
session for the next provider of the owner's order (Codex cloud). By the time Codex's first run starts, its note names
the verified commit and carries the session's note. A hand-over commit that never reached origin keeps the thread on
its session: nothing is left behind.
Run:  python -I tests/test_quota_cloud_red.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-cloud-red-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
import stand_in

BIN = TMP / "bin"
CODEX_SCRIPT = TMP / "fake_codex.py"
CODEX_SCRIPT.write_text("import sys\nprint('Usage: codex exec [--cloud] [--json]') if '--help' in sys.argv else None\n",
                        encoding="utf-8")
# set in the environment only while a test of this file runs: other files in the same worker read these too
CODEX = stand_in.make_python_cli(BIN, CODEX_SCRIPT, name="codex-exec")
CLAUDE = stand_in.make_claude(BIN)              # the cloud runner gets it in its config, as the board passes it
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import cloud, config, continuity, ownbranches, quota, runs, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

BRANCH = "t1407/cloud-work"
SETTINGS = {"enabled": True, "order": {"work": ["claude", "codex", "pi"]}}


def red_line(util: float = 0.97) -> dict:
    return {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning", "rateLimitType": "five_hour",
                                                             "utilization": util, "resetsAt": int(time.time() + 3 * 3600)}}


def git(*args: str, cwd: pathlib.Path | None = None) -> str:
    return subprocess.run(["git", *config.GIT_SAFE, *(["-C", str(cwd)] if cwd else []), "-c", "user.name=t",
                           "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class CloudRed(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=TMP))
        self.ctl = self.dir / "ctl.json"
        self._env = {k: os.environ.get(k) for k in ("BOARD_CODEX_CLOUD",)}
        os.environ["BOARD_CODEX_CLOUD"] = CODEX
        # a disposable remote: the cloud session works in one clone of it, the board's thread folder is another
        self.remote = self.dir / "remote.git"
        git("init", "-q", "--bare", "-b", "main", str(self.remote))
        seed = self.dir / "seed"
        git("clone", "-q", str(self.remote), str(seed))
        (seed / "README").write_text("project\n", encoding="utf-8")
        git("add", "-A", cwd=seed)
        git("commit", "-q", "-m", "base", cwd=seed)
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=seed)
        self.session_repo, self.board_repo = self.dir / "session", self.dir / "board"
        git("clone", "-q", str(self.remote), str(self.session_repo))
        git("clone", "-q", str(self.remote), str(self.board_repo))
        self.control()
        self._setting = config.setting
        config.setting = lambda k, d=None: dict(SETTINGS) if k == "continuity" else self._setting(k, d)
        self.started: list[str] = []
        self._start = runs.start_run
        runs.start_run = lambda tid, msg: self.started.append(msg["id"])   # the next run is started by the test
        store.state["threads"], store.state["messages"], store.state["quota"] = {}, [], {}
        store.state.setdefault("accounts", {}).clear()
        self.note_at_start: dict[str, str] = {}
        runs.start_run = lambda tid, msg: (self.started.append(msg["id"]), self.note_at_start.__setitem__(
            msg["id"], str(store.state["threads"][tid].get("handoverNote") or "")))
        store.state["threads"]["T5"] = {"id": "T5", "title": "cloud work", "engine": "claude", "run": "running",
                                        "status": "working", "cwd": str(self.board_repo), "cloud": True, "cloudProvider": "claude",
                                        "cloudSid": "session_abc"}

    def control(self, **extra) -> None:
        self.ctl.write_text(json.dumps({"dir": str(self.dir / "fake"), "branch": BRANCH, "repo": str(self.session_repo),
                                        **extra}), encoding="utf-8")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        config.setting = self._setting
        runs.start_run = self._start

    def turn(self, msg: dict, run: str) -> list[dict]:
        """One real turn: the cloud runner on the thread's session with the message, then the board reads its log."""
        cfg = {"claude": CLAUDE, "name": "n", "repos": ["https://github.com/o/r"], "model": "m",
               "env_id": "e", "text": msg["text"], "session": "session_abc", "poll": 1}
        (self.dir / f"{run}.json").write_text(json.dumps(cfg), encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-I", str(HERE / "board" / "runners" / "cloud_runner.py"), str(self.dir / f"{run}.json")],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                             env=dict(os.environ, FAKE_CLAUDE_CTL=str(self.ctl)))
        out, err = p.communicate(timeout=180)
        log = self.dir / f"T5-{run}.jsonl"
        log.write_text(out, encoding="utf-8")
        events = [json.loads(x) for x in out.splitlines() if x.startswith("{")]
        self.assertTrue(events and events[-1]["type"] == "result", out[-1500:] + err[-1500:])
        with store.lock:
            store.state["threads"]["T5"]["run"] = "running"
            if msg not in store.state["messages"]:
                store.state["messages"].append(msg)
            msg["state"] = "running"
        with mock.patch.object(store, "save_and_push"), mock.patch.object(runs.summaries, "summarize_then_settle"), \
                mock.patch.object(runs.decisions, "decide_next"):
            runs.read_run("T5", msg, p.pid, log)
        return events

    def decisions(self, kind: str) -> list[dict]:
        f = config.DATA / "decisions.jsonl"
        lines = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
        return [d for d in map(json.loads, lines) if d.get("decision") == kind and d.get("thread") == "T5"]

    def test_a_red_cloud_thread_pushes_its_work_then_moves_to_the_next_provider(self):
        self.assertIn("codex", cloud.available_providers())      # the successor runs here; the Red one may not
        quota.see("claude", red_line())                      # the account's usage, read from one of its runs
        self.assertEqual(quota.level("claude"), "red")
        first = {"id": "m1", "thread": "T5", "text": "build the parser", "at": store.now(), "state": "running",
                 "mergeAsked": True}
        self.turn(first, "r1")

        # turn boundary 1: the answer stands, and the same session's hand-over push turn is first in line
        t = store.state["threads"]["T5"]
        self.assertEqual(first["state"], "answered")
        self.assertEqual((t["cloudProvider"], t.get("cloudSid")), ("claude", "session_abc"))   # still its session
        push = next(m for m in store.state["messages"] if m.get("redHandover"))
        self.assertEqual((push["state"], push["now"]), ("queued", True))
        self.assertIn('subject line "wip: hand-over to codex"', push["text"])
        self.assertIn(BRANCH, push["text"])                  # the branch its session works on
        self.assertEqual(self.started, [push["id"]])          # the push turn starts next: nothing waits
        self.assertEqual(t["redHandover"]["to"], "codex")
        pending = dict(t["redHandover"])
        asked = self.decisions("red-handover-push")[-1]
        self.assertEqual((asked["from"], asked["to"], asked["used"]), ("claude", "codex", 97.0))

        # turn boundary 2: the session committed and pushed; the thread moves to Codex cloud on that branch
        user_next = {"id": "m2", "thread": "T5", "text": "now the tests", "at": store.now(), "state": "queued"}
        store.state["messages"].append(user_next)
        events = self.turn(push, "r2")
        commands = [json.dumps(e) for e in events if "git " in json.dumps(e)]
        self.assertTrue(any("git commit" in c for c in commands), commands)
        self.assertEqual(push["state"], "answered")
        # the disposable remote holds the hand-over commit, with its note, and the work it saved
        tip = git("rev-parse", f"refs/heads/{BRANCH}", cwd=self.remote)
        self.assertEqual(git("log", "-1", "--format=%s", tip, cwd=self.remote), "wip: hand-over to codex")
        self.assertIn("left: the parser's error paths", git("log", "-1", "--format=%b", tip, cwd=self.remote))
        self.assertIn("half-finished parser change", git("show", f"{tip}:work.txt", cwd=self.remote))
        self.assertEqual(ownbranches.newest("T5")[0], BRANCH)  # the branch the session's own commands made
        t = store.state["threads"]["T5"]
        self.assertEqual((t["cloud"], t["cloudProvider"]), (True, "codex"))
        self.assertNotIn("cloudSid", t)                       # a fresh session on the successor
        self.assertNotIn("redHandover", t)
        moved = t["failovers"][-1]
        self.assertEqual((moved["kind"], moved["from"], moved["to"], moved["branch"], moved["wip"]),
                         ("red", "claude", "codex", BRANCH, tip))
        done = self.decisions("red-handover")[-1]
        self.assertEqual((done["to"], done["branch"], done["cloud"], done["wip"]), ("codex", BRANCH, True, tip))
        # when Codex's first run starts, its note already names the verified commit and carries the session's note
        self.assertEqual(self.started[-1], "m2")              # the owner's next message runs at once, on Codex
        note = self.note_at_start["m2"]
        self.assertIn(f"{BRANCH} is at {tip[:12]}", note)
        self.assertIn("left: the parser's error paths", note)
        self.assertIn(f"git fetch origin {BRANCH}", note)
        self.assertIn(f"Board-Handover: {pending['token']}", git("log", "-1", "--format=%b", tip, cwd=self.remote))
        self.assertNotIn(pending["token"], note)
        # Even the correct remote tip and reported SHA cannot satisfy a different pending turn.
        other = dict(t, redHandover=dict(pending, token="another-turn"))
        self.assertIn("another turn", quota.verify_wip("T5", other, f"WIP-SHA: {tip}")["error"])

    def test_a_hand_over_whose_commit_never_reached_origin_keeps_the_session(self):
        self.failed_push(stale=False)

    def test_an_old_hand_over_on_origin_cannot_prove_a_new_push(self):
        self.failed_push(stale=True)

    def failed_push(self, *, stale: bool):
        quota.see("claude", red_line())
        first = {"id": "m1", "thread": "T5", "text": "build the parser", "at": store.now(), "state": "running",
                 "mergeAsked": True}
        self.turn(first, "r1")
        push = next(m for m in store.state["messages"] if m.get("redHandover"))
        if stale:
            git("commit", "--allow-empty", "-m", "wip: hand-over to codex", "-m", "old unrelated note", cwd=self.session_repo)
            git("push", "origin", f"HEAD:{BRANCH}", cwd=self.session_repo)
        self.control(skip_push=True)                         # the session commits but never pushes
        before = git("rev-parse", f"refs/heads/{BRANCH}", cwd=self.remote)
        self.turn(push, "r2")
        self.assertEqual(git("rev-parse", f"refs/heads/{BRANCH}", cwd=self.remote), before)
        t = store.state["threads"]["T5"]
        self.assertEqual((t["cloudProvider"], t.get("cloudSid")), ("claude", "session_abc"))   # nothing left behind
        self.assertNotIn("redHandover", t)
        self.assertFalse([f for f in t.get("failovers") or [] if f.get("kind") == "red"])
        kept = self.decisions("red-handover-unverified")[-1]
        self.assertIn("hand-over", kept["reason"])
        self.assertNotEqual(before, git("rev-parse", "HEAD", cwd=self.session_repo))
        self.assertIn("half-finished parser change", git("show", "HEAD:work.txt", cwd=self.session_repo))
        self.assertNotIn("half-finished parser change", git("show", f"{before}:work.txt", cwd=self.remote))
        self.assertNotIn("handoverNote", t)

    def test_destination_out_during_push_keeps_original_session_and_remote_work(self):
        quota.see("claude", red_line())
        self.turn({"id": "m1", "thread": "T5", "text": "build the parser", "at": store.now(),
                   "state": "running", "mergeAsked": True}, "r1")
        t = store.state["threads"]["T5"]
        push = next(m for m in store.state["messages"] if m.get("redHandover"))
        with store.lock:
            continuity.mark_out({"engine": t["redHandover"]["to"], "kind": "limit",
                                 "until": continuity._stamp(time.time() + 3600)})
        self.turn(push, "r2")
        self.assertIn("half-finished parser change", git("show", f"{BRANCH}:work.txt", cwd=self.remote))
        self.assertIn("left: the parser's error paths", git("log", "-1", "--format=%b", BRANCH, cwd=self.remote))
        self.assertEqual((t["cloudProvider"], t.get("cloudSid")), ("claude", "session_abc"))
        self.assertNotIn("redHandover", t)
        self.assertFalse(t.get("handoverNote"))

    def test_no_eligible_successor_keeps_the_session_and_its_work_goes_on(self):
        quota.see("claude", red_line())
        quota.see("codex", {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": 99, "window_minutes": 300, "resets_at": int(time.time() + 3600)}}}})
        first = {"id": "m1", "thread": "T5", "text": "build the parser", "at": store.now(), "state": "running",
                 "mergeAsked": True}
        self.turn(first, "r1")
        t = store.state["threads"]["T5"]
        self.assertEqual(first["state"], "answered")
        self.assertEqual((t["cloudProvider"], t.get("cloudSid")), ("claude", "session_abc"))
        self.assertFalse([m for m in store.state["messages"] if m.get("redHandover")])  # pi is never a cloud successor
        self.assertNotIn("redHandover", t)


if __name__ == "__main__":
    unittest.main()
