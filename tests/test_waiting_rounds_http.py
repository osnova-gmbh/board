"""Waiting classification and ignored ORCH replies through real HTTP, queues and disk."""
import http.cookiejar
import http.server
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-waiting-http-"))
os.environ["BOARD_DATA"] = str(TMP)
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[name]
from board import config, rounds, store, web
assert config.DATA == TMP


class WaitingRoundHTTP(unittest.TestCase):
    def test_real_queue_resurfaces_three_replies_then_escalates_and_persists(self):
        now = store.now()
        base = {"status": "need", "driver": "board", "run": "idle", "updated": now, "needs": ""}
        store.state.clear()
        store.state.update({"threads": {
            # The real enqueue path holds delivery at a probe, so no external agent is launched.
            "ORCH": {**base, "id": "ORCH", "waitingProbe": "provider-fixture"},
            "H": {**base, "id": "H", "handoff": {"item": "finish deployment", "at": now},
                  "parked": {"on": "orchestrator", "note": "finish deployment"}},
            "U": {**base, "id": "U", "hold": {"by": "user", "why": "stop all agents"}},
            "W": {**base, "id": "W", "waitFor": {"text": "CI finishes"}},
            "S": {**base, "id": "S", "startWhen": {"text": "later"}},
            "N": {**base, "id": "N"},
            "D": {**base, "id": "D", "status": "done"},
        }, "messages": [{"principal": "user", "id": "closed-answer", "thread": "D", "state": "answered", "at": now,
                          "answeredAt": now, "answer": "closed just now"}], "permissions": []})
        store.procs.clear()
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        old_port, old_hosts = config.PORT, web.HOSTS
        config.PORT = server.server_port
        web.HOSTS = {f"127.0.0.1:{server.server_port}"}
        worker.start()
        url = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def get_state():
            with opener.open(url + "/api/state", timeout=5) as response:
                self.assertEqual(response.status, 200)
                return json.load(response)

        try:
            with opener.open(url + "/login", timeout=5) as response:
                self.assertEqual(response.status, 200)
            view = get_state()
            self.assertEqual({tid: t["tab"] for tid, t in view["threads"].items() if tid != "ORCH"},
                             {"H": "waiting", "U": "paused", "W": "waiting", "S": "waiting", "N": "need", "D": "done"})
            self.assertFalse(any(m["thread"] == "D" for m in view["messages"]))
            for attempt in range(3):
                sent = rounds.run_round(time.time() + attempt * 1200, force=True)
                self.assertIn("still unresolved", sent)
                queued = [m for m in get_state()["messages"] if m["thread"] == "ORCH" and m["state"] == "queued"]
                self.assertEqual(len(queued), 1)
                self.assertIn("handoff", get_state()["threads"]["H"])
                with store.lock:
                    msg = next(m for m in store.state["messages"] if m["id"] == queued[0]["id"])
                    # Supply an external provider reply; enqueue, rounds, persistence and HTTP are real.
                    msg.update(state="answered", answer="I have not acted on the deployment.", answeredAt=store.now(), summary={})
                store.save_and_push()
                store.flush()
            original_attention = rounds.attention

            def orch_starts_during_attention(*args, **kwargs):
                with store.lock:
                    store.state["threads"]["ORCH"]["run"] = "running"
                return original_attention(*args, **kwargs)

            rounds.attention = orch_starts_during_attention
            try:
                self.assertIsNone(rounds.run_round(time.time() + 3600, force=True))
            finally:
                rounds.attention = original_attention
            # Read disk directly: flushing here would itself save and hide a missed persist.
            saved = store.load()["threads"]["H"]
            self.assertEqual(saved["lastDecision"]["kind"], "ask-user")
            self.assertNotIn("handoff", saved)
            with store.lock:
                store.state["threads"]["ORCH"]["run"] = "idle"
            view = get_state()["threads"]["H"]
            self.assertEqual(view["tab"], "need")
            self.assertNotIn("handoff", view)
            self.assertNotIn("parked", view)
            self.assertIn("three review rounds", view["needs"])
            self.assertNotIn("H", rounds.box()["seen"])
            self.assertIsNone(rounds.run_round(time.time() + 4800, force=True))
            store.flush()
            saved = store.load()["threads"]["H"]
            self.assertEqual(saved["lastDecision"]["kind"], "ask-user")
            self.assertNotIn("handoff", saved)
        finally:
            server.shutdown()
            worker.join(timeout=5)
            server.server_close()
            config.PORT, web.HOSTS = old_port, old_hosts
            store.flush()
