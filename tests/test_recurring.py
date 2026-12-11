"""Rule proposals for recurring questions (board/recurring.py): grouping by class and answer, mixed answers, unsafe lines,
once-per-round listing, and GET /api/recurring. Fixture decisions in a temporary BOARD_DATA; no agent runs.
Run:  python -I tests\\test_recurring.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-recurring-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, recurring, rounds, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"
LOG = TMP / "decisions.jsonl"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class Get(web.H):
    def __init__(self, path):
        self.path = path
        self.headers = {"Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"}
        self.rfile = io.BytesIO(b"")
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)

    def _refuse(self, code, why):
        self.out = (code, {"error": why})


class Base(unittest.TestCase):
    def setUp(self):
        LOG.unlink(missing_ok=True)
        store.state.clear()
        store.state.update({"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done"}}, "messages": [],
                            "permissions": []})
        store.procs.clear()
        self.sent, self.n = [], 0
        self.addCleanup(setattr, rounds.threads, "enqueue", rounds.threads.enqueue)
        self.addCleanup(setattr, rounds, "PR_CHECK", rounds.PR_CHECK)
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        rounds.threads.enqueue = lambda tid, text, **kw: self.sent.append(text)
        rounds.PR_CHECK = lambda pr: ""
        store.save_and_push = lambda: None

    def ask(self, cls, said, tid="T1", ago=3600, kind="ask-user", classes_key="asked_classes"):
        """A question logged at `ago` seconds back and the user's answer a minute later."""
        self.n += 1
        t = f"T{self.n}" if tid == "T1" else tid
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"thread": t, "decision": kind, classes_key: cls, "at": stamp(ago), "ask_user": "secret words"}) + "\n")
        store.state["messages"].append({"id": f"u{self.n}", "thread": t, "text": said, "at": stamp(ago - 60), "state": "answered"})
        return t


class Grouping(Base):
    def test_three_alike_make_one_proposal_two_none(self):
        for _ in range(3):
            self.ask("deploy", "yes, go ahead")
        for _ in range(2):
            self.ask("publish", "no, don't")
        ps = recurring.proposals()
        self.assertEqual([(p["class"], p["answer"], p["count"], p["mixed"]) for p in ps], [("deploy", "yes", 3, False)])
        self.assertEqual(len(ps[0]["examples"]), 3)
        self.assertIn("deploy", ps[0]["rule"])

    def test_pause_and_declared_classes_count_and_n_is_adjustable(self):
        self.ask("push", "ok", kind="pause", classes_key="classes")
        self.ask("push", "ok")
        self.assertEqual(recurring.proposals(), [])
        self.assertEqual(recurring.proposals(n=2)[0]["count"], 2)

    def test_different_answers_are_mixed_with_no_rule(self):
        self.ask("deploy", "yes")
        self.ask("deploy", "yes")
        self.ask("deploy", "no, stop")
        ps = recurring.proposals()
        self.assertEqual(len(ps), 1)
        self.assertTrue(ps[0]["mixed"])
        self.assertEqual(ps[0]["rule"], "")

    def test_answered_cards_count_and_the_window_applies(self):
        for i in range(3):
            store.state["permissions"].append({"id": f"p{i}", "thread": "T9", "state": "denied", "at": stamp(100),
                                               "policy": {"classes": ["secrets"]}})
        store.state["permissions"].append({"id": "auto", "thread": "T9", "state": "allowed", "auto": True, "at": stamp(100),
                                           "policy": {"classes": ["secrets"]}})
        for _ in range(3):
            self.ask("old", "yes", ago=30 * 86400)
        ps = recurring.proposals()
        self.assertEqual([(p["class"], p["answer"], p["count"]) for p in ps], [("secrets", "no", 3)])

    def test_unanswered_questions_do_not_count(self):
        for _ in range(3):
            self.ask("deploy", "yes")
        store.state["messages"].clear()
        self.assertEqual(recurring.proposals(), [])


class Safety(Base):
    def test_proposals_hold_no_message_text_and_bad_lines_are_skipped(self):
        for _ in range(3):
            self.ask("deploy", "yes")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write('{"decision": "ask-user", "thread": "T1", broken\n[1, 2, "ask-user"]\n')
            f.write(json.dumps({"thread": "../x", "decision": "ask-user", "asked_classes": "deploy", "at": stamp(10)}) + "\n")
            f.write(json.dumps({"thread": "T7", "decision": "ask-user", "asked_classes": "rm -rf /; $(x)", "at": stamp(10)}) + "\n")
            f.write(json.dumps({"thread": "T7", "decision": "ask-user", "asked_classes": 5, "at": "garbage"}) + "\n")
        store.state["messages"].append({"id": "x", "thread": "T7", "text": "yes", "at": stamp(1), "state": "answered"})
        ps = recurring.proposals()
        self.assertEqual([(p["class"], p["count"]) for p in ps], [("deploy", 3)])
        blob = json.dumps(ps)
        self.assertNotIn("secret words", blob)
        self.assertEqual(set(ps[0]), {"class", "answer", "mixed", "count", "examples", "rule"})


class Rounds(Base):
    def test_listed_once_and_again_when_the_count_grows(self):
        for _ in range(3):
            self.ask("deploy", "yes")
        text = rounds.run_round(force=True)
        self.assertIn("rule proposal (deploy, 3x answered yes", text or "")
        self.assertIn("Only the user applies it", text)
        self.assertIsNone(rounds.run_round(force=True))
        self.assertEqual(len(self.sent), 1)
        self.ask("deploy", "yes")
        text = rounds.run_round(force=True)
        self.assertIn("4x answered yes", text or "")
        self.assertIsNone(rounds.run_round(force=True))
        self.assertEqual(store.state["permissions"], [])        # never applied: no rule, no policy change

    def test_mixed_is_not_listed(self):
        self.ask("deploy", "yes")
        self.ask("deploy", "yes")
        self.ask("deploy", "no")
        self.assertIsNone(rounds.run_round(force=True))


class Endpoint(Base):
    def get(self):
        r = Get("/api/recurring")
        r.do_GET()
        return r.out

    def test_empty_data_folder_gives_200_and_json(self):
        code, body = self.get()
        self.assertEqual((code, body), (200, {"proposals": []}))

    def test_serves_proposals(self):
        for _ in range(3):
            self.ask("deploy", "yes")
        code, body = self.get()
        self.assertEqual(code, 200)
        self.assertEqual(body["proposals"][0]["class"], "deploy")
        json.dumps(body)


if __name__ == "__main__":
    unittest.main()
