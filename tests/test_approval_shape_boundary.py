"""Malformed envelopes and bounded sizing through real isolated HTTP, file and decision boundaries."""
import http.client
import json
import pathlib
import sys
import tracemalloc
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from readable_tool_fixture import ReadableToolFixture


class ApprovalShapeBoundary(ReadableToolFixture):
    def request(self, number, tool, value):
        return {"id": f"{number:012x}", "thread": "TEST", "run": "synthetic", "tool": tool,
                "input": value, "proof_sha256": "0" * 64}

    def malformed(self):
        return [(tool, {}) for tool in (None, False, 7, [], {"bad": "PRIVATE_INPUT_SENTINEL"})] + [
            ("synthetic_tool", value) for value in (None, False, 0, [], "PRIVATE_INPUT_SENTINEL")]

    def test_http_rejects_malformed_shapes_without_persisting_them(self):
        for number, (tool, value) in enumerate(self.malformed(), 1):
            with self.subTest(tool_type=type(tool).__name__, input_type=type(value).__name__):
                conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
                try:
                    conn.request("POST", "/api/perm/ask", body=json.dumps(self.request(number, tool, value)),
                                 headers={"Content-Type": "application/json",
                                          "Origin": f"http://127.0.0.1:{self.server.server_port}"})
                    response = conn.getresponse()
                    body = json.loads(response.read())
                finally:
                    conn.close()
                self.assertEqual(response.status, 400)
                self.assertIn("must be", body["error"])
                self.assertEqual(self.store.state["permissions"], [])
                self.assertEqual(self.permissions.take_request(self.request(number, tool, value)), "")

    def test_file_bridge_denies_bad_shapes_and_removes_pending_data(self):
        from board import config
        self.permissions.FILE_BRIDGE_RUNS.add("synthetic")
        self.addCleanup(self.permissions.FILE_BRIDGE_RUNS.discard, "synthetic")
        for number, (tool, value) in enumerate(self.malformed(), 1):
            with self.subTest(tool_type=type(tool).__name__, input_type=type(value).__name__):
                req = self.request(number, tool, value)
                req.pop("proof_sha256")
                pending = config.PENDING / f"{req['id']}.json"
                pending.write_text(json.dumps(req), encoding="utf-8")
                self.assertEqual(self.permissions.take(pending), "deny")
                self.assertFalse(pending.exists())
                answer = json.loads((config.DECISIONS / pending.name).read_text(encoding="utf-8"))
                self.assertFalse(answer["allow"])
                self.assertIn("must be", answer["message"])
                self.assertEqual(self.store.state["permissions"], [])

    def test_resume_redacts_invalid_shapes_and_logs_only_bounded_denials(self):
        from board import decider
        engine = self.enterContext(mock.patch.object(decider, "ENGINE", return_value=("STEP: allow", {})))
        for number, (tool, value) in enumerate(self.malformed(), 1):
            with self.subTest(tool_type=type(tool).__name__, input_type=type(value).__name__):
                req = self.request(number, tool, value)
                req.update(state="deciding", policy={"classes": ["flagged-step"]})
                self.store.state["permissions"] = [req]
                self.steps._decide(req["id"])
                self.assertEqual(req["state"], "denied")
                self.assertIsInstance(req["tool"], str)
                self.assertEqual(req["input"], {})
                self.assertTrue(req["inputIncomplete"])
        self.assertEqual(engine.call_count, 0)
        saved = self.store.board_store().read_state()["permissions"][0]
        self.assertEqual(saved["input"], {})
        entries = [json.loads(row) for row in self.store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), len(self.malformed()))
        self.assertTrue(all(row["verdict"] == "deny" and row["source"] == "input limit" for row in entries))
        self.assertNotIn("PRIVATE_INPUT_SENTINEL", json.dumps(entries))
        self.assertFalse(self.thread.get("goAheads"))

    def test_nested_json_sizing_stops_without_allocating_the_pretty_expansion(self):
        value = 0
        for _ in range(650):
            value = {"child": value}
        tracemalloc.start()
        try:
            error = self.permissions.request_limit_error({"tool": "synthetic_tool", "input": value})
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertTrue(error)
        self.assertLess(peak, 512000, "sizing must not allocate the complete indented JSON")
        stdout = self.finish_blocked(self.launch_gate(value, "synthetic_tool"))
        self.assertEqual(json.loads(stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(("/api/perm/ask", 413), self.responses)
        self.assertEqual(self.store.state["permissions"], [])


if __name__ == "__main__":
    unittest.main()
