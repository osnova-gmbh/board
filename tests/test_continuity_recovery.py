"""Subscription-cloud repair and account recovery on isolated, persisted Board state."""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-continuity-recovery-"))
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, continuity, store

assert config.DATA == TMP
config.SETTINGS_FILE = TMP / "settings.json"


def stamp(ahead=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + ahead))


class SubscriptionRecovery(unittest.TestCase):
    def setUp(self):
        config.SETTINGS_FILE.write_text(json.dumps({"continuity": {
            "enabled": True, "wait_minutes": 45,
            "order": {"work": ["antigravity", "codex", "claude", "pi"]},
        }}), encoding="utf-8")
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        store.flush(cache=False)
        self.thread = {"title": "Repair parser", "goal": "Parser checks pass", "engine": "claude",
                       "cloud": True, "cloudProvider": "claude", "cloudSid": "previous-session",
                       "status": "working", "run": "idle", "branch": "fix/parser",
                       "adoptedPr": {"number": 7}}
        self.message = {"id": "repair-message", "thread": "repair", "text": "Repair the parser checks.",
                        "at": store.now(), "state": "failed", "answer": "Usage limit reached"}
        store.state["threads"]["repair"] = self.thread
        store.state["messages"].append(self.message)
        continuity.mark_out({"engine": "antigravity", "kind": "limit", "until": stamp(5 * 86400)})
        self.limit = {"engine": "claude", "kind": "limit", "until": stamp(6 * 86400)}

    def assert_moved(self):
        self.assertEqual((self.thread["engine"], self.thread["cloudProvider"], self.thread["cloud"]),
                         ("codex", "codex", True))
        self.assertNotIn("cloudSid", self.thread)
        self.assertEqual(self.thread["adoptedPr"], {"number": 7})
        self.assertIn("claude ended at its usage limit", self.thread["handoverNote"])
        self.assertIn("fix/parser", self.thread["handoverNote"])
        self.assertEqual((self.message["state"], self.message["failoverFrom"]), ("queued", "claude"))
        self.assertNotIn("answer", self.message)

    def test_cloud_repair_fails_over_with_handover_and_requeued_message(self):
        with store.lock:
            self.assertTrue(continuity.failover("repair", self.thread, self.message, self.limit,
                                                available_cloud={"codex", "claude"}))
        self.assert_moved()
        self.assertTrue(continuity.is_out("claude"))

    def test_cloud_repair_waits_when_no_subscription_cloud_can_take_it(self):
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": stamp(7 * 86400)})
        with store.lock:
            self.assertFalse(continuity.failover("repair", self.thread, self.message, self.limit,
                                                 available_cloud={"codex", "claude"}))
            self.assertEqual(continuity.rehome_one("repair", self.thread, available_cloud={"codex", "claude"}), {})
        self.assertEqual((self.thread["engine"], self.thread["cloudProvider"], self.thread["cloud"]),
                         ("claude", "claude", True))
        self.assertNotIn("handoverNote", self.thread)
        # A healthy account with an unavailable cloud must not fall through to its local CLI either.
        continuity.clear("codex")
        with store.lock:
            self.assertFalse(continuity.failover("repair", self.thread, self.message, self.limit,
                                                 available_cloud={"claude"}))
        self.assertEqual(self.thread["engine"], "claude")

    def test_idle_cloud_repair_with_waiting_message_is_rehomed(self):
        self.message.update(state="queued")
        continuity.mark_out(self.limit)
        with store.lock:
            moved = continuity.rehome_one("repair", self.thread, available_cloud={"codex", "claude"})
        self.assertEqual((moved["engine"], moved["start"]), ("codex", True))
        self.assert_moved()

    def test_non_cloud_repair_stays_on_its_engine(self):
        self.thread.pop("cloud")
        continuity.mark_out(self.limit)
        with store.lock:
            self.assertFalse(continuity.failover("repair", self.thread, self.message, self.limit,
                                                 available_cloud={"codex"}))
            self.assertEqual(continuity.rehome_one("repair", self.thread, available_cloud={"codex"}), {})
        self.assertEqual(self.thread["engine"], "claude")

    def selectors(self):
        return (continuity.next_engine(self.thread, "claude", cloud_only=True, available_cloud={"codex"}),
                continuity.rehome_target(self.thread, "claude", before=stamp(2 * 86400),
                                         cloud_only=True, available_cloud={"codex"}))

    def record_codex_outage(self):
        self.record = {"from": "cloud:codex", "to": "claude", "at": stamp(-3600),
                       "until": stamp(3 * 86400), "kind": "limit"}
        self.thread["failovers"] = [self.record]
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": self.record["until"]})

    def test_account_recovery_clears_thread_exclusion_and_survives_reload(self):
        self.record_codex_outage()
        self.assertEqual(self.selectors(), ("", ("", "")))
        with store.lock:
            self.assertTrue(continuity.clear("codex"))
        self.assertNotIn("codex", store.state["accounts"])
        self.assertTrue(self.record["clearedAt"])
        self.assertEqual(self.selectors(), ("codex", ("codex", "")))
        store.flush(cache=False)
        store.state.clear()
        store.state.update(store.load())
        self.thread = store.state["threads"]["repair"]
        self.assertEqual(self.selectors(), ("codex", ("codex", "")))
        # A later outage still excludes the account despite the earlier proof of recovery.
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": stamp(3 * 86400)})
        self.assertEqual(self.selectors(), ("", ("", "")))

    def test_stale_success_does_not_clear_newer_outage_or_thread_records(self):
        self.record_codex_outage()
        generation = continuity.account_generation("codex")
        continuity.mark_out({"engine": "codex", "kind": "limit", "until": stamp(4 * 86400)})
        with store.lock:
            self.assertFalse(continuity.clear("cloud:codex", started_gen=generation))
        self.assertNotIn("clearedAt", self.record)
        self.assertEqual(self.selectors(), ("", ("", "")))

    def test_orphaned_exclusions_require_a_later_success_on_the_same_account(self):
        self.record_codex_outage()
        store.state["accounts"].pop("codex")
        other = {**self.record, "from": "antigravity"}
        self.thread["failovers"].append(other)
        with store.lock:
            self.assertFalse(continuity.clear("codex", started_at=stamp(-7200)))
            self.assertFalse(continuity.clear("codex", started_at=self.record["at"]))
            self.assertEqual(self.selectors(), ("", ("", "")))
            self.assertTrue(continuity.clear("codex", started_at=stamp(-60)))
            self.assertFalse(continuity.clear("codex", started_at=stamp(-60)))
        self.assertNotIn("clearedAt", other)
        self.assertEqual(self.selectors(), ("codex", ("codex", "")))

    def test_clear_without_an_account_entry_does_not_invalidate_thread_record(self):
        self.record_codex_outage()
        store.state["accounts"].pop("codex")
        with store.lock:
            self.assertFalse(continuity.clear("codex"))
        self.assertNotIn("clearedAt", self.record)
        self.assertEqual(self.selectors(), ("", ("", "")))


if __name__ == "__main__":
    unittest.main()
