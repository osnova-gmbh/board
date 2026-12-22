"""Yellow/Red (board/quota.py): each subscription's usage, read from the lines its CLI writes (Claude's
rate_limit_event, Codex's token_count and app-server rateLimits), decides where new threads and reviews go (Yellow:
the next engine of the owner's order) and whether a thread on an engine moves at its turn boundary (Red: WIP commit
and a hand-over note) before the account hits the wall. Work only ever moves; with every engine Yellow it still starts.
The engines' programs are real files here (nothing runs them); the thread's folder is a real git repository.
Run:  python -I tests/test_quota_yellow_red.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-quota-"))
os.environ["BOARD_DATA"] = str(TMP)
BIN = TMP / "bin"
BIN.mkdir()
for _exe in ("claude", "codex"):
    (BIN / _exe).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (BIN / _exe).chmod(0o755)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, continuity, ownbranches, quota, reviews, runs, store, threads
assert config.DATA == TMP, "tests must never touch the real data folder"

SETTINGS = {"enabled": True, "order": {"work": ["claude", "codex"], "review": ["claude", "codex"]}}


def epoch(ahead_s: float) -> int:
    return int(time.time() + ahead_s)


def claude_line(util: float, status: str = "allowed", window: str = "five_hour") -> dict:
    # the shape the Agent SDK documents for claude -p --output-format stream-json (RateLimitEvent / RateLimitInfo)
    return {"type": "rate_limit_event", "rate_limit_info": {"status": status, "rateLimitType": window,
                                                            "utilization": util, "resetsAt": epoch(3 * 3600)}}


def codex_line(primary: float, secondary: float = 10.0) -> dict:
    # an event_msg line of a Codex session file (~/.codex/sessions/.../rollout-*.jsonl)
    return {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "primary": {"used_percent": primary, "window_minutes": 300, "resets_at": epoch(2 * 3600)},
        "secondary": {"used_percent": secondary, "window_minutes": 10080, "resets_at": epoch(4 * 86400)}}}}


class Base(unittest.TestCase):
    def setUp(self):
        # Keep the stand-ins local to each test, including during pytest collection.
        self.addCleanup(setattr, config, "CLAUDE", config.CLAUDE)
        self.addCleanup(setattr, agents, "find_codex", agents.find_codex)
        config.CLAUDE = str(BIN / "claude")
        agents.find_codex = lambda: str(BIN / "codex")
        self._setting = config.setting
        self._start = runs.start_run
        self.started: list[str] = []
        runs.start_run = lambda tid, msg: self.started.append(tid)      # (no agent process is started here)
        config.setting = lambda k, d=None: dict(SETTINGS) if k == "continuity" else self._setting(k, d)
        with store.lock:
            store.state["quota"] = {}
            store.state.setdefault("accounts", {}).clear()

    def tearDown(self):
        config.setting = self._setting
        runs.start_run = self._start


class Reading(Base):
    def test_claude_and_codex_lines_are_read_into_windows_per_account(self):
        self.assertEqual(quota.see("claude", claude_line(0.42)), 1)
        self.assertEqual(quota.see("codex", codex_line(81.0)), 2)
        self.assertEqual(quota.see("claude", {"type": "assistant"}), 0)
        v = quota.view()["accounts"]
        self.assertEqual(round(v["claude"]["windows"]["five_hour"]["used"]), 42)
        self.assertEqual(v["claude"]["level"], "green")
        self.assertEqual(set(v["codex"]["windows"]), {"300m", "10080m"})
        self.assertEqual(v["codex"]["level"], "yellow")

    def test_a_cloud_run_counts_on_its_providers_account(self):
        quota.see("cloud:codex", codex_line(97.0))
        self.assertEqual(quota.level("codex"), "red")

    def test_unified_windows_and_the_warning_status_count(self):
        quota.see("claude", {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
            "five_hour": {"utilization": 0.3, "resetsAt": epoch(3600)},
            "seven_day": {"utilization": 0.96, "resetsAt": epoch(86400)}}}})
        self.assertEqual(quota.level("claude"), "red")
        with store.lock:
            store.state["quota"] = {}
        quota.see("claude", {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning"}})
        self.assertEqual(quota.level("claude"), "yellow")

    def test_codex_app_server_rate_limits(self):
        quota.see("codex", {"method": "account/rateLimits/updated", "params": {"rateLimits": {
            "primary": {"usedPercent": 90, "windowDurationMins": 300, "resetsAt": epoch(3600)}, "secondary": None}}})
        self.assertEqual(quota.level("codex"), "yellow")

    def test_a_codex_session_file_gives_its_last_reading(self):
        f = TMP / "rollout.jsonl"
        f.write_text("\n".join(json.dumps(x) for x in (
            {"type": "turn_context", "payload": {"model": "gpt"}}, codex_line(50.0), codex_line(96.0))) + "\n",
            encoding="utf-8")
        got = quota.codex_session(str(f))
        self.assertEqual([w["used"] for w in got], [96.0, 10.0])
        self.assertEqual(quota.codex_session(str(TMP / "none.jsonl")), [])

    def test_a_window_that_reset_counts_no_more(self):
        quota.see("codex", {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": 99, "window_minutes": 300, "resets_at": epoch(-600)}}}})
        self.assertEqual(quota.level("codex"), "green")

    def test_the_thresholds_are_the_users(self):
        quota.see("codex", codex_line(70.0))
        self.assertEqual(quota.level("codex"), "green")
        config.setting = lambda k, d=None: {**SETTINGS, "yellow": 60, "red": 75} if k == "continuity" else self._setting(k, d)
        self.assertEqual(quota.level("codex"), "yellow")


class OrchNote(Base):
    def test_orch_hears_which_engines_are_yellow_or_red(self):
        self.assertEqual(quota.note(), "")
        quota.see("codex", codex_line(86.0))
        quota.see("claude", claude_line(0.97))
        line = quota.note()
        self.assertIn("claude red (97% of five_hour", line)
        self.assertIn("codex yellow (86% of 300m", line)
        self.assertIn("threads on a Red engine move at their next turn boundary", line)
        from board import orch
        self.assertIn("subscription usage", orch.notes())


    def test_burn_rate_requires_fresh_readings_in_one_window(self):
        reset = epoch(3600)
        def read(used, end):
            quota.record("codex", [{"window": "300m", "used": used, "resets": end}])
        read(80, reset)
        store.state["quota"]["codex"]["300m"]["at"] = quota.continuity._stamp(epoch(-300))
        read(85, reset)
        w = quota.windows("codex")["300m"]
        self.assertAlmostEqual(w["pctPerHour"], 60, delta=0.3)
        self.assertAlmostEqual(w["estMinutesToRed"], 10, delta=0.1)
        self.assertNotIn("pctPerHour", quota.windows("codex", epoch(950))["300m"])
        read(97, reset + 3600)
        self.assertNotIn("pctPerHour", quota.windows("codex")["300m"])
        self.assertEqual(quota.level("codex", epoch(950)), "green")

    def test_grouped_usage_preserves_each_provider_bucket(self):
        # Usage fields from agy 1.2.6 output published in HarnessDesk/HarnessDesk#769.
        groups = [
            {"name": "Gemini Models", "buckets": [{"id": "gemini-weekly", "window": "weekly",
                "remaining_fraction": 0, "reset_time": "2026-09-24T00:02:21Z"}]},
            {"name": "Claude and GPT models", "buckets": [{"id": "3p-weekly", "window": "weekly",
                "remaining_fraction": 1, "reset_time": "2026-09-25T05:22:58Z"}]},
        ]
        data = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": groups}}}
        rows = quota.agy_samples(data)
        self.assertEqual([(r["window"], r["used"], continuity._stamp(r["resets"])) for r in rows], [
            ("gemini-weekly", 100, "2026-09-24T00:02:21Z"), ("3p-weekly", 0, "2026-09-25T05:22:58Z")])
        self.assertFalse(quota.agy_samples(dict(data, status="ERROR")))

    def test_idle_probes_use_cli_results_and_back_off_on_failure(self):
        import runpy
        cli = runpy.run_path(str(HERE / "tests/fixtures/continuity/stand_in.py"))["make_python_cli"]
        folder = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        script = folder / "usage.py"
        script.write_text('import sys,json\n'
                          'if sys.argv[1:] == ["usage","--json"]:\n'
                          ' print(json.dumps({"limits":[{"name":"fast","remaining_fraction":0.16}]}))\n'
                          'else:\n'
                          ' for line in sys.stdin:\n'
                          '  m=json.loads(line)\n'
                          '  if "id" in m: print(json.dumps({"id":m["id"],"result":{"rateLimits":{"primary":'
                          '{"usedPercent":97,"windowDurationMins":300}}}}),flush=True)\n', encoding="utf-8")
        exe = cli(folder, script, name="quota-cli")
        agents.find_codex = lambda: exe
        prior = os.environ.get("BOARD_AGY")
        self.addCleanup(os.environ.__setitem__, "BOARD_AGY", prior) if prior else self.addCleanup(os.environ.pop, "BOARD_AGY", None)
        os.environ["BOARD_AGY"] = exe
        quota._health.clear()
        self.addCleanup(quota._health.clear)
        quota.tick()
        self.assertEqual(quota.level("codex"), "red")
        self.assertEqual(quota.level("antigravity"), "yellow")
        script.write_text("raise SystemExit(1)", encoding="utf-8")
        quota._health.clear()
        store.state["quota"] = {}
        quota.tick()
        quota.tick()
        self.assertEqual(quota.view()["probes"]["codex"]["consecutiveFailures"], 1)

class Yellow(Base):
    def test_cloud_yellow_selects_an_available_subscription_and_drops_the_old_model(self):
        quota.see("codex", codex_line(83))
        tid = threads.new_thread("remote", "g", str(TMP), "go", engine="codex", model="codex-model",
                                 cloud=True, cloudProvider="codex")
        thread = store.state["threads"][tid]
        self.assertEqual((thread["engine"], thread["cloudProvider"], thread["model"]), ("claude", "claude", ""))
        self.assertTrue(thread["cloud"])

    def test_a_new_thread_starts_on_the_next_engine_while_its_own_is_yellow(self):
        quota.see("claude", claude_line(0.83))
        tid = threads.new_thread("yellow route", "g", str(TMP), "hello", engine="claude")
        self.assertEqual(store.state["threads"][tid]["engine"], "codex")
        self.assertEqual(self.started, [tid])

    def test_green_stays_and_every_engine_yellow_still_starts(self):
        tid = threads.new_thread("green", "g", str(TMP), "hello", engine="claude")
        self.assertEqual(store.state["threads"][tid]["engine"], "claude")
        quota.see("claude", claude_line(0.85))
        quota.see("codex", codex_line(88.0))
        tid2 = threads.new_thread("all yellow", "g", str(TMP), "hello", engine="claude")
        self.assertEqual(store.state["threads"][tid2]["engine"], "claude")      # nothing greener: it starts anyway
        quota.see("codex", codex_line(99.0))
        self.assertEqual(quota.route("codex"), "claude")                       # yellow beats red
        self.assertEqual(self.started, [tid, tid2])

    def test_nothing_moves_while_continuity_is_off(self):
        quota.see("claude", claude_line(0.99))
        config.setting = lambda k, d=None: {**SETTINGS, "enabled": False} if k == "continuity" else self._setting(k, d)
        self.assertEqual(quota.route("claude"), "claude")

    def test_reviews_leave_out_yellow_engines_before_the_pick(self):
        before = reviews.review_candidates("antigravity")
        self.assertIn("claude", before)
        self.assertIn("codex", before)
        quota.see("codex", codex_line(85.0))
        after = reviews.review_candidates("antigravity")
        self.assertIn("claude", after)
        self.assertNotIn("codex", after)
        self.assertEqual(reviews.reviewer_engine({"id": "T1", "engine": "antigravity"}), "claude")


class Red(Base):
    def repo(self) -> pathlib.Path:
        d = pathlib.Path(tempfile.mkdtemp(dir=TMP, prefix="repo-"))
        g = ["git", *config.GIT_SAFE, "-C", str(d)]
        subprocess.run([*g, "init", "-q", "-b", "work"], check=True)
        subprocess.run([*g, "config", "user.name", "t"], check=True)        # (CI has no global identity)
        subprocess.run([*g, "config", "user.email", "t@t"], check=True)
        subprocess.run([*g, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        (d / "half.txt").write_text("half done\n", encoding="utf-8")
        return d

    def test_a_thread_on_a_red_engine_hands_over_at_its_turn_boundary(self):
        d = self.repo()
        g = ["git", *config.GIT_SAFE, "-C", str(d)]
        subprocess.run([*g, "add", "half.txt"], check=True)
        subprocess.run([*g, "commit", "-qm", "tracked"], check=True)
        (d / "half.txt").write_text("latest edit\n", encoding="utf-8")
        with store.lock:
            store.state["threads"]["T50"] = {"id": "T50", "engine": "claude", "cwd": str(d), "title": "red", "goal": "g",
                                             "status": "working", "run": "idle"}
        ownbranches.record("T50", "git checkout -b work")               # the thread's own branch: its WIP goes there
        quota.see("claude", claude_line(0.97))
        with store.lock:
            t = store.state["threads"]["T50"]
            new = quota.red_handover("T50", t, "m1")
        self.assertEqual(new, "codex")
        self.assertEqual(t["engine"], "codex")
        self.assertIn("usage near its limit", t["handoverNote"])
        self.assertEqual(t["failovers"][-1]["kind"], "red")
        wip = t["failovers"][-1].get("wip")
        self.assertTrue(wip, "the work in progress was not committed")
        log = subprocess.run(["git", *config.GIT_SAFE, "-C", str(d), "show", "--stat", "--format=%s", "HEAD"],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn("half.txt", log)
        self.assertIn(wip, t["handoverNote"])
        self.assertEqual(subprocess.check_output([*g, "show", f"{wip}:half.txt"], text=True), "latest edit\n")
        dec = [json.loads(x) for x in (TMP / "decisions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(x.get("decision") == "red-handover" and x.get("to") == "codex" for x in dec))

    def test_unrecorded_turn_and_read_only_session_stay_on_the_original_engine(self):
        d = self.repo()
        ownbranches.record("T50", "git checkout -b work")
        quota.see("claude", claude_line(0.97))
        with store.lock:
            t = store.state["threads"]["T50"] = {"id": "T50", "engine": "claude", "cwd": str(d), "status": "working"}
            quota.finish_turn("T50", t, {"id": "missing", "state": "answered"}, "missing-run",
                              available_cloud=None, wip_proof=None)
            self.assertEqual(t["engine"], "claude")
            t["mode"] = "plan"
            self.assertEqual(quota.red_handover("T50", t), "")
        self.assertTrue((d / "half.txt").exists())

    def test_failed_local_commit_keeps_the_session_and_edit(self):
        d = self.repo()
        g = ["git", *config.GIT_SAFE, "-C", str(d)]
        before = subprocess.check_output([*g, "rev-parse", "HEAD"])
        subprocess.run([*g, "config", "commit.gpgSign", "true"], check=True)
        # the missing program signs in the OpenPGP format: a machine whose own git config signs with ssh keys
        # (gpg.format=ssh and a working gpg.ssh.program) would otherwise sign, and the commit would not fail
        subprocess.run([*g, "config", "gpg.format", "openpgp"], check=True)
        subprocess.run([*g, "config", "gpg.program", str(d / "missing-signing-program")], check=True)
        ownbranches.record("T50", "git checkout -b work")
        quota.see("claude", claude_line(0.97))
        with store.lock:
            t = store.state["threads"]["T50"] = {"id": "T50", "engine": "claude", "cwd": str(d), "status": "working"}
            self.assertEqual(quota.red_handover("T50", t, "m1"), "")
            self.assertEqual(t["engine"], "claude")
            self.assertNotIn("failovers", t)
            self.assertNotIn("handoverNote", t)
        self.assertEqual(subprocess.check_output([*g, "rev-parse", "HEAD"]), before)
        self.assertEqual((d / "half.txt").read_text(encoding="utf-8"), "half done\n")

    def test_yellow_or_a_red_target_keeps_the_thread_where_it_is(self):
        with store.lock:
            store.state["threads"]["T51"] = {"id": "T51", "engine": "claude", "cwd": str(TMP), "status": "working"}
            t = store.state["threads"]["T51"]
        quota.see("claude", claude_line(0.9))
        with store.lock:
            self.assertEqual(quota.red_handover("T51", t), "")
        quota.see("claude", claude_line(0.99))
        quota.see("codex", codex_line(98.0))
        with store.lock:
            self.assertEqual(quota.red_handover("T51", t), "")
        self.assertEqual(t["engine"], "claude")


if __name__ == "__main__":
    unittest.main()
