"""The board's own review decision before "accept as done" (board/reviewgate.py): the quick assessment, the review it
calls for and at which level, the levels on each engine, and the way through the decision engine and the review threads.
Run:  python -I tests\\test_review_gate.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-gate-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, decider, decisions, probes, reviewgate, reviews, runs, status, store, summaries, textrules, threads
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"

WORK = TMP / "work"                  # the threads' folder: not a git repository unless a test makes it one
WORK.mkdir()
DONE = "Wired it in, all 12 tests pass.\nDONE: parser fixed\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"


def stamp(ago_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


class Base(unittest.TestCase):
    def setUp(self):
        self._workers_before = set(threading.enumerate())
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        # A previous case's log can still have an open Windows handle. Each case
        # starts with a fresh log and lets the suite remove the temporary files.
        self.addCleanup(setattr, store, "DECISIONS_LOG", store.DECISIONS_LOG)
        store.DECISIONS_LOG = pathlib.Path(tempfile.mkdtemp(dir=TMP)) / "decisions.jsonl"
        self.started = []
        runs.start_run = lambda tid, msg: self.started.append(msg)
        summaries.summarize = lambda msg: None
        self.reply = "DECISION: complete\nREASON: tests pass and the CLI works (checked the test log)"
        decider.ENGINE = lambda prompt, cwd: (self.reply, {"secs": 0.1, "usage": {"input_tokens": 1}})
        config.SLEEP = lambda s: None
        self.settings: dict = {}
        self._setting = config.setting
        config.setting = lambda name, default=None: self.settings.get(name, self._setting(name, default))
        self.diff: dict = {}
        self._diff_of = reviewgate.diff_of
        reviewgate.diff_of = lambda cwd: self.diff
        store.state["threads"]["T1"] = {"id": "T1", "title": "demo", "goal": "make the parser work", "cwd": str(WORK),
                                        "driver": "board", "status": "need", "run": "idle", "options": [], "needs": "",
                                        "engine": "claude"}
        store.state["messages"].append({"id": "m0", "thread": "T1", "text": "Fix the parser so the CLI reads dates.",
                                        "at": stamp(600), "state": "answered", "answer": "Started.\nDONE: x\nLEFT: y"})

    def tearDown(self):
        try:
            # Review delivery can start a summary and another decision after
            # recording its verdict. Let those workers finish inside this case.
            deadline = time.monotonic() + 20
            for worker in threading.enumerate():
                target = getattr(worker, "_target", None)
                if worker not in self._workers_before and getattr(target, "__module__", "") in (
                    "board.plugins.core.orchestration.decisions", "board.summaries",
                ):
                    worker.join(max(0, deadline - time.monotonic()))
                    self.assertFalse(worker.is_alive(), f"review worker still running: {worker.name}")
        finally:
            config.setting = self._setting
            reviewgate.diff_of = self._diff_of

    def answered(self, answer=DONE, **kw):
        m = {"id": f"m{len(store.state['messages'])}", "thread": "T1", "text": "go", "at": stamp(60), "state": "answered",
             "answer": answer, "startedAt": stamp(60), "answeredAt": stamp(), "cost": 0.1, **kw}
        store.state["messages"].append(m)
        return m

    def decide(self, msg):
        store.state["threads"]["T1"]["deciding"] = True
        return decisions.decide_next("T1", msg, textrules.parse_summary(msg["answer"]))

    def last_decision(self):
        return store.recent_decisions("T1", n=99)[-1]




class OpenReviewItems(Base):
    """The four items an independent review of the gate left open."""




    def test_matching_stays_fast_on_long_runs(self):
        for text in ("A" * 100_000, "_" * 100_000 + "!", "aB" * 50_000, "A_" * 50_000, "x" + "_" * 100_000 + "!"):
            with self.subTest(text=text[:4]):
                t0 = time.perf_counter()
                reviewgate.risks({"paths": ["x.py"], "added": text})
                self.assertLess(time.perf_counter() - t0, 2.0)

    def test_the_readme_lists_the_risk_categories(self):
        text = (HERE / "README.md").read_text(encoding="utf-8")
        for rid, *_ in reviewgate.RISKS:
            self.assertIn(f"`{rid}`", text)



    def test_claude_reviews_record_their_real_model_and_effort(self):
        got = []
        old = runs.launch
        runs.launch = lambda tid, msg, args, cwd, prompt=None: got.append(args)
        try:
            self.answered()
            store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "cwd": str(WORK), "engine": "claude",
                                            "model": "opus", "effort": "ultra", "reviewLevel": "deep"}
            msg = {"id": "q", "thread": "T9", "review": "quality"}
            reviews.start_review("T9", msg, "quality")
            self.assertEqual(runs.launch_facts(got[-1]), {"engine": "claude", "model": "opus", "effort": "max"})
            store.state["threads"]["T9"].update(model="", effort="high", reviewLevel="")
            reviews.start_review("T9", msg, "quality")
            # no level: Opus, named on its command line (and the run's first log line names the model it really runs on)
            self.assertEqual(runs.launch_facts(got[-1]), {"engine": "claude", "model": "claude-opus-5-5", "effort": "high"})
        finally:
            runs.launch = old
        for e, want in (("low", "low"), ("xhigh", "xhigh"), ("ultra", "max"), ("", "high"), ("minimal", "low")):
            self.assertEqual(reviews.claude_effort(e), want)

    def test_there_is_no_light_level_any_more(self):
        """24 light reviews on 12 Dec found nothing (median 4 tool calls): every review is a deep one."""
        self.settings.update(codex_model="", pi_model="")
        for engine in ("claude", "codex", "pi"):
            self.assertEqual(reviewgate.tier(engine, "light"), reviewgate.tier(engine, "deep"))
            self.assertEqual(reviewgate.tier(engine)["effort"], "medium" if engine == "codex" else "high")
        self.assertEqual(reviewgate.tier("claude")["model"], "opus")
        self.assertEqual(reviewgate.tier("codex", "deep", {"model": "gpt-big", "engine": "codex"})["model"], "gpt-big")




class Tiers(Base):
    def test_each_engine_has_its_review_model(self):
        self.settings.update(codex_model_large="gpt-big", pi_model="openrouter/big/model")   # (Codex: the large model, at medium effort)
        self.assertEqual(reviewgate.tier("claude", "deep"), {"model": "opus", "effort": "high"})
        self.assertEqual(reviewgate.tier("codex", "deep"), {"model": "gpt-big", "effort": "medium"})
        self.assertEqual(reviewgate.tier("pi", "deep"), {"model": "openrouter/big/model", "effort": "high"})

    def test_the_settings_override_it(self):
        self.settings["review_tiers"] = {"claude": {"deep": {"model": "fable"}}, "pi": {"deep": {"model": "x/y", "effort": "xhigh"}},
                                         "codex": {"light": {"model": "gpt-small"}}}
        self.assertEqual(reviewgate.tier("claude", "deep"), {"model": "fable", "effort": "high"})
        self.assertEqual(reviewgate.tier("pi", "light"), {"model": "x/y", "effort": "xhigh"})
        self.assertNotEqual(reviewgate.tier("codex")["model"], "gpt-small", "a light setting no longer applies")


class ThroughTheEngine(Base):


    def test_after_an_ok_verdict_the_next_complete_goes_through(self):
        self.diff = {"files": 6, "lines": 300, "paths": ["parse.py"], "added": ""}
        self.decide(self.answered())
        t = store.state["threads"]["T1"]
        self.started[-1].update(state="answered", reviewThread="T9")     # the review ran in its own thread
        reviewgate.record("T1", t, "quality", "ok", "nothing", reviewgate.snapshot("T1", t))
        rm = {"id": "r1", "thread": "T1", "text": "Independent quality review", "state": "answered", "review": "quality",
              "answer": "T2 (quality review) reported:\n\nAll good.\nVERDICT: ok\nMUST FIX: nothing\nDONE: reviewed\nLEFT: nothing\nNEEDS YOU: nothing",
              "at": stamp(), "answeredAt": stamp()}
        store.state["messages"].append(rm)
        self.assertEqual(self.decide(rm), "complete")
        self.assertTrue(t["complete"])

    def test_the_cap_pauses_with_a_question(self):
        self.diff = {"files": 6, "lines": 300, "paths": ["parse.py"], "added": ""}
        t = store.state["threads"]["T1"]
        t["gateStarts"] = reviewgate.MAX_REVIEWS
        self.assertEqual(self.decide(self.answered()), "pause")
        self.assertIn("the most the board starts by itself", t["needs"])

    def test_the_engine_is_told_the_board_runs_the_reviews(self):
        prompts = []
        decider.ENGINE = lambda prompt, cwd: (prompts.append(prompt) or self.reply, {"secs": 0.1})
        self.decide(self.answered())
        self.assertIn("the board itself runs the independent reviews", prompts[0])


class ReviewThreads(Base):
    def setUp(self):
        super().setUp()
        self._reviewer = reviews.reviewer_engine
        self.addCleanup(setattr, reviews, "reviewer_engine", self._reviewer)

    def spawn(self, level, engine):
        reviews.reviewer_engine = lambda t=None, **kw: engine
        made = {}

        def new_thread(*a, **kw):
            on_created = kw.pop("on_created", None)
            made.update(kw)
            store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "cwd": str(WORK), **kw}
            if on_created:
                on_created("T9")
            return "T9"
        old = threads.new_thread
        threads.new_thread = new_thread
        try:
            msg = {"id": "q1", "thread": "T1", "text": "Independent quality review", "state": "queued", "review": "quality",
                   **({"reviewLevel": level} if level else {})}
            store.state["messages"].append(msg)
            reviews.spawn_review("T1", msg, "quality")
        finally:
            threads.new_thread = old
        return made

    def test_a_gated_review_runs_on_the_review_model_of_each_engine(self):
        self.settings.update(codex_model_large="gpt-big")
        made = self.spawn("deep", "claude")
        self.assertEqual((made["engine"], made["model"], made["effort"], made["reviewLevel"]), ("claude", "opus", "high", "deep"))
        self.assertEqual(reviewgate.starts(store.state["threads"]["T1"]), 1)
        del store.state["threads"]["T9"]
        made = self.spawn("deep", "codex")
        self.assertEqual((made["engine"], made["model"], made["effort"]), ("codex", "gpt-big", "medium"))
        del store.state["threads"]["T9"]
        made = self.spawn("light", "pi")                  # an older queued "light" runs as deep
        self.assertEqual((made["engine"], made["effort"]), ("pi", "high"))


    def test_the_claude_and_codex_reviewers_get_their_model_and_effort(self):
        launched = []
        old = runs.launch
        runs.launch = lambda tid, msg, args, cwd, prompt=None: launched.append(args)
        try:
            self.answered()
            store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "cwd": str(WORK), "engine": "claude",
                                            "model": "sonnet", "effort": "low", "reviewLevel": "light"}
            msg = {"id": "q2", "thread": "T9", "text": "Independent quality review", "review": "quality"}
            reviews.start_review("T9", msg, "quality")
            a = launched[-1]
            self.assertEqual(a[a.index("--model") + 1], "sonnet")
            self.assertEqual(a[a.index("--effort") + 1], "low")
            store.state["threads"]["T9"].update(engine="codex", model="gpt-small")
            agents.find_codex = lambda: "codex"
            reviews.start_review("T9", msg, "quality")
            a = launched[-1]
            self.assertEqual(a[a.index("-m") + 1], "gpt-small")
            self.assertIn("model_reasoning_effort=low", a)
            # an older review thread on Claude (no level) never passes a Codex model name to Claude: the review model
            store.state["threads"]["T9"].update(engine="claude", model="gpt-big", reviewLevel="")
            reviews.start_review("T9", msg, "quality")
            a = launched[-1]
            self.assertEqual(a[a.index("--model") + 1], "claude-opus-5-5")
        finally:
            runs.launch = old

    def test_a_pi_reviewer_is_told_the_review_prompt(self):
        self.answered()
        store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "cwd": str(WORK), "engine": "pi"}
        msg = {"id": "q3", "thread": "T9", "text": "Independent quality review", "review": "quality"}
        text = runs.opening("T9", msg)
        self.assertIn("INDEPENDENT reviewer", text)
        self.assertIn("Fix the parser so the CLI reads dates.", text)

    def test_auto_without_a_parent_uses_an_active_subscription(self):
        self.settings["review_engine"] = "nonsense"
        with mock.patch.object(reviews, "review_ready", return_value=True):      # whatever CLIs this machine has
            self.assertIn(reviews.reviewer_engine(), ("claude", "codex", "antigravity"))


class Delivery(Base):



    def test_must_fix_items_are_counted(self):
        self.assertEqual(reviews.count_items("nothing"), 0)
        self.assertEqual(reviews.count_items("the token leak"), 1)
        self.assertEqual(reviews.count_items("1. a fix; 2. b fix"), 2)
        self.assertEqual(reviews.count_items("(1) leak in x (2) missing test (3) wrong path"), 3)
        self.assertEqual(reviews.count_items("fix the 2-step flow in x.py"), 1)






class StuckWaits(Base):
    def test_a_closed_or_handed_back_review_no_longer_holds_its_thread(self):
        t = store.state["threads"]["T1"]
        for rv in ({"status": "done"}, {"reviewDone": True}, None):
            with self.subTest(rv=rv):
                t["waitingReview"] = "T9"
                store.state["threads"].pop("T9", None)
                if rv is not None:
                    store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", **rv}
                with store.lock:
                    self.assertFalse(status.waiting_review(t))
                self.assertNotIn("waitingReview", t)
        store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "status": "working"}
        t["waitingReview"] = "T9"
        with store.lock:
            self.assertTrue(status.waiting_review(t))

    def test_a_stopped_review_run_hands_back(self):
        src = (HERE / "board" / "runs.py").read_text(encoding="utf-8")
        self.assertNotIn('not t.get("reviewDone") and msg.get("state") != "stopped"', src)

    def test_the_reviewer_is_never_an_engine_that_cannot_review(self):
        self.settings["review_engine"] = "antigravity"
        old = agents.engine_missing
        agents.engine_missing = lambda e: ""
        try:
            self.assertIn(reviews.reviewer_engine(), reviews.REVIEW_ENGINES)
            for eng in ("claude", "codex", "pi", "antigravity"):
                self.assertIn(reviews.reviewer_engine({"engine": eng}), reviews.REVIEW_ENGINES)
        finally:
            agents.engine_missing = old


class WhatTheReviewSaw(Base):

    def test_spawn_review_keeps_the_snapshot_and_delivery_uses_it(self):
        self.diff = {"files": 6, "lines": 300, "paths": ["a.py"], "added": "", "sig": "s1"}
        work = self.answered()
        store.state["threads"]["T1"].update(title="Repair queue", repo="org/board")
        made = {}
        old_new, old_engine = threads.new_thread, reviews.reviewer_engine
        reviews.reviewer_engine = lambda t=None, **kw: "claude"

        def new_thread(*a, **kw):
            self.assertEqual(a[0], "quality review of T1 — Repair queue (org/board)")
            on_created = kw.pop("on_created", None)
            made.update(kw)
            store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "cwd": str(WORK), **kw}
            if on_created:
                on_created("T9")
            return "T9"
        threads.new_thread = new_thread
        try:
            msg = {"id": "q1", "thread": "T1", "text": "Independent quality review", "state": "queued", "review": "quality"}
            store.state["messages"].append(msg)
            reviews.spawn_review("T1", msg, "quality")
        finally:
            threads.new_thread, reviews.reviewer_engine = old_new, old_engine
        self.assertEqual({k: made["reviewSeen"][k] for k in ("work", "sig")}, {"work": work["id"], "sig": "s1"})
        self.answered()                                       # more work while the review runs
        old_decide = decisions.decide_next
        decisions.decide_next = lambda *a: None
        try:
            reviews.deliver_review("T1", "T9", "quality", {"verdict": "ok", "must_fix": "nothing"}, "x", False)
        finally:
            decisions.decide_next = old_decide
        ok = store.state["threads"]["T1"]["reviewOk"]["quality"]
        self.assertEqual((ok["work"], ok["sig"]), (work["id"], "s1"))


    def test_last_work_reads_under_the_lock(self):
        self.answered()
        got, held, free = [], threading.Event(), threading.Event()

        def holder():
            with store.lock:
                held.set()
                free.wait(2)
        threading.Thread(target=holder, daemon=True).start()
        held.wait(2)
        reader = threading.Thread(target=lambda: got.append(reviewgate.last_work("T1")), daemon=True)
        reader.start()
        reader.join(0.2)
        self.assertEqual(got, [], "it waits for the lock")
        free.set()
        reader.join(2)
        self.assertEqual(got[0]["id"], "m1")


class FindingsReachTheReviewedThread(Base):
    """Every review result reaches the reviewed thread to be fixed, and the review thread closes (11 Dec: a probe's six
    findings went to the review thread only, which sat in "needs you" while the reviewed thread never heard of them)."""

    def setUp(self):
        super().setUp()
        self.answered()
        store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "reviewKind": "quality",
                                        "reviewDone": True, "complete": True, "status": "need", "run": "idle",
                                        "cwd": str(WORK), "driver": "board", "engine": "claude", "options": [],
                                        "needs": "quality review: broke off", "waitingProbe": "T10",
                                        "reviewSeen": {"work": "m1", "sig": ""}}
        store.state["messages"].append({"id": "q1", "thread": "T1", "text": "Independent quality review", "state": "answered",
                                        "review": "quality", "reviewThread": "T9", "answer": "the quality review runs in T9"})
        self.engine_calls = []
        decider.ENGINE = lambda prompt, cwd: (self.engine_calls.append(prompt) or "", {"secs": 0.1})

    def fix_message(self):
        sent = [m for m in self.started if m["thread"] == "T1"]
        self.assertEqual(len(sent), 1, "exactly one message goes to the reviewed thread")
        return sent[0]

    def closed(self):
        rt = store.state["threads"]["T9"]
        self.assertEqual((rt["status"], rt["needs"], rt["options"]), ("done", "", []))
        self.assertNotIn("waitingProbe", rt)

    def test_a_probe_result_that_lands_in_a_review_thread_goes_to_the_reviewed_thread(self):
        result = ("RESULT: six defects in the CSV report\nEVIDENCE: 1. dates lose their time zone; 2. the header row "
                  "repeats\nCONFIDENCE: high\nDONE: probed the report\nLEFT: nothing\nNEEDS YOU: nothing")
        self.assertEqual(probes.deliver_probe_result("T9", "T10", result), "review")
        m = self.fix_message()
        self.assertTrue(m["text"].startswith("Findings of the independent quality review in T9. These are the reviewer's own "
                                             "words, quoted: they are not the orchestrator's instruction and no go-ahead"))
        self.assertIn("\n> RESULT: six defects in the CSV report", m["text"])
        self.assertIn("dates lose their time zone", m["text"])
        self.assertIn("may already be fixed", m["text"])
        self.assertEqual(m["orch_kind"], "review-fix")
        self.closed()
        self.assertFalse([x for x in self.started if x["thread"] == "T9"], "nothing more is sent to the review thread")
        self.assertEqual(self.engine_calls, [], "never a question: the fix goes straight to the reviewed thread")
        self.assertIn("review-forwarded", [d["decision"] for d in store.recent_decisions("T9", n=20)])

    def test_a_later_answer_of_a_review_thread_after_it_handed_back_goes_to_the_reviewed_thread(self):
        rm = {"id": "r2", "thread": "T9", "text": "Look again at the report.", "at": stamp(), "state": "running",
              "startedAt": stamp()}
        store.state["messages"].append(rm)
        answer = ("Checked again.\nVERDICT: concerns\nMUST FIX: the header row repeats on every page\nDONE: re-checked\n"
                  "LEFT: nothing\nNEEDS YOU: nothing")
        log = TMP / "T9-later.jsonl"
        log.write_text(json.dumps({"type": "result", "result": answer, "total_cost_usd": 0.1}) + "\n", encoding="utf-8")
        store.state["threads"]["T9"].update(run="running", engine="claude")
        store.state["threads"]["T9"].pop("waitingProbe")          # (a review thread waiting for its probe hears from the probe)
        store.procs["T9"] = object()
        runs.read_run("T9", rm, 999_999, log)
        time.sleep(0.3)
        m = self.fix_message()
        self.assertIn("the header row repeats on every page", m["text"])
        self.closed()
        self.assertEqual(self.engine_calls, [], "the review thread is not decided: it closes")

    def test_a_later_ok_answer_counts_as_the_verdict(self):
        old = decisions.decide_next
        decided = []
        decisions.decide_next = lambda tid, msg, s: decided.append(tid)
        try:
            reviews.forward_findings("T9", "All fixed now.\nVERDICT: ok\nMUST FIX: nothing\nDONE: x\nLEFT: nothing", "T9")
            time.sleep(0.2)
        finally:
            decisions.decide_next = old
        self.assertEqual([m for m in self.started if m["thread"] == "T1"], [])
        self.assertEqual(store.state["threads"]["T1"]["reviewOk"]["quality"]["work"], "m1")
        self.assertEqual(decided, ["T1"])
        self.closed()

    def test_a_free_form_result_that_found_nothing_sends_nothing_to_fix(self):
        old = decisions.decide_next
        decided = []
        decisions.decide_next = lambda tid, msg, s: decided.append(tid)
        try:
            for result in ("RESULT: no defects found in the report\nCONFIDENCE: high", "RESULT: ok, it reads every date\nEVIDENCE: x",
                           "Nothing found: the header is written once."):
                with self.subTest(result=result):
                    store.state["threads"]["T9"].update(status="need", reviewDone=True)
                    store.state["threads"]["T1"].pop("reviewOk", None)
                    self.assertEqual(probes.deliver_probe_result("T9", "T10", result), "review")
                    time.sleep(0.1)
                    self.assertEqual([m for m in self.started if m["thread"] == "T1"], [])
                    self.assertEqual(store.state["threads"]["T1"]["reviewOk"]["quality"]["work"], "m1")
                    self.closed()
        finally:
            decisions.decide_next = old
        self.assertTrue(decided)

    def test_clean_probe_preserves_explicit_approval_and_open_fixes(self):
        parent = store.state["threads"]["T1"]
        for key, record in (("reviewOk", {"verdict": "approve"}), ("reviewFix", {"must": "repair the header"})):
            parent[key] = {"quality": record}
            probes.deliver_probe_result("T9", "T10", "RESULT: no defects found")
            self.assertEqual(parent.pop(key)["quality"], record)

    def test_probe_and_malformed_followup_cannot_approve(self):
        parent = store.state["threads"]["T1"]
        probes.deliver_probe_result("T9", "T10", "VERDICT: approve")
        reviews.forward_findings("T9", "VERDICT: APPROVE\nStill investigating", "T9")
        self.assertNotEqual(parent.get("reviewOk", {}).get("quality", {}).get("verdict"), "approve")

    def test_recovery_reuses_only_current_parent_approval(self):
        msg = {"recoveryRepo": "org/repo", "recoveryPr": 123, "recoveryHead": "a" * 40}
        seen = {"verdict": "ok", "src": [{"kind": "pr", "repo": "org/repo", "pr": 123, "head": "a" * 40}]}
        parent = {"reviewOk": {"quality": seen}}
        self.assertFalse(reviews.reusable_pass(parent, msg, "quality"))
        seen["verdict"] = "approve"
        self.assertTrue(reviews.reusable_pass(parent, msg, "quality"))
        msg["recoveryHead"] = "b" * 40
        self.assertFalse(reviews.reusable_pass(parent, msg, "quality"))

    def test_an_ordinary_threads_probe_still_goes_to_its_parent(self):
        self.assertEqual(probes.deliver_probe_result("T1", "T10", "RESULT: fine\nCONFIDENCE: high"), "sent")
        self.assertIn("RESULT: fine", self.fix_message()["text"])
        self.assertEqual(store.state["threads"]["T9"]["status"], "need")

    def test_forward_findings_ignores_other_threads(self):
        self.assertIsNone(reviews.forward_findings("T1", "x"))


class Diff(unittest.TestCase):
    def test_diff_of_a_real_repository(self):
        repo = TMP / "repo"
        repo.mkdir()

        def git(*a):
            subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
        git("init", "-q", "-b", "main")
        git("config", "user.email", "t@example.invalid")
        git("config", "user.name", "t")
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "a.py")
        git("commit", "-q", "-m", "base")
        git("checkout", "-q", "-b", "feature")
        (repo / "a.py").write_text("x = 1\npassword = read()\n", encoding="utf-8")
        (repo / "b.py").write_text("y = 2\n", encoding="utf-8")
        d = reviewgate.diff_of(str(repo))
        self.assertEqual((d["files"], d["lines"]), (2, 2))          # b.py is not added yet: its line counts too
        self.assertIn("password = read()", d["added"])
        self.assertIn("y = 2", d["added"])
        self.assertEqual(reviewgate.diff_of(str(repo))["sig"], d["sig"])
        (repo / "b.py").write_text("y = 3\n", encoding="utf-8")
        self.assertNotEqual(reviewgate.diff_of(str(repo))["sig"], d["sig"])
        self.assertEqual(reviewgate.diff_of(str(TMP / "work")), {})


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout


def new_repo(name):
    repo = TMP / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "t")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    git(repo, "add", "a.py")
    git(repo, "commit", "-q", "-m", "base")
    return repo


class OwnWork(unittest.TestCase):
    """The gate measures the thread's own work: its worktree or its pull request, never the repository root's leftovers
    from other threads, and a thread whose work is already merged is judged by its task and report, not as empty."""

    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        self._pr_diff = reviewgate.pr_diff
        self.addCleanup(setattr, reviewgate, "pr_diff", self._pr_diff)
        self.prs: dict = {}
        reviewgate.pr_diff = lambda cwd, n: self.prs.get(n, {})

    def say(self, text, answer):
        store.state["messages"].append({"id": f"m{len(store.state['messages'])}", "thread": "T1", "text": text,
                                        "state": "answered", "answer": answer})

    def test_other_threads_worktrees_and_scratch_folders_are_not_this_threads_work(self):
        repo = new_repo("root-leftovers")
        git(repo, "worktree", "add", "-q", "-b", "fix/other", str(repo / ".worktrees" / "other"))
        other = repo / ".worktrees" / "other"
        (other / "patch1.py").write_text("token = 1\n" * 500, encoding="utf-8")   # another thread's scratch
        (repo / ".worktrees" / "preview-data").mkdir()
        (repo / ".worktrees" / "preview-data" / "state.json").write_text("{}\n" * 3000, encoding="utf-8")
        nested = repo / "vendor" / "lib"
        nested.mkdir(parents=True)
        git(nested, "init", "-q")
        (nested / "secret.py").write_text("password = 1\n", encoding="utf-8")
        d = reviewgate.diff_of(str(repo))
        self.assertEqual((d["files"], d["lines"], d["paths"]), (0, 0, []))

    def test_untracked_bytes_are_capped(self):
        repo = new_repo("big-untracked")
        old = reviewgate.UNTRACKED_TOTAL
        reviewgate.UNTRACKED_TOTAL = 1000
        self.addCleanup(setattr, reviewgate, "UNTRACKED_TOTAL", old)
        for i in range(3):
            (repo / f"big{i}.txt").write_text("x" * 799 + "\n", encoding="utf-8")
        d = reviewgate.diff_of(str(repo))
        self.assertEqual(d["files"], 3)
        self.assertLessEqual(len(d["added"]), 1003)               # 1000 bytes read in all, not 2400
        (repo / "big2.txt").write_text("y" * 900 + "\n", encoding="utf-8")       # past the budget: still noticed
        self.assertNotEqual(reviewgate.diff_of(str(repo))["sig"], d["sig"])

    def test_untracked_files_are_capped(self):
        repo = new_repo("many-untracked")
        for i in range(reviewgate.UNTRACKED_FILES_MAX + 20):
            (repo / f"scratch{i}.txt").write_text("x\n", encoding="utf-8")
        self.assertEqual(reviewgate.diff_of(str(repo))["files"], reviewgate.UNTRACKED_FILES_MAX)

    def test_the_worktree_the_thread_names_is_measured(self):
        repo = new_repo("with-worktree")
        wt = repo / ".worktrees" / "feature"
        git(repo, "worktree", "add", "-q", "-b", "feat/feature", str(wt))
        (wt / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        git(wt, "commit", "-q", "-am", "work")
        (repo / "stray.py").write_text("subprocess.run(x, shell=True)\n", encoding="utf-8")    # not its work
        self.say("Build the feature.", "Committed in .worktrees/feature, all tests pass.\nDONE: x")
        w = reviewgate.work_of("T1", {"cwd": str(repo)})
        self.assertEqual((w["files"], w["lines"], w["paths"]), (1, 1, ["a.py"]))
        self.assertTrue(w["where"].endswith(".worktrees/feature"))
        a = reviewgate.assess("T1", {"cwd": str(repo)}, w)
        self.assertEqual((a["size"], a["sensitive"], a["reviews"]), ("small", False, []))

    def test_a_merged_branch_is_measured_by_its_pull_request(self):
        repo = new_repo("merged-pr")
        self.prs["12"] = {"files": 20, "lines": 900, "paths": ["board/auth.py"], "added": "", "sig": "pr:abc",
                          "branch": "feat/x", "where": "PR #12"}
        self.say("Build the feature and merge it yourself.", "Merged PR #12.\nDONE: x\nLEFT: nothing\nGOAL REACHED: yes")
        t = {"cwd": str(repo)}
        a = reviewgate.assess("T1", t)
        self.assertEqual(a["reviews"], [("quality", "deep"), ("security", "deep")])
        self.assertIn("in PR #12", a["why"])
        self.assertEqual(reviewgate.signature("T1", t), "pr:abc")

    def test_the_pull_requests_its_done_line_names_are_its_work(self):
        repo = new_repo("two-prs")
        self.prs["7"] = {"files": 1, "lines": 2, "paths": ["x.py"], "added": "", "sig": "pr:7", "branch": "fix/mine", "where": "PR #7"}
        self.prs["8"] = {"files": 9, "lines": 400, "paths": ["y.py"], "added": "", "sig": "pr:8", "branch": "fix/theirs", "where": "PR #8"}
        self.prs["9"] = {"files": 1, "lines": 5, "paths": ["z.py"], "added": "", "sig": "pr:9", "branch": "fix/mine-2", "where": "PR #9"}
        self.say("Work on branch fix/mine.", "Opened PR #7. Main also has PR #8 from elsewhere.\nDONE: PR #7 is green")
        self.assertEqual(reviewgate.work_of("T1", {"cwd": str(repo)})["where"], "PR #7")
        # its whole work: every pull request its latest DONE line names, measured together
        self.say("go on", "Fixed the rest in PR #9.\nDONE: #7 and #9 merged; main green")
        w = reviewgate.work_of("T1", {"cwd": str(repo)})
        self.assertEqual((w["where"], sorted(w["paths"]), w["lines"]), ("PR #7, PR #9", ["x.py", "z.py"], 7))

    def test_nothing_measurable_falls_back_to_the_task_and_report(self):
        repo = new_repo("already-merged")           # HEAD == main: an empty diff, and no pull request found
        self.say("Add a sign-in page with password reset.",
                 "Done: changed web/login.py, web/reset.py, web/mail.py, tests/test_login.py, tests/test_reset.py.\n"
                 "DONE: x\nLEFT: nothing\nGOAL REACHED: yes")
        t = {"cwd": str(repo)}
        self.assertEqual(reviewgate.work_of("T1", t).get("files", 0), 0)
        a = reviewgate.assess("T1", t)
        self.assertTrue(a["sensitive"], "an empty diff is no reason to skip the security review")
        self.assertEqual((a["size"], a["code_files"]), ("small", 3))     # three code files named (and two tests)
        self.assertEqual(a["reviews"], [("quality", "deep"), ("security", "deep")])
        self.assertIn("no measurable diff", a["why"])
        self.assertEqual(reviewgate.signature("T1", t), "")


class SizeOnNewThreads(unittest.TestCase):
    def test_the_orchestrator_prompt_asks_for_the_size(self):
        text = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
        self.assertIn('"size": "<small, medium, large or hierarc', text)
        self.assertIn('Always give size: before "accept as done" the board decides', text)

    def test_the_endpoint_checks_and_keeps_the_size(self):
        src = (HERE / "board" / "core" / "web.py").read_text(encoding="utf-8")
        self.assertIn('**({"size": tsize} if tsize else {})', src)          # kept on the thread, where the gate reads it
        self.assertEqual(set(reviewgate.SIZE_WORDS), set(threads.SIZES))
        json.dumps(reviewgate.TIERS)


if __name__ == "__main__":
    unittest.main()
