"""Antigravity cloud VM daily limit: the Pacific day and its DST-safe midnight reset, the launch count and the measured
limit on disk, VM-limit errors told apart from token quota, the overflow decision, a real runner subprocess in a real
terminal hitting the limit, and GET /api/quota on a live server.
Run:  python -I tests/test_agy_vm_limit.py
"""
import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection

TEMP = tempfile.TemporaryDirectory(prefix="board-agy-vm-test-")
TMP = pathlib.Path(TEMP.name)
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
from fixtures.continuity.stand_in import make_python_cli
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agy_vm_limit as vm
from board import config

assert config.DATA == TMP / "data"
UTC = dt.UTC


def at(text: str) -> float:
    return dt.datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


VM_ERRORS = [
    "Failed to send message: daily remote sandbox compute limit reached. Try again tomorrow.",
    "RESOURCE_EXHAUSTED: You have used your daily cloud VM allowance.",
    "Your VM time allowance for today is used up",
    "Remote sandbox usage limit exceeded for today",
    "The daily compute quota for remote agents is exhausted",
]
TOKEN_ERRORS = [
    "RESOURCE_EXHAUSTED: quota exceeded for tokens per minute",
    "You have reached your 5-hour usage limit. Resets at 14:00.",
    "Weekly limit reached for gemini models",
    "429 rate limit exceeded, retry later",
    "Daily token limit reached",
    "Antigravity Remote Agents reached its running-environment limit; stop an unused cloud environment and retry.",
    "",
]


class PacificDay(unittest.TestCase):
    def test_the_day_turns_at_midnight_pacific_not_utc(self):
        # 07:59 UTC on 1 Jul is 00:59 PDT (UTC-7): already 1 Jul; 06:59 UTC is still 30 Jun
        self.assertEqual(vm.pacific_day(at("2026-07-01T06:59:00")), "2026-06-30")
        self.assertEqual(vm.pacific_day(at("2026-07-01T07:00:00")), "2026-07-01")
        # in winter PST is UTC-8
        self.assertEqual(vm.pacific_day(at("2026-12-30T07:59:59")), "2026-12-29")
        self.assertEqual(vm.pacific_day(at("2026-12-30T08:00:00")), "2026-12-30")

    def test_next_reset_is_the_next_local_midnight_in_both_offsets(self):
        self.assertEqual(vm.reset_info(at("2026-12-29T22:58:00"))["resetAt"], "2026-12-30T08:00:00Z")
        self.assertEqual(vm.reset_info(at("2026-07-15T12:00:00"))["resetAt"], "2026-07-16T07:00:00Z")
        info = vm.reset_info(at("2026-12-29T22:58:00"))
        self.assertEqual(info["resetEpoch"], int(at("2026-12-30T08:00:00")))

    def test_spring_forward_day_is_23_hours_and_its_reset_is_at_pdt_midnight(self):
        # 8 Mar 2026: clocks go 02:00 PST -> 03:00 PDT. Midnight that starts 8 Mar is PST, the next one PDT.
        start = vm.next_reset(at("2026-03-07T20:00:00"))
        self.assertEqual(vm.iso(start), "2026-03-08T08:00:00Z")
        end = vm.next_reset(start + 1)
        self.assertEqual(vm.iso(end), "2026-03-09T07:00:00Z")
        self.assertEqual(end - start, 23 * 3600)
        self.assertEqual(vm.pacific_day(end - 1), "2026-03-08")
        self.assertEqual(vm.pacific_day(end), "2026-03-09")

    def test_fall_back_day_is_25_hours_and_its_reset_is_at_pst_midnight(self):
        # 1 Nov 2026: clocks go 02:00 PDT -> 01:00 PST
        start = vm.next_reset(at("2026-10-31T20:00:00"))
        self.assertEqual(vm.iso(start), "2026-11-01T07:00:00Z")
        end = vm.next_reset(start + 1)
        self.assertEqual(vm.iso(end), "2026-11-02T08:00:00Z")
        self.assertEqual(end - start, 25 * 3600)
        # the repeated 01:xx hour stays on 1 Nov and never resets twice
        self.assertEqual(vm.next_reset(at("2026-11-01T08:30:00")), end)
        self.assertEqual(vm.next_reset(at("2026-11-01T09:30:00")), end)


class Usage(unittest.TestCase):
    def setUp(self):
        self.file = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(dir=TMP))) / "agy-vm-usage.json"

    def test_missing_file_reads_as_a_fresh_day_and_writes_nothing(self):
        state = vm.load(at("2026-12-29T22:00:00"), self.file)
        self.assertEqual((state["launches"], state["limitHit"], state["limitHitCount"]), (0, False, None))
        self.assertEqual(state["pacificDay"], "2026-12-29")
        self.assertFalse(self.file.exists())
        self.assertFalse(self.file.parent.joinpath(self.file.name + ".lock").exists())

    def test_default_file_lives_in_the_board_data(self):
        self.assertEqual(vm.usage_file(), config.DATA / "agy-vm-usage.json")

    def test_launches_limit_hit_count_and_next_day_reset_persist_on_disk(self):
        t = at("2026-12-29T18:00:00")            # 10:00 PST, 29 Dec
        for i in range(3):
            vm.record_launch(t + i, self.file)
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["launches"], 3)
        self.assertIsNone(vm.record_error(TOKEN_ERRORS[0], t + 5, self.file))
        self.assertFalse(vm.load(t + 6, self.file)["limitHit"])
        hit = vm.record_error(VM_ERRORS[0], t + 10, self.file)
        self.assertIsNotNone(hit)
        disk = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual((disk["limitHit"], disk["limitHitCount"], disk["limitHitAt"]), (True, 3, "2026-12-29T18:00:10Z"))
        self.assertIn("daily remote sandbox", disk["lastError"])
        # a second refusal the same day keeps the first measured count
        vm.record_launch(t + 20, self.file)
        vm.record_limit_hit("again: daily cloud VM limit", t + 30, self.file)
        same = vm.load(t + 31, self.file)
        self.assertEqual((same["launches"], same["limitHitCount"], same["empiricalLimit"]), (4, 3, 3))
        self.assertEqual(same["resetAt"], "2026-12-30T08:00:00Z")
        # past midnight Pacific: counters start over, yesterday goes into the history, the measured limit is kept
        nxt = vm.load(at("2026-12-30T08:00:01"), self.file)
        self.assertEqual((nxt["pacificDay"], nxt["launches"], nxt["limitHit"], nxt["limitHitCount"]), ("2026-12-30", 0, False, None))
        self.assertEqual(nxt["history"], [{"day": "2026-12-29", "launches": 4, "limitHit": True, "limitHitCount": 3}])
        self.assertEqual(nxt["empiricalLimit"], 3)
        vm.record_launch(at("2026-12-30T09:00:00"), self.file)
        disk = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual((disk["day"], disk["launches"], len(disk["history"])), ("2026-12-30", 1, 1))

    def test_history_is_bounded(self):
        for d in range(vm.HISTORY_DAYS + 5):
            vm.record_launch(at("2026-01-01T20:00:00") + d * 86400, self.file)
        hist = vm.load(at("2026-03-01T20:00:00"), self.file)["history"]
        self.assertEqual(len(hist), vm.HISTORY_DAYS)
        self.assertEqual(hist[-1]["day"], "2026-01-19")

    def test_a_corrupt_file_reads_as_a_fresh_day_and_is_rewritten(self):
        self.file.write_text("{not json", encoding="utf-8")
        self.assertEqual(vm.load(path=self.file)["launches"], 0)
        self.assertEqual(vm.record_launch(path=self.file)["launches"], 1)

    def test_concurrent_writers_from_threads_and_processes_lose_no_launch(self):
        threads = [threading.Thread(target=lambda: [vm.record_launch(path=self.file) for _ in range(10)]) for _ in range(4)]
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from board import agy_vm_limit as v\n"
                "for _ in range(10): v.record_launch(path=sys.argv[2])\n")
        procs = [subprocess.Popen([sys.executable, "-I", "-c", code, str(HERE), str(self.file)]) for _ in range(3)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        for p in procs:
            self.assertEqual(p.wait(timeout=60), 0)
        self.assertEqual(vm.load(path=self.file)["launches"], 70)
        self.assertEqual([p.name for p in self.file.parent.iterdir()], [self.file.name])


class ErrorSignature(unittest.TestCase):
    def test_vm_limit_errors_are_recognised(self):
        for text in VM_ERRORS:
            with self.subTest(text=text):
                self.assertTrue(vm.is_vm_limit_error(text))

    def test_token_and_environment_limits_are_not_vm_limits(self):
        for text in TOKEN_ERRORS:
            with self.subTest(text=text):
                self.assertFalse(vm.is_vm_limit_error(text))


SAFE = {"ramOk": True, "diskOk": True}


class Overflow(unittest.TestCase):
    now = at("2026-12-29T22:00:00")

    def decide(self, state, **kw):
        return vm.decide_overflow(state, now=self.now, **kw)

    def test_under_the_limit_stays_on_antigravity_cloud(self):
        d = self.decide({"launches": 4, "limitHit": False}, vm_daily_limit=5, host=None, fallbacks=["claude"])
        self.assertEqual((d["target"], d["engine"], d["limitReached"]), ("cloud_agy", "antigravity", False))

    def test_limit_hit_with_ram_and_disk_headroom_runs_local(self):
        d = self.decide({"launches": 3, "limitHit": True}, host=SAFE, fallbacks=["claude", "codex"])
        self.assertEqual((d["target"], d["engine"]), ("local_agy", "antigravity"))

    def test_operator_threshold_reached_counts_as_the_limit(self):
        d = self.decide({"launches": 5, "limitHit": False}, vm_daily_limit=5, host=SAFE)
        self.assertEqual(d["target"], "local_agy")
        self.assertIn("5 of 5", d["reason"])

    def test_low_ram_or_disk_pressure_or_unknown_health_moves_to_the_next_cloud_engine(self):
        for host in ({"ramOk": False, "diskOk": True}, {"ramOk": True, "diskOk": False}, None, {}, {"ramOk": "yes", "diskOk": True}):
            with self.subTest(host=host):
                d = self.decide({"launches": 3, "limitHit": True}, host=host, fallbacks=["claude", "codex"])
                self.assertEqual((d["target"], d["engine"]), ("cloud_fallback", "claude"))

    def test_a_spent_first_fallback_moves_on_to_codex(self):
        fb = vm.healthy_fallbacks(["antigravity", "claude", "codex"], {"claude": {"level": "out"}, "codex-weekly": {"level": "green"}})
        self.assertEqual(fb, ["codex"])
        d = self.decide({"launches": 3, "limitHit": True}, host={"ramOk": False, "diskOk": False}, fallbacks=fb)
        self.assertEqual((d["target"], d["engine"]), ("cloud_fallback", "codex"))
        self.assertEqual(vm.healthy_fallbacks(["claude"], {"claude-5h": {"level": "red"}}), [])

    def test_no_safe_host_and_no_fallback_parks_until_midnight_pacific(self):
        d = self.decide({"launches": 3, "limitHit": True}, host={"ramOk": False, "diskOk": True}, fallbacks=[])
        self.assertEqual(d["target"], "park_until_reset")
        self.assertEqual(d["resetAt"], "2026-12-30T08:00:00Z")
        self.assertIsNone(d["engine"])

    def test_policies_order_the_targets(self):
        hit = {"launches": 3, "limitHit": True}
        self.assertEqual(self.decide(hit, policy="cloud_fallback", host=SAFE, fallbacks=["codex"])["engine"], "codex")
        self.assertEqual(self.decide(hit, policy="cloud_fallback", host=SAFE, fallbacks=[])["target"], "local_agy")
        self.assertEqual(self.decide(hit, policy="local_agy", host=SAFE, fallbacks=["claude"])["target"], "local_agy")
        self.assertEqual(self.decide(hit, policy="park", host=SAFE, fallbacks=["claude"])["target"], "park_until_reset")
        self.assertEqual(self.decide(hit, policy="nonsense", host=SAFE)["policy"], "auto")

    def test_decision_reads_operator_settings_and_real_host_health_only_past_the_limit(self):
        path = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(dir=TMP))) / "u.json"
        settings = {"vm_daily_limit": 2, "overflow_policy": "cloud_fallback", "fallbacks": ["codex", "claude"]}
        self.assertEqual(vm.decide(self.now, path, settings=settings)["target"], "cloud_agy")
        vm.record_launch(self.now, path)
        vm.record_launch(self.now, path)
        d = vm.decide(self.now, path, settings=settings)
        self.assertEqual((d["target"], d["engine"]), ("cloud_fallback", "codex"))
        health = vm.host_health(min_free_mb=10 ** 9)          # more RAM than any host has: never safe
        self.assertFalse(health["ramOk"])
        self.assertIn(health["diskLevel"], ("ok", "warn", "critical", "unknown"))
        self.assertIn("midnight Pacific", vm.refusal(d))


CONCURRENT_ERRORS = [
    "resource_exhausted: Antigravity Remote Agents reached its running-environment limit",
    "Antigravity Remote Agents reached its running-environment limit; stop an unused cloud environment and retry.",
    "Too many running environments: stop one and retry",
    "Concurrent remote sandbox limit reached (5 of 5)",
]


class Classification(unittest.TestCase):
    def test_each_kind_is_told_apart_from_the_others_and_from_token_quota(self):
        for text in VM_ERRORS:
            with self.subTest(text=text):
                self.assertEqual(vm.classify_vm_limit(text), "daily_compute")
        for text in CONCURRENT_ERRORS:
            with self.subTest(text=text):
                self.assertEqual(vm.classify_vm_limit(text), "concurrent_env")
                self.assertFalse(vm.is_vm_limit_error(text))
        for text in [*TOKEN_ERRORS[:5], ""]:
            with self.subTest(text=text):
                self.assertEqual(vm.classify_vm_limit(text), "")


class ConcurrentCap(unittest.TestCase):
    now = at("2026-12-29T22:00:00")          # 14:00 PST

    def setUp(self):
        self.file = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(dir=TMP))) / "agy-vm-usage.json"

    def test_a_cap_refusal_holds_for_the_cooldown_and_never_sets_the_daily_limit(self):
        vm.record_launch(self.now - 60, self.file)
        state = vm.record_error(CONCURRENT_ERRORS[0], self.now, self.file)
        self.assertIsNotNone(state)
        disk = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual((disk["limitHit"], disk["limitHitCount"], disk["concurrentHitCount"]), (False, None, 1))
        self.assertEqual(disk["concurrentHitAt"], "2026-12-29T22:00:00Z")
        self.assertEqual(disk["concurrentRetryEpoch"], int(self.now + vm.CONCURRENT_COOLDOWN_S))
        live = vm.load(self.now + 1, self.file)
        self.assertEqual((live["concurrentLimitHit"], live["limitKind"], live["concurrentRetryAt"]),
                         (True, "concurrent_env", "2026-12-29T22:10:00Z"))
        later = vm.load(self.now + vm.CONCURRENT_COOLDOWN_S, self.file)
        self.assertEqual((later["concurrentLimitHit"], later["limitKind"], later["limitHit"]), (False, "", False))
        self.assertEqual(vm.decide_overflow(later, now=self.now + vm.CONCURRENT_COOLDOWN_S)["target"], "cloud_agy")

    def test_the_cooldown_carries_over_midnight_but_the_day_count_starts_over(self):
        late = at("2026-12-30T07:55:00")       # 23:55 PST
        vm.record_concurrent_hit("running-environment limit", late, self.file)
        after = vm.load(late + 6 * 60, self.file)   # 00:01 PST, next Pacific day
        self.assertEqual((after["pacificDay"], after["concurrentLimitHit"], after["concurrentHitCount"]), ("2026-12-30", True, 0))
        self.assertEqual(after["concurrentHitAt"], "2026-12-30T07:55:00Z")

    def test_a_cap_overflows_or_waits_for_the_cooldown_never_until_midnight(self):
        vm.record_concurrent_hit("running-environment limit", self.now, self.file)
        state = vm.load(self.now + 1, self.file)
        t1 = self.now + 1
        local = vm.decide_overflow(state, host=SAFE, fallbacks=["claude"], now=t1)
        self.assertEqual((local["target"], local["limitKind"]), ("local_agy", "concurrent_env"))
        cloud = vm.decide_overflow(state, host={"ramOk": False, "diskOk": True}, fallbacks=["claude", "codex"], now=t1)
        self.assertEqual((cloud["target"], cloud["engine"]), ("cloud_fallback", "claude"))
        wait = vm.decide_overflow(state, host=None, fallbacks=[], now=t1)
        self.assertEqual((wait["target"], wait["resetAt"]), ("retry_after_cooldown", "2026-12-29T22:10:00Z"))
        self.assertIn("cleaned up", wait["reason"])
        self.assertEqual(vm.decide_overflow(state, policy="park", host=SAFE, now=t1)["target"], "retry_after_cooldown")
        text = vm.refusal(wait)
        self.assertIn("running-environment limit", text)
        self.assertIn("Clean up finished or cancelled", text)
        self.assertNotIn("midnight", text)

    def test_the_daily_limit_outranks_a_cap_cooldown(self):
        vm.record_concurrent_hit("running-environment limit", self.now, self.file)
        vm.record_limit_hit("daily cloud VM limit reached", self.now + 5, self.file)
        state = vm.load(self.now + 6, self.file)
        self.assertEqual((state["limitKind"], state["concurrentLimitHit"]), ("daily_compute", True))
        d = vm.decide_overflow(state, host=None, fallbacks=[], now=self.now + 6)
        self.assertEqual((d["target"], d["limitKind"], d["resetAt"]), ("park_until_reset", "daily_compute", "2026-12-30T08:00:00Z"))

    def test_view_surfaces_both_kinds(self):
        vm.record_concurrent_hit("running-environment limit", self.now, self.file)
        v = vm.view(self.now + 1, self.file, settings={"overflow_policy": "park"})
        self.assertEqual((v["concurrentLimitHit"], v["concurrentRetryAt"], v["concurrentHitCount"], v["limitHit"]),
                         (True, "2026-12-29T22:10:00Z", 1, False))
        self.assertEqual((v["overflowTarget"], v["limitKind"]), ("retry_after_cooldown", "concurrent_env"))


class RunnerHitsTheLimit(unittest.TestCase):
    def run_refusal(self, line: str, launches: int) -> tuple[pathlib.Path, list[dict]]:
        """A real runner subprocess whose agy prints `line` in its real terminal at startup."""
        if os.name == "nt":
            self.skipTest("POSIX PTY process test")
        folder = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory(dir=TMP)))
        usage = folder / "agy-vm-usage.json"
        for _ in range(launches):
            vm.record_launch(path=usage)
        script = folder / "fake_agy.py"
        script.write_text("import sys, time\n"
                          "sys.stdout.write('Starting remote agent...\\r\\n')\n"
                          f"sys.stdout.write({line + chr(13) + chr(10)!r})\n"
                          "sys.stdout.flush()\ntime.sleep(30)\n", encoding="utf-8")
        cfg = {"agy": make_python_cli(folder / "bin", script, name="agy"), "cwd": str(folder), "session": "", "model": "",
               "environment": "", "text": "hi", "effort": "", "read_only": True, "stop_file": str(folder / "stop"),
               "vm_usage_file": str(usage)}
        (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        started = time.monotonic()
        out = subprocess.run([sys.executable, "-I", str(HERE / "board" / "runners" / "antigravity_cloud_runner.py"),
                              str(folder / "run.json")], capture_output=True, text=True, encoding="utf-8", timeout=90)
        self.assertLess(time.monotonic() - started, 30, "the refusal ends the run at once, not after the startup timeout")
        self.assertEqual(out.returncode, 1, out.stderr)
        return usage, [json.loads(ln) for ln in out.stdout.splitlines() if ln.strip()]

    def test_a_real_terminal_refusal_is_recorded_with_its_launch_count(self):
        usage, events = self.run_refusal("Error: daily remote sandbox compute limit reached. Resets at midnight PT.", 2)
        flag = [e for e in events if e.get("type") == "board.agy-vm-limit"]
        self.assertEqual(len(flag), 1)
        self.assertEqual((flag[0]["kind"], flag[0]["launches"], flag[0]["limitHitCount"]), ("daily_compute", 2, 2))
        self.assertTrue(events[-1]["is_error"])
        self.assertIn("daily cloud VM limit hit after 2 launches", events[-1]["result"])
        state = vm.load(path=usage)
        self.assertEqual((state["limitHit"], state["limitHitCount"], state["launches"]), (True, 2, 2))
        self.assertIn("remote sandbox compute limit", state["lastError"])
        self.assertFalse(state["concurrentLimitHit"])

    def test_a_real_running_environment_refusal_holds_only_a_cooldown_not_the_day(self):
        before = time.time()
        usage, events = self.run_refusal(
            "resource_exhausted: Antigravity Remote Agents reached its running-environment limit", 1)
        flag = [e for e in events if e.get("type") == "board.agy-vm-limit"]
        self.assertEqual([e["kind"] for e in flag], ["concurrent_env"])
        self.assertIn("cleaned up", events[-1]["result"])
        state = vm.load(path=usage)
        self.assertEqual((state["limitHit"], state["limitHitCount"], state["concurrentLimitHit"], state["limitKind"]),
                         (False, None, True, "concurrent_env"))
        retry = dt.datetime.fromisoformat(state["concurrentRetryAt"].replace("Z", "+00:00")).timestamp()
        self.assertLessEqual(retry - before, vm.CONCURRENT_COOLDOWN_S + 30)
        self.assertIn("running-environment limit", state["lastConcurrentError"])

    def test_the_engine_refuses_a_new_vm_past_the_limit_and_names_the_target(self):
        from board.engines import antigravity_cloud
        vm.record_launch()
        vm.record_limit_hit("daily cloud VM limit reached")
        self.addCleanup(vm.usage_file().unlink)
        orig = antigravity_cloud.missing
        antigravity_cloud.missing = lambda: ""
        self.addCleanup(setattr, antigravity_cloud, "missing", orig)

        class Ctx:
            tid, run_id, text = "t1", "r1", "hello"

            def __init__(self):
                self.thread = {"id": "t1", "cwd": str(TMP)}
        with self.assertRaisesRegex(RuntimeError, r"Antigravity cloud VM daily limit: the daily cloud VM limit was hit"):
            antigravity_cloud.plan_run(Ctx())        # type: ignore[arg-type]


VM_RUNNER_ERRORS = [
    # what antigravity_cloud_runner reports at the end of a run on each VM limit: the CLI's line plus its own note
    "the run ended with an error: Antigravity cloud VM daily limit: RESOURCE_EXHAUSTED: You have used your daily cloud VM "
    "allowance. (daily cloud VM limit hit after 3 launches on Pacific day 2026-12-29; no new Antigravity cloud VM launches "
    "until 2026-12-30T08:00:00Z)",
    "the run ended with an error: Antigravity cloud running-environment limit: resource_exhausted: Antigravity Remote "
    "Agents reached its running-environment limit (running-environment cap: finished or cancelled Antigravity environments "
    "count until they are cleaned up; new cloud launches wait until 2026-12-29T22:10:00Z or overflow)",
]


class VmLimitLeavesTheAccountIn(unittest.TestCase):
    """26-30 Dec on Main: a cloud VM daily-limit ending carried RESOURCE_EXHAUSTED, was read as the antigravity
    account's usage limit and marked the whole account out, so local Antigravity runs were blocked too while
    gemini-weekly still had 64% left. A VM limit belongs to the cloud VM lane (agyCloudVm) only."""

    def setUp(self):
        from board import continuity, store
        self.continuity, self.store = continuity, store
        settings = config.SETTINGS_FILE
        settings.write_text(json.dumps({"continuity": {"enabled": True, "order": {"work": ["antigravity", "claude"]}}}),
                            encoding="utf-8")
        self.addCleanup(settings.unlink)
        with store.lock:
            saved = {k: store.state.get(k) for k in ("threads", "messages", "accounts", "quota")}
            store.state["threads"], store.state["messages"], store.state["accounts"] = {}, [], {}
        self.addCleanup(lambda: store.state.update(saved))

    def test_recognition_gives_a_thread_scoped_signal_never_an_account_limit(self):
        from board.engines import limits
        for text in VM_RUNNER_ERRORS + VM_ERRORS + CONCURRENT_ERRORS:
            for engine in ("antigravity", "cloud:antigravity", "antigravity-cloud"):
                with self.subTest(text=text, engine=engine):
                    sig = self.continuity.classify(engine, text)
                    self.assertEqual((sig.get("scope"), sig.get("kind")), (self.continuity.THREAD_SCOPE, "capacity"))
                    self.assertIn(sig["vmLimit"], ("daily_compute", "concurrent_env"))
        daily = limits.vm_signal("antigravity", VM_RUNNER_ERRORS[0], now=at("2026-12-29T22:00:00"))
        self.assertEqual(daily["until"], "2026-12-30T08:00:00Z")
        cap = limits.vm_signal("antigravity", VM_RUNNER_ERRORS[1], now=at("2026-12-29T22:00:00"))
        self.assertEqual(cap["until"], "2026-12-29T22:10:00Z")
        # the account's own token notices still are the account's
        for text in ("Individual quota reached. Please upgrade your subscription", "You have exhausted your quota",
                     "RESOURCE_EXHAUSTED: quota exceeded for quota metric generate_content"):
            with self.subTest(text=text):
                sig = self.continuity.classify("antigravity", text)
                self.assertIn(sig.get("kind"), ("limit", "quota"))
                self.assertNotIn("scope", sig)
        self.assertEqual(self.continuity.classify("claude", VM_RUNNER_ERRORS[1]), {})   # another account's text

    def failover(self, text: str) -> dict:
        tid = "T9"
        msg = {"id": "m9", "thread": tid, "state": "failed", "text": "do the work", "from": "user", "at": self.store.now()}
        thread = {"id": tid, "title": "cloud work", "engine": "antigravity", "run": "idle", "status": "working",
                  "cwd": str(TMP), "cloud": True, "cloudProvider": "antigravity", "kind": "work"}
        with self.store.lock:
            self.store.state["threads"][tid] = thread
            self.store.state["messages"].append(msg)
            sig = self.continuity.classify("cloud:antigravity", text)
            self.continuity.failover(tid, thread, msg, sig, available_cloud={"claude", "codex"})
        return sig

    def test_a_vm_limit_ending_never_marks_the_antigravity_account_out(self):
        from board import quota
        for text in VM_RUNNER_ERRORS:
            with self.subTest(text=text[:60]):
                sig = self.failover(text)
                self.assertEqual(sig["scope"], self.continuity.THREAD_SCOPE)
                with self.store.lock:
                    self.assertFalse(self.continuity.is_out("antigravity"))
                    self.assertNotIn("antigravity", self.store.state.get("accounts") or {})
                accounts = quota.view()["accounts"]
                self.assertNotEqual((accounts.get("antigravity") or {}).get("level"), "out")
        # with the account in and the host safe, the VM lane's overflow is local Antigravity
        d = vm.decide_overflow({"launches": 3, "limitHit": True}, host=SAFE, fallbacks=["claude"])
        self.assertEqual((d["target"], d["engine"]), ("local_agy", "antigravity"))

    def policy(self, name: str) -> None:
        config.SETTINGS_FILE.write_text(json.dumps({
            "continuity": {"enabled": True, "order": {"work": ["antigravity", "claude"]}},
            "agy_cloud_vm": {"overflow_policy": name}}), encoding="utf-8")

    def moved(self, text: str) -> dict:
        self.failover(text)
        with self.store.lock:
            t = self.store.state["threads"]["T9"]
            return {"engine": t["engine"], "provider": t.get("cloudProvider"), "failovers": list(t.get("failovers") or [])}

    def test_policy_park_keeps_the_thread_on_antigravity_for_both_vm_limits_with_failover_on(self):
        self.policy("park")
        for label, text in (("daily_compute", VM_RUNNER_ERRORS[0]), ("concurrent_env", VM_RUNNER_ERRORS[1])):
            with self.subTest(limit=label):
                self.assertEqual(self.continuity.classify("cloud:antigravity", text)["vmLimit"], label)
                after = self.moved(text)
                self.assertEqual((after["engine"], after["provider"], after["failovers"]), ("antigravity", "antigravity", []))
                with self.store.lock:
                    self.assertFalse(self.continuity.is_out("antigravity"))     # the token quota account stays unpoisoned

    def test_other_policies_still_fail_over_a_vm_limit(self):
        for name in ("auto", "local_agy", "cloud_fallback"):
            self.policy(name)
            for label, text in (("daily_compute", VM_RUNNER_ERRORS[0]), ("concurrent_env", VM_RUNNER_ERRORS[1])):
                with self.subTest(policy=name, limit=label):
                    with self.store.lock:
                        self.store.state["threads"].clear()
                        self.store.state["messages"].clear()
                    self.assertNotEqual(self.moved(text)["engine"], "antigravity")

    def test_a_real_account_notice_still_marks_it_out(self):
        self.failover("Individual quota reached. Please upgrade your subscription")
        with self.store.lock:
            self.assertTrue(self.continuity.is_out("antigravity"))


    # A VM limit is held to its own reset or cooldown, never retried every two minutes, and the pre-flight refusal
    # routes by the operator's policy with its whole text.

    def seed(self, tid: str = "T9") -> tuple[dict, dict]:
        msg = {"id": "m9", "thread": tid, "state": "running", "text": "do the work", "from": "user", "at": self.store.now()}
        thread = {"id": tid, "title": "cloud work", "engine": "antigravity", "run": "idle", "status": "working",
                  "cwd": str(TMP), "cloud": True, "cloudProvider": "antigravity", "kind": "work"}
        with self.store.lock:
            self.store.state["threads"][tid] = thread
            self.store.state["messages"].append(msg)
        return thread, msg

    def test_park_holds_to_the_exact_reset_or_cooldown_and_never_retries_in_two_minutes(self):
        from board import retries
        self.policy("park")
        for label, text in (("daily_compute", VM_RUNNER_ERRORS[0]), ("concurrent_env", VM_RUNNER_ERRORS[1])):
            with self.subTest(limit=label):
                thread, msg = self.seed()
                with self.store.lock:
                    sig = self.continuity.classify("cloud:antigravity", text)
                    self.assertEqual(sig["vmLimit"], label)
                    msg.update(state="failed", account="capacity")
                    self.assertFalse(self.continuity.failover("T9", thread, msg, sig, available_cloud={"claude"}))
                    self.continuity.vm_hold("T9", thread, msg, sig)
                    limit = dict(thread["limit"])
                    self.assertNotEqual(limit.get("rest"), "retry")
                    self.assertNotEqual(limit.get("what"), "retry")
                    self.assertEqual(retries.count(thread, "run"), 0)
                    self.assertFalse(self.continuity.is_out("antigravity"))
                    self.assertNotIn("antigravity", self.store.state.get("accounts") or {})
                from board.engines import limits as rec
                # daily: the next Pacific midnight; concurrent: the whole 10-minute cooldown, not the 2-minute retry
                self.assertGreater(rec.secs(limit["until"]) - time.time(), 300)
                self.assertLessEqual(abs(rec.secs(limit["until"]) - rec.secs(sig["until"])), 91)

    def refuse(self, policy: str, state: dict, fallbacks=("claude",)):
        from board.engines import limits as rec
        config.SETTINGS_FILE.write_text(json.dumps({
            "continuity": {"enabled": True, "order": {"work": ["antigravity", "claude"]}},
            "agy_cloud_vm": {"overflow_policy": policy, "fallbacks": list(fallbacks), "local_min_free_mb": 1}}), encoding="utf-8")
        path = TMP / "refuse-usage.json"
        path.write_text(json.dumps(state), encoding="utf-8")
        d = vm.decide(path=path, accounts={}, settings=vm.operator_settings())
        long_text = vm.refusal({**d, "reason": d["reason"] + " " + "x" * 400})
        self.assertGreater(len(long_text), 300)
        thread, msg = self.seed()
        err = vm.AgyVmLimitError({**d, "reason": d["reason"] + " " + "x" * 400})
        with self.store.lock:
            moved = self.continuity.vm_refused("T9", thread, msg, err, available_cloud={"claude", "codex"})
        return d, err, thread, msg, moved, rec

    def test_preflight_refusal_under_cloud_fallback_moves_to_claude_without_marking_antigravity_out(self):
        d, _err, thread, _msg, moved, _ = self.refuse("cloud_fallback", {"launches": 3, "limitHit": True,
                                                                        "day": vm.pacific_day()})
        self.assertEqual(d["target"], "cloud_fallback")
        self.assertTrue(moved)
        self.assertEqual((thread["engine"], thread.get("cloudProvider")), ("claude", "claude"))
        self.assertEqual(thread["movedFrom"]["why"], "daily cloud VM limit")
        with self.store.lock:
            self.assertFalse(self.continuity.is_out("antigravity"))

    def test_preflight_refusal_under_park_holds_to_the_reset_with_the_whole_text(self):
        d, err, thread, msg, moved, rec = self.refuse("park", {"launches": 3, "limitHit": True, "day": vm.pacific_day()})
        self.assertEqual(d["target"], "park_until_reset")
        self.assertFalse(moved)
        self.assertEqual(thread["engine"], "antigravity")
        self.assertEqual(msg["answer"], err.message)
        self.assertGreater(len(msg["answer"]), 300)
        self.assertTrue(msg["answer"].endswith(")."))                       # not cut mid-word
        self.assertLessEqual(abs(rec.secs(thread["limit"]["until"]) - d["resetEpoch"]), 91)

    def test_preflight_refusal_under_park_holds_a_concurrent_cap_to_its_retry_time(self):
        now = int(time.time())
        d, err, thread, msg, moved, rec = self.refuse("park", {"launches": 1, "day": vm.pacific_day(),
                                                              "concurrentRetryEpoch": now + 600})
        self.assertEqual((d["target"], d["limitKind"]), ("retry_after_cooldown", "concurrent_env"))
        self.assertFalse(moved)
        self.assertLessEqual(abs(rec.secs(thread["limit"]["until"]) - (now + 600)), 91)
        self.assertEqual(msg["answer"], err.message)

    def test_a_refused_start_is_held_by_the_run_start_not_retried_after_two_minutes(self):
        from board import runs
        config.SETTINGS_FILE.write_text(json.dumps({"continuity": {"enabled": True}, "agy_cloud_vm": {"overflow_policy": "park"}}),
                                        encoding="utf-8")
        thread, msg = self.seed()
        d = vm.decide_overflow({"launches": 3, "limitHit": True}, policy="park")
        runs.fail_start_vm_limit("T9", msg, vm.AgyVmLimitError(d))
        with self.store.lock:
            self.assertEqual(thread["limit"]["what"], "run")
            self.assertNotIn("rest", thread["limit"])
            self.assertEqual(msg["answer"], vm.refusal(d))
            self.assertEqual(thread["engine"], "antigravity")
            self.assertFalse(self.continuity.is_out("antigravity"))

    def test_a_daily_compute_failover_says_daily_and_the_running_environment_cap_keeps_its_words(self):
        for text, why in ((VM_RUNNER_ERRORS[0], "daily cloud VM limit"), (VM_RUNNER_ERRORS[1], "running-environment limit")):
            self.policy("auto")
            with self.subTest(why=why):
                with self.store.lock:
                    self.store.state["threads"].clear()
                    self.store.state["messages"].clear()
                self.failover(text)
                with self.store.lock:
                    self.assertEqual(self.store.state["threads"]["T9"]["movedFrom"]["why"], why)

    def test_plan_run_raises_the_structured_refusal(self):
        from board.engines import antigravity_cloud
        with self.assertRaises(vm.AgyVmLimitError) as ctx:
            raise vm.AgyVmLimitError(vm.decide_overflow({"launches": 2, "limitHit": True}, policy="park"))
        self.assertEqual(ctx.exception.decision["target"], "park_until_reset")
        self.assertTrue(hasattr(antigravity_cloud, "plan_run"))


class QuotaApi(unittest.TestCase):
    def test_live_quota_payload_carries_the_cloud_vm_state_apart_from_token_windows(self):
        from http.server import ThreadingHTTPServer

        from board import web
        settings = config.SETTINGS_FILE
        self.assertEqual(settings, TMP / "board-settings.json")
        settings.write_text(json.dumps({"agy_cloud_vm": {"overflow_policy": "park"}}), encoding="utf-8")
        self.addCleanup(settings.unlink)
        usage = vm.usage_file()
        usage.unlink(missing_ok=True)
        self.addCleanup(usage.unlink, missing_ok=True)
        vm.record_launch()
        vm.record_launch()
        vm.record_limit_hit("daily remote sandbox limit reached")
        vm.record_concurrent_hit("reached its running-environment limit")
        with ThreadingHTTPServer(("127.0.0.1", 0), web.H) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                port = server.server_address[1]
                c = HTTPConnection("127.0.0.1", port, timeout=20)
                c.request("GET", "/api/quota", headers={"Host": f"127.0.0.1:{config.PORT}", "Cookie": f"{web.COOKIE}={config.SESSION}"})
                r = c.getresponse()
                body = json.loads(r.read())
                c.close()
            finally:
                server.shutdown()
        self.assertEqual(r.status, 200, body)
        agy = body["agyCloudVm"]
        self.assertEqual(agy["pacificDay"], vm.pacific_day())
        self.assertEqual((agy["launches"], agy["limitHit"], agy["limitHitCount"]), (2, True, 2))
        self.assertEqual((agy["overflowTarget"], agy["policy"]), ("park_until_reset", "park"))
        self.assertEqual((agy["limitKind"], agy["concurrentLimitHit"], agy["concurrentHitCount"]), ("daily_compute", True, 1))
        self.assertTrue(agy["concurrentRetryAt"].endswith("Z"))
        self.assertEqual(agy["resetAt"], vm.reset_info()["resetAt"])
        self.assertIsInstance(agy["history"], list)
        self.assertIn("accounts", body)
        self.assertNotIn("agyCloudVm", body["accounts"])


if __name__ == "__main__":
    unittest.main()
