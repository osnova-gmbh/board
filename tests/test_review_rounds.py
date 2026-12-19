"""The orchestrator's review round (board/rounds.py): every 15 minutes (on by default; the settings menu switches it off
or changes the interval) the board sends ORCH one event listing the threads that need attention, one line each with
what is wrong and the thread's latest closing lines. Nothing is sent when the list is empty, a thread unchanged since
the round that listed it is not listed again for an hour, a round ORCH gave no usable answer to is sent again, and a
round waits while ORCH runs or is on hold.
Run:  python -I tests\\test_review_rounds.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-rounds-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
import test_index_ui as ui
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, payload, rounds, store, web
assert config.DATA == TMP, "tests must never touch the real data folder"
ORCH_PROMPT = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")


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


def call(path, body, **kw):
    r = FakeRequest(path, body, **kw)
    r.do_POST()
    return r.out


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done"}},
                            "messages": [], "permissions": []})
        store.procs.clear()
        self.sent, self.prs = [], {}
        self.addCleanup(setattr, rounds.threads, "enqueue", rounds.threads.enqueue)
        self.addCleanup(setattr, rounds, "PR_CHECK", rounds.PR_CHECK)
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        self.orch_reply = {"state": "answered", "answer": "T01: sent it the fix."}   # how ORCH's run on a round ends
        rounds.threads.enqueue = self.fake_enqueue
        rounds.PR_CHECK = lambda pr: self.prs.get(pr, "")
        store.save_and_push = lambda: None
        self.n = 0

    def fake_enqueue(self, tid, text, **kw):
        self.sent.append((tid, text, kw))
        if self.orch_reply is None:
            return None                                                     # the message never went out
        return self.msg(tid, text=text, **kw, **self.orch_reply)

    def thread(self, tid, ago=0, **kw):
        t = {"id": tid, "title": f"work {tid}", "status": "need", "updated": stamp(ago), "done": f"{tid} did a thing",
             "left": "nothing", "needs": "", **kw}
        store.state["threads"][tid] = t
        return t

    def msg(self, tid, **kw):
        self.n += 1
        m = {"id": f"m{self.n}", "thread": tid, "text": "go", "at": stamp(), "state": "answered", "answer": "ok", **kw}
        store.state["messages"].append(m)
        return m


class ForgottenHandoff(Base):
    def test_ignored_handoff_resurfaces_then_escalates(self):
        t = self.thread("T01", ago=3600, handoff={"item": "finish deployment"},
                        parked={"on": "orchestrator", "note": "finish deployment"})
        first = rounds.run_round(force=True)
        self.assertIn("still unresolved", first)
        second = rounds.run_round(force=True)
        self.assertIn("still unresolved", second)
        self.assertTrue(t["handoff"])
        self.assertIn("still unresolved", rounds.run_round(force=True))
        self.assertTrue(t["handoff"])
        self.assertIsNone(rounds.run_round(force=True))
        self.assertNotIn("handoff", t)
        self.assertNotIn("parked", t)
        self.assertEqual(t["status"], "need")
        self.assertIn("three review rounds", t["needs"])
        self.assertTrue(rounds.status.asks_user("T01", t))
        self.assertNotIn("T01", rounds.box()["seen"])
        self.assertIsNone(rounds.run_round(force=True))

    def test_persisted_retry_survives_reload_and_new_handoff_resets_it(self):
        t = self.thread("T01", handoff={"item": "deploy", "at": "first"})
        rounds.run_round(force=True)
        rounds.run_round(force=True)
        saved = json.loads(json.dumps(store.state))
        store.state.clear()
        store.state.update(saved)
        t = store.state["threads"]["T01"]
        t["handoff"] = {"item": "different deployment", "at": "second"}
        self.assertIn("different deployment", rounds.run_round(force=True))
        self.assertEqual(rounds.box()["seen"]["T01"]["misses"], 0)
        rounds.run_round(force=True)
        saved = json.loads(json.dumps(store.state))
        store.state.clear()
        store.state.update(saved)
        rounds.run_round(force=True)
        self.assertIn("handoff", store.state["threads"]["T01"])
        rounds.run_round(force=True)
        self.assertNotIn("handoff", store.state["threads"]["T01"])

    def test_legacy_and_deleted_round_references_resurface(self):
        self.thread("T01", status="working", handoff={"item": "deploy"})
        rounds.box()["seen"]["T01"] = "legacy signature"
        self.assertIn("still unresolved", rounds.run_round(force=True))
        store.state["messages"][-1]["state"] = "deleted"
        self.assertIn("still unresolved", rounds.run_round(force=True))
        self.assertEqual(rounds.box()["seen"]["T01"]["misses"], 0)

    def test_failed_orch_rounds_also_have_a_bound(self):
        self.orch_reply = {"state": "failed", "answer": ""}
        t = self.thread("T01", handoff={"item": "deploy"})
        rounds.run_round(force=True)
        rounds.run_round(force=True)
        rounds.run_round(force=True)
        self.assertTrue(t["handoff"])
        rounds.run_round(force=True)
        self.assertNotIn("handoff", t)
        self.assertIn("three review rounds", t["needs"])

    def test_missing_round_message_does_not_suppress_handoff(self):
        t = self.thread("T01", handoff={"item": "deploy"})
        rounds.run_round(force=True)
        store.state["messages"].clear()
        self.assertIn("T01", rounds.run_round(force=True))
        self.assertTrue(t["handoff"])
        self.assertEqual(rounds.box()["seen"]["T01"]["misses"], 0)

    def test_run_wait_close_and_hold_do_not_escalate(self):
        for change in ({"run": "running"}, {"waitFor": {"text": "CI"}}, {"status": "done"},
                       {"hold": {"by": "user"}}, {"startWhen": {"text": "CI"}}):
            with self.subTest(change=change):
                t = self.thread("T01", handoff={"item": "deploy"})
                rounds.run_round(force=True)
                t.update(change)
                rounds.run_round(force=True)
                self.assertTrue(t["handoff"])
                self.assertNotIn("T01", rounds.box()["seen"])

    def test_queued_orch_round_waits_without_counting_a_miss(self):
        self.orch_reply = {"state": "queued", "answer": ""}
        t = self.thread("T01", handoff={"item": "deploy"})
        rounds.run_round(force=True)
        self.assertIsNone(rounds.run_round(force=True))
        self.assertTrue(t["handoff"])
        self.assertEqual(rounds.box()["seen"]["T01"]["misses"], 0)


class TabClassification(Base):
    def test_api_and_live_browser_classify_the_same_observable_states(self):
        cases = [
            ({"status": "working"}, [], [], "need"),
            ({"run": "running"}, [], [], "working"),
            ({"deciding": True}, [], [], "working"),
            ({}, [{"state": "queued"}], [], "working"),
            ({"startWhen": {"text": "CI"}}, [{"state": "pending"}], [], "waiting"),
            ({"startWhen": {"text": "CI", "blocked": "closed"}}, [], [], "need"),
            ({"waitFor": {"text": "CI"}}, [], [], "waiting"),
            ({"waitFor": {"text": "CI"}, "parked": {"on": "outside", "note": "CI"}}, [], [], "waiting"),
            ({"trunkQueue": {"state": "queued"}, "parked": {"on": "outside", "note": "Trunk merge queue"}}, [], [], "waiting"),
            ({"handoff": {"item": "deploy"}}, [], [], "waiting"),
            ({"parked": {"note": "vendor"}}, [], [], "need"),
            ({"parked": {"on": "outside", "note": "Azure outage"}}, [], [], "need"),
            # a continue brake still resting: the board goes on by itself, nothing is asked; past its end it shows
            ({"limit": {"until": "2099-01-01T00:00:00Z", "rest": "brake", "why": "brake: 10 automatic continues in a row (limit 10)"}}, [], [], "waiting"),
            ({"limit": {"until": "2001-01-01T00:00:00Z", "rest": "brake", "why": "brake: 10 automatic continues in a row (limit 10)"}}, [], [], "need"),
            ({"limit": {"until": "2099-01-01T00:00:00Z", "rest": "brake", "why": "brake: 40 decisions"}}, [], [], "waiting"),
            ({"limit": {"until": "2099-01-01T00:00:00Z", "when": "4:30am"}}, [], [], "need"),
            ({"slotWait": {"reason": "cloud_runs_max", "limit": 2}}, [{"state": "queued"}], [], "waiting"),
            ({"held": True}, [{"state": "held"}], [], "paused"),
            ({"hold": {"by": "orch"}}, [{"state": "queued"}], [], "paused"),
            ({"hold": {"by": "user"}}, [{"state": "queued"}], [], "paused"),
            ({"hold": {"by": "user"}, "snoozeUntil": "2099-01-01T00:00:00Z"}, [{"state": "queued"}], [], "waiting"),
            ({"snoozeUntil": "2099-01-01T00:00:00Z"}, [], [], "waiting"),
            ({"snoozeUntil": "2000-01-01T00:00:00Z"}, [], [], "need"),
            ({"run": "running"}, [], [{"state": "waiting"}], "need"),
            ({"hold": {"by": "user"}}, [], [{"state": "waiting"}], "need"),
            ({"hold": {"by": "user"}, "snoozeUntil": "2099-01-01T00:00:00Z"}, [], [{"state": "waiting"}], "waiting"),
            ({"run": "running", "snoozeUntil": "2099-01-01T00:00:00Z"}, [], [{"state": "waiting"}], "waiting"),
            ({"status": "done", "handoff": {"item": "old"}}, [], [], "done"),
            ({"status": "done"}, [{"state": "answered", "answer": "closed just now", "answeredAt": stamp()}], [], "done"),
            ({}, [{"state": "answered", "answer": "ok", "answeredAt": stamp()}], [], "working"),
            ({}, [{"state": "answered", "answer": "ok", "answeredAt": stamp(600)}], [], "need"),
        ]
        for fields, messages, permissions, expected in cases:
            with self.subTest(fields=fields, messages=messages, permissions=permissions):
                t = {"id": "T01", "status": "need", **fields}
                ms = [{"thread": "T01", "id": "m1", **m} for m in messages]
                ps = [{"thread": "T01", "id": "p1", **p} for p in permissions]
                page = payload.page_state({"threads": {"T01": t}, "messages": ms, "permissions": ps})
                self.assertEqual(page["threads"]["T01"]["tab"], expected)
                visible_messages, visible_permissions = page["messages"], page["permissions"]
                script = (f"S.messages={json.dumps(visible_messages)}; S.permissions={json.dumps(visible_permissions)};"
                          f"console.log(JSON.stringify(tabOf({json.dumps(t)})));")
                self.assertEqual(ui.run(script), expected)


class ListContents(Base):
    def test_every_kind_is_listed_with_its_closing_lines(self):
        self.thread("T01", needs="pick the product name")
        self.thread("T02"); self.msg("T02", state="failed", brokeOff=True)
        self.thread("T03"); self.msg("T03", state="failed", stalled=18)
        self.thread("T04", ago=20 * 60, parked={"note": "the staging deploy", "why": "outside"})
        self.thread("T05", ago=5 * 60)                                       # waits only 5 min: not yet
        self.thread("T06", complete=True)
        self.thread("T07"); self.msg("T07", reviewThread="T70",
                                     answer="T70 (quality review) reported:\n\nVERDICT: concerns\nMUST FIX: the test is missing\n")
        self.thread("T08", ago=60); self.msg("T08", answer="PR: https://github.com/acme/app/pull/12")
        self.prs["acme/app#12"] = "red checks: tests"
        self.thread("T09", startWhen={"text": "acme/app#3 is merged", "blocked": "PR acme/app#3 was closed without a merge"})
        self.thread("T10", run="running", needs="x")                         # working: left alone
        self.thread("T11", status="done", needs="x")                         # closed
        self.thread("T12", needs="x", hold={"why": "user said stop"})        # on hold
        self.thread("T13"); self.msg("T13", state="stopped")
        self.thread("T14", startWhen={"text": "T02 is done"})                # waits to start: fine
        self.thread("T15", ago=3600, kind="review")                          # a review thread is not listed
        self.thread("T16", needs="deploy it to production")                  # only the user decides that: counted, not listed

        text = rounds.run_round(force=True)
        self.assertEqual(len(self.sent), 1)
        tid, sent, kw = self.sent[0]
        self.assertEqual((tid, sent), ("ORCH", text))
        self.assertTrue(kw.get("event") and kw.get("auto") and kw.get("by_orch"))
        self.assertEqual(kw.get("orch_kind"), "review-round")
        self.assertTrue(text.startswith("Review round (board, "))
        lines = {ln[2:5]: ln for ln in text.splitlines() if ln.startswith("- ")}
        self.assertEqual(sorted(lines), ["T01", "T02", "T03", "T04", "T07", "T08", "T09", "T13"])   # not T06, T16: the user's
        self.assertIn("in needs you: pick the product name", lines["T01"])
        self.assertIn("broke off", lines["T02"])
        self.assertIn("went silent for 18 min", lines["T03"])
        self.assertIn("parked for 20 min on: the staging deploy", lines["T04"])
        self.assertIn("review said concerns: must fix the test is missing", lines["T07"])
        self.assertIn("pull request acme/app#12: red checks: tests", lines["T08"])
        self.assertIn("can no longer happen", lines["T09"])
        self.assertIn("was stopped", lines["T13"])
        self.assertIn("Latest: DONE: T01 did a thing · LEFT: nothing · NEEDS YOU: pick the product name", lines["T01"])
        last = store.state["orchRounds"]["last"]
        self.assertEqual(last["result"], "sent 8: T01, T02, T03, T04, T07, T08, T09, T13; 2 wait for the user")
        self.assertEqual(last["waits_for_user"], 2)                          # T06 (accepting is theirs) and T16

    def test_a_review_answered_by_a_fix_is_not_listed(self):
        self.thread("T07", ago=60)
        self.msg("T07", reviewThread="T70", answer="VERDICT: stop\nMUST FIX: all of it\n")
        self.msg("T07", text="Orchestrator: must-fix items ...", by_orch=True, orch_kind="review-fix", answer="fixed")
        self.assertIsNone(rounds.run_round(force=True))

    def test_merge_conflicts_are_listed(self):
        self.thread("T08", ago=60); self.msg("T08", answer="opened https://github.com/acme/app/pull/7")
        self.prs["acme/app#7"] = "merge conflicts"
        self.assertIn("acme/app#7: merge conflicts", rounds.run_round(force=True))

    def test_prompt_has_the_rule(self):
        self.assertIn('"Review round (board, HH:MM):"', ORCH_PROMPT)
        for words in ("send a failed review's findings", "merge a pull request whose checks are green",
                      "open a fix thread", "Leave in needs you only what is the user's own", "one short line per thread",
                      "Act on what you can move", "waits for the user", "never tell a finished thread to wrap up"):
            self.assertIn(words, ORCH_PROMPT)
        round_rule = next(ln for ln in ORCH_PROMPT.splitlines() if ln.startswith("- Review rounds:"))
        self.assertNotIn("Act on every item", round_rule)
        self.assertNotIn("goal is reached but not accepted", round_rule)

    def test_a_finished_thread_and_a_user_only_step_are_counted_not_listed(self):
        self.thread("T01", complete=True)
        self.thread("T02", needs="deploy it to production")
        self.thread("T03", complete=True, needs="pick a name")               # reached its goal: waits for accepting
        self.assertIsNone(rounds.run_round(force=True))
        self.assertEqual(self.sent, [])
        last = store.state["orchRounds"]["last"]
        self.assertEqual((last["result"], last["waits_for_user"]), ("nothing to look at; 3 wait for the user", 3))
        self.thread("T04", needs="pick a name")                              # ORCH can decide this one
        self.assertIn("T04", rounds.run_round(force=True) or "")
        self.assertEqual(store.state["orchRounds"]["last"]["waits_for_user"], 3)
        self.assertNotIn("T01", self.sent[0][1])
        self.assertIn("what you can move", self.sent[0][1])
        self.assertIn("waits for the user", self.sent[0][1])

    def test_a_thread_listed_for_a_fault_is_not_also_counted_for_the_user(self):
        self.thread("T01", complete=True); self.msg("T01", state="failed", brokeOff=True)
        self.assertIn("T01", rounds.run_round(force=True) or "")
        self.assertNotIn("waits_for_user", store.state["orchRounds"]["last"])


class SkipUnchanged(Base):
    def test_unchanged_threads_are_not_repeated(self):
        self.thread("T01", needs="pick a name")
        self.thread("T02", ago=30 * 60)
        self.assertIsNotNone(rounds.run_round(force=True))
        self.sent.clear()
        self.assertIsNone(rounds.run_round(force=True))                      # nothing changed (only the minutes)
        self.assertEqual(self.sent, [])
        self.assertEqual(store.state["orchRounds"]["last"]["result"], "nothing new (2 unchanged)")
        store.state["threads"]["T01"]["needs"] = "pick a colour"             # T01 moved on: only it is listed
        text = rounds.run_round(force=True)
        self.assertIn("T01", text)
        self.assertNotIn("T02", text)

    def test_a_thread_that_recovered_and_falls_back_is_listed_again(self):
        self.thread("T01", needs="pick a name")
        rounds.run_round(force=True)
        store.state["threads"]["T01"]["needs"] = ""
        rounds.run_round(force=True)                                         # fine now: forgotten
        store.state["threads"]["T01"]["needs"] = "pick a name"
        self.assertIn("T01", rounds.run_round(force=True) or "")


class ResendAndRelist(Base):
    def test_a_round_that_got_no_usable_answer_is_sent_again(self):
        for reply in ({"state": "failed", "answer": "You've hit your weekly limit · resets Dec 15, 9am"},
                      {"state": "answered", "answer": "You've hit your weekly limit · resets Dec 15, 9am"},
                      {"state": "answered", "answer": "the run ended with an error: API Error: 500"},
                      {"state": "answered", "answer": ""},
                      {"state": "failed", "answer": "the run ended without an answer.", "brokeOff": True},
                      {"state": "stopped", "answer": "stopped by you."}):
            with self.subTest(reply=reply):
                store.state["messages"].clear()
                store.state.pop("orchRounds", None)
                self.thread("T01", needs="pick a name")
                self.orch_reply = reply
                self.assertIn("T01", rounds.run_round(force=True) or "")
                self.orch_reply = {"state": "answered", "answer": "T01: asked the user."}
                self.assertIn("T01", rounds.run_round(force=True) or "")        # nothing changed, still sent again
                self.assertIsNone(rounds.run_round(force=True))                   # answered now: not repeated

    def test_a_message_that_never_went_out_is_sent_again(self):
        self.thread("T01", needs="pick a name")
        self.orch_reply = None
        self.assertIsNotNone(rounds.run_round(force=True))
        self.orch_reply = {"state": "answered", "answer": "ok"}
        self.assertIn("T01", rounds.run_round(force=True) or "")

    def test_a_round_still_waiting_for_orch_is_not_repeated(self):
        self.thread("T01", needs="pick a name")
        self.orch_reply = {"state": "running", "answer": ""}
        now = time.time()
        rounds.run_round(now, force=True)
        store.state["threads"]["ORCH"]["run"] = "done"
        store.state["messages"][-1]["state"] = "steered"                    # not answered yet, not failed either
        self.assertIsNone(rounds.run_round(now + 60, force=True))

    def test_an_unchanged_item_is_never_listed_again_however_long_it_stays_open(self):
        self.thread("T01", needs="pick a name")
        self.thread("T02", ago=30 * 60)
        now = time.time()
        self.assertIsNotNone(rounds.run_round(now, force=True))
        for hours in (1, 2, 5, 24):
            self.assertIsNone(rounds.run_round(now + hours * 3600, force=True))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(store.state["orchRounds"]["last"]["result"], "nothing new (2 unchanged)")
        store.state["threads"]["T02"]["parked"] = {"note": "the staging deploy"}      # it changed: listed
        text = rounds.run_round(now + 25 * 3600, force=True)
        self.assertIn("T02", text or "")
        self.assertNotIn("T01", text or "")

    def test_a_resolved_item_is_not_listed_again(self):
        self.thread("T01", needs="pick a name")
        now = time.time()
        rounds.run_round(now, force=True)
        store.state["threads"]["T01"].update(needs="", status="working", run="running")    # resolved: it works on again
        self.assertIsNone(rounds.run_round(now + 2 * 3600, force=True))
        self.assertEqual(self.sent[1:], [])

    def test_seen_from_before_the_upgrade_still_reads(self):
        self.thread("T01", needs="pick a name")
        items = rounds.attention()
        rounds.box()["seen"] = {"T01": items[0]["sig"]}                     # the old form: a bare sig
        self.assertIsNone(rounds.run_round(force=True))                      # unchanged: not listed again
        rounds.box()["seen"] = {"T01": "an older sig"}
        self.assertIn("T01", rounds.run_round(force=True) or "")             # changed since: listed


class SkipBusy(Base):
    def test_waits_while_orch_runs_and_comes_after_its_run(self):
        self.thread("T01", needs="pick a name")
        store.procs["ORCH"] = object()
        self.assertIsNone(rounds.run_round(time.time()))
        self.assertEqual(self.sent, [])
        self.assertNotIn("lastAt", store.state["orchRounds"])                # still due
        store.procs.clear()
        self.msg("ORCH", state="queued")                                     # a message waits for ORCH: still busy
        self.assertIsNone(rounds.run_round(time.time()))
        store.state["messages"].clear()
        self.assertIsNotNone(rounds.run_round(time.time()))                  # ORCH is free: the round goes now

    def test_on_hold_skips(self):
        self.thread("T01", needs="pick a name")
        store.state["threads"]["ORCH"]["hold"] = {"why": "stop"}
        self.assertIsNone(rounds.run_round(force=True))
        self.assertEqual(self.sent, [])
        self.assertIn("on hold", store.state["orchRounds"]["last"]["result"])


class EmptyAndTiming(Base):
    def test_empty_list_sends_nothing(self):
        self.thread("T01", ago=60)                                           # idle a minute: fine
        self.thread("T02", status="done")
        self.assertIsNone(rounds.run_round(force=True))
        self.assertEqual(self.sent, [])
        self.assertEqual(store.state["orchRounds"]["last"]["result"], "nothing to look at")

    def test_interval_and_off(self):
        self.thread("T01", needs="pick a name")
        now = time.time()
        self.assertIsNotNone(rounds.run_round(now))                          # on by default, first round at once
        store.state["threads"]["T01"]["needs"] = "other"
        self.assertIsNone(rounds.run_round(now + 14 * 60))                   # not due before 15 min
        self.assertIsNotNone(rounds.run_round(now + 15 * 60))
        store.state["threads"]["T01"]["needs"] = "third"
        rounds.set_rounds(on=False)
        self.assertIsNone(rounds.run_round(now + 60 * 60))


    def test_tick_runs_the_round_off_the_loop(self):
        self.thread("T01", needs="pick a name")
        rounds.tick()
        for _ in range(100):
            if self.sent:
                break
            time.sleep(0.02)
        self.assertEqual(self.sent[0][0], "ORCH")
        rounds._running.acquire()                                            # the round's thread is over
        rounds._running.release()
        rounds.tick()                                                        # not due again for 15 min
        time.sleep(0.05)
        self.assertEqual(len(self.sent), 1)


class Setting(Base):
    def test_page_sets_it_and_agents_cannot(self):
        code, out = call("/api/orch-rounds", {"on": False, "every_min": 30})
        self.assertEqual((code, out["on"], out["every_min"]), (200, False, 30))
        self.assertEqual(call("/api/orch-rounds", {"every_min": 1})[1]["every_min"], rounds.MIN_EVERY)
        self.assertEqual(call("/api/orch-rounds", {"every_min": "x"})[0], 400)
        code, _ = call("/api/orch-rounds", {"on": True}, cookie=False, agent="ORCH")
        self.assertEqual(code, 403)
        self.assertFalse(store.state["orchRounds"]["on"])

    def test_page_shows_the_last_round(self):
        before, after, off = ui.page_run("""
          const rounds={on:true,every_min:9}; S.threads.ORCH={id:"ORCH",rounds};
          const before=roundsLine(); rounds.last={at:"2026-01-01T10:20:00Z",result:"2 reviewed"};
          const after=roundsLine(); rounds.on=false;
          console.log(JSON.stringify([before,after,roundsLine()]));
        """)
        self.assertIn("every 9 min · none yet", before)
        self.assertRegex(after, r"every 9 min · last .+: 2 reviewed")
        self.assertIn("round: off", off)


class ReviewFixes(Base):
    def test_page_state_carries_the_round(self):
        self.thread("T01", needs="pick a name")
        rounds.run_round(force=True)
        with store.lock:
            page = payload.page_state(store.state)
        r = page["threads"]["ORCH"]["rounds"]
        self.assertEqual((r["on"], r["every_min"]), (True, 15))
        self.assertTrue(r["last"]["result"].startswith("sent 1: T01"))
        rounds.set_rounds(on=False, every_min=30)
        r = payload.page_state(store.state)["threads"]["ORCH"]["rounds"]
        self.assertEqual((r["on"], r["every_min"]), (False, 30))

    def test_bad_values_in_the_state_file_are_repaired(self):
        self.thread("T01", needs="pick a name")
        store.state["orchRounds"] = {"on": "false", "every_min": "15m", "lastAt": "x", "seen": []}
        self.assertTrue(rounds.due())                                        # no crash, and on
        self.assertEqual(rounds.box()["every_min"], 15)
        store.state["orchRounds"]["every_min"] = 0
        self.assertEqual(rounds.box()["every_min"], rounds.MIN_EVERY)        # never a round every 10 s
        store.state["orchRounds"]["every_min"] = None
        self.assertIsNotNone(rounds.run_round(time.time()))

    def test_a_thread_that_moved_on_during_the_lookups_is_not_listed(self):
        self.thread("T02", ago=60); self.msg("T02", state="failed", brokeOff=True,
                                             answer="see https://github.com/acme/app/pull/5")

        def lookup(pr):                                                      # the user continues T02 meanwhile
            store.state["threads"]["T02"]["run"] = "running"
            return "red checks: tests"
        rounds.PR_CHECK = lookup
        self.assertIsNone(rounds.run_round(force=True))
        self.assertEqual(self.sent, [])

    def test_a_usage_limit_failure_is_not_a_broken_run(self):
        self.thread("T02", ago=60); self.msg("T02", state="failed", limit="18:00")
        self.thread("T03", ago=60); self.msg("T03", state="failed", account="spent")
        self.assertIsNone(rounds.run_round(force=True))

    def test_busy_orch_starts_no_round_thread(self):
        self.thread("T01", needs="pick a name")
        store.procs["ORCH"] = object()
        rounds.tick()
        self.assertTrue(rounds._running.acquire(blocking=False))            # no round thread holds it
        rounds._running.release()
        self.assertNotIn("lastAt", store.state["orchRounds"])


class PrLookups(Base):
    def test_lookups_rotate_so_later_threads_are_covered(self):
        self.addCleanup(setattr, rounds, "PRS_PER_ROUND", rounds.PRS_PER_ROUND)
        rounds.PRS_PER_ROUND = 2
        for k in (1, 2, 3):
            self.thread(f"T0{k}", ago=60); self.msg(f"T0{k}", answer=f"https://github.com/acme/app/pull/{k}")
        asked = []
        rounds.PR_CHECK = lambda pr: asked.append(pr) or ""
        now = time.time()
        rounds.run_round(now, force=True)
        rounds.run_round(now + 1, force=True)
        self.assertEqual(asked[:2], ["acme/app#1", "acme/app#2"])
        self.assertEqual(asked[2], "acme/app#3")                             # never asked: it goes first now
        self.assertEqual(set(asked), {"acme/app#1", "acme/app#2", "acme/app#3"})

    def test_a_failed_lookup_is_unknown_not_a_change(self):
        self.thread("T08", ago=60); self.msg("T08", answer="https://github.com/acme/app/pull/12")
        self.prs["acme/app#12"] = "red checks: tests"
        self.assertIn("acme/app#12: red checks", rounds.run_round(force=True) or "")
        rounds.PR_CHECK = lambda pr: None                                    # gh fails: what was known stays
        self.assertIsNone(rounds.run_round(force=True))
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(store.state["orchRounds"]["last"]["result"].startswith("nothing new"))
        rounds.PR_CHECK = lambda pr: ""                                      # fine now: the item goes
        self.assertIsNone(rounds.run_round(force=True))
        self.assertEqual(store.state["orchRounds"]["last"]["result"], "nothing to look at")

    def test_a_failed_first_lookup_lists_nothing(self):
        self.thread("T08", ago=60); self.msg("T08", answer="https://github.com/acme/app/pull/12")
        rounds.PR_CHECK = lambda pr: None
        self.assertIsNone(rounds.run_round(force=True))
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
