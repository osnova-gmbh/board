"""Orders and decisions (board/orders.py). What the orchestrator sends is an ORDER, what the decision engine sends is a
DECISION; both carry a short id the agent reads and quotes, a repeat of an open one is merged, and each side leaves a
thread alone while the other's open item is on it, and sees it before it acts (the architecture review's H3).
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
from board import config, decisions, intake, orch, orders, runs, steer, store, threads, web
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

    def _agent_refused(self, who, what, **facts):
        pass

    def _refuse(self, code, why):
        self.out = (code, {"error": why})

    def _json(self, code, obj):
        self.out = (code, obj)


def post(path, body, **kw):
    r = FakeRequest(path, body, **kw)
    r.do_POST()
    return r.out


def decisions_log():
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

    def test_the_kinds_are_named_apart(self):
        self.assertEqual([orders.kind_of(d) for d in ("orchestrator", "intake", "engine", "gate", "rule", "", None)],
                         ["order", "order", "decision", "message", "message", "message", "message"])

    def test_the_footer_names_the_kind_and_the_id_and_a_reply_quoting_it_is_read(self):
        for who, word in (("orchestrator", "order"), ("engine", "decision"), ("", "message")):
            m = {"text": "do x", "decider": who}
            f = orders.footer(m)
            self.assertIn(f"({word} {m['ref']}:", f)
            self.assertIn(f'"{word.capitalize()} {m["ref"]}:"', f)
            self.assertTrue(orders.quoted(f"{word.capitalize()} {m['ref']}: done, the fix is in.", m["ref"]))
            self.assertTrue(orders.quoted(f"{word} {m['ref'].upper()}: done", m["ref"]))
        self.assertFalse(orders.quoted("Order abcdefgh: done", m["ref"]))
        self.assertFalse(orders.quoted(None, m["ref"]))
        self.assertFalse(orders.quoted("Order abcdefgh: done", ""))

    def test_norm_leaves_out_what_changes_between_two_sends_of_one_message(self):
        a = "Orchestrator: merge PR 12 now (14:02), run 4411223344"
        b = "orchestrator (from T05): Merge PR 13 now (14:09), run 55667788990"
        c = "Decision: Merge PR 14 now (14:11), run 99887766554"
        self.assertEqual(orders.norm(a), orders.norm(b))
        self.assertEqual(orders.norm(a), orders.norm(c))
        self.assertEqual(orders.norm("go on" + orders.footer({"text": "x"})), orders.norm("go on"))
        self.assertNotEqual(orders.norm("merge it"), orders.norm("do not merge it"))


class Enqueue(Base):
    def test_every_message_gets_an_id_and_the_engines_is_a_decision(self):
        m = threads.enqueue("T01", "Decision: go on", by_orch=True, orch_kind="continue")
        self.assertRegex(m["ref"], r"^[a-z2-7]{8}$")
        self.assertEqual((m["decider"], orders.kind_of(m["decider"])), ("engine", "decision"))
        u = threads.enqueue("T01", "a user's words")
        self.assertRegex(u["ref"], r"^[a-z2-7]{8}$")
        self.assertNotIn("decider", u)

    def test_a_decision_keeps_the_id_the_engine_logged_for_it(self):
        m = threads.enqueue("T01", "Decision: go on", by_orch=True, orch_kind="continue", ref="abcd2345")
        self.assertEqual(m["ref"], "abcd2345")

    def test_the_same_decision_twice_is_merged_into_the_open_one(self):
        a = threads.enqueue("T01", "Decision: fix the two tests", by_orch=True, orch_kind="continue")
        b = threads.enqueue("T01", "Decision: fix the two tests", by_orch=True, orch_kind="continue")
        self.assertIs(a, b)
        self.assertEqual(len(self.open_msgs()), 1)
        d = decisions_log()[-1]
        self.assertEqual((d["decision"], d["open"]), ("decision-merged", f"decision {a['ref']}"))

    def test_an_open_decision_holds_the_orchestrators_order_and_it_is_logged_as_an_order(self):
        a = threads.enqueue("T01", "Decision: fix the two tests", by_orch=True, orch_kind="continue")
        b = threads.enqueue("T01", "Orchestrator: fix both failing tests", by_orch=True, orch_kind="notify", decider="intake")
        self.assertIsNone(b)
        self.assertEqual(self.open_msgs(), [a])
        d = decisions_log()[-1]
        self.assertEqual((d["decision"], d["by"], d["open"], d["open_decider"]),
                         ("order-held", "intake", f"decision {a['ref']}", "engine"))

    def test_an_open_order_holds_the_engines_decision_and_it_is_logged_as_a_decision(self):
        a = threads.enqueue("T01", "Orchestrator: fix the tests", by_orch=True, orch_kind="probe", decider="orchestrator")
        b = threads.enqueue("T01", "Decision: go on with the tests", by_orch=True, orch_kind="continue")
        self.assertIsNone(b)
        self.assertEqual(self.open_msgs(), [a])
        d = decisions_log()[-1]
        self.assertEqual((d["decision"], d["by"], d["open"]), ("decision-held", "engine", f"order {a['ref']}"))

    def test_the_same_sender_may_send_another_message(self):
        threads.enqueue("T01", "Decision: fix the tests", by_orch=True, orch_kind="continue")
        b = threads.enqueue("T01", "Decision: then update the notes", by_orch=True, orch_kind="continue")
        self.assertIsNotNone(b)
        self.assertEqual(len(self.open_msgs()), 2)

    def test_an_answered_item_holds_nobody(self):
        a = threads.enqueue("T01", "Decision: fix the tests", by_orch=True, orch_kind="continue")
        a["state"] = "answered"
        b = threads.enqueue("T01", "Orchestrator: do the next thing", by_orch=True, orch_kind="notify", decider="intake")
        self.assertIsNotNone(b)

    def test_an_item_open_longer_than_the_lease_holds_nobody(self):
        a = threads.enqueue("T01", "Decision: fix the tests", by_orch=True, orch_kind="continue")
        a["at"] = stamp(orders.LEASE_SECS + 60)
        b = threads.enqueue("T01", "Orchestrator: do the next thing", by_orch=True, orch_kind="notify", decider="intake")
        self.assertIsNotNone(b)

    def test_the_users_words_findings_and_resumes_are_never_held_back(self):
        threads.enqueue("T01", "Decision: fix the tests", by_orch=True, orch_kind="continue")
        user = threads.enqueue("T01", "what is the state?")
        fix = threads.enqueue("T01", "Review findings: the test is missing", by_orch=True, orch_kind="review-fix")
        resume = threads.enqueue("T01", "continue after the limit", auto=True, resumed=True)
        self.assertTrue(user and fix and resume)
        self.assertEqual((fix["decider"], resume["decider"]), ("gate", "rule"))

    def test_the_orchestrators_own_row_takes_every_message(self):
        a = threads.enqueue("ORCH", "Events (board, 10:00): one", event=True, by_orch=True, orch_kind="events")
        b = threads.enqueue("ORCH", "Events (board, 10:15): two", event=True, by_orch=True, orch_kind="events")
        self.assertIsNot(a, b)


class Send(Base):
    def test_the_orchestrators_repeat_of_an_open_order_is_refused_with_the_id(self):
        code, out = post("/api/send", {"thread": "T01", "text": "Orchestrator: fix the tests"}, cookie=False, agent="ORCH")
        self.assertEqual(code, 200)
        first = self.open_msgs()[0]
        self.assertEqual((first["decider"], orders.kind_of(first["decider"])), ("orchestrator", "order"))
        self.assertRegex(first["ref"], r"^[a-z2-7]{8}$")
        code, out = post("/api/send", {"thread": "T01", "text": "Orchestrator: fix the tests"}, cookie=False, agent="ORCH")
        self.assertEqual(code, 409)
        self.assertEqual(out["ref"], first["ref"])
        self.assertEqual(len(self.open_msgs()), 1)

    def test_the_intake_run_waits_for_the_main_runs_order(self):
        post("/api/send", {"thread": "T01", "text": "Orchestrator: fix the tests"}, cookie=False, agent="ORCH")
        code, out = post("/api/send", {"thread": "T01", "text": "Orchestrator: repair the tests"}, cookie=False,
                         agent=intake.LANE)
        self.assertEqual(code, 409)
        self.assertIn("open order", out["error"])
        self.assertEqual(len(self.open_msgs()), 1)
        self.assertEqual(decisions_log()[-1]["decision"], "order-held")

    def test_an_open_decision_holds_the_orchestrators_send_and_says_so(self):
        a = threads.enqueue("T01", "Decision: fix the tests", by_orch=True, orch_kind="continue")
        code, out = post("/api/send", {"thread": "T01", "text": "Orchestrator: do something else"}, cookie=False, agent="ORCH")
        self.assertEqual(code, 409)
        self.assertIn(f"open decision {a['ref']}", out["error"])
        self.assertEqual(len(self.open_msgs()), 1)
        self.assertEqual(decisions_log()[-1]["open"], f"decision {a['ref']}")

    def test_the_users_own_message_is_always_sent(self):
        threads.enqueue("T01", "Decision: fix the tests", by_orch=True, orch_kind="continue")
        code, _out = post("/api/send", {"thread": "T01", "text": "stop and tell me where you are"})
        self.assertEqual(code, 200)
        self.assertEqual(len(self.open_msgs()), 2)

    def test_a_stop_order_is_never_held(self):
        threads.enqueue("T01", "Decision: fix the tests", by_orch=True, orch_kind="continue")
        code, _out = post("/api/send", {"thread": "T01", "text": "Stop after this: commit and push.", "stop_order": True},
                          cookie=False, agent="ORCH")
        self.assertEqual(code, 200)


class EachSideSeesTheOther(Base):
    def test_the_engines_prompt_lists_open_orders_and_decisions_by_kind(self):
        threads.enqueue("T01", "Decision: fix the tests", by_orch=True, orch_kind="continue")
        post("/api/send", {"thread": "T01", "text": "Orchestrator: and tell me the result"}, cookie=False, agent="ORCH")
        lines = "\n".join(decisions.open_items_lines("T01", store.state["messages"]))
        mine = [m for m in store.state["messages"] if m["thread"] == "T01"][:1]
        self.assertIn("An ORDER is a message of the orchestrator; a DECISION is an output of yours", lines)
        self.assertIn(f"decision {mine[0]['ref']} (the decision engine, queued", lines)
        self.assertIn("Decision: fix the tests", lines)
        self.assertEqual(decisions.open_items_lines("T01", []) [0].count("nothing open"), 1)

    def test_the_orchestrators_note_lists_the_threads_open_items_by_kind(self):
        a = threads.enqueue("T01", "Decision: fix the tests", by_orch=True, orch_kind="continue")
        note = orch.board_view()
        self.assertIn(f"T01 has open: decision {a['ref']} (the decision engine, queued", note)
        self.assertIn("no second order until this is answered", note)
        a["state"] = "answered"
        self.assertNotIn("has open", orch.board_view())

    def test_the_orchestrators_prompt_names_orders_and_decisions(self):
        prompt = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
        line = next(ln for ln in prompt.splitlines() if ln.startswith("- Orders and decisions:"))
        for words in ("is an ORDER", "is a DECISION", "open order or an open decision", "refuses it (409)"):
            self.assertIn(words, line)


class AgentSees(Base):
    def test_the_run_starts_with_the_kind_and_id_under_the_message(self):
        store.state["threads"]["T01"].update(status="working")
        m = threads.enqueue("T01", "Decision: fix the tests", by_orch=True, orch_kind="continue")
        text = runs.opening("T01", m)
        self.assertTrue(text.startswith("Decision: fix the tests"))
        self.assertIn(f"decision {m['ref']}", text)
        self.assertIn(f'"Decision {m["ref"]}:"', text)
        m["state"] = "answered"                  # (an open decision would hold the order below)
        post("/api/send", {"thread": "T01", "text": "Orchestrator: fix the docs"}, cookie=False, agent="ORCH")
        order = next(x for x in store.state["messages"] if x["text"] == "Orchestrator: fix the docs")
        self.assertIn(f'"Order {order["ref"]}:"', runs.opening("T01", order))

    def test_the_orchestrators_row_sees_the_ids_of_what_its_run_reads_but_is_not_asked_to_quote_them(self):
        m = threads.enqueue("ORCH", "Events (board, 10:00): one", event=True, by_orch=True, orch_kind="events")
        text = runs.opening("ORCH", m)
        self.assertTrue(text.endswith(f"\n\n(message {m['ref']})"))
        self.assertNotIn("begin your reply", text)
        lead = {"id": "a1", "thread": "ORCH", "text": "first", "at": stamp(), "state": "queued", "ref": "aaaaaaa2", "merged": ["b1"]}
        store.state["messages"].extend([lead, {"id": "b1", "thread": "ORCH", "text": "second", "at": stamp(),
                                               "state": "merged", "ref": "bbbbbbb3"}])
        self.assertIn("(messages aaaaaaa2, bbbbbbb3)", runs.opening("ORCH", lead))

    def test_a_steered_message_is_answered_with_its_id_as_the_mark(self):
        w = steer.ReplyWatch()
        w.steered("msg1", "do it", delivered=True, ref="abcd2345")
        self.assertEqual(w.text("To your message [abcd2345]: done"), [("msg1", "done")])
        self.assertEqual(w.unanswered(), [])
        w.steered("msg2", "again", delivered=False, ref="efgh6723")
        w.took_in("(steered) ... [efgh6723] ...")
        self.assertTrue(w.pending["msg2"]["delivered"])
        self.assertIn('"To your message [efgh6723]:"', steer.nudge_text("again", "efgh6723"))


class WhoSent(Base):
    def test_the_engines_notify_is_a_decision_and_says_so(self):
        decisions.threads.enqueue("T01", "Decision (from T02): the parser API changed", by_orch=True, orch_kind="notify")
        self.assertEqual(self.open_msgs()[0]["decider"], "engine")
        self.assertTrue(decisions.__dict__ and "Decision (from {tid})" in (HERE / "board" / "orchestration" / "decisions.py").read_text(encoding="utf-8"))

    def test_the_engines_notify_is_a_decision_and_compares_like_the_boards_other_messages(self):
        # (its text is the engine's own: test_decision_engine checks that a NOTIFY goes out as "Decision (from T1): ...")
        m = threads.enqueue("T01", "Decision (from T02): the parser API changed", by_orch=True, orch_kind="notify")
        self.assertEqual((m["decider"], orders.kind_of(m["decider"])), ("engine", "decision"))
        self.assertEqual(orders.norm("Decision (from T02): the parser API changed"), orders.norm("Board (from T05): the parser API changed"))

    def test_the_orchestrators_review_limit_call_is_an_order_and_keeps_its_prefix(self):
        store.state["threads"]["T01"].update(status="need", reviewLimit={"n": 3})
        orig = web.reviewgate.decide_limit
        self.addCleanup(setattr, web.reviewgate, "decide_limit", orig)
        web.reviewgate.decide_limit = lambda tid, t, choice, text, why, by: ("", "fix the must-fix items")
        code, _out = post("/api/threads/review-limit", {"thread": "T01", "decision": "fix", "why": "x"}, cookie=False, agent="ORCH")
        m = self.open_msgs()
        self.assertEqual((code, len(m)), (200, 1))
        self.assertEqual((m[0]["decider"], m[0]["text"]), ("orchestrator", "Orchestrator: fix the must-fix items"))

    def test_a_closed_probes_note_is_a_board_message_not_a_decision_or_an_order(self):
        store.state["threads"]["T09"] = {"id": "T09", "title": "probe", "kind": "probe", "status": "need", "driver": "board",
                                         "spawned_by": "T01", "cwd": str(TMP), "updated": stamp()}
        store.state["threads"]["T01"]["waitingProbe"] = "T09"
        code, _out = post("/api/status", {"thread": "T09", "status": "done", "by": "you"})
        self.assertEqual(code, 200)
        m = self.open_msgs()
        self.assertEqual(len(m), 1)
        self.assertTrue(m[0]["text"].startswith("Board: probe T09 was closed before it reported"))
        self.assertEqual((m[0]["decider"], orders.kind_of(m[0]["decider"])), ("rule", "message"))
        self.assertIn('"message ', orders.footer(m[0]).lower().replace("(", '"'))

    def test_a_probes_result_comes_from_the_board(self):
        from board import probes
        store.state["threads"]["T09"] = {"id": "T09", "title": "probe", "kind": "probe", "status": "need", "cwd": str(TMP)}
        self.assertEqual(probes.deliver_probe_result("T01", "T09", "RESULT: it reads UTF-16"), "sent")
        m = self.open_msgs()
        self.assertEqual(len(m), 1)
        self.assertTrue(m[0]["text"].startswith("Board (from T09): RESULT: it reads UTF-16"))
        self.assertEqual(orders.kind_of(m[0]["decider"]), "message")

    def test_a_retry_after_a_broken_run_is_a_board_message(self):
        m = threads.enqueue("T01", "Board: the last run broke off (x). Continue where you stopped", by_orch=True,
                            orch_kind="retry")
        self.assertEqual((m["decider"], orders.kind_of(m["decider"])), ("rule", "message"))


class Measuring(unittest.TestCase):
    """scripts/order_stats.py counts by the same names and the same text rules as the board."""

    def setUp(self):
        sys.path.insert(0, str(HERE / "scripts"))
        import order_stats
        self.stats = order_stats
        self.addCleanup(sys.path.remove, str(HERE / "scripts"))

    def test_the_text_key_strips_every_sender_prefix_like_the_board_does(self):
        texts = ["Orchestrator: merge PR 12 now", "Decision: merge PR 13 now", "Board: merge PR 14 now",
                 "Decision (from T02): merge PR 15 now", "Board (from T05): merge PR 16 now"]
        keys = {self.stats.key({"text": t}) for t in texts}
        self.assertEqual(len(keys), 1)
        self.assertEqual(keys, {self.stats.key({"text": orders.norm(texts[0])})} | keys)
        self.assertEqual({self.stats.key({"text": t}) for t in texts}, {"merge pr # now"})

    def test_the_sender_is_the_one_the_board_recorded(self):
        base = {"thread": "T01", "state": "answered", "text": "x"}
        for who in ("engine", "orchestrator", "intake", "gate", "rule"):
            with self.subTest(who):
                self.assertEqual(self.stats.decider({**base, "by_orch": True, "orch_kind": "continue", "decider": who}), who)
        self.assertEqual(self.stats.decider({**base, "from_agent": True, "decider": "orchestrator"}), "orchestrator")
        self.assertEqual(self.stats.decider({**base, "from_agent": True, "text": "From T03 (a note): x"}), "")
        self.assertEqual(self.stats.decider({**base, "by_orch": True, "orch_kind": "continue"}), "engine")     # recorded before ids
        self.assertEqual(self.stats.decider({**base, "by_orch": True, "orch_kind": "retry", "decider": "rule"}), "rule")


class Redelivery(Base):
    def test_a_message_the_agent_answered_by_its_id_is_not_delivered_again_after_a_restart(self):
        lost = {"id": "m1", "thread": "T01", "text": "do x", "at": stamp(300), "state": "steering", "ref": "abcd2345"}
        later = {"id": "m2", "thread": "T01", "text": "go", "at": stamp(200), "state": "answered", "answeredAt": stamp(100),
                 "answer": "Decision abcd2345: done."}
        self.assertTrue(orders.answered_in([lost, later], lost))
        self.assertTrue(orders.answered_in([lost, dict(later, answer="Order abcd2345: done.")], lost))
        self.assertFalse(orders.answered_in([lost, dict(later, answer="done.")], lost))
        self.assertFalse(orders.answered_in([lost, dict(later, answeredAt=stamp(400))], lost))
        self.assertFalse(orders.answered_in([lost], lost))
        self.assertFalse(orders.answered_in([dict(lost, ref=""), later], dict(lost, ref="")))


if __name__ == "__main__":
    unittest.main()
