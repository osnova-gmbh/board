"""The pre-dispatch scope gate: before /api/threads/new creates a thread for an agent's or a relay's brief, the decision
model (board/decision_models.py, here a fake Jev on a loopback port, over real HTTP) says whether the brief is one
deliverable or bundles several. A bundled or oversized one is answered with 409 and a challenge (challenge_id, reason,
proposed_splits, prompt) and no thread is made; "confirm_bundled": true sends it through; an unavailable, unsure or
unconfigured model lets every brief through (fail open, with a warning in the log). scripts/relay.py prints the challenge.
Run:  uv run pytest -q tests/test_dispatch_scope_gate.py
"""
import http.client
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-scope-gate-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import config, decision_models, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

KEY_ENV = "BOARD_TEST_SCOPE_GATE_KEY"
BUNDLED = ("Do all of this:\n1. Add the export button to the stats page\n2. Rewrite the merge queue retry loop\n"
           "3. Migrate the settings file to the new schema\n4. Document the new relay fields\n" + "Details. " * 60)
FOCUSED = "Fix the off-by-one in the stats page header so the count matches the list. " + "Details. " * 60
MARK = "Rewrite the merge queue"


class FakeJev(BaseHTTPRequestHandler):
    """Jev's wire shape: split when the brief holds MARK, else single. status / confidence are set per test."""

    seen: ClassVar[list[dict[str, Any]]] = []
    status: ClassVar[int] = 200
    confidence: ClassVar[float] = 0.9

    def log_message(self, *a: Any) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        type(self).seen.append(body)
        if type(self).status != 200:
            self.send_response(type(self).status)
            self.end_headers()
            return
        qid = next(iter(body["questions"]))
        choice = "split" if MARK in json.dumps(body["state"]) else "single"
        other = "single" if choice == "split" else "split"
        conf = type(self).confidence
        out = json.dumps({"model": body["model"], "answers": {qid: {
            "type": "choice", "choice": choice, "probabilities": {choice: conf, other: 1 - conf}, "confidence": conf}}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class Scripted:
    """A DecisionModelProvider stand-in for the unit tests: answers as told, records the request, may raise."""
    name = "scripted"

    def __init__(self, choice="split", error="", confidence=0.9, raises=False):
        self.result = decision_models.DecisionResult(choice=choice, provider="scripted", confidence=confidence,
                                                     escalate=confidence < 0.55, error=error)
        self.raises, self.requests = raises, []

    def decide(self, request):
        self.requests.append(request)
        if self.raises:
            raise RuntimeError("boom")
        return self.result


class ScopeCheck(unittest.TestCase):
    def test_a_split_answer_becomes_the_challenge_with_the_briefs_own_list_as_splits(self):
        prov = Scripted()
        out = decision_models.scope_check("bundle", BUNDLED, provider=prov)
        self.assertTrue(out["needs_confirmation"])
        self.assertEqual(len(out["proposed_splits"]), 4)
        self.assertTrue(out["proposed_splits"][0].startswith("Add the export button"))
        self.assertIn("confirm_bundled=true", out["prompt"])
        self.assertIn("Do you really want to dispatch this as one thread?", out["prompt"])
        self.assertTrue(out["reason"])
        self.assertEqual(out["challenge_id"], decision_models.challenge_id("bundle", BUNDLED))
        self.assertEqual(len(prov.requests), 1)
        self.assertEqual(set(prov.requests[0].options), {"single", "split"})

    def test_single_low_confidence_short_and_unconfigured_all_let_the_brief_through(self):
        self.assertIsNone(decision_models.scope_check("t", BUNDLED, provider=Scripted("single")))
        self.assertIsNone(decision_models.scope_check("t", BUNDLED, provider=Scripted("split", confidence=0.2)))
        short = Scripted()
        self.assertIsNone(decision_models.scope_check("t", "1. a\n2. b", provider=short))
        self.assertEqual(short.requests, [], "a short brief never reaches the model")
        self.assertIsNone(decision_models.scope_check("t", BUNDLED, settings={}))
        self.assertIsNone(decision_models.scope_check("t", BUNDLED, settings={"decision_model": {"enabled": False}}))

    def test_a_failing_provider_fails_open_with_a_warning_and_never_raises(self):
        for prov in (Scripted("", error="HTTP 500"), Scripted(raises=True)):
            with self.assertLogs("board.decision_models.scope", "WARNING") as logs:
                self.assertIsNone(decision_models.scope_check("t", BUNDLED, provider=prov))
            self.assertIn("scope gate skipped", logs.output[0])

    def test_a_brief_with_no_list_still_gets_a_challenge_with_no_splits(self):
        out = decision_models.scope_check("t", "Please do everything. " * 40, provider=Scripted())
        self.assertEqual(out["proposed_splits"], [])

    def test_the_challenge_id_is_stable_per_brief_and_differs_between_briefs(self):
        self.assertEqual(decision_models.challenge_id("a", "x"), decision_models.challenge_id(" a ", "x "))
        self.assertNotEqual(decision_models.challenge_id("a", "x"), decision_models.challenge_id("a", "y"))

    def test_the_gate_caps_the_providers_timeout_and_is_safe_from_many_threads(self):
        cfg = {"decision_model": {"enabled": True, "backend": "jev", "consent": True, "timeout_s": 60,
                                  "secret_ref": f"env://{KEY_ENV}", "base_url": "http://127.0.0.1:9/v1"}}
        providers, errors = [], []

        def grab():
            try:
                providers.append(decision_models._scope_provider_for(cfg))
            except Exception as exc:          # pragma: no cover - the assertion below reports it
                errors.append(exc)
        workers = [threading.Thread(target=grab) for _ in range(8)]
        [w.start() for w in workers]
        [w.join() for w in workers]
        self.assertEqual(errors, [])
        self.assertTrue(all(p is not None for p in providers))
        self.assertLessEqual(providers[0].timeout_s, decision_models.SCOPE_TIMEOUT_S)


class Route(unittest.TestCase):
    """/api/threads/new, live, as an agent's call, with the decision model a fake Jev over HTTP."""

    @classmethod
    def setUpClass(cls):
        from board import app, web
        cls.web = web
        cls.srv = app.Server(("127.0.0.1", 0), web.H)
        cls.port = cls.srv.server_port
        cls.host = f"127.0.0.1:{cls.port}"
        web.HOSTS.add(cls.host)
        web.ORIGINS.add("http://" + cls.host)
        threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.web.HOSTS.discard(cls.host)
        cls.web.ORIGINS.discard("http://" + cls.host)

    def setUp(self):
        store.state["threads"], store.state["messages"] = {}, []
        FakeJev.seen, FakeJev.status, FakeJev.confidence = [], 200, 0.9
        self.jev = ThreadingHTTPServer(("127.0.0.1", 0), FakeJev)
        threading.Thread(target=self.jev.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.jev.server_close)
        self.addCleanup(self.jev.shutdown)
        os.environ[KEY_ENV] = "test-key-not-a-secret"
        self.addCleanup(os.environ.pop, KEY_ENV, None)
        self.configure(True)
        self.addCleanup(lambda: pathlib.Path(config.SETTINGS_FILE).unlink(missing_ok=True))
        sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
        import stand_in                               # the stand-in CLIs: no real one, no paid call
        fake = stand_in.make_claude(pathlib.Path(tempfile.mkdtemp(prefix="bin-", dir=TMP)))
        for p in (mock.patch.object(config, "CLAUDE", fake),
                  mock.patch.object(self.web.agents, "engine_missing", return_value=""),
                  mock.patch.object(self.web.threads.runs, "start_run"), mock.patch.object(store, "save_and_push"),
                  mock.patch.object(store, "log_decision"),
                  mock.patch.object(self.web.H, "_page_or_supervisor", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def configure(self, enabled, url=None):
        block = {"enabled": enabled, "backend": "jev", "consent": True, "secret_ref": f"env://{KEY_ENV}",
                 "base_url": url or f"http://127.0.0.1:{self.jev.server_port}/v1", "min_confidence": 0.55}
        pathlib.Path(config.SETTINGS_FILE).write_text(json.dumps({"decision_model": block}), encoding="utf-8")
        decision_models._scope_provider = None

    def brief(self, text, **kw):
        return {"title": "a brief", "first_message": text, "engine": "claude", "size": "small", "cloud": False,
                "cwd": str(TMP), **kw}

    def post(self, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            conn.request("POST", "/api/threads/new", body=json.dumps(body).encode(),
                         headers={"Content-Type": "application/json", "Origin": "http://" + self.host})
            r = conn.getresponse()
            return r.status, json.loads(r.read() or b"{}")
        finally:
            conn.close()

    def test_a_bundled_brief_is_challenged_and_no_thread_is_made(self):
        code, out = self.post(self.brief(BUNDLED))
        self.assertEqual(code, 409, out)
        self.assertTrue(out["needs_confirmation"])
        self.assertEqual(len(out["challenge_id"]), 12)
        self.assertEqual(len(out["proposed_splits"]), 4)
        self.assertIn("confirm_bundled=true", out["prompt"])
        self.assertIn("reason", out)
        self.assertEqual(store.state["threads"], {})
        self.assertEqual(len(FakeJev.seen), 1)
        self.assertEqual(FakeJev.seen[0]["model"], decision_models.JEV_MODEL)

    def test_confirm_bundled_sends_the_same_brief_through_without_asking_the_model(self):
        code, out = self.post(self.brief(BUNDLED, confirm_bundled=True))
        self.assertEqual(code, 200, out)
        self.assertIn(out["thread"], store.state["threads"])
        self.assertEqual(FakeJev.seen, [])

    def test_a_focused_brief_and_a_short_one_are_not_challenged(self):
        code, out = self.post(self.brief(FOCUSED))
        self.assertEqual(code, 200, out)
        self.assertEqual(len(FakeJev.seen), 1)
        code, out = self.post(self.brief("1. " + MARK + "\n2. other"))
        self.assertEqual(code, 200, out)
        self.assertEqual(len(FakeJev.seen), 1, "a short brief is not sent to the model")

    def test_an_unsure_model_does_not_block(self):
        FakeJev.confidence = 0.3
        code, out = self.post(self.brief(BUNDLED))
        self.assertEqual(code, 200, out)

    def test_an_unavailable_model_fails_open_with_a_warning(self):
        FakeJev.status = 500
        with self.assertLogs("board.decision_models.scope", "WARNING") as logs:
            code, out = self.post(self.brief(BUNDLED))
        self.assertEqual(code, 200, out)
        self.assertIn("scope gate skipped", logs.output[0])
        self.jev.shutdown()
        self.jev.server_close()                        # now nothing listens at all
        with self.assertLogs("board.decision_models.scope", "WARNING"):
            code, out = self.post(self.brief(BUNDLED))
        self.assertEqual(code, 200, out)

    def test_no_model_configured_changes_nothing(self):
        self.configure(False)
        code, out = self.post(self.brief(BUNDLED))
        self.assertEqual(code, 200, out)
        self.assertEqual(FakeJev.seen, [])

    def test_confirm_bundled_must_be_a_boolean(self):
        code, out = self.post(self.brief(BUNDLED, confirm_bundled="yes"))
        self.assertEqual(code, 400)
        self.assertIn("confirm_bundled", out["error"])


class RelayNotice(unittest.TestCase):
    def test_the_relay_prints_the_challenge_and_exits_3(self):
        spec = importlib.util.spec_from_file_location("relay_script", HERE / "scripts" / "relay.py")
        relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(relay)
        challenge = decision_models.scope_check("t", BUNDLED, provider=Scripted())
        text = relay.challenge_notice(json.dumps({"error": challenge["prompt"], **challenge}))
        self.assertIn("NEEDS CONFIRMATION", text)
        self.assertIn("1. Add the export button", text)
        self.assertIn(challenge["challenge_id"], text)
        self.assertIn("confirm_bundled=true", text)
        self.assertEqual(relay.challenge_notice(json.dumps({"error": "no"})), "")
        self.assertEqual(relay.challenge_notice("not json"), "")

    def test_a_409_from_a_live_board_exits_3_with_the_notice_on_stderr(self):
        import subprocess

        class Board(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                out = json.dumps({"error": "p", "needs_confirmation": True, "challenge_id": "abc", "reason": "too big",
                                  "proposed_splits": ["one", "two"], "prompt": "Split it."}).encode()
                self.send_response(409)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Board)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        data = TMP / "relay-data"
        (data / "runtime").mkdir(parents=True, exist_ok=True)
        (data / "runtime" / "relay-key").write_text("k", encoding="utf-8")
        run = subprocess.run([sys.executable, "-I", str(HERE / "scripts" / "relay.py"), "--port", str(srv.server_port),
                              "--data", str(data), "post", "/api/threads/new", "{}"], capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 3, run.stderr)
        self.assertIn("NEEDS CONFIRMATION", run.stderr)
        self.assertIn("2. two", run.stderr)


if __name__ == "__main__":
    unittest.main()
