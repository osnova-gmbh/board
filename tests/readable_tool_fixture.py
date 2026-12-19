"""Synthetic Codex hook -> real bridge -> isolated HTTP handler -> policy/card -> hook.

No reviewer, model, captured task or native protocol trial is executed. Card decisions are
explicit test actions; these tests prove transport and approval enforcement, not model judgement.
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))


class ReadableToolFixture(unittest.TestCase):
    def setUp(self):
        self.data = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(prefix="board-readable-tool-")))
        self.enterContext(mock.patch.dict(os.environ, BOARD_DATA=str(self.data), BOARD_POLICY="strict",
                                         BOARD_SETTINGS=str(self.data / "settings.json"),
                                         BOARD_AUTHORITY=str(self.data / "authority.md")))
        old = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "board" or k.startswith("board.")}
        self.addCleanup(sys.modules.update, old)
        self.addCleanup(self.detach_board)
        from board import agents, config, permissions, policy, steps, store, web
        self.agents, self.permissions, self.policy, self.steps, self.store = agents, permissions, policy, steps, store
        self.assertEqual(config.DATA, self.data)
        self.thread = {"id": "TEST", "title": "Inspect synthetic evidence", "goal": "Read-only local inspection",
                       "cwd": str(self.data), "driver": "board", "run": "running", "runId": "synthetic",
                       "pid": os.getpid(), "allowed": [], "mode": "default"}
        store.state.update(threads={"TEST": self.thread}, messages=[], permissions=[])
        self.responses = []
        responses = self.responses
        class Handler(web.H):
            def send_response(self, code, message=None):
                responses.append((self.path.split("?", 1)[0], code))
                super().send_response(code, message)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.server.server_close)
        port = self.server.server_port
        host, origin = f"127.0.0.1:{port}", f"http://127.0.0.1:{port}"
        web.HOSTS.add(host); web.ORIGINS.add(origin)
        self.addCleanup(web.HOSTS.discard, host); self.addCleanup(web.ORIGINS.discard, origin)
        worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, kwargs={"poll_interval": 0.02})
        worker.start()
        self.addCleanup(worker.join); self.addCleanup(self.server.shutdown)
        self.spec = json.loads(agents.pi_gate("TEST", "synthetic")["BOARD_PI_GATE"])
        self.spec["rules"]["port"] = port
        self.spec["rules"]["card_wait"] = 15
        (self.data / "runs/TEST-synthetic").mkdir(parents=True, exist_ok=True)

    @staticmethod
    def detach_board():
        for key in list(sys.modules):
            if key == "board" or key.startswith("board."):
                sys.modules.pop(key)

    def launch_gate(self, args, tool="collaborationspawn_agent"):
        event = {"tool_name": tool, "tool_input": args, "cwd": str(self.data)}
        proc = subprocess.Popen([*self.spec["argv"], "--codex"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                env=dict(os.environ, BOARD_PI_GATE=json.dumps(self.spec)))
        def finish():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)
        self.addCleanup(finish)
        proc.stdin.write(json.dumps(event, ensure_ascii=True)); proc.stdin.close(); proc.stdin = None
        return proc

    def start_gate(self, args, tool="collaborationspawn_agent"):
        proc = self.launch_gate(args, tool)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with self.store.lock:
                cards = list(self.store.state["permissions"])
            if cards:
                return proc, cards[-1]
            if proc.poll() is not None:
                self.fail(f"gate exited without a question: {proc.communicate()}")
            time.sleep(0.02)
        self.fail("real bridge did not reach isolated server")

    def answer(self, proc, card, allow):
        with self.store.lock:
            card.update(state="allowed" if allow else "denied", by="user", message="synthetic test decision")
            self.permissions.card_answered(card, allow)
            self.permissions.answer_file(card, allow, card["message"])
        stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, stderr)
        return stdout

    def capture_decisions(self):
        from board import decider
        seen = []
        def capture(prompt, cwd):
            seen.append((prompt, cwd, threading.current_thread()))
            return "STEP: deny\nREASON: Synthetic decision boundary; no task may execute.\nSAY: Leave it blocked.", {}
        self.enterContext(mock.patch.object(decider, "ENGINE", capture))
        def finish_decisions():
            # The hook answer precedes the final persistence write; finish it before deleting BOARD_DATA.
            for _prompt, _cwd, worker in seen:
                worker.join(timeout=10)
                self.assertFalse(worker.is_alive(), "synthetic decision thread did not finish")
        self.addCleanup(finish_decisions)
        return seen

    def assert_prompt_arguments(self, prompt, args):
        step = prompt.split("THE STEP the agent wants to take now (", 1)[1]
        start = step.index("\n<<UNTRUSTED ") + 1
        opening, rest = step[start:].split("\n", 1)
        marker = opening.removeprefix("<<UNTRUSTED ").removesuffix(">>")
        body, _tail = rest.split(f"\n<<END {marker}>>", 1)
        self.assertEqual(json.loads(body), args, "complete effective arguments must survive prompt sanitization")

    def finish_blocked(self, proc):
        # Older code may leave a strict-policy card; explicitly deny that synthetic proposal before asserting.
        deadline = time.monotonic() + 10
        while proc.poll() is None and time.monotonic() < deadline:
            with self.store.lock:
                waiting = next((p for p in self.store.state["permissions"] if p.get("state") == "waiting"), None)
            if waiting:
                return self.answer(proc, waiting, False)
            time.sleep(0.02)
        stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, stderr)
        return stdout

