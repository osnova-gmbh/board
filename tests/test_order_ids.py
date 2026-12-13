"""Order ids and one decider at a time (board/orders.py). Every message sent to a thread has a short id the agent reads
and quotes; a repeat of an order that is still open is merged, and the decision engine, the orchestrator's main run and
its intake run no longer send orders to the same thread while another's is open (the architecture review's H3).
Run:  python -I tests\\test_order_ids.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-orders-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, intake, orders, runs, steer, store, threads, web
assert config.DATA == TMP, "tests must never touch the real data folder"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class FakeRequest(web.H):
    def __init__(self, path, body, cookie=True, agent=""):
        raw = json.dumps(body).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self._who = agent
        self.out = None

    def _agent(self):
        return self._who

    def _agent_refused(self, who, what):
        pass

    def _refuse(self, code, why):
        self.out = (code, {"error": why})

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body, **kw):
    r = FakeRequest(path, body, **kw)
    r.do_POST()
    return r.out


def decisions():
    f = config.DATA / "decisions.jsonl"
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done"},
                                        "T01": {"id": "T01", "title": "work", "status": "need", "driver": "board",
                                                "cwd": str(TMP), "updated": stamp()}},
                            "messages": [], "permissions": []})
        store.procs.clear()
        self.started = []
        self.addCleanup(setattr, runs, "start_run", runs.start_run)
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        runs.start_run = lambda tid, msg: self.started.append(msg)
        store.save_and_push = lambda: None
        f = config.DATA / "decisions.jsonl"
        if f.exists():
            f.unlink()

    def open_msgs(self, tid="T01"):
        return [m for m in store.state["messages"] if m["thread"] == tid]


class Ids(unittest.TestCase):
    def test_an_id_is_eight_base32_characters(self):
        ids = {orders.new_id() for _ in range(200)}
        self.assertEqual(len(ids), 200)
        for i in ids:
            self.assertRegex(i, r"^[a-z2-7]{8}$")

    def test_the_footer_names_the_id_and_the_agent_quoting_it_is_read(self):
        m = {"text": "do x"}
        f = orders.footer(m)
        self.assertIn(m["order"], f)
        self.assertTrue(orders.quoted(f"Order {m['order']}: done, the fix is in.", m["order"]))
        self.assertTrue(orders.quoted(f"order {m['order'].upper()}: done", m["order"]))
        self.assertFalse(orders.quoted("Order abcdefgh: done", m["order"]))
        self.assertFalse(orders.quoted(None, m["order"]))

    def test_norm_leaves_out_what_changes_between_two_sends_of_one_order(self):
        a = "Orchestrator: merge PR 12 now (14:02), run 4411223344"
        b = "orchestrator (from T05): Merge PR 13 now (14:09), run 55667788990"
        self.assertEqual(orders.norm(a), orders.norm(b))
        self.assertEqual(orders.norm("go on" + orders.footer({"text": "x"})), orders.norm("go on"))
        self.assertNotEqual(orders.norm("merge it"), orders.norm("do not merge it"))


class Enqueue(Base):
    def test_every_message_gets_an_id_and_a_decider(self):
        m = threads.enqueue("T01", "Orchestrator: go on", by_orch=True, orch_kind="continue")
        self.assertRegex(m["order"], r"^[a-z2-7]{8}$")
        self.assertEqual(m["decider"], "engine")
        u = threads.enqueue("T01", "a user's words")
        self.assertRegex(u["order"], r"^[a-z2-7]{8}$")
        self.assertNotIn("decider", u)

    def test_the_same_order_twice_is_merged_into_the_open_one(self):
        a = threads.enqueue("T01", "Orchestrator: fix the two tests", by_orch=True, orch_kind="continue")
        b = threads.enqueue("T01", "Orchestrator: fix the two tests", by_orch=True, orch_kind="continue")
        self.assertIs(a, b)
        self.assertEqual(len(self.open_msgs()), 1)
        self.assertEqual([d["decision"] for d in decisions()], ["order-merged"])

    def test_a_second_decider_waits_while_the_first_ones_order_is_open(self):
        a = threads.enqueue("T01", "Orchestrator: fix the two tests", by_orch=True, orch_kind="continue")
        b = threads.enqueue("T01", "Orchestrator: fix both failing tests", by_orch=True, orch_kind="notify",
                            decider="intake")
        self.assertIsNone(b)
        self.assertEqual(self.open_msgs(), [a])
        d = decisions()[-1]
        self.assertEqual((d["decision"], d["by"], d["open_decider"], d["open_order"]), ("order-held", "intake", "engine", a["order"]))

    def test_the_same_decider_may_send_another_order(self):
        threads.enqueue("T01", "Orchestrator: fix the tests", by_orch=True, orch_kind="continue")
        b = threads.enqueue("T01", "Orchestrator: then update the notes", by_orch=True, orch_kind="continue")
        self.assertIsNotNone(b)
        self.assertEqual(len(self.open_msgs()), 2)

    def test_an_answered_order_holds_nobody(self):
        a = threads.enqueue("T01", "Orchestrator: fix the tests", by_orch=True, orch_kind="continue")
        a["state"] = "answered"
        b = threads.enqueue("T01", "Orchestrator: do the next thing", by_orch=True, orch_kind="notify", decider="intake")
        self.assertIsNotNone(b)

    def test_an_order_open_longer_than_the_lease_holds_nobody(self):
        a = threads.enqueue("T01", "Orchestrator: fix the tests", by_orch=True, orch_kind="continue")
        a["at"] = stamp(orders.LEASE_SECS + 60)
        b = threads.enqueue("T01", "Orchestrator: do the next thing", by_orch=True, orch_kind="notify", decider="intake")
        self.assertIsNotNone(b)

    def test_the_users_words_findings_and_resumes_are_never_held_back(self):
        threads.enqueue("T01", "Orchestrator: fix the tests", by_orch=True, orch_kind="continue")
        user = threads.enqueue("T01", "what is the state?")
        fix = threads.enqueue("T01", "Review findings: the test is missing", by_orch=True, orch_kind="review-fix")
        resume = threads.enqueue("T01", "continue after the limit", auto=True, resumed=True)
        self.assertTrue(user and fix and resume)
        self.assertEqual(fix["decider"], "gate")
        self.assertEqual(resume["decider"], "rule")

    def test_the_orchestrators_own_row_takes_every_message(self):
        a = threads.enqueue("ORCH", "Events (board, 10:00): one", event=True, by_orch=True, orch_kind="events")
        b = threads.enqueue("ORCH", "Events (board, 10:15): two", event=True, by_orch=True, orch_kind="events")
        self.assertIsNot(a, b)


class Send(Base):
    def test_the_orchestrators_repeat_of_an_open_order_is_refused_with_the_id(self):
        code, out = post("/api/send", {"thread": "T01", "text": "Orchestrator: fix the tests"}, cookie=False, agent="ORCH")
        self.assertEqual(code, 200)
        first = self.open_msgs()[0]
        self.assertEqual(first["decider"], "orchestrator")
        self.assertRegex(first["order"], r"^[a-z2-7]{8}$")
        code, out = post("/api/send", {"thread": "T01", "text": "Orchestrator: fix the tests"}, cookie=False, agent="ORCH")
        self.assertEqual(code, 409)
        self.assertEqual(out["order"], first["order"])
        self.assertEqual(len(self.open_msgs()), 1)

    def test_the_intake_run_waits_for_the_main_runs_order(self):
        post("/api/send", {"thread": "T01", "text": "Orchestrator: fix the tests"}, cookie=False, agent="ORCH")
        code, out = post("/api/send", {"thread": "T01", "text": "Orchestrator: repair the tests"}, cookie=False,
                         agent=intake.LANE)
        self.assertEqual(code, 409)
        self.assertIn("open order", out["error"])
        self.assertEqual(len(self.open_msgs()), 1)

    def test_the_engines_open_order_holds_the_orchestrators_send(self):
        threads.enqueue("T01", "Orchestrator: fix the tests", by_orch=True, orch_kind="continue")
        code, _out = post("/api/send", {"thread": "T01", "text": "Orchestrator: do something else"}, cookie=False, agent="ORCH")
        self.assertEqual(code, 409)
        self.assertEqual(len(self.open_msgs()), 1)

    def test_the_users_own_message_is_always_sent(self):
        threads.enqueue("T01", "Orchestrator: fix the tests", by_orch=True, orch_kind="continue")
        code, _out = post("/api/send", {"thread": "T01", "text": "stop and tell me where you are"})
        self.assertEqual(code, 200)
        self.assertEqual(len(self.open_msgs()), 2)

    def test_a_stop_order_is_never_held(self):
        threads.enqueue("T01", "Orchestrator: fix the tests", by_orch=True, orch_kind="continue")
        code, _out = post("/api/send", {"thread": "T01", "text": "Stop after this: commit and push.", "stop_order": True},
                         cookie=False, agent="ORCH")
        self.assertEqual(code, 200)


class AgentSees(Base):
    def test_the_run_starts_with_the_id_under_the_message(self):
        store.state["threads"]["T01"].update(status="working")
        m = threads.enqueue("T01", "Orchestrator: fix the tests", by_orch=True, orch_kind="continue")
        text = runs.opening("T01", m)
        self.assertTrue(text.startswith("Orchestrator: fix the tests"))
        self.assertIn(f"order {m['order']}", text)
        self.assertIn(f'"Order {m["order"]}:"', text)

    def test_the_orchestrators_row_and_compactions_get_no_id_line(self):
        m = threads.enqueue("ORCH", "Events (board, 10:00): one", event=True, by_orch=True, orch_kind="events")
        self.assertNotIn("order ", runs.opening("ORCH", m))

    def test_a_steered_message_is_answered_with_its_order_id_as_the_mark(self):
        w = steer.ReplyWatch()
        w.steered("msg1", "do it", delivered=True, order="abcd2345")
        self.assertEqual(w.text("To your message [abcd2345]: done"), [("msg1", "done")])
        self.assertEqual(w.unanswered(), [])
        w.steered("msg2", "again", delivered=False, order="efgh6723")
        w.took_in("(steered) ... [efgh6723] ...")
        self.assertTrue(w.pending["msg2"]["delivered"])
        for _ in range(2):
            out = w.tool()
        self.assertIn('"To your message [efgh6723]:"', out[0][2] if out else steer.nudge_text("again", "efgh6723"))


class Redelivery(Base):
    def test_a_message_the_agent_answered_by_its_id_is_not_delivered_again_after_a_restart(self):
        lost = {"id": "m1", "thread": "T01", "text": "do x", "at": stamp(300), "state": "steering", "order": "abcd2345"}
        later = {"id": "m2", "thread": "T01", "text": "go", "at": stamp(200), "state": "answered", "answeredAt": stamp(100),
                 "answer": "Order abcd2345: done."}
        self.assertTrue(orders.answered_in([lost, later], lost))
        self.assertFalse(orders.answered_in([lost, dict(later, answer="done.")], lost))
        self.assertFalse(orders.answered_in([lost, dict(later, answeredAt=stamp(400))], lost))
        self.assertFalse(orders.answered_in([lost], lost))
        self.assertFalse(orders.answered_in([dict(lost, order=""), later], dict(lost, order="")))


if __name__ == "__main__":
    unittest.main()
