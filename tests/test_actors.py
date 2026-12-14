"""Who made a decision or a change (board/actors.py): every record the board keeps says it, in six names.
Run:  python -I tests\\test_actors.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-actors-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import actors, grants, holds, runs, store, threads, waits


class Names(unittest.TestCase):
    def test_a_source_reads_as_the_actor_it_stands_for(self):
        for source, want in [("user", "user"), ("orchestrator", "orchestrator"), ("model", "orchestrator"), ("engine", "engine"),
                             ("summary", "engine"), ("agent", "agent"), ("probe", "agent"), ("rule", "rule"), ("board", "rule"),
                             ("guard", "rule"), ("file", "rule"), ("error", "rule"), ("", "rule"), (None, "rule"), ("what", "rule")]:
            self.assertEqual(actors.of_source(source), want, source)

    def test_the_recording_the_orchestrator_used_to_get_in_the_users_name_is_the_orchestrators(self):
        self.assertEqual(actors.of_source("the user, via the orchestrator"), "orchestrator")
        self.assertEqual(actors.of_source("the user"), "user")

    def test_a_log_entry_names_its_actor_else_its_source_else_its_kind(self):
        of = actors.of_decision
        self.assertEqual(of({"decision": "hold", "actor": "user", "source": "orchestrator"}), "user")
        self.assertEqual(of({"decision": "step", "source": "engine"}), "engine")
        self.assertEqual(of({"decision": "review-result"}), "reviewer")
        self.assertEqual(of({"decision": "review-round", "source": "rule"}), "rule")
        self.assertEqual(of({"decision": "continue"}), "engine")
        self.assertEqual(of({"decision": "events"}), "rule")
        self.assertEqual(of({"decision": "x", "actor": "somebody"}), "rule", "an unknown name is not taken over")

    def test_a_card_says_who_decided_it(self):
        of = actors.of_card
        self.assertEqual(of({"state": "allowed", "decidedBy": "engine"}), "engine")
        self.assertEqual(of({"state": "allowed"}), "user", "the user's click leaves nothing else")
        self.assertEqual(of({"state": "allowed", "by": "orchestrator", "auto": True}), "engine", "the engine answers for it, marked auto")
        self.assertEqual(of({"state": "allowed", "by": "orchestrator"}), "orchestrator")
        for by in ("policy", "rule", "merge check", "your no", "no answer", "one at a time", "user-words"):
            self.assertEqual(of({"state": "denied", "auto": True, "by": by}), "rule", by)

    def test_a_message_says_who_wrote_it(self):
        of = actors.of_message
        self.assertEqual(of({}), "user")
        self.assertEqual(of({"from_agent": True}), "agent")
        self.assertEqual(of({"from_agent": True, "from_orch": True}), "orchestrator")
        self.assertEqual(of({"by_orch": True, "orch_kind": "continue"}), "engine")
        self.assertEqual(of({"by_orch": True, "orch_kind": "wait-nudge", "auto": True}), "rule")
        self.assertEqual(of({"by_orch": True, "orch_kind": "continue", "actor": "orchestrator"}), "orchestrator")
        self.assertEqual(of({"review": "security"}), "reviewer")
        self.assertEqual(of({"event": True, "auto": True}), "rule")


class Records(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"T1": {"id": "T1", "title": "t", "status": "need"}}, "messages": [], "permissions": []})

    def test_every_logged_decision_has_an_actor(self):
        store.log_decision({"thread": "T1", "decision": "hold", "source": "orchestrator"})
        store.log_decision({"thread": "T1", "decision": "continue", "source": "engine"})
        store.log_decision({"thread": "T1", "decision": "hold-lifted", "actor": "user", "source": "orchestrator"})
        store.log_decision({"thread": "T1", "decision": "events"})
        got = [d["actor"] for d in store.recent_decisions("T1", n=4)]
        self.assertEqual(got, ["orchestrator", "engine", "user", "rule"])

    def test_a_hold_a_wait_and_a_start_condition_name_their_actor(self):
        t = store.state["threads"]["T1"]
        holds.put("T1", t, "the user asked", "user")
        self.assertEqual(t["hold"]["actor"], "user")
        holds.put("T1", t, "relayed", "orchestrator")
        self.assertEqual((t["hold"]["by"], t["hold"]["actor"]), ("orchestrator", "orchestrator"))
        waits.put("T1", t, [{"thread": "T2", "done": True}], "go on", "engine")
        self.assertEqual(t["waitFor"]["actor"], "engine")

    def test_a_message_the_board_queues_names_its_actor(self):
        with mock.patch.object(runs, "start_run"), mock.patch.object(store, "save_and_push"):
            m1 = threads.enqueue("T1", "next", by_orch=True, orch_kind="continue", actor="engine")
            m2 = threads.enqueue("T1", "again", by_orch=True, orch_kind="wait-nudge", auto=True)
            m3 = threads.enqueue("T1", "from me", by_orch=True, orch_kind="continue", actor="orchestrator")
            m4 = threads.enqueue("T1", "hello")
        self.assertEqual([m["actor"] for m in (m1, m2, m3, m4)], ["engine", "rule", "orchestrator", "user"])

    def test_the_go_ahead_the_engine_gives_is_the_engines(self):
        t = store.state["threads"]["T1"]
        t["runId"] = "run1"
        grants.step_allowed(t, "run1", ["dependencies"])
        self.assertEqual(t["goAheads"]["orch"]["actor"], "engine")
        self.assertEqual({g["class"]: g["actor"] for g in grants.describe(t)}.get("dependencies"), "engine")
        grants.orchestrator_sent(t, "m1", ["dependencies"])
        self.assertEqual(t["goAheads"]["orch"]["actor"], "orchestrator")

    def test_saving_gives_older_records_their_actor_and_keeps_named_ones(self):
        t = store.state["threads"]["T1"]
        t["lastDecision"] = {"kind": "park", "source": "rule", "at": store.now()}
        t["hold"] = {"why": "w", "by": "orchestrator", "at": store.now()}
        t["startWhen"] = {"conds": [], "by": "user", "set": store.now()}
        store.state["permissions"] += [
            {"id": "p1", "thread": "T1", "state": "allowed", "auto": True, "by": "orchestrator"},
            {"id": "p2", "thread": "T1", "state": "allowed"},
            {"id": "p3", "thread": "T1", "state": "denied", "auto": True, "by": "your no"},
            {"id": "p4", "thread": "T1", "state": "allowed", "by": "orchestrator", "decidedBy": "orchestrator"},
            {"id": "p5", "thread": "T1", "state": "waiting"}]
        store.settle_actors()
        self.assertEqual((t["lastDecision"]["actor"], t["hold"]["actor"], t["startWhen"]["actor"]), ("rule", "orchestrator", "user"))
        self.assertEqual([p.get("decidedBy") for p in store.state["permissions"]], ["engine", "user", "rule", "orchestrator", None])
        json.dumps(store.state)


if __name__ == "__main__":
    unittest.main()
