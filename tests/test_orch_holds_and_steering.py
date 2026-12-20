"""Real HTTP and process tests for ORCH hold safety, immediate wake, and steering delivery.

Verifies without mocks (real ThreadingHTTPServer, isolated BOARD_DATA, real runner/stub processes):
1. /api/stop-all stops ORCH (main + intake) and drops queued non-user board events without placing a
   blocking hold on ORCH, while still placing a user stop-hold on running work threads.
2. Stale persisted holds on ORCH are cleared by /api/threads/release, /api/resume-held, /api/send
   (typed user, supervisor relay, or /compact), and startup reconciliation — and queued ORCH messages
   wake immediately. Holding ORCH via /api/threads/hold or stop_order=True is rejected (400).
3. Sending a typed user message to an idle ORCH (even with store.background=True and an older queued
   board event or message already present) wakes ORCH immediately instead of stranding the queue.
4. Sending a typed user message while ORCH is stopping never steers into the dying runner or defers
   behind a 12 s intake timer; steer_runner.py and codex_runner.py reject pending steers once stop_file
   exists, so the message runs immediately in a fresh run.
5. Antigravity (agy) stream-json next-turn steering waits until turn.completed before marking the
   steered message delivered in ReplyWatch, avoiding spurious reminder nudges during Turn 1 tool calls.
"""
from __future__ import annotations

import importlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import zipfile
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _detach_board() -> dict[str, object]:
    return {k: sys.modules.pop(k) for k in list(sys.modules) if k == "board" or k.startswith("board.")}


def _make_stub_exe(folder: pathlib.Path, name: str, script: pathlib.Path) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        exe = folder / name
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
        return str(exe)
    import pip._vendor.distlib as distlib
    exe = folder / f"{name}.exe"
    launcher = (pathlib.Path(distlib.__file__).parent / "t64.exe").read_bytes()
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as z:
        z.writestr("__main__.py", f"import runpy\nrunpy.run_path({str(script)!r}, run_name='__main__')\n")
    exe.write_bytes(launcher + b'#!"' + sys.executable.encode() + b'"\n' + body.getvalue())
    return str(exe)


STUB_CLAUDE = textwrap.dedent("""
    import json, os, queue, re, sys, threading, time
    if "--version" in sys.argv:
        print("2.1.300", flush=True)
        raise SystemExit(0)
    if "--output-format" in sys.argv and sys.argv[sys.argv.index("--output-format") + 1] == "json":
        _ = sys.stdin.read()
        print(json.dumps({"type": "result", "subtype": "success", "result": "summary ok", "total_cost_usd": 0.001}), flush=True)
        raise SystemExit(0)
    q = queue.Queue()
    def rd():
        for line in sys.stdin:
            if line.strip():
                q.put(json.loads(line))
        q.put(None)
    threading.Thread(target=rd, daemon=True).start()
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "11111111-1111-4111-8111-111111111111"}), flush=True)
    while True:
        m = q.get()
        if m is None:
            break
        if m.get("type") == "control_request":
            continue
        txt = m["message"]["content"][0]["text"]
        print(json.dumps({"type": "user", "isReplay": True, "uuid": m["uuid"], "message": m["message"]}), flush=True)
        last_line = [ln.strip() for ln in txt.splitlines() if ln.strip()][-1] if txt.strip() else ""
        if "SLEEP_LONG" in last_line:
            print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "sleep 30"}}]}}), flush=True)
            time.sleep(30)
        reply = f"ORCH replied to: {last_line[:80]}\\nDONE: answered\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"
        print(json.dumps({"type": "result", "subtype": "success", "result": reply,
                          "session_id": "11111111-1111-4111-8111-111111111111",
                          "user_message_uuids": [m["uuid"]], "total_cost_usd": 0.01}), flush=True)
""")


STUB_AGY_MULTI_TOOL = textwrap.dedent("""
    import json, re, sys, time
    if "--version" in sys.argv:
        print("1.5.31", flush=True)
        raise SystemExit(0)
    SID = "a7f4a690-eca0-4553-8c0e-110d96eb6c49"
    print(json.dumps({"event": "init", "conversation_id": SID, "init": {"model": "gemini-4-neon"}}), flush=True)
    turns_seen = []
    for idx, line in enumerate(sys.stdin):
        if not line.strip():
            continue
        m = json.loads(line)
        content = (m.get("message") or {}).get("content") or ""
        turns_seen.append(content)
        if idx == 0:
            # Emit 5 tool calls during Turn 1 so a naive ReplyWatch would fire spurious reminders before Turn 2 starts.
            for step in range(1, 6):
                print(json.dumps({"event": "step_update", "step_update": {
                    "conversation_id": SID, "step_index": step, "state": "ACTIVE", "step_type": "tool",
                    "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": f"echo step-{step}"}},
                }}), flush=True)
                time.sleep(0.18)
            resp = "Turn 1 complete.\\nDONE: turn 1 done\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"
            print(json.dumps({"event": "result", "result": {
                "conversation_id": SID, "status": "SUCCESS", "response": resp,
                "usage": {"input_tokens": 30, "output_tokens": 10},
            }}), flush=True)
        else:
            ref = re.search(r"To your message \\[([^\\]]+)\\]", content)
            mark = f"To your message [{ref.group(1)}]:" if ref else "To your message:"
            is_reminder = "Reminder from the board" in content
            resp = f"{mark} Agy turn {idx + 1} reply (reminder={is_reminder})."
            print(json.dumps({"event": "result", "result": {
                "conversation_id": SID, "status": "SUCCESS", "response": resp,
                "usage": {"input_tokens": 15, "output_tokens": 8},
            }}), flush=True)
""")


class RealBoardHTTPFixture(unittest.TestCase):
    """Real ThreadingHTTPServer + isolated BOARD_DATA + real executable stubs."""

    def setUp(self) -> None:
        self.data = pathlib.Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="board-orch-holds-", ignore_cleanup_errors=True))
        )
        self.bin_dir = self.data / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.claude_script = self.bin_dir / "stub_claude.py"
        self.claude_script.write_text(STUB_CLAUDE, encoding="utf-8")
        self.claude_exe = _make_stub_exe(self.bin_dir, "claude", self.claude_script)
        self.agy_script = self.bin_dir / "stub_agy.py"
        self.agy_script.write_text(STUB_AGY_MULTI_TOOL, encoding="utf-8")
        self.agy_exe = _make_stub_exe(self.bin_dir, "agy", self.agy_script)

        self._saved_env = dict(os.environ)
        self.bearer_token = "orch-hold-test-token"
        os.environ.update(
            BOARD_DATA=str(self.data),
            BOARD_SETTINGS=str(self.data / "settings.json"),
            BOARD_AUTHORITY=str(self.data / "authority.md"),
            BOARD_POLICY=str(self.data / "policy.json"),
            BOARD_SELF_UPDATE="0",
            BOARD_CANARY="0",
            BOARD_SESSION="",
            BOARD_MOBILE_BEARER_TOKEN=self.bearer_token,
            BOARD_PORT="0",
            BOARD_INTAKE_SETTLE="0.1",
            BOARD_CLAUDE=self.claude_exe,
            BOARD_AGY=self.agy_exe,
            PATH=str(self.bin_dir) + os.pathsep + self._saved_env.get("PATH", ""),
        )
        (self.data / "settings.json").write_text(
            json.dumps({"agents": "claude", "orch_intake": False, "default_where": "local", "ci_watch": False}),
            encoding="utf-8",
        )
        (self.data / "policy.json").write_text(json.dumps({"preset": "hands-off"}), encoding="utf-8")
        (self.data / "authority.md").write_text("Test authority", encoding="utf-8")

        self.addCleanup(self._restore_env)
        self._saved_modules = _detach_board()
        self.addCleanup(self._restore_modules)

        from board import app, config, holds, intake, runs, steer, store, threads, web
        self.app, self.config, self.holds, self.intake = app, config, holds, intake
        self.runs, self.steer, self.store, self.threads, self.web = runs, steer, store, threads, web
        self.assertEqual(config.DATA, self.data)
        self.threads.ensure_orch()
        with self.store.lock:
            self.store.state["threads"]["ORCH"]["cwd"] = str(self.data)
            self.store.state["threads"]["ORCH"]["engine"] = "claude"

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), web.H))
        self.port = server.server_port
        self.origin = f"http://127.0.0.1:{self.port}"
        config.PORT = self.port
        os.environ["BOARD_PORT"] = str(self.port)
        server.RequestHandlerClass = importlib.reload(web).H
        self.web = web
        worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.shutdown)

        self._procs: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self._cleanup_procs)

    def _restore_env(self) -> None:
        os.environ.clear()
        os.environ.update(self._saved_env)

    def _restore_modules(self) -> None:
        for tid in list(self.store.procs):
            self.runs.stop_run(tid)
        timer = self.intake._timer.get("t")
        if timer:
            timer.cancel()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and (
            self.store.procs
            or any(
                th is not threading.current_thread()
                and (
                    th.name.startswith(("after-send-", "intake-read-"))
                    or getattr(getattr(th, "_target", None), "__name__", "") in ("read_run", "summarize_then_settle", "summarize")
                )
                for th in threading.enumerate()
            )
            or any(m.get("summarizing") for m in self.store.state.get("messages", []))
        ):
            time.sleep(0.05)
        _detach_board()
        sys.modules.update(self._saved_modules)  # type: ignore[arg-type]

    def _cleanup_procs(self) -> None:
        for p in self._procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=3)

    def post(self, path: str, body: dict[str, Any], *, expected: int = 200, auth: bool = True) -> dict[str, Any]:
        headers: dict[str, str] = {"Origin": self.origin, "Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        raw = json.dumps(body).encode("utf-8")
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", path, raw, headers)
            with conn.getresponse() as resp:
                data = resp.read()
                self.assertEqual(resp.status, expected, (path, resp.status, data[:300]))
                return json.loads(data.decode("utf-8"))
        finally:
            conn.close()

    def wait_for(self, predicate: Any, timeout: float = 12.0, label: str = "condition") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail(f"Timed out waiting for {label}")


class OrchStopAllAndStaleHoldTests(RealBoardHTTPFixture):
    """Stop-all never holds ORCH; stale ORCH holds clear cleanly and wake ORCH immediately."""

    def test_stop_all_stops_orch_without_hold_and_typed_message_runs_immediately(self) -> None:
        self.store.background = True
        with self.store.lock:
            self.store.state["threads"]["T01"] = {
                "id": "T01", "title": "worker", "goal": "work", "cwd": str(self.data),
                "driver": "board", "status": "working", "run": "idle", "engine": "claude",
                "mode": "default", "allowed": [], "options": [], "needs": "", "steering": True,
            }
        # Start real long-running processes on both ORCH and T01.
        r_orch = self.post("/api/send", {"thread": "ORCH", "text": "SLEEP_LONG orch", "by": "you", "via": "typed"})
        r_work = self.post("/api/send", {"thread": "T01", "text": "SLEEP_LONG work", "by": "you", "via": "typed"})
        self.wait_for(
            lambda: "ORCH" in self.store.procs and "T01" in self.store.procs,
            label="ORCH and T01 running",
        )
        # Queue an internal board event on ORCH while running; stop-all must drop it so ORCH doesn't bounce back on events.
        with self.store.lock:
            self.store.state["messages"].append({
                "id": "ev1", "thread": "ORCH", "text": "Review round (board): check threads",
                "at": self.store.now(), "state": "queued", "principal": "board",
                "by_orch": True, "event": True, "auto": True, "orch_kind": "review-round",
            })

        stopped = self.post("/api/stop-all", {})
        self.assertTrue(stopped.get("ok"))
        self.assertIn("ORCH", stopped["stopped"])
        self.assertIn("T01", stopped["stopped"])

        with self.store.lock:
            orch_t = self.store.state["threads"]["ORCH"]
            work_t = self.store.state["threads"]["T01"]
            ev1 = next(m for m in self.store.state["messages"] if m["id"] == "ev1")
            self.assertIsNone(self.holds.hold_of(orch_t), f"ORCH must never be held by stop-all: {orch_t.get('hold')}")
            self.assertIsNotNone(self.holds.hold_of(work_t), "work thread T01 must stay held by stop-all")
            self.assertTrue(work_t["hold"]["stop"])
            self.assertEqual(ev1["state"], "deleted")

        # Wait for stopped runs to finish exiting.
        self.wait_for(lambda: "ORCH" not in self.store.procs and "T01" not in self.store.procs, label="stopped runs exited")
        with self.store.lock:
            m_orch = next(m for m in self.store.state["messages"] if m["id"] == r_orch["id"])
            m_work = next(m for m in self.store.state["messages"] if m["id"] == r_work["id"])
            self.assertEqual(m_orch["state"], "stopped")
            self.assertEqual(m_work["state"], "stopped")
            self.assertIsNone(self.holds.hold_of(self.store.state["threads"]["ORCH"]))

        # Now type a new user message to ORCH -> must run and answer immediately without getting stuck.
        after = self.post("/api/send", {"thread": "ORCH", "text": "Hello after stop-all", "by": "you", "via": "typed"})
        self.assertTrue(after.get("ok"))
        self.assertIsNone(after["thread"].get("hold"))
        self.wait_for(
            lambda: next(m for m in self.store.state["messages"] if m["id"] == after["id"])["state"] == "answered",
            label="post-stop-all ORCH message answered",
        )
        with self.store.lock:
            ans = next(m for m in self.store.state["messages"] if m["id"] == after["id"])["answer"]
        self.assertIn("Hello after stop-all", ans)

    def test_release_resume_held_send_and_startup_all_clear_stale_orch_hold(self) -> None:
        self.store.background = True
        # 1) /api/threads/hold and stop_order=True on ORCH are rejected with 400.
        self.post("/api/threads/hold", {"thread": "ORCH", "why": "never"}, expected=400)
        self.post("/api/send", {"thread": "ORCH", "text": "stop", "stop_order": True, "by": "you", "via": "typed"}, expected=400)

        # 2) Simulate a stale persisted user hold + queued message on ORCH -> /api/threads/release clears & wakes it.
        with self.store.lock:
            o = self.store.state["threads"]["ORCH"]
            o["hold"] = {"why": "you stopped every agent (stop all agents)", "by": "user", "at": self.store.now(), "stop": True}
            o["needs"] = "the run was stopped: continue it, or ask where it stood"
            q1 = {"id": "q-rel-1", "thread": "ORCH", "text": "Queued before release", "at": self.store.now(),
                  "state": "queued", "principal": "user"}
            self.store.state["messages"].append(q1)
        rel = self.post("/api/threads/release", {"thread": "ORCH"})
        self.assertEqual(rel, {"ok": True, "released": True})
        self.assertIsNone(self.holds.hold_of(self.store.state["threads"]["ORCH"]))
        self.wait_for(lambda: q1["state"] == "answered", label="queued ORCH message woken by /api/threads/release")
        self.assertIn("Queued before release", q1["answer"])

        # 3) Stale hold + queued message -> /api/resume-held clears & wakes ORCH.
        self.wait_for(lambda: "ORCH" not in self.store.procs, label="ORCH idle before resume-held")
        with self.store.lock:
            o = self.store.state["threads"]["ORCH"]
            o["hold"] = {"why": "stale stop-all hold", "by": "user", "at": self.store.now(), "stop": True}
            q2 = {"id": "q-res-1", "thread": "ORCH", "text": "Queued before resume-held", "at": self.store.now(),
                  "state": "queued", "principal": "user"}
            self.store.state["messages"].append(q2)
        res = self.post("/api/resume-held", {})
        self.assertIn("ORCH", res["resumed"])
        self.assertIsNone(self.holds.hold_of(self.store.state["threads"]["ORCH"]))
        self.wait_for(lambda: q2["state"] == "answered", label="queued ORCH message woken by /api/resume-held")

        # 4) Stale hold + stopped recovery UI markers -> typed /api/send clears hold/needs/options and runs immediately.
        self.wait_for(lambda: "ORCH" not in self.store.procs, label="ORCH idle before typed send")
        with self.store.lock:
            o = self.store.state["threads"]["ORCH"]
            o["hold"] = {"why": "stale stop-all hold", "by": "user", "at": self.store.now(), "stop": True}
            o["needs"] = "the run was stopped: continue it, or ask where it stood"
            o["options"] = [
                {"label": "continue", "text": "Continue where you stopped.", "rec": True},
                {"label": "where did you stop?", "text": "Where did you stop?"},
                {"label": self.holds.RELEASE_LABEL, "text": self.holds.RELEASE_TEXT},
            ]
        sent = self.post("/api/send", {"thread": "ORCH", "text": "Wake up ORCH now", "by": "you", "via": "typed"})
        self.assertIsNone(sent["thread"].get("hold"))
        self.assertEqual(sent["thread"]["needs"], "")
        self.assertEqual(sent["thread"]["options"], [])
        self.wait_for(
            lambda: next(m for m in self.store.state["messages"] if m["id"] == sent["id"])["state"] == "answered",
            label="typed message cleared stale ORCH hold and answered",
        )

        # 5) Startup reconciliation clears any stale persisted hold on ORCH.
        fake_state = {
            "threads": {"ORCH": {"id": "ORCH", "run": "idle", "hold": {"why": "old", "by": "user", "stop": True}}},
            "messages": [],
        }
        self.app.reconcile_startup_state(fake_state, set())
        self.assertNotIn("hold", fake_state["threads"]["ORCH"])

    def assert_orch_dispatched_and_answered(self, mid: str, label: str) -> None:
        def state() -> str:
            with self.store.lock:
                return str(next(m for m in self.store.state["messages"] if m["id"] == mid)["state"])

        # Measure dispatch separately from process startup, exit and log draining.
        # A queued message must not pass by waiting out the 12-second intake timer.
        self.wait_for(lambda: state() in ("running", "answered"), timeout=10.0, label=label)
        self.wait_for(lambda: state() == "answered", timeout=60.0, label=f"runner completed: {label}")

    def test_idle_orch_with_older_queued_event_starts_typed_user_message_immediately(self) -> None:
        self.store.background = True
        with self.store.lock:
            self.store.state["messages"].append({
                "id": "old-ev", "thread": "ORCH", "text": "Events (board): T02 updated",
                "at": self.store.now(), "state": "queued", "principal": "board",
                "by_orch": True, "event": True, "orch_kind": "events",
            })
        sent = self.post("/api/send", {"thread": "ORCH", "text": "Urgent user ask on idle ORCH", "by": "you", "via": "typed"})
        mid = sent["id"]
        self.assert_orch_dispatched_and_answered(mid, "user message started ahead of older queued board event on idle ORCH")
        with self.store.lock:
            m = next(m for m in self.store.state["messages"] if m["id"] == mid)
            self.assertIn("Urgent user ask on idle ORCH", m["answer"])

    def test_message_sent_while_orch_is_stopping_runs_in_fresh_run_not_dying_runner(self) -> None:
        self.store.background = True
        first = self.post("/api/send", {"thread": "ORCH", "text": "SLEEP_LONG first", "by": "you", "via": "typed"})
        self.wait_for(lambda: "ORCH" in self.store.procs, label="first ORCH run started")

        # Stop ORCH, and immediately send a follow-up BEFORE the stopping process finishes exiting.
        self.post("/api/stop-all", {})
        followup = self.post("/api/send", {"thread": "ORCH", "text": "Fresh prompt during stop", "by": "you", "via": "typed"})
        self.assertIsNone(followup.get("steered"), "must not steer into a stopping run")
        self.assertIsNone(followup.get("intake"), "must not defer behind intake while stopping")

        self.assert_orch_dispatched_and_answered(followup["id"], "follow-up sent during stop answered by fresh ORCH run")
        with self.store.lock:
            m1 = next(m for m in self.store.state["messages"] if m["id"] == first["id"])
            m2 = next(m for m in self.store.state["messages"] if m["id"] == followup["id"])
            self.assertEqual(m1["state"], "stopped")
            self.assertIn("Fresh prompt during stop", m2["answer"])


class RunnerStopAndAntigravitySteerTests(RealBoardHTTPFixture):
    """Runner-level stop rejection and Antigravity Turn-1 non-spurious-nudge verification."""

    def test_antigravity_turn1_tool_calls_do_not_trigger_spurious_steer_nudges(self) -> None:
        self.store.background = True
        with self.store.lock:
            self.store.state["threads"]["ORCH"]["engine"] = "antigravity"
            self.store.state["threads"]["ORCH"]["steering"] = True
        first = self.post("/api/send", {"thread": "ORCH", "text": "Run agy turn 1", "by": "you", "via": "typed"})
        self.wait_for(
            lambda: "ORCH" in self.store.procs and self.store.state["threads"]["ORCH"].get("runnerEngine") == "antigravity",
            label="antigravity ORCH run started",
        )
        steered = self.post("/api/send", {"thread": "ORCH", "text": "Follow-up during agy turn 1", "by": "you", "via": "typed"})
        self.assertTrue(steered.get("steered"), steered)

        self.wait_for(
            lambda: "ORCH" not in self.store.procs
            and next(m for m in self.store.state["messages"] if m["id"] == first["id"])["state"] == "answered",
            timeout=15.0,
            label="antigravity run finished both turns",
        )
        with self.store.lock:
            sm = next(m for m in self.store.state["messages"] if m["id"] == steered["id"])
            steer_dir = pathlib.Path(self.store.state["threads"]["ORCH"]["steerDir"])
        self.assertEqual(sm["state"], "steered")
        self.assertIn("Agy turn 2 reply (reminder=False).", sm.get("reply") or "")
        self.assertFalse(sm.get("reminded"), f"spurious reminder fired during Turn 1: {sm}")
        nudge_files = list(steer_dir.glob(f"{steered['id']}-r*"))
        self.assertEqual(nudge_files, [], f"unexpected nudge files written during agy Turn 1: {nudge_files}")

    def test_steer_runner_rejects_pending_steer_when_stop_file_already_exists(self) -> None:
        rdir = self.data / "runner-stop-check"
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        stop_file = rdir / "stop"
        stop_file.write_text("stop", encoding="utf-8")
        (rdir / "steer" / "late1.json").write_text(json.dumps({"id": "late1", "text": "do not swallow"}), encoding="utf-8")
        cfg = {
            "engine": "claude",
            "argv": [self.claude_exe, "-p"],
            "cwd": str(self.data),
            "text": "SLEEP_LONG",
            "steer_dir": str(rdir / "steer"),
            "stop_file": str(stop_file),
        }
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-I", str(ROOT / "steer_runner.py"), str(rdir / "run.json")],
            capture_output=True, text=True, timeout=15,
        )
        events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip().startswith("{")]
        steered_ev = [e for e in events if e.get("type") == "board.steered" and e.get("id") == "late1"]
        self.assertEqual(len(steered_ev), 1, events)
        self.assertFalse(steered_ev[0]["ok"], steered_ev)
        self.assertTrue((rdir / "steer" / "late1.rejected").exists())
        self.assertFalse((rdir / "steer" / "late1.taken").exists())


if __name__ == "__main__":
    unittest.main()
