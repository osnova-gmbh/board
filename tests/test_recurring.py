"""Rule proposals for recurring questions (board/recurring.py), the round's listing and GET /api/recurring.
Run:  python -I tests\\test_recurring.py
"""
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

CLS = "production"
SECRET = "SECRET-QUESTION-TEXT"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def entry(i, cls=CLS, kind="ask-user", said=True, ago=60, **kw):
    d = {"thread": "T1", "decision": kind, "ask_user": f"{SECRET} {i}", "asked_classes": [cls], "at": stamp(ago),
         "inputs": {"run": f"q{i}"}, **kw}
    if said:
        d["user_said"] = f"{cls} | {SECRET} yes"
    return d


def card(i, state="allowed", cls=CLS, **kw):
    return {"id": f"c{i}", "thread": "T1", "state": state, "by": "user", "at": stamp(30), "policy": {"classes": [cls]}, **kw}


class Fake(web.H):
    def __init__(self, path):
        self.path = path
        self.headers = {"Host": f"127.0.0.1:{config.PORT}"}
        self.out = None

    def _json(self, code, obj):
        self.out = (code, obj)

    def _signed_in(self):
        return True

    def _agent(self):
        return ""


class Base(unittest.TestCase):
    def setUp(self):
        for p in TMP.glob("decisions.jsonl"):
            p.unlink()
        store.state.clear()
        store.state.update({"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done"}},
                            "messages": [], "permissions": []})
        store.procs.clear()
        self.sent = []
        for obj, name, val in ((rounds.threads, "enqueue", lambda tid, text, **kw: self.sent.append(text)),
                               (rounds, "PR_CHECK", lambda pr: ""), (store, "save_and_push", lambda: None)):
            self.addCleanup(setattr, obj, name, getattr(obj, name))
            setattr(obj, name, val)

    def log(self, *entries, raw=()):
        with open(config.DATA / "decisions.jsonl", "a", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
            for r in raw:
                f.write(r + "\n")


class Proposals(Base):
    def test_three_same_answers_give_one_proposal_two_give_none(self):
        self.log(entry(1), entry(2))
        self.assertEqual(recurring.proposals(), [])
        self.log(entry(3))
        (p,) = recurring.proposals()
        self.assertEqual((p["class"], p["answer"], p["count"], p["applied"]), (CLS, "yes", 3, False))
        self.assertEqual(sorted(p["examples"]), ["q1", "q2", "q3"])
        self.assertTrue(p["rule"])

    def test_answered_cards_count_and_a_custom_threshold_works(self):
        store.state["permissions"] = [card(1), card(2, state="denied", cls="push-default"), card(3, cls="push-default"), card(4)]
        self.assertEqual(recurring.proposals(), [])
        self.assertEqual([p["class"] for p in recurring.proposals(min_count=2)], [CLS])  # push-main answered both ways
        store.state["permissions"].append(card(5, auto=True, by="policy"))             # a policy answer is not the user's
        self.assertEqual(recurring.proposals(min_count=3), [])

    def test_log_and_cards_add_up_and_pause_counts(self):
        self.log(entry(1), entry(2, kind="pause"))
        store.state["permissions"] = [card(3)]
        self.assertEqual(recurring.proposals()[0]["count"], 3)

    def test_a_card_as_the_board_stores_a_user_answer_counts(self):
        # a card the user answered carries neither "auto" nor "by"; one a rule or the orchestrator answered does
        user = [{"id": f"u{i}", "thread": "T1", "state": "allowed", "at": stamp(30), "policy": {"classes": [CLS]}} for i in range(3)]
        store.state["permissions"] = [*user, card(9, auto=True, by="rule"), card(8, by="orchestrator")]
        (p,) = recurring.proposals()
        self.assertEqual((p["count"], sorted(p["examples"])), (3, ["u0", "u1", "u2"]))

    def test_different_answers_give_no_proposal(self):
        store.state["permissions"] = [card(1), card(2), card(3, state="denied"), card(4, state="denied")]
        self.assertEqual(recurring.proposals(), [])

    def test_a_question_asked_twice_counts_once_and_old_ones_fall_out(self):
        self.log(entry(1), entry(1), entry(2), entry(3, ago=60 * 86400), entry(4, ago=60 * 86400))
        self.assertEqual(recurring.proposals(), [])

    def test_no_message_text_and_bad_lines_are_skipped(self):
        self.log(entry(1), entry(2), entry(3), entry(4, cls="no-such-class"), entry(5, said=False),
                 entry(6, inputs={"run": "../../etc/passwd"}, thread="bad id!"),
                 raw=["{not json", "[1, 2]", '"ask-user"', json.dumps({"decision": "ask-user", "user_said": 5, "at": 7}),
                      "x" * 30000 + '"ask-user"'])
        out = recurring.proposals()
        self.assertEqual([p["count"] for p in out], [3])
        self.assertNotIn(SECRET, json.dumps(out))
        self.assertEqual(set(out[0]), {"key", "class", "answer", "count", "examples", "rule", "applied"})


class Round(Base):
    def test_listed_once_until_the_count_grows(self):
        self.log(entry(1), entry(2), entry(3))
        text = rounds.run_round(force=True)
        self.assertIn(f"{CLS} answered yes 3 times", text)
        self.assertNotIn(SECRET, text)
        self.assertEqual(len(self.sent), 1)
        self.assertIsNone(rounds.run_round(force=True))                  # same count: not again
        self.assertEqual(store.state["orchRounds"]["last"]["result"], "nothing to look at")
        self.log(entry(4))
        self.assertIn("4 times", rounds.run_round(force=True) or "")
        self.assertEqual(len(self.sent), 2)

    def test_threads_and_proposals_go_in_one_message(self):
        self.log(entry(1), entry(2), entry(3))
        store.state["threads"]["T7"] = {"id": "T7", "title": "work T7", "status": "need", "updated": stamp(0), "done": "x",
                                         "left": "nothing", "needs": "pick a name"}
        text = rounds.run_round(force=True)
        self.assertIn("1 thread needs attention.", text)
        self.assertIn("- T7 ", text)
        self.assertIn(f"{CLS} answered yes 3 times", text)
        self.assertEqual(len(self.sent), 1)

    def test_no_proposals_keeps_the_empty_round_empty(self):
        self.assertIsNone(rounds.run_round(force=True))
        self.assertEqual(self.sent, [])


class Endpoint(Base):
    def get(self):
        r = Fake("/api/recurring")
        r.do_GET()
        return r.out

    def test_empty_data_folder_is_200_json(self):
        self.assertEqual(self.get(), (200, {"proposals": []}))

    def test_serves_proposals_and_ignores_garbage(self):
        self.log(entry(1), entry(2), entry(3), raw=["garbage"])
        code, body = self.get()
        self.assertEqual(code, 200)
        self.assertEqual(body["proposals"][0]["count"], 3)
        json.dumps(body)


if __name__ == "__main__":
    unittest.main()
