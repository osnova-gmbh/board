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
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        decisions._engine_busy.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()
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


class Assess(Base):
    def t(self, **kw):
        return {**store.state["threads"]["T1"], **kw}

    def test_small_and_green_needs_no_review(self):
        self.answered()
        self.diff = {"files": 2, "lines": 40, "paths": ["board/parse.py", "tests/test_parse.py"], "added": "x = 1"}
        a = reviewgate.assess("T1", self.t())
        self.assertEqual((a["size"], a["green"], a["sensitive"], a["reviews"]), ("small", True, False, []))
        self.assertEqual(reviewgate.gate("T1", self.t()).get("review"), None)

    def test_no_repository_and_no_size_counts_as_small(self):
        self.answered()
        self.assertEqual(reviewgate.assess("T1", self.t())["reviews"], [])

    def test_medium_gets_one_deep_quality_review(self):
        self.answered()
        self.diff = {"files": 6, "lines": 300, "paths": [f"a{i}.py" for i in range(6)], "added": ""}
        self.assertEqual(reviewgate.assess("T1", self.t())["reviews"], [("quality", "deep")])

    def test_the_measured_diff_decides_not_the_orchestrators_size(self):
        """12 Dec: "hierarchical" and "medium" alone forced reviews of 53- and 6-line changes."""
        self.answered()
        self.diff = {"files": 1, "lines": 5, "paths": ["a.py"], "added": ""}
        for size in ("medium", "large", "hierarchical"):
            with self.subTest(size=size):
                a = reviewgate.assess("T1", self.t(size=size))
                self.assertEqual((a["size"], a["reviews"]), ("small", []))
        self.diff = {"files": 30, "lines": 2000, "paths": [f"a{i}.py" for i in range(30)], "added": ""}
        a = reviewgate.assess("T1", self.t(size="small"))
        self.assertEqual((a["size"], a["reviews"]), ("large", [("quality", "deep")]))

    def test_the_size_word_counts_only_without_a_measurable_diff(self):
        self.answered("Changed web/app.py and web/routes.py; all tests pass.\nDONE: x\nLEFT: nothing\nGOAL REACHED: yes")
        self.assertEqual(reviewgate.assess("T1", self.t(size="large"))["reviews"], [("quality", "deep")])
        self.assertEqual(reviewgate.assess("T1", self.t(size="small"))["reviews"], [])
        # code named but nothing measurable and no size word: it fails closed
        self.assertEqual(reviewgate.assess("T1", self.t())["reviews"], [("quality", "deep")])

    def test_documentation_tests_and_data_need_no_quality_review(self):
        self.answered()
        for paths in (["README.md", "docs/guide.md"], ["tests/test_parse.py", "web/app.test.ts"],
                      ["data/rows.csv", "results/summary.json", "out/plot.png"], ["CHANGELOG", "notes.txt"]):
            with self.subTest(paths=paths):
                self.diff = {"files": len(paths), "lines": 2000, "paths": paths, "added": "",
                             "per_file": {p: 2000 // len(paths) for p in paths}}
                a = reviewgate.assess("T1", self.t())
                self.assertEqual((a["code_files"], a["reviews"]), (0, []), a["why"])

    def test_only_code_lines_count_toward_small(self):
        self.answered()
        self.diff = {"files": 3, "lines": 900, "paths": ["board/parse.py", "tests/test_parse.py", "README.md"], "added": "",
                     "per_file": {"board/parse.py": 40, "tests/test_parse.py": 700, "README.md": 160}}
        a = reviewgate.assess("T1", self.t())
        self.assertEqual((a["code_files"], a["code_lines"], a["reviews"]), (1, 40, []))
        self.diff["per_file"]["board/parse.py"] = 151
        self.assertEqual(reviewgate.assess("T1", self.t())["reviews"], [("quality", "deep")])

    def test_a_report_without_code_needs_no_review(self):
        self.answered("Wrote the comparison of the three vendors to results.md; checked every figure.\n"
                      "DONE: report written\nLEFT: nothing\nGOAL REACHED: yes")
        a = reviewgate.assess("T1", self.t(size="large"))
        self.assertEqual(a["reviews"], [])
        self.assertEqual(set(reviewgate.gate("T1", self.t(size="large"))), {"assessment"})

    def test_small_with_failing_or_unrun_checks_gets_a_deep_review(self):
        for report in ("2 tests failed, the rest pass.", "Not tested yet: no test runner here.", "CI is red build"):
            with self.subTest(report=report):
                store.state["messages"] = store.state["messages"][:1]
                self.answered(report + "\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes")
                self.diff = {"files": 1, "lines": 10, "paths": ["parse.py"], "added": ""}
                a = reviewgate.assess("T1", self.t())
                self.assertFalse(a["green"])
                self.assertEqual(a["reviews"], [("quality", "deep")])

    def test_errors_in_data_are_not_failing_tests(self):
        """12 Dec: "198 errors" in a classification report read as failing tests."""
        self.answered("Classified 4,000 invoices: 198 errors in the supplier field, listed in errors.csv. Tests pass.\nDONE: x")
        self.assertTrue(reviewgate.assess("T1", self.t())["green"])

    def test_zero_failed_is_green(self):
        self.answered("All 40 passed, 0 failed.\nDONE: x\nLEFT: nothing")
        self.assertTrue(reviewgate.assess("T1", self.t())["green"])

    def test_a_risk_category_adds_a_security_review_and_a_quality_review(self):
        self.answered()
        for paths, added, risk in ((["board/auth.py"], "", "secrets"), (["x.py"], "subprocess.run(cmd, shell=True)", "outside-text"),
                                   (["x.py"], "server.bind(('0.0.0.0', 80))", "network"), (["x.py"], "shutil.rmtree(folder)", "deletion"),
                                   (["x.py"], "API_TOKEN = os.environ['API_TOKEN']", "secrets")):
            with self.subTest(paths=paths, added=added):
                self.diff = {"files": 1, "lines": 3, "paths": paths, "added": added}
                a = reviewgate.assess("T1", self.t())
                self.assertEqual(a["reviews"], [("quality", "deep"), ("security", "deep")])
                self.assertIn(risk, a["risks"])

    def test_without_a_diff_prose_is_no_risk(self):
        store.state["messages"][0]["text"] = "Add a sign-in page with password reset."
        self.answered("Explained how the session token and the cookie work; nothing changed. Tests pass.\nDONE: x")
        a = reviewgate.assess("T1", self.t())
        self.assertEqual((a["sensitive"], a["reviews"]), (False, []))

    def test_review_and_probe_threads_and_the_orchestrator_are_never_gated(self):
        self.answered()
        self.diff = {"files": 30, "lines": 2000, "paths": ["auth.py"], "added": ""}
        self.assertEqual(reviewgate.gate("ORCH", self.t()), {})
        self.assertEqual(reviewgate.gate("T1", self.t(kind="review")), {})
        self.assertEqual(reviewgate.gate("T1", self.t(kind="probe")), {})

    def test_the_setting_switches_it_off(self):
        self.answered()
        self.diff = {"files": 30, "lines": 2000, "paths": ["auth.py"], "added": ""}
        self.settings["review_gate"] = False
        self.assertEqual(reviewgate.gate("T1", self.t()), {})


class OpenReviewItems(Base):
    """The four items an independent review of the gate left open."""

    def test_the_security_words_count_as_code(self):
        """The trigger words stay (13 Dec): session, token, cookie, login, delete, sudo, chmod, upload and the rest
        count when they are code: a call, an attribute, a name being assigned."""
        self.answered()
        t = store.state["threads"]["T1"]
        for added, risk in (("self.session.commit()", "auth-session"), ("session = Session()", "auth-session"),
                            ("token_count = 3", "auth-session"), ("cookie = jar.get('c')", "auth-session"),
                            ("msg.delete()", "deletion"), ("os.remove(path)", "deletion"), ("p.unlink()", "deletion"),
                            ("fs.unlinkSync(p)", "deletion"), ("await fs.promises.unlink(p)", "deletion"),
                            ("fs.rmSync(dir, {recursive: true})", "deletion"), ("fs.rm(dir, cb)", "deletion"),
                            ("fs.rmdirSync(dir)", "deletion"),
                            ("x = upload_file(f)", "injection-upload"), ("os.chmod(p, 0o777)", "privileges"),
                            ('subprocess.run(["sudo", "apt", "install", "x"])', "privileges")):
            with self.subTest(added=added):
                self.diff = {"files": 1, "lines": 3, "paths": ["board/parse.py"], "added": added}
                a = reviewgate.assess("T1", t)
                self.assertIn(risk, a["risks"], a["why"])
                self.assertIn(("security", "deep"), a["reviews"])

    def test_the_same_words_in_prose_are_no_risk(self):
        """28 of 39 security reviews on 12 Dec came from these words outside code."""
        self.answered()
        t = store.state["threads"]["T1"]
        for added in ("author = 'x'", "html = escape(text)", "import subprocess", "# delete the old row", "port = 8080",
                      "key = event.key == 'Escape'", "note = 'never delete a token or a session cookie'",
                      "# rm -rf build/ before you start", "msg = 'the session ended, log in again'", "# sudo is not needed"):
            with self.subTest(added=added):
                self.diff = {"files": 1, "lines": 3, "paths": ["board/parse.py"], "added": added}
                a = reviewgate.assess("T1", t)
                self.assertFalse(a["sensitive"], a["why"])
                self.assertEqual(a["reviews"], [], "small and green: no review")

    def test_prose_files_never_raise_a_risk(self):
        self.answered()
        self.diff = {"files": 2, "lines": 30, "paths": ["README.md", "docs/ops.md"],
                     "added_by": {"README.md": "API_KEY = 'x'\nrm -rf data\nsession = Session()\nmsg.delete()",
                                  "docs/ops.md": "server.bind(('0.0.0.0', 80))\nos.chmod(p, 0o777)\nupload_file(f)"}}
        self.assertEqual(reviewgate.risks(self.diff), [])

    def test_each_risk_category_is_matched_on_code(self):
        cases = {
            "authority": [(["board/grants.py"], ""), (["x.py"], "if user_only(step):"), (["x.py"], "msg['from_orch'] = True"),
                          (["x.py"], "def may_send(agent, target):")],
            "outside-text": [(["board/ciwatch.py"], ""), (["x.py"], 'cmd = ["gh", "run", "view", rid, "--log-failed"]'),
                             (["x.py"], "if pr['isCrossRepository']:"), (["x.py"], "data = request.json"), (["x.py"], "eval(body)")],
            "artifact-integrity": [(["src/download.ts"], ""), (["x.py"], "artifact_path = fetch_one(id)")],
            "confidential-data": [(["data/customers.csv"], ""), (["t1/build.py"], "name = codecs.decode(x, 'rot13')"),
                                  (["x.py"], "iban = 'DE89 3704 0044 0532 0130 00'")],
            "secrets": [([".env"], ""), (["x.py"], "check_password(user, pw)"), (["x.py"], "API_KEY = os.environ['K']"),
                        (["x.py"], "headers['Authorization'] = bearer"), (["x.py"], "access_token = get()")],
            "network": [(["docker-compose.yml"], ""), (["x.py"], "server.bind(('0.0.0.0', 80))"), (["x.py"], "sock.listen(5)"),
                        (["x.py"], "Access-Control-Allow-Origin: *"), (["x.py"], 'if path == "/api/send":')],
            "deletion": [(["x.py"], "shutil.rmtree(folder)"), (["x.py"], "DROP TABLE users"), (["x.py"], "git push --force"),
                         (["x.ps1"], "Remove-Item -Recurse $dir"), (["x.sh"], "git worktree remove $wt")],
            "auth-session": [(["web/session_store.py"], ""), (["x.py"], "request.session['user'] = u"), (["x.py"], "csrf = make()")],
            "privileges": [(["x.sh"], "sudo apt install x"), (["x.sh"], "chmod 600 key")],
            "injection-upload": [(["web/upload.py"], ""), (["x.py"], 'cur.execute(f"select * from t where id = {i}")')],
        }
        for risk, rows in cases.items():
            for paths, added in rows:
                with self.subTest(risk=risk, paths=paths, added=added):
                    self.assertIn(risk, [r for r, _ in reviewgate.risks({"paths": paths, "added": added})])
        self.assertEqual({r for r, *_ in reviewgate.RISKS}, set(cases))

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

    def test_a_report_that_never_mentions_tests_is_not_green(self):
        self.answered("Wired it into the CLI.\nDONE: wired it in\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes")
        self.diff = {"files": 1, "lines": 10, "paths": ["parse.py"], "added": ""}
        a = reviewgate.assess("T1", store.state["threads"]["T1"])
        self.assertFalse(a["green"])
        self.assertEqual(a["reviews"], [("quality", "deep")])
        self.assertIn("checks unknown", a["why"])

    def test_a_report_that_says_its_checks_passed_is_green(self):
        for report in ("ruff and mypy are clean.", "The full suite passed.", "CI is green.", "pytest: 40 passed"):
            with self.subTest(report=report):
                store.state["messages"] = store.state["messages"][:1]
                self.answered(report + "\nDONE: x\nLEFT: nothing")
                self.assertTrue(reviewgate.assess("T1", store.state["threads"]["T1"])["green"])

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


class Rounds(Base):
    def test_an_ok_verdict_counts_until_much_new_work(self):
        t = store.state["threads"]["T1"]
        self.answered()
        self.diff = {"files": 6, "lines": 300, "paths": ["a.py"], "added": "", "sig": "s1"}
        self.assertEqual(reviewgate.gate("T1", t)["review"], "quality")
        self.assertTrue(reviewgate.record("T1", t, "quality", "ok", "nothing", reviewgate.snapshot("T1", t)))
        self.assertNotIn("review", reviewgate.gate("T1", t))
        self.answered()                                   # a little more work: the pass stands
        self.diff = {"files": 6, "lines": 400, "paths": ["a.py"], "added": "", "sig": "s2"}
        self.assertNotIn("review", reviewgate.gate("T1", t))
        self.diff = {"files": 6, "lines": 500, "paths": ["a.py"], "added": "", "sig": "s3"}    # 200 more lines: new work
        g = reviewgate.gate("T1", t)
        self.assertEqual((g["review"], g["mode"]), ("quality", "full"))

    def test_a_run_that_changed_nothing_needs_no_new_review(self):
        t = store.state["threads"]["T1"]
        self.answered()
        self.diff = {"files": 6, "lines": 300, "paths": ["a.py"], "added": "", "sig": "abc"}
        reviewgate.record("T1", t, "quality", "ok", "nothing", {"work": "m1", "sig": "abc"})
        self.answered()                                   # it only re-reported: the same changes
        self.assertNotIn("review", reviewgate.gate("T1", t))
        self.diff = {**self.diff, "sig": "changed"}
        self.assertEqual(reviewgate.gate("T1", t)["review"], "quality")

    def test_must_fix_or_stop_does_not_pass(self):
        t = store.state["threads"]["T1"]
        self.answered()
        self.assertFalse(reviewgate.record("T1", t, "quality", "concerns", "the CLI flag is not wired", reviewgate.snapshot("T1", t)))
        self.assertFalse(reviewgate.record("T1", t, "quality", "stop", "nothing", reviewgate.snapshot("T1", t)))
        self.assertTrue(reviewgate.record("T1", t, "quality", "concerns", "nothing", reviewgate.snapshot("T1", t)))

    def test_quality_first_then_security(self):
        t = store.state["threads"]["T1"]
        self.answered()
        self.diff = {"files": 6, "lines": 300, "paths": ["auth.py"], "added": ""}
        self.assertEqual(reviewgate.gate("T1", t)["review"], "quality")
        reviewgate.record("T1", t, "quality", "ok", "nothing", reviewgate.snapshot("T1", t))
        g = reviewgate.gate("T1", t)
        self.assertEqual((g["review"], g["level"]), ("security", "deep"))
        reviewgate.record("T1", t, "security", "ok", "nothing", reviewgate.snapshot("T1", t))
        self.assertEqual(set(reviewgate.gate("T1", t)), {"assessment"})

    def test_reviews_are_capped_per_thread_on_starts(self):
        t = store.state["threads"]["T1"]
        self.answered()
        self.diff = {"files": 6, "lines": 300, "paths": ["auth.py"], "added": "", "sig": "s1"}
        reviewgate.started(t, "quality")
        reviewgate.record("T1", t, "quality", "ok", "nothing", reviewgate.snapshot("T1", t))
        reviewgate.started(t, "security")
        reviewgate.record("T1", t, "security", "concerns", "the session key leaks", reviewgate.snapshot("T1", t))
        reviewgate.started(t, "security")
        self.assertEqual(reviewgate.starts(t), 3, "a pass does not reset the count")
        self.diff = {**self.diff, "sig": "s2"}
        g = reviewgate.gate("T1", t)
        self.assertIn("stop", g)
        self.assertIn("3 independent reviews already ran", g["stop"])
        self.assertEqual(reviewgate.starts({"gateRounds": {"quality": 2, "security": 1}}), 3)    # an older state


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
    def test_completion_waits_for_another_threads_matching_review(self):
        self.diff = {"files": 1, "lines": 200, "paths": ["app.py"], "sig": "same", "where": str(WORK)}
        store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T2", "reviewKind": "quality",
                                        "reviewSeen": {"sig": "same", "where": str(WORK)}}
        self.assertEqual(self.decide(self.answered()), "park")
        t = store.state["threads"]["T1"]
        self.assertFalse(t["complete"])
        self.assertEqual(t["needs"], "")
        self.assertEqual(t["waitFor"]["conds"], [{"thread": "T9", "is": "done"}])
        self.assertEqual(self.started, [])

    def test_small_and_green_completes(self):
        self.diff = {"files": 1, "lines": 10, "paths": ["parse.py"], "added": ""}
        self.assertEqual(self.decide(self.answered()), "complete")
        self.assertTrue(store.state["threads"]["T1"]["complete"])
        self.assertEqual(self.last_decision()["gate"]["reviews"], [])

    def test_medium_runs_a_deep_quality_review_first(self):
        self.diff = {"files": 6, "lines": 300, "paths": ["parse.py"], "added": ""}
        self.assertEqual(self.decide(self.answered()), "review")
        t = store.state["threads"]["T1"]
        self.assertFalse(t.get("complete"))
        m = self.started[-1]
        self.assertEqual((m["review"], m["reviewLevel"]), ("quality", "deep"))
        d = self.last_decision()
        self.assertEqual((d["decision"], d["proposed"], d["gate"]["level"], d["gate"]["mode"]), ("review", "complete", "deep", "full"))
        self.assertEqual((d["gate"]["code_files"], d["gate"]["code_lines"]), (1, 300))
        self.assertIn("runs a quality review", d["reason"])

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

    def spawn(self, level, engine, **flags):
        reviews.reviewer_engine = lambda t=None: engine
        made = {}

        def new_thread(*a, **kw):
            made.update(kw)
            store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "cwd": str(WORK), **kw}
            return "T9"
        old = threads.new_thread
        threads.new_thread = new_thread
        try:
            msg = {"id": "q1", "thread": "T1", "text": "Independent quality review", "state": "queued", "review": "quality",
                   **({"reviewLevel": level} if level else {}), **flags}
            store.state["messages"].append(msg)
            reviews.spawn_review("T1", msg, "quality")
        finally:
            threads.new_thread = old
        return made

    def test_every_start_but_the_users_own_counts_and_a_repeat_on_the_same_changes_is_skipped(self):
        """13 Dec: the stuck-thread approach review, buttons and "Independent ... review" messages started reviews outside
        the gate's count, and three security reviews of one head ran within 5 minutes."""
        self.diff = {"files": 6, "lines": 300, "paths": ["a.py"], "added": "", "sig": "head1"}
        self.answered()
        t = store.state["threads"]["T1"]
        made = self.spawn("", "claude", by_orch=True)                  # the orchestrator's (or the board's) start
        self.assertEqual((made["reviewSeen"]["sig"], reviewgate.starts(t)), ("head1", 1))
        store.state["threads"]["T9"]["reviewDone"] = True
        again = self.spawn("", "claude", from_orch=True)                # the same kind on the same changes: not again
        self.assertEqual((again, reviewgate.starts(t)), ({}, 1))
        self.assertIn("already ran in T9", store.state["messages"][-1]["answer"])
        mine = self.spawn("", "claude")                                  # the user's own click always runs, uncounted
        self.assertTrue(mine)
        self.assertEqual(reviewgate.starts(t), 1)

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

    def test_a_review_the_user_asked_for_runs_on_the_review_model_and_counts_no_start(self):
        """12 Dec: six reviews started outside the gate ran on the CLI's default model."""
        store.state["threads"]["T1"]["effort"] = "xhigh"
        made = self.spawn("", "claude")
        self.assertEqual((made["model"], made["effort"]), ("opus", "xhigh"))
        self.assertEqual(reviewgate.starts(store.state["threads"]["T1"]), 0)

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

    def test_reviewer_engine_setting(self):
        self.settings["review_engine"] = "nonsense"
        with mock.patch.object(reviews, "review_ready", return_value=True):      # whatever CLIs this machine has
            self.assertEqual(reviews.reviewer_engine(), "codex")


class Delivery(Base):
    def test_an_ok_verdict_is_recorded_and_a_must_fix_is_not(self):
        work = self.answered()
        t = store.state["threads"]["T1"]
        t["waitingReview"] = "T9"
        store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "reviewSeen": {"work": work["id"], "sig": ""}}
        pm = {"id": "q1", "thread": "T1", "text": "Independent quality review", "state": "answered", "review": "quality",
              "reviewThread": "T9", "answer": "runs in T9"}
        store.state["messages"].append(pm)
        sent = []
        old, old_decide = threads.enqueue, decisions.decide_next
        threads.enqueue = lambda tid, text, read_as=None, **kw: sent.append(text)
        try:
            reviews.deliver_review("T1", "T9", "quality", {"verdict": "concerns", "must_fix": "wire the flag"}, "x", False)
            self.assertNotIn("reviewOk", t)
            self.assertIn("wire the flag", sent[-1])
            decisions.decide_next = lambda *a: None
            # the same answer again (a second delivery of one run): nothing is sent twice
            reviews.deliver_review("T1", "T9", "quality", {"verdict": "concerns", "must_fix": "wire the flag"}, "x", False)
            self.assertEqual(len(sent), 1)
            # a later "ok" answer of the same review never turns its must-fix into a pass
            reviews.deliver_review("T1", "T9", "quality", {"verdict": "ok", "must_fix": "nothing"}, "y", False)
            self.assertNotIn("reviewOk", t)
            # a new review's ok verdict passes
            store.state["threads"]["T8"] = {"id": "T8", "kind": "review", "reviewOf": "T1",
                                            "reviewSeen": reviewgate.snapshot("T1", t)}
            reviews.deliver_review("T1", "T8", "quality", {"verdict": "ok", "must_fix": "nothing"}, "z", False)
            self.assertEqual({k: t["reviewOk"]["quality"][k] for k in ("work", "sig")}, {"work": work["id"], "sig": ""})
        finally:
            threads.enqueue, decisions.decide_next = old, old_decide
        logged = [d for d in store.recent_decisions("T1", n=99) if d["decision"] == "review-result"]
        self.assertEqual([d["passed"] for d in logged], [False, True])
        # the outcome, for the stats: how many must-fix items, and that the review did not break off
        self.assertEqual([(d["must_count"], d["should_count"], d["failed"]) for d in logged], [(1, 0, False), (0, 0, False)])

    def test_a_concerns_report_with_empty_lines_found_something(self):
        self.answered()
        store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1"}
        old = threads.enqueue
        threads.enqueue = lambda tid, text, read_as=None, **kw: {"id": "f1"}
        try:
            # its body goes on as should-fix (review_findings), so its counts say it found something
            reviews.deliver_review("T1", "T9", "quality", {"verdict": "concerns", "must_fix": "nothing", "should_fix": ""},
                                   "The retry loop never ends when the server is down.\nVERDICT: concerns", False)
        finally:
            threads.enqueue = old
        d = [d for d in store.recent_decisions("T1", n=99) if d["decision"] == "review-result"][-1]
        self.assertEqual((d["must_count"], d["should_count"]), (0, 1))

    def test_the_findings_message_says_which_review_it_fixes(self):
        self.answered()
        store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1"}
        got = []
        old = threads.enqueue
        threads.enqueue = lambda tid, text, read_as=None, **kw: got.append(kw) or {"id": "f1"}
        try:
            reviews.send_findings("T1", "T9", "quality", [("must-fix", "wire the flag")])
        finally:
            threads.enqueue = old
        self.assertEqual(got[0]["reviewFix"], "T9")

    def test_must_fix_items_are_counted(self):
        self.assertEqual(reviews.count_items("nothing"), 0)
        self.assertEqual(reviews.count_items("the token leak"), 1)
        self.assertEqual(reviews.count_items("1. a fix; 2. b fix"), 2)
        self.assertEqual(reviews.count_items("(1) leak in x (2) missing test (3) wrong path"), 3)
        self.assertEqual(reviews.count_items("fix the 2-step flow in x.py"), 1)


class FindingsAndUserSteps(Base):
    """Must-fix items always reach the thread to fix, also when the reviewer names a step that is only the user's."""

    def setUp(self):
        super().setUp()
        self.work = self.answered()
        store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "status": "done",
                                        "reviewSeen": {"work": self.work["id"], "sig": ""}}
        store.state["messages"].append({"id": "q1", "thread": "T1", "text": "Independent quality review", "state": "answered",
                                        "review": "quality", "reviewThread": "T9", "answer": "runs in T9"})

    def sent(self):
        return [m for m in self.started if m["thread"] == "T1"]

    def test_must_fix_items_go_on_when_the_reviewer_also_asks_a_user_step(self):
        s = {"verdict": "concerns", "must_fix": "the date parser drops the time zone", "needs": "merge PR #12 into main"}
        reviews.deliver_review("T1", "T9", "quality", s, "x", False)
        m = self.sent()
        self.assertEqual(len(m), 1)
        self.assertIn("> the date parser drops the time zone", m[0]["text"])
        self.assertIn("The reviewer also asks the user: merge PR #12 into main", m[0]["text"])
        self.assertFalse(store.state["threads"]["T1"]["needs"].startswith("quality review (T9)"), "no question for the user")

    def test_findings_that_name_a_user_step_send_the_rest(self):
        must = "The date parser drops the time zone and must keep it. Then deploy it to production and merge the PR."
        reviews.deliver_review("T1", "T9", "quality", {"verdict": "concerns", "must_fix": must}, "x", False)
        m = self.sent()
        self.assertEqual(len(m), 1, "not held for the user as a whole")
        self.assertIn("> The date parser drops the time zone and must keep it.", m[0]["text"])
        self.assertNotIn("> Then deploy it", m[0]["text"])
        self.assertIn("The reviewer also asks the user: Then deploy it to production", m[0]["text"])

    def test_findings_that_are_only_a_user_step_go_to_the_user(self):
        reviews.deliver_review("T1", "T9", "quality", {"verdict": "concerns", "must_fix": "Deploy it to production."}, "x", False)
        self.assertEqual(self.sent(), [])
        t = store.state["threads"]["T1"]
        self.assertEqual(t["status"], "need")
        self.assertIn("only you may approve", t["needs"])           # the board's own hold, with its buttons
        self.assertTrue(t["options"])


class RoundsAndAcceptance(Base):
    def test_an_ok_verdict_does_not_reset_the_count(self):
        """12 Dec: with the count reset on every pass, ok-plus-should-fix loops had no bound."""
        t = store.state["threads"]["T1"]
        self.answered()
        t["gateStarts"] = 2
        reviewgate.record("T1", t, "quality", "ok", "nothing", reviewgate.snapshot("T1", t))
        self.assertEqual(reviewgate.starts(t), 2)

    def test_an_acceptance_holds_for_the_work_it_accepted_only(self):
        t = store.state["threads"]["T1"]
        t["id"] = "T1"
        w1 = self.answered()
        self.diff = {"files": 40, "lines": 2000, "paths": ["a.py"], "added": "", "sig": "s"}
        t["gateRounds"] = {"quality": reviewgate.MAX_ROUNDS}
        self.assertEqual(reviewgate.accept("T1", t, "orchestrator", "fine as it is"), ["quality", "security"])
        self.assertNotIn("review", reviewgate.gate("T1", t))
        self.assertEqual(t["gateAccepted"]["quality"]["work"], w1["id"])
        time.sleep(1.1)
        self.answered()                                       # the run going when it was accepted reports: still accepted
        self.assertTrue(reviewgate.accepted(t, "quality", reviewgate.last_work("T1")["id"]))
        self.answered()                                       # new work after that: reviewed again
        self.assertFalse(reviewgate.accepted(t, "quality", reviewgate.last_work("T1")["id"]))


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
        src = (HERE / "board" / "orchestration" / "runs.py").read_text(encoding="utf-8")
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
    def test_work_done_while_the_review_ran_is_not_covered_by_its_ok(self):
        self.diff = {"files": 6, "lines": 300, "paths": ["a.py"], "added": "", "sig": "before"}
        t = store.state["threads"]["T1"]
        self.answered()
        seen = reviewgate.snapshot("T1", t)                  # the review starts
        self.answered()                                       # the thread goes on working meanwhile: much new work
        self.diff = {**self.diff, "lines": 600, "sig": "after"}
        self.assertTrue(reviewgate.record("T1", t, "quality", "ok", "nothing", seen))
        self.assertEqual(reviewgate.gate("T1", t)["review"], "quality")      # the new work still needs its review

    def test_spawn_review_keeps_the_snapshot_and_delivery_uses_it(self):
        self.diff = {"files": 6, "lines": 300, "paths": ["a.py"], "added": "", "sig": "s1"}
        work = self.answered()
        made = {}
        old_new, old_engine = threads.new_thread, reviews.reviewer_engine
        reviews.reviewer_engine = lambda t=None: "claude"

        def new_thread(*a, **kw):
            made.update(kw)
            store.state["threads"]["T9"] = {"id": "T9", "kind": "review", "reviewOf": "T1", "cwd": str(WORK), **kw}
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

    def test_without_a_snapshot_an_ok_counts_for_nothing(self):
        t = store.state["threads"]["T1"]
        self.answered()
        self.assertTrue(reviewgate.record("T1", t, "quality", "ok", "nothing", None))
        self.assertNotIn("reviewOk", t)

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
                    store.state["threads"]["T9"].pop("delivered", None)          # each result stands for a fresh review
                    self.assertEqual(probes.deliver_probe_result("T9", "T10", result), "review")
                    time.sleep(0.1)
                    self.assertEqual([m for m in self.started if m["thread"] == "T1"], [])
                    self.assertEqual(store.state["threads"]["T1"]["reviewOk"]["quality"]["work"], "m1")
                    self.closed()
        finally:
            decisions.decide_next = old
        self.assertTrue(decided)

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
        self.assertEqual((a["size"], a["code_files"]), ("unmeasured", 3))     # three code files named (and two tests)
        self.assertEqual(a["reviews"], [("quality", "deep"), ("security", "deep")])
        self.assertIn("no measurable diff", a["why"])
        self.assertEqual(reviewgate.signature("T1", t), "")


class SizeOnNewThreads(unittest.TestCase):
    def test_the_orchestrator_prompt_asks_for_the_size(self):
        text = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
        self.assertIn('"size": "<small, medium, large or hierarc', text)
        self.assertIn('Always give size: before "accept as done" the board decides', text)

    def test_the_endpoint_checks_and_keeps_the_size(self):
        src = (HERE / "board" / "surface" / "web.py").read_text(encoding="utf-8")
        self.assertIn('**({"size": tsize} if tsize else {})', src)          # kept on the thread, where the gate reads it
        self.assertEqual(set(reviewgate.SIZE_WORDS), set(threads.SIZES))
        json.dumps(reviewgate.TIERS)


if __name__ == "__main__":
    unittest.main()
