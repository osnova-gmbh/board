"""Follow-ups of research, report and review threads (board/followups.py): a research thread's prompt asks for a list
of recommended actions; when it finishes the board keeps the digest on the thread and tells the orchestrator once, with
every action sorted into "starts" or "the user's choice"; a thread made as a follow-up is linked to its action.
Run:  python -I tests\\test_followups.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from typing import ClassVar

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-followups-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, decider, decisions, events, followups, prompts, runs, store, summaries, web
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"
ORCH_PROMPT = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")

REPORT = """The research is merged.

```follow-ups
{"found": "Four layers fit; the hook fails open.",
 "recommends": "Fix the hook first, then the path list.",
 "costs": "Eight small and medium changes.",
 "actions": [
  {"id": "1", "title": "hook error asks", "goal": "A hook error answers ask (docs/research/guardrails.md, section 7).", "after": [], "size": "small", "choice": ""},
  {"id": "2", "title": "never-touch paths", "goal": "A never_touch list in policy.json, compiled into every engine.", "after": ["1"], "size": "medium", "choice": ""},
  {"id": "3", "title": "optional prompt guard", "goal": "A local classifier signal.", "after": ["2"], "size": "medium", "choice": "an optional extra"},
  {"id": "4", "title": "deploy the new hook to production", "goal": "Deploy it to production.", "after": [], "size": "small", "choice": ""}
 ]}
```

DONE: x
GOAL REACHED: yes
"""


class FakeRequest(web.H):
    def __init__(self, path, body, cookie=False, agent="ORCH"):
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

    def _json(self, code, obj):
        self.out = (code, obj)


def orch_call(path, body):
    r = FakeRequest(path, body)
    r.do_POST()
    return r.out


class Base(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": [], "orchEvents": {"pending": [], "sent": []}})
        store.procs.clear()
        decisions._engine_busy.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        self.started = []
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append((tid, msg["text"]))),
                                (summaries, "summarize", lambda msg: None),
                                (store, "save_and_push", lambda *a, **k: None)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        store.state["threads"]["ORCH"] = {"id": "ORCH", "title": "orch", "goal": "g", "cwd": str(TMP), "driver": "board",
                                          "status": "need", "run": "idle", "options": [], "needs": ""}

    def thread(self, tid="T05", title="research: guardrails", research=True, **kw):
        t = {"id": tid, "title": title, "goal": "g", "cwd": str(TMP), "driver": "board", "status": "working",
             "run": "idle", "options": [], "needs": "", **({"research": True} if research else {}), **kw}
        store.state["threads"][tid] = t
        return t

    def answer(self, tid, text):
        store.state["messages"].append({"id": f"m{len(store.state['messages'])}", "thread": tid, "text": "go",
                                        "state": "answered", "answer": text})

    def pending(self):
        return [e for e in store.state["orchEvents"]["pending"] if e["decision"] == "followups"]


class Parse(Base):
    def test_reads_the_block(self):
        got = followups.parse(REPORT)
        self.assertEqual(got["found"], "Four layers fit; the hook fails open.")
        self.assertEqual([a["id"] for a in got["actions"]], ["1", "2", "3", "4"])
        self.assertEqual(got["actions"][1]["after"], ["1"])
        self.assertEqual(got["actions"][1]["size"], "medium")

    def test_no_block_or_bad_json(self):
        self.assertIsNone(followups.parse("DONE: x"))
        self.assertIsNone(followups.parse("```follow-ups\nnot json\n```"))
        self.assertIsNone(followups.parse('```follow-ups\n["a"]\n```'))

    def test_list_fields_read_as_sentences(self):
        # T670 (16 Dec) gave found/recommends/costs as lists; the page showed "['a', 'b']".
        got = followups.parse('```follow-ups\n{"found": ["One.", "Two."], "recommends": ["Do it."], '
                              '"costs": [], "actions": []}\n```')
        self.assertEqual(got["found"], "One. Two.")
        self.assertEqual(got["recommends"], "Do it.")
        self.assertEqual(got["costs"], "")

    def test_unknown_after_is_dropped_and_the_last_block_wins(self):
        a = '```follow-ups\n{"actions":[{"id":"1","title":"a","after":["9","1"]}]}\n```'
        b = '```follow-ups\n{"actions":[{"id":"7","title":"b","after":["7"]}]}\n```'
        self.assertEqual(followups.parse(a)["actions"][0]["after"], [])
        self.assertEqual(followups.parse(a + "\n" + b)["actions"][0]["id"], "7")

    def test_actions_are_capped(self):
        many = {"actions": [{"id": str(i), "title": f"t{i}"} for i in range(50)]}
        got = followups.parse("```follow-ups\n" + json.dumps(many) + "\n```")
        self.assertEqual(len(got["actions"]), followups.ACTIONS_MAX)


class Sorting(Base):
    def test_choice_or_a_user_step_waits_for_the_user(self):
        got = followups.parse(REPORT)
        where = {a["id"]: followups.sort_action(a)[0] for a in got["actions"]}
        self.assertEqual(where, {"1": "starts", "2": "starts", "3": "user", "4": "user"})


class Titles(Base):
    def test_which_titles_are_research(self):
        for t in ("research: guardrails and policy engines", "board: catalogue every way a thread stops (report first)",
                  "board: architecture review of decisions and their flow", "audit the login flow", "report on usage"):
            self.assertTrue(followups.looks_like_research(t), t)
        for t in ("board: fix the review gate cap", "board: command checks for every engine", "add a stats page"):
            self.assertFalse(followups.looks_like_research(t), t)


class Prompt(Base):
    def test_a_research_thread_is_told_to_end_with_the_list(self):
        t = self.thread()
        p = prompts.prompt_for("T05", t)
        self.assertIn("```follow-ups", p)
        self.assertIn("recommends", p)

    def test_other_threads_and_reviews_are_not(self):
        self.assertEqual(followups.prompt_rule("T06", self.thread("T06", research=False)), "")
        self.assertEqual(followups.prompt_rule("T07", self.thread("T07", kind="review")), "")


class Watch(Base):
    def test_a_finished_research_thread_is_reported_once_with_its_digest(self):
        t = self.thread()
        self.answer("T05", REPORT)
        self.assertEqual(followups.watch(), [])                  # still working: nothing yet
        t["complete"] = True
        self.assertEqual(followups.watch(), ["T05"])
        self.assertEqual(followups.watch(), [])                  # once
        f = t["followups"]
        self.assertEqual(f["recommends"], "Fix the hook first, then the path list.")
        self.assertEqual([a["where"] for a in f["actions"]], ["starts", "starts", "user", "user"])
        (ev,) = self.pending()
        self.assertIn("4 recommended actions", ev["line"])
        self.assertIn("2 start, 2 wait for the user's choice", ev["line"])
        self.assertIn("hook error asks", ev["detail"])
        self.assertIn("the user's choice: an optional extra", ev["detail"])
        self.assertIn("after 1", ev["detail"])
        self.assertIn("followups", [d["decision"] for d in store.recent_decisions("T05", n=99)])

    def test_closed_thread_counts(self):
        self.thread(status="done")
        self.answer("T05", REPORT)
        self.assertEqual(followups.watch(), ["T05"])

    def test_missing_list_is_said_once(self):
        t = self.thread(complete=True)
        self.answer("T05", "All done.\nGOAL REACHED: yes")
        self.assertEqual(followups.watch(), ["T05"])
        self.assertTrue(t["followups"]["missing"])
        (ev,) = self.pending()
        self.assertIn("without the list", ev["line"])
        self.assertEqual(followups.watch(), [])

    def test_a_new_report_after_more_work_is_reported_again(self):
        self.thread(complete=True)
        self.answer("T05", REPORT)
        followups.watch()
        self.answer("T05", REPORT.replace("hook error asks", "hook error asks again"))
        self.assertEqual(followups.watch(), ["T05"])

    def test_an_old_thread_without_the_flag_is_never_reported(self):
        self.thread("T06", title="architecture review of old things", research=False, complete=True)
        self.answer("T06", "found things\nGOAL REACHED: yes")
        self.assertEqual(followups.watch(), [])
        self.assertNotIn("followups", store.state["threads"]["T06"])

    def test_review_threads_and_a_discarded_one_are_left_alone(self):
        self.thread("T08", kind="review", complete=True)
        self.thread("T09", status="done", discarded=True)
        self.answer("T08", REPORT)
        self.answer("T09", REPORT)
        self.assertEqual(followups.watch(), [])

    def test_a_thread_made_for_an_action_stays_linked_when_reported_again(self):
        t = self.thread(complete=True)
        self.answer("T05", REPORT)
        followups.watch()
        t["followups"]["actions"][0]["thread"] = "T20"
        t["followups"]["sig"] = "old"
        followups.watch()
        self.assertEqual(t["followups"]["actions"][0].get("thread"), "T20")


class Api(Base):
    def new(self, **extra):
        body = {"title": "hook error asks", "goal": "g", "cwd": str(TMP), "first_message": "do it", "size": "small", **extra}
        return orch_call("/api/threads/new", body)

    def test_research_flag_from_the_caller_or_the_title(self):
        _, out = self.new(title="research: x")
        self.assertTrue(store.state["threads"][out["thread"]].get("research"))
        _, out = self.new(title="plain work", research=True)
        self.assertTrue(store.state["threads"][out["thread"]].get("research"))
        _, out = self.new(title="research: x", research=False)
        self.assertNotIn("research", store.state["threads"][out["thread"]])
        _, out = self.new(title="plain work")
        self.assertNotIn("research", store.state["threads"][out["thread"]])

    def test_follow_up_of_links_the_thread_and_the_action(self):
        t = self.thread(complete=True)
        self.answer("T05", REPORT)
        followups.watch()
        code, out = self.new(follow_up_of={"thread": "T05", "action": "1"})
        self.assertEqual(code, 200, out)
        self.assertEqual(store.state["threads"][out["thread"]]["followUpOf"], {"thread": "T05", "action": "1"})
        self.assertEqual(t["followups"]["actions"][0]["thread"], out["thread"])
        self.assertIsNone(t["followups"]["actions"][1].get("thread"))

    def test_follow_up_of_an_unknown_thread_is_refused(self):
        code, _ = self.new(follow_up_of={"thread": "T99", "action": "1"})
        self.assertEqual(code, 400)
        code, _ = self.new(follow_up_of="T05")
        self.assertEqual(code, 400)



class Record(Base):
    DIGEST: ClassVar[dict] = {"found": "f", "recommends": "r", "costs": "c", "actions": [
        {"id": "1", "title": "first", "goal": "do the first", "size": "small"},
        {"id": "2", "title": "second", "goal": "deploy it to production", "after": ["1"]}]}

    def post(self, body, orch=True):
        r = FakeRequest("/api/threads/follow-ups", body, agent="ORCH" if orch else "T77")
        r.do_POST()
        return r.out

    def test_a_finished_thread_gets_its_digest_recorded_once(self):
        t = self.thread("T05", research=False, status="done")
        code, out = self.post({"thread": "T05", **self.DIGEST}, orch=False)
        self.assertEqual(code, 200, out)
        self.assertEqual([a["where"] for a in t["followups"]["actions"]], ["starts", "user"])
        other = FakeRequest("/api/threads/follow-ups", {"thread": "T05", **self.DIGEST}, agent="T88")
        other.do_POST()
        code = other.out[0]
        self.assertEqual(code, 409)                                       # the first caller wins
        code, out = self.post({"thread": "T05", **self.DIGEST, "found": "changed"}, orch=True)
        self.assertEqual(code, 200)                                       # the orchestrator may change it
        self.assertEqual(t["followups"]["found"], "changed")
        self.assertIn("followups-recorded", [d["decision"] for d in store.recent_decisions("T05", n=99)])
        self.assertEqual(followups.watch(), [])                           # recording sends nothing to the orchestrator
        self.assertEqual(self.pending(), [])

    def test_record_survives_repeated_scans_with_existing_and_new_links(self):
        t = self.thread(complete=True)
        self.answer("T05", "Research complete without a block.")
        self.assertEqual(followups.watch(), ["T05"])
        self.thread("T30", followUpOf={"thread": "T05", "action": "2"})
        self.assertEqual(self.post({"thread": "T05", **self.DIGEST})[0], 200)
        self.thread("T31")
        self.assertEqual(followups.link("T31", {"thread": "T05", "action": "1"}), "")
        recorded = json.loads(json.dumps(t["followups"]))
        event_count = len(self.pending())
        for answer in (None, "Still complete.", "```follow-ups\ninvalid json\n```"):
            if answer:
                self.answer("T05", answer)
            self.assertEqual(followups.watch(), [])
            self.assertEqual(followups.watch(), [])
            self.assertEqual(t["followups"], recorded)
            self.assertEqual(len(self.pending()), event_count)
        self.assertEqual([a["thread"] for a in recorded["actions"]], ["T31", "T30"])
        self.assertEqual([a["where"] for a in recorded["actions"]], ["starts", "user"])
        self.answer("T05", REPORT)
        self.assertEqual(followups.watch(), ["T05"])
        self.assertEqual([a["thread"] for a in t["followups"]["actions"][:2]], ["T31", "T30"])
        self.assertEqual(followups.watch(), [])
        self.assertEqual(len(self.pending()), event_count + 1)

    def test_record_superseded_only_by_a_different_valid_report(self):
        t = self.thread(status="done")
        self.answer("T05", REPORT)
        self.thread("T30", followUpOf={"thread": "T05", "action": "2"})
        self.assertEqual(self.post({"thread": "T05", **self.DIGEST})[0], 200)
        recorded = json.loads(json.dumps(t["followups"]))
        for _ in range(3):
            self.assertEqual(followups.watch(), [])
            self.assertEqual(t["followups"], recorded)
        self.answer("T05", REPORT.replace("hook error asks", "revised recommendation"))
        self.assertEqual(followups.watch(), ["T05"])
        self.assertEqual(t["followups"]["actions"][0]["title"], "revised recommendation")
        self.assertEqual(t["followups"]["actions"][1]["thread"], "T30")
        self.assertEqual([a["where"] for a in t["followups"]["actions"]], ["starts", "starts", "user", "user"])
        self.assertEqual(followups.watch(), [])
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(t["status"], "done")

    def test_new_valid_report_can_explicitly_recommend_no_actions(self):
        t = self.thread(complete=True)
        self.assertEqual(self.post({"thread": "T05", **self.DIGEST})[0], 200)
        self.answer("T05", '```follow-ups\n{"found":"All addressed", "actions":[]}\n```')
        self.assertEqual(followups.watch(), ["T05"])
        self.assertEqual(t["followups"]["actions"], [])
        self.assertEqual(t["followups"]["found"], "All addressed")
        self.assertEqual(followups.watch(), [])
        self.assertIn("no recommended actions", self.pending()[0]["line"])

    def test_legacy_record_without_report_signature_survives_missing_report(self):
        t = self.thread(complete=True)
        self.assertEqual(self.post({"thread": "T05", **self.DIGEST})[0], 200)
        del t["followups"]["report_sig"]
        self.assertEqual(followups.watch(), [])
        self.assertEqual(t["followups"]["found"], "f")
        t["discarded"] = True
        self.answer("T05", REPORT)
        self.assertEqual(followups.watch(), [])
        self.assertEqual(t["followups"]["found"], "f")

    def test_refused_for_a_running_thread_a_missing_thread_and_a_bad_digest(self):
        self.thread("T05", research=False, run="running")
        self.assertEqual(self.post({"thread": "T05", **self.DIGEST})[0], 409)
        self.assertEqual(self.post({"thread": "T99", **self.DIGEST})[0], 404)
        self.thread("T06", research=False, complete=True)
        self.assertEqual(self.post({"thread": "T06", "actions": "x"})[0], 200)   # no actions is a digest with none
        self.assertEqual(self.post({"thread": "T06", "found": "f"}, orch=True)[0], 200)

    def test_threads_made_before_the_digest_are_linked_to_their_actions(self):
        self.thread("T05", research=False, status="done")
        self.thread("T30", research=False, followUpOf={"thread": "T05", "action": "2"})
        code, _ = self.post({"thread": "T05", **self.DIGEST}, orch=False)
        self.assertEqual(code, 200)
        acts = {a["id"]: a for a in store.state["threads"]["T05"]["followups"]["actions"]}
        self.assertEqual(acts["2"]["thread"], "T30")
        self.assertNotIn("thread", acts["1"])

    def test_the_same_recorder_may_record_again_another_may_not(self):
        t = self.thread("T05", research=False, status="done")
        self.assertEqual(self.post({"thread": "T05", **self.DIGEST}, orch=False)[0], 200)
        self.assertEqual(self.post({"thread": "T05", **self.DIGEST, "found": "again"}, orch=False)[0], 200)
        self.assertEqual(t["followups"]["found"], "again")
        other = FakeRequest("/api/threads/follow-ups", {"thread": "T05", **self.DIGEST}, agent="T88")
        other.do_POST()
        self.assertEqual(other.out[0], 409)

    def test_a_missing_list_can_be_filled(self):
        t = self.thread(complete=True)
        self.answer("T05", "done\nGOAL REACHED: yes")
        followups.watch()
        self.assertTrue(t["followups"]["missing"])
        self.assertEqual(self.post({"thread": "T05", **self.DIGEST}, orch=False)[0], 200)
        self.assertFalse(t["followups"].get("missing"))


class OrchestratorPrompt(Base):
    def test_it_knows_what_to_do_with_the_event(self):
        self.assertIn("Follow-ups of research", ORCH_PROMPT)
        self.assertIn("follow_up_of", ORCH_PROMPT)
        self.assertIn("one question for the user with the list", ORCH_PROMPT)
        self.assertIn("/api/threads/follow-ups", ORCH_PROMPT)

    def test_event_kind_is_known(self):
        self.assertIn("followups", events.EVENT_WORDS)
        self.assertIn("followups", config.DEFAULT_EVENTS["defaults"])


if __name__ == "__main__":
    unittest.main()
