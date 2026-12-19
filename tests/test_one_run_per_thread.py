"""Real admission races, provider processes, queued work and cancellation."""
from concurrent.futures import ThreadPoolExecutor
import json
import time

from fixtures.continuity.stand_in import make_claude
from http_board import HTTPBoard


class OneRun(HTTPBoard):
    def prepare_environment(self, env):
        self.calls = self.data / "provider/calls.jsonl"
        ctl = self.data / "provider.json"
        ctl.write_text(json.dumps({"dir": str(self.calls.parent)}), encoding="utf-8")
        env.update(BOARD_CLAUDE=make_claude(self.data / "bin"), FAKE_CLAUDE_CTL=str(ctl),
                   BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0")

    def prepare_seed(self, seed):
        thread = seed["threads"]["T5"]
        thread.pop("hold")
        thread.update(engine="claude", kind="probe", runId="new")

    def until(self, read, predicate):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            value = read()
            if predicate(value):
                return value
            time.sleep(0.05)
        self.fail(f"condition did not become true; last value: {value}")

    def provider_runs(self):
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()
                if json.loads(line)["kind"] == "run"] if self.calls.exists() else []

    def send(self, key):
        _, raw = self.request("/api/send", {"thread": "T5", "text": f"Inspect this FAKE-SLOW 120. {key}", "via": "typed", "request_id": key}, bearer=True)
        return json.loads(raw)

    def test_concurrent_requests_start_one_real_process_and_queue_the_other(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.send, ("first", "second")))
        self.assertEqual(len({result["id"] for result in results}), 2)
        records = self.until(self.provider_runs, lambda records: len(records) >= 1)
        self.assertEqual(len(records), 1)
        saved = self.snapshot()
        messages = [m for m in saved["messages"] if m["thread"] == "T5"]
        self.assertEqual(sorted(m["state"] for m in messages), ["queued", "running"])
        self.assertEqual(saved["threads"]["T5"]["run"], "running")
        self.assertTrue(saved["threads"]["T5"]["pid"])
        self.assertTrue(self.evaluate('from board import peers; print(json.dumps(peers.started(int(sys.argv[2])) is not None))',
                                     saved["threads"]["T5"]["pid"]))
        # The production hold cancels this process and prevents queued work from restarting it.
        self.request("/api/threads/hold", {"thread": "T5", "why": "stop this work", "stop": True})
        saved = self.until(self.snapshot, lambda state: state["threads"]["T5"]["run"] != "running")
        self.assertEqual(saved["threads"]["T5"]["hold"]["by"], "user")
        self.assertFalse(any(m["state"] == "running" for m in saved["messages"]))
        self.assertEqual(len(self.provider_runs()), 1)

    def test_request_identity_replay_admits_only_once_while_busy(self):
        first = self.send("same-request")
        self.until(self.provider_runs, bool)
        second = self.send("same-request")
        self.assertEqual(first["id"], second["id"])
        saved = self.snapshot()
        self.assertEqual(len(saved["messages"]), 1)
        self.assertEqual(len(self.provider_runs()), 1)

    def test_real_live_pid_survives_reload_and_stale_identity_is_not_current(self):
        self.send("live-process")
        self.until(self.provider_runs, bool)
        current = self.snapshot()["threads"]["T5"]
        result = self.evaluate('from board import runs, store; '
                               'print(json.dumps([runs.live_run("T5"), runs.is_current("T5", int(sys.argv[2]), sys.argv[3]), '
                               'runs.is_current("T5", int(sys.argv[2]), "old"), runs.is_current("T5", 0, "old")]))',
                               current["pid"], current["runId"])
        self.assertEqual(result, [True, True, False, True])
