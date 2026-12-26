"""The board's own GitHub calls (board/ghcalls.py): counted per caller and kind; REST asked with the last ETag, so an
unchanged answer (304) costs nothing and the last one is used; JSON answers kept for their time, merged pull requests
for good; pollers wait while GitHub's limit is low, a merge check never does; GitHub's own refusal counts as a spent
limit. The callers: CI watch skips pull requests no thread can own and asks less often while they stay green, and
does no look while the limit is low; a start condition on a finished run is asked rarely; the prompts tell agents to
watch runs with --interval 30.
Run:  python -I tests\\test_gh_calls.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-gh-calls-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import ciwatch, config, ghcalls, policy, prompts, rounds, startwhen, store, web
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

REPO = "osnova-gmbh/board"
NOW = 1_800_000_000.0


class Fake:
    """gh, as the tests want it: rate_limit answers from self.left, REST paths from self.rest (ETag per answer),
    everything else from self.answers by its first two words."""
    def __init__(self):
        self.left, self.gql_left, self.calls, self.answers, self.rest, self.refuse = 4000, 4000, [], {}, {}, ""

    def __call__(self, args, cwd, timeout):
        self.calls.append(list(args))
        if args[:2] == ["api", "rate_limit"]:
            return 0, json.dumps({"resources": {"core": {"remaining": self.left, "limit": 5000, "reset": NOW + 900},
                                                "graphql": {"remaining": self.gql_left, "limit": 5000,
                                                            "reset": NOW + 900}}}), ""
        if self.refuse:
            return 1, "", self.refuse
        if args[:2] == ["api", "-i"]:
            body, etag = self.rest[args[2]]
            head = f"X-Ratelimit-Remaining: {self.left}\r\nX-Ratelimit-Limit: 5000\r\nX-Ratelimit-Reset: {int(NOW + 900)}\r\n" \
                   f"X-Ratelimit-Resource: core\r\n"
            if "-H" in args and args[args.index("-H") + 1] == f"If-None-Match: {etag}":
                return 1, "HTTP/2.0 304 Not Modified\r\n" + head + "\r\n", "gh: HTTP 304"
            return 0, f"HTTP/2.0 200 OK\r\nEtag: {etag}\r\n" + head + "\r\n" + json.dumps(body), ""
        return 0, json.dumps(self.answers.get(" ".join(args[:2]))), ""

    def spent(self):
        return [c for c in self.calls if c[:2] != ["api", "rate_limit"]]


class Base(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.gh = Fake()
        old = ghcalls.RUNNER, ghcalls.CLOCK
        self.addCleanup(lambda: (setattr(ghcalls, "RUNNER", old[0]), setattr(ghcalls, "CLOCK", old[1])))
        ghcalls.RUNNER, ghcalls.CLOCK = self.gh, (lambda: self.now)
        ghcalls.reset()


class Calls(Base):
    def test_calls_are_counted_per_caller_and_kind(self):
        self.gh.answers["pr view"] = {"state": "OPEN"}
        ghcalls.json_call("rounds", ["pr", "view", "1", "--repo", REPO, "--json", "state"])
        ghcalls.call("ciwatch", ["run", "view", "5", "-R", REPO, "--log-failed"])
        st = ghcalls.stats()
        self.assertEqual(st["lastHour"]["rounds"], {"graphql": 1})
        self.assertEqual(st["lastHour"]["ciwatch"], {"rest": 1})
        self.assertEqual(st["spentLastHour"], {"rounds": 1, "ciwatch": 1})
        self.now += 3700
        self.assertEqual(ghcalls.stats()["spentLastHour"], {}, "only the last hour")
        self.assertEqual(ghcalls.stats()["totals"]["rounds graphql"], 1, "the totals stay")

    def test_an_unchanged_rest_answer_is_a_free_304_and_the_last_answer_is_used(self):
        path = f"repos/{REPO}/actions/runs/7"
        self.gh.rest[path] = ({"status": "in_progress"}, 'W/"a"')
        self.assertEqual(ghcalls.rest("startwhen", path), {"status": "in_progress"})
        self.assertEqual(ghcalls.rest("startwhen", path), {"status": "in_progress"})
        self.assertIn('If-None-Match: W/"a"', self.gh.spent()[-1])
        self.assertEqual(ghcalls.stats()["lastHour"]["startwhen"], {"rest": 1, "rest-304": 1})
        self.assertEqual(ghcalls.stats()["spentLastHour"]["startwhen"], 1, "the 304 is not spent")
        self.gh.rest[path] = ({"status": "completed", "conclusion": "success"}, 'W/"b"')
        self.assertEqual(ghcalls.rest("startwhen", path)["status"], "completed", "a change is read")

    def test_the_rest_headers_say_what_is_left(self):
        path = f"repos/{REPO}/actions/runs/7"
        self.gh.rest[path] = ({"status": "queued"}, 'W/"a"')
        self.gh.left = 321
        ghcalls.rest("merge-check", path)
        self.assertEqual(ghcalls.stats()["limits"]["core"]["remaining"], 321)

    def test_answers_are_kept_for_their_time_and_a_merged_one_for_good(self):
        args = ["pr", "view", "9", "--repo", REPO, "--json", "state"]
        self.gh.answers["pr view"] = {"state": "OPEN"}
        ghcalls.json_call("rounds", args, ttl=60)
        ghcalls.json_call("startwhen", args, ttl=60)
        self.assertEqual(len(self.gh.spent()), 1, "two callers, one call")
        self.now += 61
        self.gh.answers["pr view"] = {"state": "MERGED"}
        merged = lambda j: j.get("state") == "MERGED"
        self.assertEqual(ghcalls.json_call("rounds", args, ttl=60, final=merged), {"state": "MERGED"})
        self.now += 10 * 3600
        ghcalls.json_call("rounds", args, ttl=60, final=merged)
        self.assertEqual(len(self.gh.spent()), 2, "merged: never asked again")

    def test_nothing_is_kept_when_gh_could_not_tell(self):
        self.gh.answers["pr view"] = None
        args = ["pr", "view", "9", "--repo", REPO, "--json", "state"]
        self.assertIsNone(ghcalls.json_call("rounds", args, ttl=60))
        ghcalls.json_call("rounds", args, ttl=60)
        self.assertEqual(len(self.gh.spent()), 2)


class LowLimit(Base):
    def test_pollers_wait_while_the_limit_is_low_and_a_merge_check_does_not(self):
        self.gh.left = 120
        self.gh.answers["pr view"] = {"state": "OPEN"}
        args = ["run", "view", "5", "-R", REPO, "--json", "status"]
        for caller in ("ciwatch", "startwhen", "rounds", "batches", "selfupdate"):
            self.assertIsNone(ghcalls.call(caller, args), caller)
        self.assertEqual(self.gh.spent(), [], "no poller asked GitHub")
        self.assertIsNotNone(ghcalls.call("merge-check", args), "a merge someone waits on still asks")
        self.assertEqual(ghcalls.stats()["lastHour"]["ciwatch"], {"skipped": 1})

    def test_the_limits_are_read_at_most_every_minute(self):
        for _ in range(5):
            ghcalls.call("ciwatch", ["run", "list"])
        self.assertEqual(sum(1 for c in self.gh.calls if c[:2] == ["api", "rate_limit"]), 1)
        self.now += ghcalls.RATE_EVERY
        ghcalls.call("ciwatch", ["run", "list"])
        self.assertEqual(sum(1 for c in self.gh.calls if c[:2] == ["api", "rate_limit"]), 2)

    def test_after_the_reset_the_pollers_ask_again(self):
        self.gh.left = 10
        self.assertIsNone(ghcalls.call("ciwatch", ["run", "list"]))
        self.now += 901                              # past the reset: low() no longer holds, even before a new read
        self.assertIsNotNone(ghcalls.call("ciwatch", ["run", "list"]))

    def test_a_graphql_poller_only_waits_for_the_graphql_limit(self):
        self.gh.left, self.gh.gql_left = 10, 4000
        self.gh.answers["pr list"] = []
        self.assertEqual(ghcalls.json_call("ciwatch", ["pr", "list", "-R", REPO]), [])
        self.assertIsNone(ghcalls.call("ciwatch", ["run", "list"]))

    def test_githubs_refusal_counts_as_a_spent_limit_until_the_reset(self):
        self.gh.refuse = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"
        self.assertIsNone(ghcalls.call("merge-check", ["run", "list"]))
        self.gh.refuse = ""
        self.assertIsNone(ghcalls.call("ciwatch", ["run", "list"]), "pollers now wait")
        self.assertEqual(len(self.gh.spent()), 1)


class Callers(Base):
    def setUp(self):
        super().setUp()
        store.state.clear()
        store.state.update({"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done"},
                                        "T5": {"id": "T5", "title": "fix", "status": "need", "cwd": "x"}},
                            "messages": [], "permissions": []})
        saved = {k: getattr(ciwatch, k) for k in ("MAIN_RUNS", "OPEN_PRS", "BRANCHES", "REPO_OF")}
        self.addCleanup(lambda: [setattr(ciwatch, k, v) for k, v in saved.items()])
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        store.save_and_push = lambda *a, **k: None
        ciwatch._pr_next.clear()
        ciwatch._pr_seen.clear()
        ciwatch.REPO_OF = lambda cwd: REPO
        ciwatch.BRANCHES = lambda tid: frozenset()
        ciwatch.MAIN_RUNS = lambda repo: []
        self.pr_looks = []
        self.prs = []
        ciwatch.OPEN_PRS = lambda repo: self.pr_looks.append(repo) or [dict(p) for p in self.prs]

    def test_ci_watch_reads_main_through_one_etag_request(self):
        path = f"repos/{REPO}/actions/runs?branch=main&per_page=30"
        run = {"id": 9, "name": "checks", "status": "completed", "conclusion": "success", "event": "push",
               "head_sha": "a" * 40, "display_title": "Merge pull request #1 from o/b", "html_url": "u"}
        self.gh.rest[path] = ({"workflow_runs": [run]}, 'W/"r"')
        first = ciwatch.main_runs(REPO)
        self.assertEqual(ciwatch.main_runs(REPO), first)
        self.assertEqual(first[0]["id"], "9")
        self.assertEqual(first[0]["conclusion"], "SUCCESS")
        self.assertEqual(ghcalls.stats()["lastHour"]["ciwatch"], {"rest": 1, "rest-304": 1})

    def test_pull_requests_no_thread_can_own_are_not_asked(self):
        _all, read, _found = ciwatch.look(self.now)
        self.assertEqual(self.pr_looks, [])
        self.assertIn(REPO, read, "read as empty: what was open for them is cleared")

    def test_green_unchanged_pull_requests_are_asked_less_often(self):
        store.state["messages"].append({"id": "m1", "thread": "T5", "state": "done",
                                        "answer": f"https://github.com/{REPO}/pull/95"})
        self.prs = [{"number": 95, "branch": "feat/x", "draft": False, "title": "x", "fork": False, "head": "b" * 40,
                     "url": "u", "checks": [{"name": "tests", "conclusion": "SUCCESS", "state": "", "completedAt": "",
                                             "url": ""}]}]
        minutes = [0, 3, 6, 9, 12, 15, 18, 21, 24, 27, 30, 33, 36, 39, 42, 45]
        for m in minutes:
            ciwatch.look(self.now + 60 * m)
        self.assertLess(len(self.pr_looks), len(minutes) // 2, self.pr_looks)
        before = len(self.pr_looks)
        self.prs[0]["checks"][0].update(conclusion="", state="PENDING")     # a new push: its checks run
        for m in range(48, 48 + 13 * 3, 3):
            ciwatch.look(self.now + 60 * m)
        self.assertGreaterEqual(len(self.pr_looks) - before, 1, "seen at the latest after the longest pause")
        after = len(self.pr_looks)
        for m in range(90, 99, 3):
            ciwatch.look(self.now + 60 * m)
        self.assertEqual(len(self.pr_looks) - after, 3, "a running check: asked at every look")

    def test_no_look_while_the_limit_is_low(self):
        self.gh.left = 50
        store.state["threads"]["ORCH"]["status"] = "done"
        old = ciwatch.orch_busy
        self.addCleanup(setattr, ciwatch, "orch_busy", old)
        ciwatch.orch_busy = lambda: False
        asked = []
        ciwatch.MAIN_RUNS = lambda repo: asked.append(repo) or []
        self.assertIsNone(ciwatch.run_watch(self.now, force=True))
        self.assertEqual(asked, [])
        self.assertIn("GitHub's limit is low", store.state["ciWatch"]["last"]["result"])

    def test_a_finished_run_or_closed_pull_request_is_asked_rarely(self):
        old = startwhen.PR_BACKGROUND
        self.addCleanup(setattr, startwhen, "PR_BACKGROUND", old)
        startwhen.PR_BACKGROUND = False
        asked = []
        saved = startwhen.run_info, startwhen.pr_info
        self.addCleanup(lambda: (setattr(startwhen, "run_info", saved[0]), setattr(startwhen, "pr_info", saved[1])))
        startwhen.run_info = lambda run: asked.append(run) or {"status": "COMPLETED", "conclusion": "FAILURE"}
        startwhen.pr_info = lambda pr, caller="startwhen": asked.append(pr) or {"state": "CLOSED", "checks": "green"}
        store.state["threads"]["T5"]["waitFor"] = {"set": "", "conds": [{"run": f"{REPO}/actions/runs/7"},
                                                                        {"pr": f"{REPO}#3"}]}
        for s in range(0, 900, 180):
            startwhen.mark("waitFor", self.now + s)
        self.assertEqual(len(asked), 2, "asked once each; a failed run and a closed pull request wait FINISHED_EVERY")
        startwhen.mark("waitFor", self.now + startwhen.FINISHED_EVERY)
        self.assertEqual(len(asked), 4)

    def test_start_conditions_read_runs_with_an_etag(self):
        path = f"repos/{REPO}/actions/runs/7"
        self.gh.rest[path] = ({"status": "completed", "conclusion": "success"}, 'W/"r"')
        self.assertEqual(startwhen.run_info(f"https://github.com/{REPO}/actions/runs/7"),
                         {"status": "COMPLETED", "conclusion": "SUCCESS"})
        startwhen.run_info(f"https://github.com/{REPO}/actions/runs/7")
        self.assertEqual(ghcalls.stats()["lastHour"]["startwhen"], {"rest": 1, "rest-304": 1})

    def test_the_review_round_asks_a_merged_pull_request_once(self):
        self.gh.answers["pr view"] = {"state": "MERGED"}
        self.assertEqual(rounds.pr_problem(f"{REPO}#4"), "")
        self.now += 7200
        self.assertEqual(rounds.pr_problem(f"{REPO}#4"), "")
        self.assertEqual(len(self.gh.spent()), 1)

    def test_the_self_update_never_keeps_a_finished_result_beyond_the_minute(self):
        from board import selfupdate
        self.gh.answers["run list"] = [{"status": "in_progress", "conclusion": "", "event": "push"}]
        self.assertEqual(selfupdate.main_checks("c" * 40), "pending")
        self.assertEqual(selfupdate.main_checks("c" * 40), "pending")
        self.assertEqual(len(self.gh.spent()), 1, "one answer for a minute")
        self.now += 61
        self.gh.answers["run list"] = [{"status": "completed", "conclusion": "success", "event": "push"}]
        self.assertEqual(selfupdate.main_checks("c" * 40), "")
        self.now += 40
        selfupdate.main_checks("c" * 40)
        self.assertEqual(len(self.gh.spent()), 2, "still within the minute: the one answer")
        self.now += 30
        self.gh.answers["run list"] = [{"status": "completed", "conclusion": "failure", "event": "push"}]
        self.assertEqual(selfupdate.main_checks("c" * 40), "red", "a re-run that failed is seen within a minute")

    def _pull(self, state="open", merged=False):
        sha = "a" * 40
        self.gh.rest[f"repos/{REPO}/pulls/8"] = ({"state": state, "merged": merged, "head": {"sha": sha}}, '"pr"')
        return f"repos/{REPO}/commits/{sha}"

    def test_pull_checks_combine_runs_and_commit_statuses_at_the_head(self):
        commit = self._pull()
        self.gh.rest[f"{commit}/check-runs?per_page=100"] = ({"check_runs": [{"conclusion": "success"}]}, '"run"')
        path = f"{commit}/status?per_page=100"
        for state, expected in (("pending", "pending"), ("failure", "failed"), ("success", "green")):
            self.gh.rest[path] = ({"statuses": [{"context": "build", "state": state}]}, f'"{state}"')
            self.assertEqual(startwhen.pr_info(f"{REPO}#8"), {"state": "OPEN", "checks": expected, "nochecks": False})
        self.assertEqual(ghcalls.stats()["lastHour"]["startwhen"], {"rest": 5, "rest-304": 4})

    def test_pull_without_checks_requires_both_empty_responses(self):
        commit = self._pull("closed")
        self.gh.rest[f"{commit}/check-runs?per_page=100"] = ({"check_runs": []}, '"runs"')
        path = f"{commit}/status?per_page=100"
        self.gh.rest[path] = ({"statuses": []}, '"empty"')
        self.assertEqual(startwhen.pr_info(f"{REPO}#8"), {"state": "CLOSED", "checks": "pending", "nochecks": True})
        self.gh.rest[path] = (None, '"invalid"')
        self.assertIsNone(startwhen.pr_info(f"{REPO}#8"))

    def test_the_batch_report_counts_as_its_own_caller(self):
        from board import batches
        commit = self._pull("closed", merged=True)
        self.gh.rest[f"{commit}/check-runs?per_page=100"] = ({"check_runs": []}, '"runs"')
        self.gh.rest[f"{commit}/status?per_page=100"] = ({"statuses": []}, '"empty"')
        self.assertEqual(batches.pr_state(f"{REPO}#8"), "MERGED")
        self.assertEqual(ghcalls.stats()["lastHour"]["batches"], {"rest": 3})
        self.gh.left, self.gh.gql_left = 10, 10
        ghcalls.reset()
        self.assertIsNone(batches.pr_state(f"{REPO}#9"), "a poller: waits while GitHub's limit is low")

    def test_a_final_answer_is_the_last_to_be_dropped(self):
        old = ghcalls.KEEP_MAX
        self.addCleanup(setattr, ghcalls, "KEEP_MAX", old)
        ghcalls.KEEP_MAX = 6
        self.gh.answers["pr view"] = {"state": "MERGED"}
        merged = lambda j: j.get("state") == "MERGED"
        ghcalls.json_call("rounds", ["pr", "view", "1"], final=merged)
        self.gh.answers["pr view"] = {"state": "OPEN"}
        for n in range(2, 20):
            ghcalls.json_call("rounds", ["pr", "view", str(n)], ttl=600)
        self.assertEqual(len(self.gh.spent()), 19)
        self.gh.answers["pr view"] = {"state": "MERGED"}
        ghcalls.json_call("rounds", ["pr", "view", "1"], final=merged)
        self.assertEqual(len(self.gh.spent()), 19, "the merged one was kept through the evictions")


class WatchCheck(unittest.TestCase):
    """The permission layer refuses an unbounded `gh run watch` (it asks GitHub every 3 s): what is said in a prompt is
    not enough."""

    def verdict(self, cmd):
        return policy.command_verdict(cmd, str(TMP))

    def test_a_watch_without_interval_is_refused_with_the_fix(self):
        v = self.verdict("gh run watch 123 --exit-status")
        self.assertEqual(v.action, "refuse", v)
        self.assertIn("--interval 30", v.why)
        self.assertEqual(self.verdict("cd x && gh run watch 1 -R o/r --exit-status | tail -3").action, "refuse")
        self.assertEqual(self.verdict("gh run watch 1 --interval 3").action, "refuse", "too short")

    def test_wrapped_forms_are_refused_too(self):
        for cmd in ("timeout 600 gh run watch 1 --exit-status", "env GH_PAGER=cat gh run watch 1", "nohup gh run watch 1 &",
                    "bash -c 'gh run watch 1 --exit-status'", 'bash -lc "cd x && gh run watch 1"',
                    'powershell -Command "gh run watch 1"', "/usr/bin/gh run watch 1",
                    r"& 'C:\Program Files\GitHub CLI\gh.exe' run watch 1", "cmd /c gh run watch 1"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.verdict(cmd).action, "refuse", cmd)

    def test_the_last_interval_is_the_one_that_counts(self):
        for cmd in ("gh run watch 1 --interval 30 --interval 3", "gh run watch 1 -i 30 --interval=5",
                    "timeout 60 gh run watch 1 --interval=30 -i 2"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.verdict(cmd).action, "refuse", cmd)
        self.assertNotEqual(self.verdict("gh run watch 1 --interval 3 --interval 30").action, "refuse")

    def test_a_value_next_to_a_redirect_or_quote_is_read(self):
        for cmd in ("gh run watch 1 --interval=30>log", "gh run watch 1 -i30>log", "gh run watch 1 --interval 30 2>&1",
                    "gh run watch 1 --interval=30|tail -3", "bash -c 'gh run watch 1 --interval 30'"):
            with self.subTest(cmd=cmd):
                self.assertNotEqual(self.verdict(cmd).action, "refuse", cmd)
        self.assertEqual(self.verdict("gh run watch 1 --interval=3>log").action, "refuse")

    def test_the_refusal_is_no_class_of_the_policy(self):
        self.assertNotIn("gh-run-watch", policy.BY_ID)       # BY_ID is the classes with a tier and a line on the page
        self.assertNotIn("gh-run-watch", [c.id for c in policy.CLASSES])
        self.assertEqual(self.verdict("gh run watch 1").classes, ["gh-run-watch"])

    def test_the_board_labels_the_refusal_by_its_own_name(self):
        from board import permissions
        t = {"id": "T1", "cwd": str(TMP), "history": [], "allowed": [], "goAheads": {}}
        what, more = permissions.route(t, {"id": "b" * 12, "thread": "T1", "run": "r1", "tool": "Bash",
                                           "input": {"command": "gh run watch 5 --exit-status"}})
        self.assertEqual(what, "deny")
        self.assertEqual(more["by"], "GitHub call check")
        self.assertIn("--interval 30", more["message"])

    def test_a_bounded_watch_and_other_run_commands_are_not_touched(self):
        for cmd in ("gh run watch 123 --exit-status --interval 30", "gh run watch 1 -i 60", "gh run watch 1 --interval=30",
                    "gh run list --limit 3", "echo gh run watch", "timeout 600 gh run watch 1 --interval 30",
                    "bash -c 'gh run watch 1 --interval 30'"):
            self.assertNotEqual(self.verdict(cmd).action, "refuse", cmd)


class Route(unittest.TestCase):
    """GET /api/github: open to agents without the cookie (counts only), like the stats' period numbers."""

    def get(self, cookie=False):
        out = {}

        class Req(web.H):
            def __init__(self):
                self.path = "/api/github"
                self.headers = {"Host": f"127.0.0.1:{config.PORT}"}
                if cookie:
                    self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"

            def _agent(self):
                return "T5"

            def _agent_refused(self, *a):
                pass

            def _json(self, code, obj):
                out["r"] = (code, obj)

        Req().do_GET()
        return out["r"]

    def test_agents_read_the_counts_without_the_cookie(self):
        self.assertIn("/api/github", web.AGENT_READS)
        code, body = self.get()
        self.assertEqual(code, 200, body)
        self.assertIn("lastHour", body)
        self.assertIn("limits", body)

    def test_the_counts_say_no_thread_text(self):
        _code, body = self.get()
        self.assertEqual(set(body), {"since", "lastHour", "spentLastHour", "totals", "limits", "low"})


class Prompts(unittest.TestCase):
    def test_agents_watch_runs_with_an_interval(self):
        text = prompts.THREAD_PROMPT if hasattr(prompts, "THREAD_PROMPT") else " ".join(
            str(v) for v in vars(prompts).values() if isinstance(v, str))
        self.assertIn("gh run watch <id> --exit-status --interval 30", text)
        self.assertIn("--exit-status --interval 30` with a long timeout", text)
        self.assertNotIn("--exit-status` with a long timeout", text)


if __name__ == "__main__":
    unittest.main()
