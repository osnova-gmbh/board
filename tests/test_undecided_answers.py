"""A finished answer with no decision carried out on it is decided again (decisions.undecided_answers), and a check
the orchestrator's own order ruled not needed keeps no finished thread from "accept as done" (textrules.note_of).

Both replays rebuild a thread's history as the board recorded it on 13 Dec (its row, its last messages, its decision
log), cut down to what the decision reads, with the times moved so that the last answer came in ten minutes ago:
- T224: its answer (goal reached, nothing left or asked) came in at 18:08:30 while the board was going down; no
  decision was ever recorded on it. Its note named a check the order had ruled not needed.
- T116: the board decided a quality review on its answer at 18:08:53; the board went down before the review's
  message was saved, and no review ever ran.
Run:  python -I tests\\test_undecided_answers.py
"""
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-undecided-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, decider, decisions, reviewgate, reviews, runs, store, summaries, textrules
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"

WORK = TMP / "work"
WORK.mkdir()
ANSWERED = "2026-12-13T18:08:30Z"    # T224's last answer: every recorded time is moved by the same amount


def at(recorded: str, answered: str = ANSWERED) -> str:
    """A recorded time, moved so that `answered` lies ten minutes before now."""
    shift = time.time() - 600 - store.ts(answered)
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(store.ts(recorded) + shift))


T224_ORDER = ("Decision: Close the one open item without a second cloud session. Read the 429 handling in board/cloud.py "
              "and the experiment report docs/experiments/skills-2026-12.md. Confirm the parser matches the real message "
              "\"Trigger creation rate limit reached. Try again in Ns\", that it honours N, and that the minimum gap "
              "between launches is applied. If a test lacks a case for N or for a missing N, add one in a small PR on a "
              "feature branch. Run the full suite, ruff and mypy, merge when green, and wait for main's run. If the code "
              "already matches, say so. Report what is left. Assumption: a real 429 from the cloud is not needed, "
              "because the retry rests on the message text recorded in the experiment.")
T224_ANSWER = (
    "Decision c4udubzn: the code already matches, tests already cover each point, so I made no change and opened no PR.\n\n"
    "- **Message parsing:** `RATE_LIMIT` matches \"Try again in Ns\" and takes N.\n"
    "- **N is honoured:** the wait is N+1 seconds, capped at 600.\n"
    "- **No N:** the run backs off 30 s, then 60 s and so on, and gives up after 6 tries.\n"
    "- **Minimum gap:** every create goes through `launch_slot`, which spaces creations 30 s apart.\n\n"
    "The experiment report only says \"HTTP 429\"; it doesn't quote the message. The \"Try again in Ns\" wording comes from "
    "your task text, and it is the one input I couldn't check. Following your assumption, I took that wording as given. "
    "If the real wording differs, a refused create still falls back to the 30 s backoff, so it retries instead of "
    "failing.\n\nMain's last run on my merged work was green, and my worktree has no uncommitted changes.\n\n"
    "DONE: 429 code and tests match your spec; no change needed.\nLEFT: nothing\nNEEDS YOU: nothing\n"
    "GOAL REACHED: yes\nCHECKPOINT: none")
T224_NOTE = ("Retry waits the seconds the refusal names, plus one, capped at 10 minutes; no seconds means backoff, then "
             "giving up after six tries.\nLaunches are spaced 30 seconds apart across all cloud runs, and tests cover "
             "each rule.\nThe experiment report only says HTTP 429 and does not quote the message wording.\n"
             "Still open: Exact \"Try again in Ns\" wording is unverified against a real cloud 429; the experiment "
             "report does not quote it.")

T116_ANSWERED = "2026-12-13T18:05:55Z"
T116_ANSWER = ("Decision rdchmnex: Agreed. The platform-scope trust fix is another thread's work, and this thread does "
               "not wait on it. I did no work on it here and changed nothing.\n"
               "DONE: The purge is on main through PR #357 and PR #383, both merged with green CI.\nLEFT: nothing\n"
               "NEEDS YOU: nothing\nGOAL REACHED: yes. A suspended tenant can be purged completely and resumably; the "
               "tests are green in CI.\nCHECKPOINT: quality")
# what the gate measured on 13 Dec at 18:08: both pull requests, 26 code files / 2314 code lines, after the quality
# review had passed on the first pull request alone
T116_NOW = {"files": 60, "lines": 4413, "per_file": {"src/purge/coordinator.ts": 1400, "src/purge/receipt.ts": 914,
                                                      "README.md": 40}, "sig": "pr:462252ac", "where": "PR #357, PR #383"}


class Replay(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        decisions._again.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
        with store._dec_lock:
            store._index.clear()
        self.started: list = []
        runs.start_run = lambda tid, msg: self.started.append((tid, msg))
        summaries.summarize = lambda msg: None
        self.prompts: list = []

        def engine(prompt, cwd):
            self.prompts.append(prompt)
            return "DECISION: complete\nREASON: merged with green CI and nothing is left (checked the report)", {"secs": 0.1}
        decider.ENGINE = engine
        config.SLEEP = lambda s: None
        self._setting, self._work_of = config.setting, reviewgate.work_of
        config.setting = lambda name, default=None: True if name == "review_gate" else self._setting(name, default)

    def tearDown(self):
        config.setting, reviewgate.work_of = self._setting, self._work_of

    def wait_idle(self, tid):
        end = time.time() + 20
        while time.time() < end:
            t = store.state["threads"][tid]
            if not (t.get("deciding") or tid in decisions._engine_busy or tid in decisions._again):
                return
            time.sleep(0.05)
        self.fail(f"{tid} is still being decided")

    def decided(self, tid, kind):
        return [d for d in store.recent_decisions(tid, n=99) if d.get("decision") == kind]

    # ---- T224 ----

    def t224(self):
        store.state["threads"]["T224"] = {
            "id": "T224", "title": "board: cloud threads with preloaded skills", "goal": "cloud threads with preloaded skills",
            "cwd": str(WORK), "driver": "board", "status": "need", "run": "idle", "engine": "claude", "size": "medium",
            "done": "429 code and tests match your spec; no change needed.", "left": "nothing", "needs": "",
            "options": [{"label": "check quality", "text": "Independent quality review (19:08)", "review": "quality",
                         "rec": False}],
            "claimsDone": True, "complete": False, "asked": "", "updated": at(ANSWERED), "created": at("2026-12-12T12:50:11Z"),
            "lastDecision": {"kind": "continue", "words": "continue", "short": "Close the one open item",
                             "reason": "The 429 retry's only gap is that its tests use old experiment text.",
                             "at": at("2026-12-13T18:01:55Z"), "source": "engine"},
            "reviewOk": {"quality": {"work": "2d22939bb1", "sig": "pr:2597c631"},
                         "security": {"work": "9a69a934f6", "sig": "pr:e2ebc3b5"}}}
        store.state["messages"] += [
            {"id": "735ce4495a", "thread": "T224", "text": "Yeah, you should do a live run.", "at": at("2026-12-13T17:50:40Z"),
             "state": "answered", "answer": "I did not run the live test.\nDONE: x\nLEFT: live run\nNEEDS YOU: go-ahead\n"
             "GOAL REACHED: no", "answeredAt": at("2026-12-13T17:53:31Z")},
            {"id": "a5ed91baee", "thread": "T224", "text": "Decision: The user told you to do a live run, so it is approved.",
             "at": at("2026-12-13T17:54:58Z"), "state": "answered", "by_orch": True, "orch_kind": "continue",
             "decider": "engine", "answer": "Decision pjtark4b: the live run is done.\nDONE: live run\nLEFT: nothing\n"
             "NEEDS YOU: nothing\nGOAL REACHED: yes", "answeredAt": at("2026-12-13T18:00:50Z")},
            {"id": "542387d365", "thread": "T224", "text": T224_ORDER, "at": at("2026-12-13T18:01:55Z"), "state": "answered",
             "ref": "c4udubzn", "decider": "engine", "classes": [], "by_orch": True, "orch_kind": "continue",
             "startedAt": at("2026-12-13T18:02:00Z"), "answer": T224_ANSWER, "answeredAt": at(ANSWERED),
             "title": "429 retry already matches the spec", "subtitle": "No change was needed.", "summary": T224_NOTE}]
        # the decision log as recorded: the last decision is the continue on the run before; none on 542387d365
        store.log_decision({"thread": "T224", "decision": "continue", "id": "c4udubzn", "source": "engine",
                            "reason": "The 429 retry's only gap is that its tests use old experiment text.",
                            "inputs": {"run": "a5ed91baee"}})
        with store._dec_lock:
            store._index["T224"][-1]["at"] = at("2026-12-13T18:01:55Z")
        return store.state["threads"]["T224"]

    def test_t224_its_answer_had_no_decision_and_gets_complete(self):
        t = self.t224()
        msg = store.state["messages"][-1]
        self.assertEqual(decisions.lost_decision("T224", msg), "no decision was recorded on its last answer")
        self.assertEqual(decisions.undecided_answers(), ["T224"])
        self.wait_idle("T224")
        done = self.decided("T224", "complete")
        self.assertEqual(len(done), 1, store.recent_decisions("T224", n=9))
        self.assertEqual(done[0]["inputs"]["run"], "542387d365")
        self.assertTrue(t["complete"])
        self.assertEqual(t["status"], "need")
        self.assertTrue(t["needs"].startswith("the goal looks reached: accept as done"), t["needs"])
        self.assertEqual(t["lastDecision"]["kind"], "complete")
        self.assertIn("complete is available", self.prompts[-1])   # the engine was told the board's check passed
        self.assertEqual(self.started, [])                          # nothing was sent back to the agent
        # decided now: not picked up again
        self.assertEqual(decisions.undecided_answers(), [])

    def test_t224_note_names_only_a_check_the_order_ruled_not_needed(self):
        self.t224()
        msg = store.state["messages"][-1]
        self.assertTrue(textrules.not_finished(msg["answer"], msg["summary"]))     # the note as written blocks it
        self.assertNotIn("Still open", textrules.note_of(msg))
        self.assertIn("does not quote the message wording", textrules.note_of(msg))
        self.assertEqual(textrules.not_finished(*decisions.own_report("T224", msg)), "")
        self.assertEqual(textrules.unrun_check(*decisions.own_report("T224", msg)), "")

    # ---- T116 ----

    def t116(self):
        store.state["threads"]["T116"] = {
            "id": "T116", "title": "purge: full tenant purge", "goal": "purge a suspended tenant completely",
            "cwd": str(WORK), "driver": "board", "status": "need", "run": "idle", "engine": "claude", "cloud": True,
            "done": "The purge is on main through PR #357 and PR #383.", "left": "nothing", "needs": "",
            "options": [{"label": "check quality", "text": "Independent quality review (19:05)", "review": "quality",
                         "rec": False}],
            "claimsDone": True, "complete": False, "asked": "", "updated": at(T116_ANSWERED), "gateRounds": {},
            "created": at("2026-12-11T14:50:24Z"),
            "lastDecision": {"kind": "review", "words": "review", "short": "quality review",
                             "reason": "PR #357 and #383 are merged with green CI. · before accept as done the board runs "
                                       "a quality review (new work since the quality review passed)",
                             "at": at("2026-12-13T18:09:10Z"), "source": "engine"},
            # what the reviews of 13 Dec 10:52-11:22 saw: the first pull request only
            "reviewOk": {"quality": {"work": "a1d50ccc7b", "sig": "pr:f59834ef"},
                         "security": {"work": "18b9520a2d", "sig": "pr:f59834ef"}}}
        for rid, kind, start, end in (("T372", "quality", "10:52:19", "10:58:27"), ("T374", "security", "11:02:49", "11:07:05"),
                                      ("T376", "security", "11:07:15", "11:12:38"), ("T377", "security", "11:08:45", "11:22:03")):
            store.state["threads"][rid] = {"id": rid, "kind": "review", "reviewOf": "T116", "reviewKind": kind,
                                           "reviewLevel": "deep", "reviewDone": True, "status": "done", "complete": True,
                                           "driver": "board", "run": "idle", "cwd": str(WORK),
                                           "created": at(f"2026-12-13T{start}Z"), "updated": at(f"2026-12-13T{end}Z")}
        store.state["messages"] += [
            {"id": "6e9fbc7289", "thread": "T116", "text": "Decision: PR #357 and PR #383 are merged with green CI.",
             "at": at("2026-12-13T17:56:46Z"), "state": "answered", "by_orch": True, "orch_kind": "continue",
             "decider": "engine", "answer": "Decision mbtt6hqz: the other thread's fix is a note, not open work.\n"
             "DONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes", "answeredAt": at("2026-12-13T17:59:41Z")},
            {"id": "75efcfafa3", "thread": "T116", "text": "Decision: The sentence about the trust fix reads as open work, but "
             "it is not.", "at": at("2026-12-13T18:01:21Z"), "state": "answered", "ref": "rdchmnex", "decider": "engine",
             "by_orch": True, "orch_kind": "continue", "startedAt": at("2026-12-13T18:01:25Z"), "answer": T116_ANSWER,
             "answeredAt": at(T116_ANSWERED), "title": "Tenant purge is complete and resumable",
             "subtitle": "Nothing is left in this thread.", "summary": "A suspended tenant's data is all removed."}]
        # the decision log as recorded: the review was decided on 75efcfafa3 and logged; its message was never saved
        store.log_decision({"thread": "T116", "decision": "continue", "id": "rdchmnex", "source": "engine",
                            "reason": "the open sentence is only a documented note", "inputs": {"run": "6e9fbc7289"}})
        store.log_decision({"thread": "T116", "decision": "review", "id": "42ur7b5v", "review": "quality", "source": "engine",
                            "proposed": "complete", "reason": "before accept as done the board runs a quality review "
                            "(new work since the quality review passed)", "inputs": {"run": "75efcfafa3"}})
        with store._dec_lock:
            store._index["T116"][-2]["at"] = at("2026-12-13T18:01:09Z")
            store._index["T116"][-1]["at"] = at("2026-12-13T18:08:53Z")
        reviewgate.work_of = lambda tid, t: dict(T116_NOW)
        return store.state["threads"]["T116"]

    def test_t116_the_lost_review_runs_and_its_verdict_ends_in_complete(self):
        t = self.t116()
        msg = store.state["messages"][-1]
        self.assertIn("decided review", decisions.lost_decision("T116", msg))
        self.assertEqual(decisions.undecided_answers(), ["T116"])
        self.wait_idle("T116")
        # decided again on the same answer: the gate still wants the quality review (the second pull request came after
        # the one that passed), and this time it reaches the thread
        rv = self.decided("T116", "review")[-1]
        self.assertEqual(rv["inputs"]["run"], "75efcfafa3")
        self.assertIn("new work since the quality review passed", rv["reason"])
        queued = [m for tid, m in self.started if tid == "T116" and m.get("review") == "quality"]
        self.assertEqual(len(queued), 1, self.started)
        rtid = reviews.spawn_review("T116", queued[0], "quality")
        self.assertEqual(t.get("waitingReview"), rtid)
        self.assertEqual(decisions.undecided_answers(), [])          # a review is open: nothing to pick up
        # the reviewer's verdict comes back ok: the thread is decided on it, and the gate lets complete through
        reviews.deliver_review("T116", rtid, "quality", {"verdict": "ok", "must_fix": "nothing"}, "VERDICT: ok", False)
        end = time.time() + 20
        while time.time() < end and not self.decided("T116", "complete"):
            time.sleep(0.05)
        self.wait_idle("T116")
        done = self.decided("T116", "complete")
        self.assertEqual(len(done), 1, store.recent_decisions("T116", n=9))
        self.assertTrue(t["complete"])
        self.assertEqual(t["status"], "need")
        self.assertEqual(t["lastDecision"]["kind"], "complete")
        self.assertEqual(t["reviewOk"]["quality"]["sig"], "pr:462252ac")
        self.assertEqual(decisions.undecided_answers(), [])

    # ---- the rule's limits ----

    def test_a_decided_answer_is_left_alone(self):
        t = self.t224()
        store.log_decision({"thread": "T224", "decision": "ask-user", "source": "engine", "reason": "r",
                            "inputs": {"run": "542387d365"}})
        self.assertEqual(decisions.undecided_answers(), [])
        self.assertNotIn("undecided", t)

    def test_a_fresh_answer_waits_for_its_own_decision(self):
        self.t224()
        store.state["messages"][-1]["answeredAt"] = store.now()
        self.assertEqual(decisions.undecided_answers(), [])

    def test_a_thread_on_hold_or_running_is_left_alone(self):
        t = self.t224()
        t["hold"] = {"why": "held", "by": "user", "at": store.now()}
        self.assertEqual(decisions.undecided_answers(), [])
        t.pop("hold")
        t["run"] = "running"
        self.assertEqual(decisions.undecided_answers(), [])

    def test_a_queued_message_is_left_to_the_queue(self):
        self.t224()
        store.state["messages"].insert(0, {"id": "q1", "thread": "T224", "text": "go", "at": store.now(), "state": "queued"})
        self.assertEqual(decisions.undecided_answers(), [])

    def test_a_lost_nudge_counts_like_a_lost_continue(self):
        self.t224()
        store.log_decision({"thread": "T224", "decision": "wait-nudge", "source": "rule", "reason": "r",
                            "inputs": {"run": "542387d365"}})
        self.assertIn("decided wait-nudge", decisions.lost_decision("T224", store.state["messages"][-1]))

    def test_tries_on_one_answer_are_spaced_and_limited(self):
        t = self.t224()
        t["undecided"] = {"run": "542387d365", "n": 1, "at": store.now()}
        self.assertEqual(decisions.undecided_answers(), [])           # tried just now
        t["undecided"] = {"run": "542387d365", "n": decisions.UNDECIDED_TRIES, "at": at("2026-12-13T18:09:00Z")}
        self.assertEqual(decisions.undecided_answers(), [])           # tried often enough

    def test_an_order_without_that_assumption_keeps_the_note_open(self):
        self.t224()
        msg = dict(store.state["messages"][-1], text=T224_ORDER.split(" Assumption:")[0])
        self.assertIn("Still open", textrules.note_of(msg))
        user = dict(store.state["messages"][-1], by_orch=False)        # the user's own message is no order of the board
        self.assertIn("Still open", textrules.note_of(user))

    DEPLOY = "Do it. Assumption: a real deploy to the cloud server is not needed for this."

    def test_a_waiver_clears_the_check_it_names(self):
        self.assertTrue(textrules.ruled_out_by_order("Not checked: the deploy to a real cloud server was not run.", self.DEPLOY))
        self.assertTrue(textrules.ruled_out_by_order("The deploy is untested on a real cloud server.",
                                                     "Assumption: a real cloud server is not needed."))
        self.assertTrue(textrules.ruled_out_by_order(
            'Still open: Exact "Try again in Ns" wording is unverified against a real cloud 429; the report does not quote it.',
            T224_ORDER))

    def test_a_deploy_waiver_never_clears_an_auth_warning(self):
        # the review's case, 14 Dec: the same place, another check
        for s in ("Not checked: authentication on the real cloud server was not tested.",
                  "Not checked: authentication was not tested on the real cloud server.",
                  "Not checked: the sign-in on the real deploy to the cloud server was not tested.",
                  "Still open: credentials for the real cloud server deploy are unverified."):
            self.assertFalse(textrules.ruled_out_by_order(s, self.DEPLOY), s)
        # and on its note: the auth warning stays, the deploy one goes
        msg = self.engine_order("Decision: " + self.DEPLOY,
                                "Built.\nNot checked: the deploy to a real cloud server was not run.\n"
                                "Not checked: authentication was not tested on the real cloud server.")
        self.assertNotIn("deploy to a real cloud server", textrules.note_of(msg))
        self.assertIn("authentication was not tested", textrules.note_of(msg))
        self.assertTrue(textrules.not_finished("DONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes", textrules.note_of(msg)))

    @staticmethod
    def engine_order(text, note):
        return {"by_orch": True, "orch_kind": "continue", "decider": "engine", "text": text, "summary": note}

    SIGNIN_NOTE = "Built.\nNot checked: a sign-in test on the real cloud server was not run."
    SIGNIN = "Assumption: a sign-in test on the real cloud server is not needed."

    def test_a_security_blocker_is_never_waived(self):
        # the second security review, 14 Dec: not even by an assumption that names it exactly
        for s, order in (("Not checked: a sign-in test on the real cloud server was not run.", self.SIGNIN),
                         ("Not checked: the token check on the real cloud server was not run.", self.SIGNIN),
                         ("Not checked: the access rules on the real cloud server were not tested.",
                          "Assumption: the access rules on the real cloud server is not needed."),
                         ("Still open: the TLS certificate on staging is unverified.",
                          "Assumption: the TLS certificate on staging is not needed.")):
            self.assertFalse(textrules.ruled_out_by_order(s, order), s)
        msg = self.engine_order("Decision: Build it. " + self.SIGNIN, self.SIGNIN_NOTE)
        self.assertIn("sign-in test", textrules.note_of(msg))

    def test_a_quoted_orchestrator_assumption_settles_nothing(self):
        note = "Built.\nNot checked: the deploy to a real cloud server was not run."
        for text in ('Decision: Do it. Earlier you said "Assumption: a real deploy to the cloud server is not needed."',
                     "Decision: Do it. As before:\n> Assumption: a real deploy to the cloud server is not needed.",
                     "Decision: Do it. `Assumption: a real deploy to the cloud server is not needed.`",
                     "Decision: Do it. The agent wrote: Assumption: a real deploy to the cloud server is not needed."):
            self.assertIn("deploy to a real cloud server", textrules.note_of(self.engine_order(text, note)), text)
        # the same assumption unquoted, in the engine's own instruction, settles it
        own = self.engine_order("Decision: Do it. Assumption: a real deploy to the cloud server is not needed.", note)
        self.assertNotIn("deploy to a real cloud server", textrules.note_of(own))

    def test_a_quoted_or_relayed_user_message_settles_nothing(self):
        note = "Built.\nNot checked: the deploy to a real cloud server was not run."
        assume = "Assumption: a real deploy to the cloud server is not needed."
        for msg in ({"text": assume, "summary": note},                                          # the user's own message
                    {"from_orch": True, "text": "Orchestrator, relaying the user: " + assume, "summary": note},
                    {"from_orch": True, "from_agent": True, "text": "Orchestrator: " + assume, "summary": note},
                    {"by_orch": True, "orch_kind": "review-fix", "text": "Findings of the review, quoted:\n> " + assume,
                     "summary": note},
                    {"by_orch": True, "orch_kind": "continue", "decider": "engine", "wake": True,
                     "text": "Decision: " + assume, "summary": note}):
            self.assertIn("deploy to a real cloud server", textrules.note_of(msg), msg["text"])
        # the orchestrator's own message, unquoted, settles it
        own = {"from_orch": True, "text": "Orchestrator: Do it. " + assume, "summary": note}
        self.assertNotIn("deploy to a real cloud server", textrules.note_of(own))

    def test_a_waiver_of_one_check_clears_no_other(self):
        for s in ("Still open: the tenant purge is untested on the real cloud server.",   # same place, other work
                  "Not checked: the migration on real data was not run.",
                  "Still open: the cloud server deploy itself is still to do.",              # work, no unrun check
                  "Not checked: the deploy to a real cloud server was not run; the backup was not tested."):
            self.assertFalse(textrules.ruled_out_by_order(s, self.DEPLOY), s)


if __name__ == "__main__":
    unittest.main()
