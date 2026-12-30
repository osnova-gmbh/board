"""Real HTTP + real subprocess tests for Waiting tab Release Hold and confirmed Run All controls."""
import http.cookiejar
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from board.db import SqliteBoardStore
from continuity.stand_in import make_claude


def _stamp(offset_s: float = 0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + offset_s))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _LiveBoard:
    def __init__(self, tmp: pathlib.Path, seed: dict):
        self.tmp = tmp
        self.work = tmp / "work"
        self.work.mkdir(exist_ok=True)
        for t in seed["threads"].values():
            t.setdefault("cwd", str(self.work))
            t.setdefault("engine", "claude")
        SqliteBoardStore(tmp / "board.db").write_state(seed)
        # Only the HTTP actions under test may dispatch work. The independent needs-you
        # watcher would otherwise verify the idle upstream thread during the negative checks.
        settings = {"ci_watch": False, "agents": "claude", "settle_routine": False}
        (tmp / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        (tmp / "policy.json").write_text(json.dumps({"preset": "strict"}), encoding="utf-8")
        self.ctl = tmp / "provider.json"
        self.provider_dir = tmp / "provider"
        self.ctl.write_text(json.dumps({"dir": str(self.provider_dir)}), encoding="utf-8")
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = tmp / "stderr.log"
        self._proc: subprocess.Popen[bytes] | None = None
        self._err = None
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.anon_opener = urllib.request.build_opener()

    def __enter__(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(
            BOARD_PORT=str(self.port),
            BOARD_DATA=str(self.tmp),
            BOARD_SETTINGS=str(self.tmp / "settings.json"),
            BOARD_AUTHORITY=str(self.tmp / "authority.md"),
            BOARD_POLICY=str(self.tmp / "policy.json"),
            BOARD_SELF_UPDATE="0",
            BOARD_CLEANUP="0",
            BOARD_NO_BROWSER="1",
            BOARD_CLAUDE=str(make_claude(self.tmp / "bin")),
            FAKE_CLAUDE_CTL=str(self.ctl),
        )
        self._err = self.log.open("wb")
        self._proc = subprocess.Popen([sys.executable, "-I", "server.py"], cwd=ROOT, env=env, stderr=self._err)
        deadline = time.monotonic() + 15
        while self._proc.poll() is None and time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise AssertionError(self.log.read_text(errors="replace"))
        with self.opener.open(self.url + "/login", timeout=5) as resp:
            assert resp.status == 200
        return self

    def __exit__(self, *_exc):
        if self._proc is not None:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(self._proc.pid), "/T", "/F"],
                               capture_output=True, timeout=10, check=False)
            else:
                self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5)
        if self._err is not None:
            self._err.close()
        err_text = self.log.read_text(errors="replace")
        assert "Traceback" not in err_text and "KeyError" not in err_text, err_text

    def get_state(self) -> dict:
        with self.opener.open(self.url + "/api/state", timeout=5) as resp:
            assert resp.status == 200
            return json.load(resp)

    def post(self, path: str, body: dict, *, authed: bool = True) -> tuple[int, dict]:
        req = urllib.request.Request(  # noqa: S310 -- localhost test server only
            self.url + path,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": self.url},
            method="POST",
        )
        opener = self.opener if authed else self.anon_opener
        try:
            with opener.open(req, timeout=10) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def calls(self) -> list[dict]:
        p = self.provider_dir / "calls.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def wait_for_runs(self, tids: set[str], expected_snippets: tuple[str, ...] = (), timeout_s: float = 10.0) -> tuple[dict, list[str]]:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            saved = SqliteBoardStore(self.tmp / "board.db").read_state()
            run_texts = [c["text"] for c in self.calls() if c.get("kind") == "run"]
            if (all(saved["threads"][tid].get("runId") for tid in tids)
                    and all(any(snip in txt for txt in run_texts) for snip in expected_snippets)):
                return saved, run_texts
            time.sleep(0.05)
        raise AssertionError(
            f"Timed out waiting for runs on {sorted(tids)} snippets={expected_snippets} got={self.calls()}"
        )


class WaitingTabControlsHTTP(unittest.TestCase):
    def test_release_hold_resumes_waiting_held_threads_without_touching_start_when_or_wait_for(self):
        now = _stamp()
        future = _stamp(7200)
        base = {"status": "need", "driver": "board", "run": "idle", "updated": now, "needs": "", "options": []}
        seed = {
            "threads": {
                "ORCH": {**base, "id": "ORCH", "title": "orchestrator"},
                "T_UP": {**base, "id": "T_UP", "title": "upstream task"},
                "T_HELD": {**base, "id": "T_HELD", "title": "agent-proposed held task", "held": True},
                "T_SNOOZE_USER": {
                    **base, "id": "T_SNOOZE_USER", "title": "snoozed user hold",
                    "hold": {"by": "user", "why": "paused by operator", "at": now, "stop": True},
                    "snoozeUntil": future,
                },
                "T_SNOOZE_ORCH": {
                    **base, "id": "T_SNOOZE_ORCH", "title": "snoozed orchestrator hold",
                    "hold": {"by": "orchestrator", "why": "paused by orchestrator", "at": now, "stop": False},
                    "snoozeUntil": future,
                },
                "T_HOLD_NEED": {
                    **base, "id": "T_HOLD_NEED", "title": "unsnoozed user hold on Needs You",
                    "hold": {"by": "user", "why": "stays on needs you", "at": now, "stop": True},
                },
                "T_START_WHEN": {
                    **base, "id": "T_START_WHEN", "title": "waits for upstream thread",
                    "startWhen": {"conds": [{"thread": "T_UP", "is": "done"}], "text": "T_UP is done", "set": now},
                },
                "T_WAIT_FOR": {
                    **base, "id": "T_WAIT_FOR", "title": "waits for upstream completion",
                    "waitFor": {"conds": [{"thread": "T_UP", "is": "done"}], "text": "T_UP is done",
                                "then": "Continue after T_UP finishes.", "by": "user", "set": now},
                },
                "T_REVIEW": {**base, "id": "T_REVIEW", "title": "in active review", "waitingReview": "T_REV"},
                "T_REV": {**base, "id": "T_REV", "title": "review child", "kind": "review", "reviewOf": "T_REVIEW"},
            },
            "messages": [
                {"id": "m-held", "thread": "T_HELD", "text": "Start held proposal task.", "at": now, "state": "held", "principal": "user"},
                {"id": "m-sw", "thread": "T_START_WHEN", "text": "Run dependent work.", "at": now, "state": "pending", "principal": "user"},
            ],
            "permissions": [],
        }
        with tempfile.TemporaryDirectory(prefix="board-waiting-release-", ignore_cleanup_errors=True) as td:
            with _LiveBoard(pathlib.Path(td), seed) as board:
                initial = board.get_state()["threads"]
                self.assertEqual(initial["T_HELD"]["tab"], "paused")
                self.assertEqual(initial["T_SNOOZE_USER"]["tab"], "waiting")
                self.assertEqual(initial["T_SNOOZE_ORCH"]["tab"], "waiting")
                self.assertEqual(initial["T_HOLD_NEED"]["tab"], "paused")
                self.assertEqual(initial["T_START_WHEN"]["tab"], "waiting")
                self.assertEqual(initial["T_WAIT_FOR"]["tab"], "waiting")

                # Unauthenticated caller (agent) is refused.
                anon_code, _ = board.post("/api/waiting/release-hold", {}, authed=False)
                self.assertIn(anon_code, (401, 403))

                code, res = board.post("/api/waiting/release-hold", {})
                self.assertEqual(code, 200, res)
                self.assertTrue(res["ok"])
                self.assertEqual(set(res["released"]), {"T_SNOOZE_USER", "T_SNOOZE_ORCH"})
                self.assertEqual(res["errors"], [])

                saved, run_texts = board.wait_for_runs(
                    {"T_SNOOZE_USER", "T_SNOOZE_ORCH"},
                    ("The hold is lifted",),
                )
                after = board.get_state()["threads"]
                for tid in ("T_SNOOZE_USER", "T_SNOOZE_ORCH"):
                    self.assertNotIn("hold", after[tid], tid)
                    self.assertFalse(after[tid].get("held"), tid)
                    self.assertNotIn("snoozeUntil", after[tid], tid)

                # Unsnoozed Paused holds (including migrated legacy proposals), startWhen, waitFor, and waitingReview remain untouched.
                self.assertEqual(after["T_HELD"]["tab"], "paused")
                self.assertNotIn("held", after["T_HELD"])
                self.assertTrue((after["T_HELD"].get("hold") or {}).get("legacyProposal"))
                self.assertFalse(saved["threads"]["T_HELD"].get("runId"))

                self.assertEqual(after["T_START_WHEN"]["tab"], "waiting")
                self.assertEqual(after["T_START_WHEN"]["startWhen"]["text"], "T_UP is done")
                self.assertFalse(saved["threads"]["T_START_WHEN"].get("runId"))
                sw_msg = next(m for m in saved["messages"] if m["id"] == "m-sw")
                self.assertEqual(sw_msg["state"], "pending")

                self.assertEqual(after["T_WAIT_FOR"]["tab"], "waiting")
                self.assertEqual(after["T_WAIT_FOR"]["waitFor"]["text"], "T_UP is done")
                self.assertFalse(saved["threads"]["T_WAIT_FOR"].get("runId"))

                self.assertEqual(after["T_HOLD_NEED"]["tab"], "paused")
                self.assertEqual(after["T_HOLD_NEED"]["hold"]["by"], "user")
                self.assertFalse(saved["threads"]["T_HOLD_NEED"].get("runId"))

                self.assertEqual(after["T_REVIEW"]["tab"], "waiting")
                self.assertFalse(saved["threads"]["T_REVIEW"].get("runId"))
                self.assertFalse(any("Run dependent work." in t for t in run_texts), run_texts)

    def test_run_all_requires_explicit_confirmation_and_force_starts_waiting_dependencies(self):
        now = _stamp()
        future = _stamp(7200)
        base = {"status": "need", "driver": "board", "run": "idle", "updated": now, "needs": "", "options": []}
        seed = {
            "threads": {
                "ORCH": {**base, "id": "ORCH", "title": "orchestrator"},
                "T_UP": {**base, "id": "T_UP", "title": "upstream task"},
                "T_HELD_PAUSED": {**base, "id": "T_HELD_PAUSED", "title": "unsnoozed paused held thread", "held": True},
                "T_HELD": {**base, "id": "T_HELD", "title": "snoozed held waiting thread", "held": True, "snoozeUntil": future},
                "T_START_WHEN": {
                    **base, "id": "T_START_WHEN", "title": "startWhen thread",
                    "startWhen": {"conds": [{"thread": "T_UP", "is": "done"}], "text": "T_UP is done", "set": now},
                },
                "T_WAIT_FOR": {
                    **base, "id": "T_WAIT_FOR", "title": "waitFor thread",
                    "waitFor": {"conds": [{"thread": "T_UP", "is": "done"}], "text": "T_UP is done",
                                "then": "Continue now after override.", "by": "user", "set": now},
                },
                "T_RATE": {
                    **base, "id": "T_RATE", "title": "rate-rested thread",
                    "limit": {"until": future, "rest": "brake", "what": "decision", "msg": "m-rate",
                              "why": "brake: 40 engine decisions in the last hour"},
                },
                "T_REVIEW": {**base, "id": "T_REVIEW", "title": "active review wait", "waitingReview": "T_REV"},
                "T_REV": {**base, "id": "T_REV", "title": "review child", "kind": "review", "reviewOf": "T_REVIEW"},
            },
            "messages": [
                {"id": "m-held", "thread": "T_HELD", "text": "Run held thread.", "at": now, "state": "held", "principal": "user"},
                {"id": "m-sw", "thread": "T_START_WHEN", "text": "Force-started startWhen task.", "at": now, "state": "pending", "principal": "user"},
                {"id": "m-rate", "thread": "T_RATE", "text": "Previous turn.", "at": now, "answeredAt": now,
                 "state": "answered", "answer": "Working.", "summary": "Working.", "principal": "user"},
            ],
            "permissions": [],
        }
        with tempfile.TemporaryDirectory(prefix="board-waiting-run-all-", ignore_cleanup_errors=True) as td:
            with _LiveBoard(pathlib.Path(td), seed) as board:
                # Unauthenticated caller refused.
                anon_code, _ = board.post("/api/waiting/run-all", {"confirm": True}, authed=False)
                self.assertIn(anon_code, (401, 403))

                # Unconfirmed requests are refused and leave every waiting thread untouched.
                for bad_body in ({}, {"confirm": False}, {"confirm": "yes"}):
                    code, err = board.post("/api/waiting/run-all", bad_body)
                    self.assertEqual(code, 400, (bad_body, err))
                    self.assertIn("confirm", err.get("error", "").lower())

                mid = board.get_state()["threads"]
                self.assertEqual(mid["T_HELD_PAUSED"]["tab"], "paused")
                self.assertEqual(mid["T_HELD"]["tab"], "waiting")
                self.assertNotIn("held", mid["T_HELD"])
                self.assertTrue((mid["T_HELD"].get("hold") or {}).get("legacyProposal"))
                self.assertIn("startWhen", mid["T_START_WHEN"])
                self.assertIn("waitFor", mid["T_WAIT_FOR"])
                self.assertIn("limit", mid["T_RATE"])
                self.assertEqual([c for c in board.calls() if c.get("kind") == "run"], [])

                # Confirmed Run All starts Waiting threads while leaving Paused holds and active review untouched.
                code, res = board.post("/api/waiting/run-all", {"confirm": True})
                self.assertEqual(code, 200, res)
                self.assertTrue(res["ok"])
                self.assertEqual(set(res["started"]), {"T_HELD", "T_START_WHEN", "T_WAIT_FOR", "T_RATE"})
                self.assertEqual(res["released"], ["T_HELD"])
                self.assertEqual(set(res["force_started"]), {"T_START_WHEN", "T_WAIT_FOR"})
                self.assertEqual(res["errors"], [])

                saved, _run_texts = board.wait_for_runs(
                    {"T_HELD", "T_START_WHEN", "T_WAIT_FOR", "T_RATE"},
                    ("Run held thread.", "Force-started startWhen task.", "Continue now after override."),
                )
                after = board.get_state()["threads"]
                self.assertEqual(after["T_HELD_PAUSED"]["tab"], "paused")
                self.assertNotIn("held", after["T_HELD_PAUSED"])
                self.assertTrue((after["T_HELD_PAUSED"].get("hold") or {}).get("legacyProposal"))
                self.assertFalse(saved["threads"]["T_HELD_PAUSED"].get("runId"))
                self.assertFalse(after["T_HELD"].get("held"))
                self.assertNotIn("startWhen", after["T_START_WHEN"])
                self.assertNotIn("waitFor", after["T_WAIT_FOR"])
                self.assertNotIn("limit", after["T_RATE"])
                self.assertEqual(after["T_REVIEW"]["tab"], "waiting")
                self.assertFalse(saved["threads"]["T_REVIEW"].get("runId"))


    def test_run_all_keeps_a_cloud_thread_queued_while_the_provider_cap_is_full(self):
        """cloud_runs_max is full (one real cloud run holds the claude slot): confirmed Run All lifts the thread's
        dependency wait, but the cap still holds it back: it waits in slotWait with its message queued, and no second
        cloud run starts."""
        now = _stamp()
        base = {"status": "need", "driver": "board", "run": "idle", "updated": now, "needs": "", "options": [],
                "cloud": True, "cloudProvider": "claude", "engine": "claude"}
        with tempfile.TemporaryDirectory(prefix="board-waiting-slot-cap-", ignore_cleanup_errors=True) as td:
            tmp = pathlib.Path(td)
            repo = tmp / "work"
            repo.mkdir()
            for cmd in (["git", "init", "-q"], ["git", "remote", "add", "origin", "https://github.com/example/repo.git"]):
                subprocess.run(cmd, cwd=repo, check=True)       # a cloud session needs a GitHub remote to start
            seed = {
                "threads": {
                    "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board", "run": "idle",
                             "updated": now, "cwd": str(repo), "engine": "claude"},
                    "T_UP": {**base, "id": "T_UP", "title": "upstream task", "cloud": False, "cwd": str(repo)},
                    "C_HOLD": {**base, "id": "C_HOLD", "title": "cloud run holding the only slot", "cwd": str(repo)},
                    "C_WAIT": {**base, "id": "C_WAIT", "title": "cloud thread waiting on a dependency", "cwd": str(repo),
                               "waitFor": {"conds": [{"thread": "T_UP", "is": "done"}], "text": "T_UP is done",
                                           "then": "Continue after T_UP finishes.", "by": "user", "set": now}},
                },
                "messages": [],
                "permissions": [],
            }
            board = _LiveBoard(tmp, seed)
            (tmp / "settings.json").write_text(
                json.dumps({"ci_watch": False, "agents": "claude", "cloud_runs_max": {"claude": 1}}), encoding="utf-8")
            with board:
                # Fill the cap with a genuine cloud run (the stand-in simulates the cloud session).
                code, res = board.post("/api/send", {"thread": "C_HOLD", "text": "Hold the only cloud slot."})
                self.assertEqual(code, 200, res)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and board.get_state()["threads"]["C_HOLD"].get("run") != "running":
                    time.sleep(0.05)
                self.assertEqual(board.get_state()["threads"]["C_HOLD"]["run"], "running")
                self.assertEqual(board.get_state()["threads"]["C_WAIT"]["tab"], "waiting")

                code, res = board.post("/api/waiting/run-all", {"confirm": True})
                self.assertEqual(code, 200, res)
                self.assertEqual(res["errors"], [])
                time.sleep(1.0)                                    # let any (wrongly) started run show itself

                state = board.get_state()
                after = state["threads"]["C_WAIT"]
                self.assertNotIn("waitFor", after)                 # Run All did lift the dependency wait ...
                self.assertIn("slotWait", after)                   # ... but the full cap keeps it waiting for a slot
                self.assertEqual(after["run"], "idle")
                self.assertEqual(after["tab"], "waiting")
                self.assertEqual([m["state"] for m in state["messages"] if m["thread"] == "C_WAIT"], ["queued"])
                self.assertEqual(state["threads"]["C_HOLD"]["run"], "running")   # the holder is undisturbed
                saved = SqliteBoardStore(tmp / "board.db").read_state()
                self.assertFalse(saved["threads"]["C_WAIT"].get("runId"))        # no second cloud run was started
                running_cloud = [tid for tid, t in state["threads"].items() if t.get("cloud") and t.get("run") == "running"]
                self.assertEqual(running_cloud, ["C_HOLD"])


if __name__ == "__main__":
    unittest.main()
