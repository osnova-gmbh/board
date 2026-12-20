"""Zero-mock tests for T908:
1. Real HTTP POST /api/send on busy ORCH across codex, antigravity, pi, and claude:
   - Real user messages (by="user" / by="you", authenticated session) immediately auto-steer into live runners
     (writing <steerDir>/<id>.json with no "send now" click) or trigger parallel intake (including non-steerable
     codex/antigravity/pi and local claude) — both with store.background=False and store.background=True.
   - Internal machine events (Events, Review round via by_orch=True/event=True) and unauthenticated agent notes
     (from_agent=True) are NEVER auto-steered and stay queued normally.
2. Crisp 1-turn closing-line format recovery:
   - Paraphrased completion answers like T608 ("STATUS: COMPLETE" without literal DONE:/LEFT:/GOAL REACHED:)
     receive one immediate targeted closing-format-nudge without calling the decision engine or bouncing reviews.
   - Replying with literal closing lines recovers completion in 1 turn; repeating without literal lines never loops.
   - Genuinely unfinished, waiting, verification-gap, or non-complete status answers never trigger the nudge.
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
import threading
import time
import unittest
import zipfile
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _detach_board() -> dict[str, object]:
    return {k: sys.modules.pop(k) for k in list(sys.modules) if k == "board" or k.startswith("board.")}


def _make_stub_exe(folder: pathlib.Path, name: str, script: pathlib.Path) -> str:
    """Create a real cross-platform executable wrapper running script with sys.executable."""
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


class RealBoardHTTPBase(unittest.TestCase):
    """Real ThreadingHTTPServer + HTTPConnection against an isolated BOARD_DATA directory (zero mocks)."""

    def setUp(self) -> None:
        self.data = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="board-t908-", ignore_cleanup_errors=True)))
        self.bin_dir = self.data / "bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        # Real executable stub scripts for codex (codex exec JSONL) and claude (stream-json)
        self.codex_script = self.bin_dir / "fake_codex.py"
        self.codex_script.write_text(
            "import json, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('codex-cli 0.99.0', flush=True)\n"
            "    raise SystemExit(0)\n"
            "_ = sys.stdin.read()\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': 'codex-intake-1'}), flush=True)\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'phase': 'final_answer', "
            "'text': 'Handled in parallel intake.\\nDONE: answered in intake\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes'}}), flush=True)\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}), flush=True)\n",
            encoding="utf-8",
        )
        self.claude_script = self.bin_dir / "fake_claude.py"
        self.claude_script.write_text(
            "import json, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('2.1.300', flush=True)\n"
            "    raise SystemExit(0)\n"
            "_ = sys.stdin.read()\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': '11111111-1111-4111-8111-111111111111'}), flush=True)\n"
            "print(json.dumps({'type': 'result', 'result': 'DONE: answered\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes', "
            "'session_id': '11111111-1111-4111-8111-111111111111', 'is_error': False, 'total_cost_usd': 0.01}), flush=True)\n",
            encoding="utf-8",
        )
        self.pi_js = self.bin_dir / "fake_pi.js"
        self.pi_js.write_text("// stub pi cli.js for availability check\n", encoding="utf-8")
        self.codex_exe = _make_stub_exe(self.bin_dir, "codex", self.codex_script)
        self.claude_exe = _make_stub_exe(self.bin_dir, "claude", self.claude_script)
        self.agy_exe = _make_stub_exe(self.bin_dir, "agy", self.codex_script)

        self._saved_env = dict(os.environ)
        self.bearer_token = "t908-bearer-token"
        os.environ.update(
            BOARD_DATA=str(self.data),
            BOARD_SETTINGS=str(self.data / "settings.json"),
            BOARD_AUTHORITY=str(self.data / "authority.md"),
            BOARD_POLICY="strict",
            BOARD_SELF_UPDATE="0",
            BOARD_CANARY="0",
            BOARD_SESSION="",
            BOARD_MOBILE_BEARER_TOKEN=self.bearer_token,
            BOARD_PORT="0",
            BOARD_CLAUDE=self.claude_exe,
            BOARD_AGY=self.agy_exe,
            BOARD_PI=str(self.pi_js),
            PATH=str(self.bin_dir) + os.pathsep + self._saved_env.get("PATH", ""),
        )
        self.addCleanup(self._restore_env)
        self._saved_modules = _detach_board()
        self.addCleanup(self._restore_modules)

        from board import agents, config, decisions, intake, prompts, runs, steer, store, textrules, threads, web
        self.agents, self.config, self.decisions = agents, config, decisions
        self.intake, self.prompts, self.runs = intake, prompts, runs
        self.steer, self.store, self.textrules, self.threads, self.web = steer, store, textrules, threads, web
        self.assertEqual(config.DATA, self.data)
        agents._CODEX, agents._CODEX_AT = self.codex_exe, time.time()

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

        self.cookie = ""
        headers, _ = self.http_request("/login", expected=303, auth=False)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        self._procs: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self._cleanup_procs)

    def _restore_env(self) -> None:
        os.environ.clear()
        os.environ.update(self._saved_env)

    def _restore_modules(self) -> None:
        timer = self.intake._timer.get("t")
        if timer:
            timer.cancel()
        for th in list(threading.enumerate()):
            if th is not threading.current_thread() and (th.name.startswith("intake-read-") or th.name.startswith("after-send-")):
                th.join(timeout=5)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and any(m.get("summarizing") for m in self.store.state.get("messages", [])):
            time.sleep(0.05)
        _detach_board()
        sys.modules.update(self._saved_modules)  # type: ignore[arg-type]

    def _cleanup_procs(self) -> None:
        # Intake and dispatched workers are real children too; their executable
        # must be released before TemporaryDirectory removes the provider CLI.
        owned = list(self._procs) + list(self.store.procs.values())
        intake = self.intake._proc.get("p")
        if intake is not None:
            owned.append(intake)
        for p in dict.fromkeys(owned):
            if p.poll() is None:
                self.runs.kill_tree(p)
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=3)

    def spawn_idle_proc(self) -> subprocess.Popen[bytes]:
        p = subprocess.Popen(
            [sys.executable, "-I", "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._procs.append(p)
        return p

    def http_request(self, path: str, body: dict | None = None, *, expected: int = 200,
                     auth: bool = True, origin: bool = True) -> tuple[object, bytes]:
        headers: dict[str, str] = {}
        if auth:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        raw = None
        if body is not None:
            if origin:
                headers["Origin"] = self.origin
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body).encode("utf-8")
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET" if raw is None else "POST", path, raw, headers)
            with conn.getresponse() as resp:
                data = resp.read()
                self.assertEqual(resp.status, expected, (path, data[:300]))
                return resp.headers, data
        finally:
            conn.close()

    def api_post(self, path: str, body: dict, *, expected: int = 200, auth: bool = True) -> dict:
        _, data = self.http_request(path, body, expected=expected, auth=auth)
        return json.loads(data.decode("utf-8"))

    def make_busy_orch(self, engine: str, *, runner: bool = True, orch_intake: bool = True) -> pathlib.Path:
        settings_path = self.data / "settings.json"
        settings_path.write_text(json.dumps({"orch_intake": orch_intake, "local_runs_max": 4}), encoding="utf-8")
        steer_dir = pathlib.Path(tempfile.mkdtemp(dir=self.data, prefix=f"steer-{engine}-"))
        proc = self.spawn_idle_proc()
        with self.store.lock:
            self.store.state["messages"] = [
                {"id": "round1", "thread": "ORCH", "text": "Review round (board, 10:00): check all threads",
                 "at": self.store.now(), "state": "running", "by_orch": True, "event": True,
                 "auto": True, "orch_kind": "review-round"}
            ]
            self.store.state["threads"]["ORCH"] = {
                "id": "ORCH", "title": "orchestrator", "goal": "oversee", "cwd": str(self.data),
                "driver": "board", "status": "working", "run": "running", "runId": "r-main",
                "engine": engine, "mode": "default", "allowed": [], "steering": runner,
                "pid": proc.pid,
                **({"runner": True, "runnerEngine": engine, "steerDir": str(steer_dir),
                    "stopFile": str(steer_dir / "stop")} if runner else {"runner": False}),
            }
            self.store.procs["ORCH"] = proc
        if engine == "claude":
            # A real main run performs this capability probe before becoming busy.
            self.assertEqual(self.agents.engines.get("claude").version(), (2, 1, 300))
        return steer_dir


class BusyOrchImmediateRoutingTests(RealBoardHTTPBase):
    """Real HTTP /api/send tests on busy ORCH across codex, antigravity, pi, and claude."""

    def test_user_message_auto_steers_immediately_across_non_claude_engines_even_in_background_mode(self) -> None:
        for background in (False, True):
            self.store.background = background
            for engine in ("codex", "antigravity", "pi"):
                for by_val in ("user", "you"):
                    with self.subTest(background=background, engine=engine, by=by_val):
                        steer_dir = self.make_busy_orch(engine, runner=True)
                        resp = self.api_post("/api/send", {
                            "thread": "ORCH",
                            "text": f"Status on T908 ({engine}/{by_val})?",
                            "by": by_val,
                            "via": "typed",
                        })
                        self.assertTrue(resp.get("ok"))
                        self.assertTrue(resp.get("steered"), f"expected immediate steer on {engine}: {resp}")
                        mid = resp["id"]
                        msg = next(m for m in self.store.state["messages"] if m["id"] == mid)
                        self.assertEqual(msg["state"], "steering")
                        steer_file = steer_dir / f"{mid}.json"
                        self.assertTrue(steer_file.is_file(), f"missing steer file for {engine}")
                        payload = json.loads(steer_file.read_text(encoding="utf-8"))
                        self.assertEqual(payload["id"], mid)
                        self.assertIn("The user wrote to you while you work", payload["text"])
                        self.assertIn(f"Status on T908 ({engine}/{by_val})?", payload["text"])

    def test_busy_claude_orch_answers_before_default_intake_settle(self) -> None:
        # With orch_intake enabled (default): immediate parallel intake routing
        self.store.background = True
        steer_dir = self.make_busy_orch("claude", runner=True, orch_intake=True)
        resp = self.api_post("/api/send", {"thread": "ORCH", "text": "Dispatch task A", "by": "user", "via": "typed"})
        self.assertTrue(resp.get("ok"))
        self.assertTrue(resp.get("intake"), resp)
        self.assertEqual(list(steer_dir.glob("*.json")), [])

        self.assertEqual(resp["settle_s"], 0)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            with self.store.lock:
                msg = next(m for m in self.store.state["messages"] if m["id"] == resp["id"])
                if msg["state"] == "answered":
                    break
            time.sleep(0.05)
        self.assertEqual(msg["state"], "answered")
        self.assertIn("answered", msg["answer"])
        self.assertTrue(msg.get("intakeNow"), msg)
        self.assertFalse(msg.get("now"), "the intake wake must not reorder ORCH's main queue")
        self.assertEqual(self.store.state["threads"]["ORCH"]["run"], "running")

    def test_busy_claude_orch_steers_when_intake_disabled(self) -> None:
        self.store.background = True
        steer_dir2 = self.make_busy_orch("claude", runner=True, orch_intake=False)
        resp2 = self.api_post("/api/send", {"thread": "ORCH", "text": "Dispatch task B", "by": "user", "via": "typed"})
        self.assertTrue(resp2.get("ok"))
        self.assertTrue(resp2.get("steered"), resp2)
        self.assertTrue((steer_dir2 / f"{resp2['id']}.json").is_file())

    def test_internal_events_and_agent_notes_never_auto_steer_on_busy_orch(self) -> None:
        for engine in ("codex", "antigravity", "pi", "claude"):
            with self.subTest(engine=engine):
                steer_dir = self.make_busy_orch(engine, runner=True, orch_intake=False)
                ev = self.threads.enqueue(
                    "ORCH", "Events (board, 10:00): T01 finished",
                    event=True, by_orch=True, orch_kind="events",
                )
                rd = self.threads.enqueue(
                    "ORCH", "Review round (board, 10:05): review open threads",
                    event=True, auto=True, by_orch=True, orch_kind="review-round",
                )
                self.assertIsNotNone(ev)
                self.assertIsNotNone(rd)
                assert ev is not None and rd is not None
                self.assertEqual(ev["state"], "queued")
                self.assertEqual(rd["state"], "queued")
                self.assertEqual(list(steer_dir.glob("*.json")), [])

                # Unauthenticated agent/thread HTTP POST to /api/send gets from_agent=True -> never auto-steered
                agent_resp = self.api_post(
                    "/api/send",
                    {"thread": "ORCH", "text": "Thread T07 status note"},
                    auth=False,
                )
                self.assertTrue(agent_resp.get("ok"))
                self.assertIsNone(agent_resp.get("steered"))
                agent_msg = next(m for m in self.store.state["messages"] if m["id"] == agent_resp["id"])
                self.assertTrue(agent_msg.get("from_agent"))
                self.assertEqual(agent_msg["state"], "queued")
                self.assertEqual(list(steer_dir.glob("*.json")), [])

        self.assertTrue(self.steer.is_user_message({"thread": "ORCH", "text": "hello"}))
        self.assertTrue(self.steer.is_user_message({"thread": "ORCH", "text": "hello", "relay": "claude"}))
        for flag in ("by_orch", "event", "orch_kind", "from_agent", "from_thread", "compact", "review", "auto", "stop_order"):
            self.assertFalse(self.steer.is_user_message({"thread": "ORCH", "text": "x", flag: True}), flag)

    def test_non_steerable_non_claude_orch_runs_real_parallel_intake_process(self) -> None:
        # When ORCH runs codex without a steerable runner (e.g. codex exec), real user messages
        # still never sit queued behind a 30-minute round: they route to parallel fresh intake.
        self.make_busy_orch("codex", runner=False, orch_intake=True)
        resp = self.api_post("/api/send", {"thread": "ORCH", "text": "Answer me during review round", "by": "user", "via": "typed"})
        self.assertTrue(resp.get("ok"))
        self.assertTrue(resp.get("intake"), resp)
        mid = resp["id"]
        self.assertEqual(resp["settle_s"], 0)
        with self.store.lock:
            msg = next(m for m in self.store.state["messages"] if m["id"] == mid)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            with self.store.lock:
                state = msg["state"]
                answer = msg.get("answer") or ""
            alive = [th for th in threading.enumerate() if th.name.startswith("intake-read-")]
            if state == "answered" and not alive:
                break
            time.sleep(0.05)
        self.assertEqual(msg["state"], "answered")
        self.assertIn("answered in intake", answer)
        self.assertIsNone(self.intake.running())


class ClosingLineFormatRecoveryTests(RealBoardHTTPBase):
    """Zero-mock 1-turn closing-line format recovery tests against real decisions + textrules + store."""

    def _setup_thread(self, tid: str, answer: str, *, orch_kind: str = "") -> tuple[dict, dict]:
        # Occupy the single local run slot with a real sleeping process so threads.enqueue queues
        # the reminder cleanly on disk without launching a paid CLI process.
        (self.data / "settings.json").write_text(json.dumps({"local_runs_max": 1}), encoding="utf-8")
        busy = self.spawn_idle_proc()
        with self.store.lock:
            self.store.procs["SLOT_HOLDER"] = busy
            t = {
                "id": tid, "title": "T608 format test", "goal": "ship fix and verify",
                "cwd": str(self.data), "driver": "board", "status": "working", "run": "idle",
                "engine": "codex", "mode": "default", "allowed": [], "decisionRevision": 1,
            }
            m: dict = {
                "id": f"m-{tid}-{len(self.store.state['messages'])}", "thread": tid,
                "text": "Implement the fix and verify.", "at": self.store.now(),
                "startedAt": self.store.now(), "answeredAt": self.store.now(),
                "state": "answered", "answer": answer,
            }
            if orch_kind:
                m["orch_kind"] = orch_kind
            self.store.state["threads"][tid] = t
            self.store.state["messages"].append(m)
        return t, m

    def test_t608_paraphrased_status_complete_gets_one_turn_literal_format_reminder(self) -> None:
        answer = "Implemented the requested change and verified all unit tests pass.\nSTATUS: COMPLETE"
        # Still NOT silently accepted as complete without literal closing lines (preserves T903 invariant)
        self.assertNotEqual(self.textrules.not_finished(answer), "")
        self.assertTrue(self.textrules.closing_format_issue(answer))

        _t, msg = self._setup_thread("T608", answer)
        kind = self.decisions.decide_next("T608", msg, self.textrules.parse_summary(answer))
        self.assertEqual(kind, "closing-format-nudge")

        queued = [m for m in self.store.state["messages"] if m["thread"] == "T608" and m["state"] == "queued"]
        self.assertEqual(len(queued), 1)
        reminder = queued[0]
        self.assertEqual(reminder.get("orch_kind"), "closing-format-nudge")
        self.assertTrue(reminder.get("by_orch") and reminder.get("auto"))
        for label in ("DONE:", "LEFT:", "NEEDS YOU:", "GOAL REACHED:"):
            self.assertIn(label, reminder["text"])
        self.assertIn("Do not redo work", reminder["text"])

        # Logged in decisions.jsonl as a rule decision (no engine call, no review bounce)
        rows = [json.loads(ln) for ln in self.store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertTrue(any(r.get("thread") == "T608" and r.get("decision") == "closing-format-nudge" for r in rows))

        # Turn 2: agent answers the 1-turn reminder with literal closing lines -> ready to complete!
        recovered = (
            "DONE: Implemented the change and verified all unit tests pass\n"
            "LEFT: nothing\n"
            "NEEDS YOU: nothing\n"
            "GOAL REACHED: yes\n"
            "CHECKPOINT: none"
        )
        self.assertEqual(self.textrules.not_finished(recovered), "")
        self.assertEqual(self.textrules.closing_format_issue(recovered), "")
        with self.store.lock:
            reminder.update(state="answered", answer=recovered, answeredAt=self.store.now())
        summ = self.textrules.parse_summary(recovered)
        prompt = self.decisions.engine_prompt("T608", self.store.state["threads"]["T608"], reminder, summ,
                                              self.store.state["messages"], rows)
        self.assertIn("complete is available", prompt)
        self.assertEqual(self.decisions.default_step(reminder, summ)[0], "complete")

    def test_other_paraphrased_and_partial_closing_forms_trigger_reminder_once_only(self) -> None:
        cases = (
            "**Final Status:** Done",
            "All work finished.\nREMAINING WORK: none",
            "All requested changes are implemented and verified.",
            "Implementation is complete.\nDONE: shipped the fix",
            "All built.\nNEEDS YOU: nothing\nGOAL REACHED: yes",
            "Everything is complete and passing.\nLEFT: nothing\nNEEDS YOU: nothing",
        )
        for i, ans in enumerate(cases):
            with self.subTest(ans=ans):
                self.assertTrue(self.textrules.closing_format_issue(ans), ans)
                _t, m = self._setup_thread(f"T70{i}", ans)
                self.assertEqual(self.decisions.decide_next(f"T70{i}", m, self.textrules.parse_summary(ans)),
                                 "closing-format-nudge")

        # Non-looping guardrail: a second paraphrased answer to closing-format-nudge is NOT nudged again
        _t, repeat = self._setup_thread("T799", "STATUS: COMPLETE", orch_kind="closing-format-nudge")
        self.assertEqual(self.decisions.closing_format_nudge_due(repeat), "")

    def test_unfinished_waiting_or_verification_gap_answers_never_get_format_nudge(self) -> None:
        non_cases = (
            "I looked at the code.",
            "I looked at it.\nDONE: looked at it\nLEFT: nothing\nNEEDS YOU: nothing\nCHECKPOINT: none",
            "Waiting for the suite result.",
            "STATUS: INCOMPLETE",
            "STATUS: BLOCKED\nWaiting on credentials.",
            "STATUS: COMPLETE\nREMAINING WORK: run end-to-end tests",
            "STATUS: COMPLETE\nStill open: live migration not run.",
            "STATUS: COMPLETE\nLive integration test was skipped.",
            "STATUS: COMPLETE\nGOAL REACHED: no",
            "STATUS: COMPLETE\nNEEDS YOU: approve production deploy",
            # Already accepted as finished (literal closing lines or T903 paired form)
            "DONE: done\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes",
            "Verified.\nSTATUS: COMPLETE\nREMAINING ORIGINAL WORK: NONE",
        )
        for ans in non_cases:
            with self.subTest(ans=ans):
                self.assertEqual(self.textrules.closing_format_issue(ans), "", ans)

    def test_prompt_rules_require_exact_literal_closing_labels(self) -> None:
        rules = self.prompts.rules()
        self.assertIn("exact literal labels", rules)
        self.assertIn("STATUS: COMPLETE", rules)


if __name__ == "__main__":
    unittest.main()
