"""Host memory (board/hostmem.py) and the kernel-memory watch (board/memjobs.py): /proc/meminfo and the Windows memory
status read the same way whatever the host, a bad line costs only itself, the test worker count follows RAM on a 4 GB
VPS, a 16 GB VPS and a 64 GB desktop, the free-memory floor holds back further local runs, and the watch writes its
line to housekeeping.jsonl when PowerShell is missing or refuses.
Run:  python -I -m pytest tests/test_hostmem_and_memjobs.py
"""
import ctypes
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hostmem-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, hostmem, housekeeping, memjobs, runs

GB = 1024 ** 3
MB = 1024 ** 2


def meminfo(total_gb, avail_gb=None, free_gb=None, extra=""):
    lines = [f"MemTotal:       {int(total_gb * GB // 1024)} kB"]
    if free_gb is not None:
        lines.append(f"MemFree:        {int(free_gb * GB // 1024)} kB")
    if avail_gb is not None:
        lines.append(f"MemAvailable:   {int(avail_gb * GB // 1024)} kB")
    return "\n".join(lines) + "\n" + extra


class ParseMeminfo(unittest.TestCase):
    def test_total_and_available_in_bytes(self):
        self.assertEqual(hostmem.parse_meminfo(meminfo(16, 10, 1)), (16 * GB, 10 * GB))

    def test_without_memavailable_memfree_stands_in(self):
        self.assertEqual(hostmem.parse_meminfo(meminfo(4, free_gb=1)), (4 * GB, 1 * GB))

    def test_zero_available_is_a_reading_not_a_missing_one(self):
        self.assertEqual(hostmem.parse_meminfo(meminfo(4, avail_gb=0)), (4 * GB, 0))

    def test_no_total_or_no_free_figure_is_none(self):
        self.assertIsNone(hostmem.parse_meminfo(""))
        self.assertIsNone(hostmem.parse_meminfo("\n\n"))
        self.assertIsNone(hostmem.parse_meminfo("MemTotal: 0 kB\nMemAvailable: 0 kB\n"))
        self.assertIsNone(hostmem.parse_meminfo("MemTotal: 1024 kB\n"))
        self.assertIsNone(hostmem.parse_meminfo("MemAvailable: 1024 kB\n"))

    def test_a_malformed_line_costs_only_itself(self):
        junk = "Garbage: notanumber kB\nno colon here\nEmpty:\n:\n\n   \nHugePages_Total:       0\nBad: 12x kB\n"
        self.assertEqual(hostmem.parse_meminfo(junk + meminfo(8, 5)), (8 * GB, 5 * GB))
        self.assertEqual(hostmem.parse_meminfo(meminfo(8, 5) + junk), (8 * GB, 5 * GB))

    def test_windows_line_endings_and_missing_final_newline(self):
        text = meminfo(2, 1).replace("\n", "\r\n").rstrip()
        self.assertEqual(hostmem.parse_meminfo(text), (2 * GB, 1 * GB))

    def test_a_real_proc_meminfo_reads_on_linux(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux only")
        got = hostmem.memory()
        self.assertIsNotNone(got)
        total, free = got
        self.assertGreater(total, 0)
        self.assertGreaterEqual(free, 0)
        self.assertIsNotNone(hostmem.available_mb())


class WindowsStatus(unittest.TestCase):
    """GlobalMemoryStatusEx answered by a stand-in kernel32 that fills the struct the code passes."""

    def setUp(self):
        self.saved = getattr(ctypes, "windll", None)
        self.addCleanup(self.restore)

    def restore(self):
        if self.saved is None:
            if hasattr(ctypes, "windll"):
                del ctypes.windll
        else:
            ctypes.windll = self.saved

    def install(self, total, avail, ok=1):
        class K32:
            def GlobalMemoryStatusEx(self, ref):
                st = ref._obj
                assert st.dwLength == ctypes.sizeof(st)
                st.ullTotalPhys, st.ullAvailPhys = total, avail
                return ok
        ctypes.windll = type("W", (), {"kernel32": K32()})()

    def test_total_and_available_physical_memory(self):
        self.install(64 * GB, 40 * GB)
        self.assertEqual(hostmem._windows(), (64 * GB, 40 * GB))

    def test_a_refusing_call_is_none(self):
        self.install(64 * GB, 40 * GB, ok=0)
        self.assertIsNone(hostmem._windows())

    def test_no_windll_is_none(self):
        if hasattr(ctypes, "windll"):
            del ctypes.windll
        self.assertIsNone(hostmem._windows())

    def test_an_oserror_from_the_call_is_none(self):
        class K32:
            def GlobalMemoryStatusEx(self, ref):
                raise OSError("denied")
        ctypes.windll = type("W", (), {"kernel32": K32()})()
        self.assertIsNone(hostmem._windows())

    def test_memory_picks_the_reader_for_the_platform(self):
        self.install(32 * GB, 8 * GB)
        saved = sys.platform
        self.addCleanup(setattr, sys, "platform", saved)
        sys.platform = "win32"
        self.assertEqual(hostmem.memory(), (32 * GB, 8 * GB))
        self.assertEqual(hostmem.available_mb(), 8 * 1024)
        sys.platform = "darwin"
        self.assertIsNone(hostmem.memory())
        self.assertIsNone(hostmem.available_mb())


class WorkerScaling(unittest.TestCase):
    def test_profiles(self):
        self.assertEqual(hostmem.default_workers(4 * GB), 1)       # 4 GB VPS
        self.assertEqual(hostmem.default_workers(16 * GB), 4)      # 16 GB VPS
        self.assertEqual(hostmem.default_workers(64 * GB), 6)      # 64 GB desktop: capped, not 16

    def test_at_least_one_never_more_than_the_maximum(self):
        for total in (1, 512 * MB, 1 * GB, 3 * GB, 4 * GB - 1):
            self.assertEqual(hostmem.default_workers(total), 1, total)
        for gb in range(1, 600):
            n = hostmem.default_workers(gb * GB)
            self.assertTrue(1 <= n <= hostmem.MAX_DEFAULT_WORKERS, (gb, n))
        self.assertEqual(hostmem.default_workers(10 ** 15), hostmem.MAX_DEFAULT_WORKERS)

    def test_grows_one_worker_per_four_gb_until_the_maximum(self):
        self.assertEqual([hostmem.default_workers(g * GB) for g in (4, 8, 12, 16, 20, 24, 28)], [1, 2, 3, 4, 5, 6, 6])
        self.assertEqual(hostmem.default_workers(8 * GB - 1), 1)

    def test_unreadable_memory_keeps_the_old_default(self):
        self.assertEqual(hostmem.default_workers(0), hostmem.MAX_DEFAULT_WORKERS)
        self.assertEqual(config.TEST_WORKERS, hostmem.MAX_DEFAULT_WORKERS)


class ConfiguredWorkers(unittest.TestCase):
    """config.test_workers on each host profile; the host's memory is the one thing set."""

    def setUp(self):
        self.saved_memory = hostmem.memory
        self.saved_settings = config.SETTINGS_FILE
        self.saved_env = os.environ.pop("BOARD_TEST_WORKERS", None)
        config.SETTINGS_FILE = TMP / "no-such-settings.json"
        self.addCleanup(self.restore)

    def restore(self):
        hostmem.memory = self.saved_memory
        config.SETTINGS_FILE = self.saved_settings
        os.environ.pop("BOARD_TEST_WORKERS", None)
        if self.saved_env is not None:
            os.environ["BOARD_TEST_WORKERS"] = self.saved_env

    def host(self, gb):
        hostmem.memory = lambda: (int(gb * GB), int(gb * GB) // 2) if gb else None

    def test_follows_the_host_when_nothing_is_set(self):
        for gb, want in ((4, 1), (16, 4), (64, 6), (1, 1), (0, 6)):
            self.host(gb)
            self.assertEqual(config.test_workers(), want, gb)

    def test_the_setting_and_env_win_and_stay_between_1_and_64(self):
        self.host(4)
        for raw, want in (("3", 3), ("500", 64), ("-5", 1), ("1", 1)):
            os.environ["BOARD_TEST_WORKERS"] = raw
            self.assertEqual(config.test_workers(), want, raw)
        for raw in ("many", "2.5"):
            os.environ["BOARD_TEST_WORKERS"] = raw
            self.assertEqual(config.test_workers(), 1, raw)       # not a number: what the host fits (4 GB: 1)
        self.host(16)
        os.environ["BOARD_TEST_WORKERS"] = "many"
        self.assertEqual(config.test_workers(), 4)
        os.environ["BOARD_TEST_WORKERS"] = "0"
        self.assertEqual(config.test_workers(), 4)                 # 0: not set


class FreeMemoryFloor(unittest.TestCase):
    def setUp(self):
        self.saved_memory = hostmem.memory
        self.saved_settings = config.SETTINGS_FILE
        self.settings = TMP / "floor-settings.json"
        config.SETTINGS_FILE = self.settings
        self.addCleanup(self.restore)

    def restore(self):
        hostmem.memory = self.saved_memory
        config.SETTINGS_FILE = self.saved_settings

    def free(self, mb):
        hostmem.memory = lambda: (16 * GB, mb * MB) if mb is not None else None

    def floor(self, value):
        self.settings.write_text(json.dumps({"local_free_mb_min": value}), encoding="utf-8")

    def test_default_floor(self):
        self.settings.write_text("{}", encoding="utf-8")
        self.assertEqual(runs.memory_floor_mb(), config.LOCAL_FREE_MB_MIN)

    def test_short_only_below_the_floor(self):
        self.floor(2048)
        for free, short in ((2047, True), (2048, False), (100000, False), (0, True)):
            self.free(free)
            self.assertIs(runs.memory_short(), short, free)

    def test_zero_floor_is_off_and_does_not_even_read_memory(self):
        self.floor(0)
        hostmem.memory = lambda: self.fail("memory read with no floor")
        self.assertIs(runs.memory_short(), False)

    def test_unreadable_memory_is_never_short(self):
        self.floor(2048)
        self.free(None)
        self.assertIs(runs.memory_short(), False)

    def test_a_bad_floor_value_falls_back_and_a_negative_one_is_off(self):
        for bad in ("lots", None, [1]):
            self.floor(bad)
            self.assertEqual(runs.memory_floor_mb(), config.LOCAL_FREE_MB_MIN, bad)
        self.floor(-5)
        self.assertEqual(runs.memory_floor_mb(), 0)

    def test_the_same_floor_holds_a_small_host_back_sooner(self):
        self.floor(2048)
        hostmem.memory = lambda: (4 * GB, 1500 * MB)
        self.assertTrue(runs.memory_short())
        hostmem.memory = lambda: (64 * GB, 50 * GB)
        self.assertFalse(runs.memory_short())


# ---- the kernel-memory watch ----------------------------------------------------------------------------------------

class WatchHost(memjobs.Host):
    """A Windows PC whose PowerShell answers what a test says (code, output)."""

    def __init__(self, answer=(0, ""), windows=True):
        self.windows = windows
        self.answer = answer
        self.calls = 0

    def now(self):
        return 2_000_000_000.0

    def powershell(self, script, timeout=120):
        self.calls += 1
        return self.answer


class MissingShell(WatchHost):
    """The real Host.run on a tool that isn't there, or isn't allowed to run."""

    def __init__(self, tool):
        super().__init__()
        self.tool = tool

    def powershell(self, script, timeout=120):
        self.calls += 1
        self.windows = False                      # (creationflags exist only on Windows; the tool call is real)
        try:
            return self.run([self.tool, "-NoProfile", "-Command", script], 10)
        finally:
            self.windows = True


def pool_answer(gb, drivers=()):
    return 0, json.dumps({"pool": int(gb * GB), "boot": 2_000_000_000 - 7200, "drivers": list(drivers)})


class KernelMemoryLog(unittest.TestCase):
    def setUp(self):
        self.data = pathlib.Path(tempfile.mkdtemp(dir=TMP))

    def run_job(self, host, dry=False):
        ctx = housekeeping.context(host=host, threads={}, data=self.data)
        return housekeeping.run("kernel-memory", dry=dry, ctx=ctx)

    def lines(self):
        f = self.data / housekeeping.LOG_NAME
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []

    def test_a_missing_powershell_is_an_error_line_not_an_exception(self):
        host = MissingShell("board-test-no-such-shell")
        res = self.run_job(host)
        self.assertEqual(res["error"], "couldn't read the non-paged pool")
        self.assertEqual((res["actions"], res["notes"]), ([], []))
        (line,) = self.lines()
        self.assertEqual((line["job"], line["run"]), ("kernel-memory", True))
        self.assertIn("couldn't read", line["error"])

    def test_a_shell_that_may_not_run_is_the_same(self):
        if os.name == "nt":
            self.skipTest("POSIX permission bits")
        fake = self.data / "powershell"
        fake.write_text("#!/bin/sh\necho {}\n", encoding="utf-8")
        fake.chmod(stat.S_IRUSR | stat.S_IWUSR)
        host = MissingShell(str(fake))
        code, out = host.powershell("x")
        self.assertEqual(code, 127)
        self.assertIn("PermissionError", out)
        self.assertEqual(self.run_job(host)["error"], "couldn't read the non-paged pool")
        self.assertEqual(len(self.lines()), 1)

    def test_refused_by_windows_a_non_zero_exit_or_empty_answer(self):
        for answer in ((1, "Access is denied"), (0, ""), (0, "[]"), (0, "not json"), (5, json.dumps({"pool": 9 * GB}))):
            self.data = pathlib.Path(tempfile.mkdtemp(dir=TMP))
            res = self.run_job(WatchHost(answer))
            self.assertEqual(res["error"], "couldn't read the non-paged pool", answer)
            self.assertEqual(res["actions"], [], answer)
            (line,) = self.lines()
            self.assertTrue(line["error"], answer)

    def test_not_windows_reads_nothing_and_logs_a_quiet_line(self):
        host = WatchHost(windows=False)
        res = self.run_job(host)
        self.assertEqual(host.calls, 0)
        self.assertEqual((res["error"], res["actions"]), ("", []))
        self.assertEqual(len(res["notes"]), 1)
        (line,) = self.lines()
        self.assertEqual(line["error"], "")

    def test_a_pool_over_the_limit_logs_the_action_and_the_note_and_only_once_a_day(self):
        drivers = ["wintun|WireGuard Tunnel", "vmswitch|Hyper-V Virtual Switch", "ndis|NDIS"]
        host = WatchHost(pool_answer(6, drivers))
        first = self.run_job(host)
        self.assertEqual(first["measured"]["nonPagedPoolBytes"], 6 * GB)
        self.assertEqual(first["measured"]["uptimeS"], 7200)
        self.assertEqual(len(first["actions"]), 1)
        self.assertTrue(first["actions"][0]["ok"])
        self.assertIn("wintun", first["notes"][0])
        self.assertIn("Hyper-V virtual switch", first["notes"][0])
        lines = self.lines()
        self.assertEqual(sum("action" in x for x in lines), 1)
        self.assertEqual(sum("note" in x for x in lines), 1)
        self.assertEqual(sum(x.get("run") is True for x in lines), 1)
        second = self.run_job(host)
        self.assertEqual(second["actions"], [])
        self.assertEqual(second["left"][0]["why"], "noted already today")

    def test_a_pool_at_the_limit_is_only_the_run_line(self):
        res = self.run_job(WatchHost(pool_answer(4)))
        self.assertEqual((res["actions"], res["notes"], res["error"]), ([], [], ""))
        (line,) = self.lines()
        self.assertEqual(line["run"], True)

    def test_a_dry_run_logs_nothing(self):
        res = self.run_job(WatchHost(pool_answer(9)), dry=True)
        self.assertTrue(res["actions"][0]["would"])
        self.assertEqual(self.lines(), [])

    def test_a_log_that_cannot_be_written_never_breaks_the_watch(self):
        self.data = self.data / "is-a-file"
        self.data.write_text("x", encoding="utf-8")
        res = self.run_job(WatchHost(pool_answer(9)))
        self.assertEqual(len(res["actions"]), 1)
        res = self.run_job(WatchHost((1, "denied")))
        self.assertEqual(res["error"], "couldn't read the non-paged pool")
        res = self.run_job(WatchHost(windows=False))
        self.assertEqual(len(res["notes"]), 1)

    def test_a_missing_log_counts_as_nothing_noted(self):
        self.assertFalse(housekeeping._noted_today(self.data / "not-yet"))

    def test_odd_answers_are_survived_through_housekeeping_run(self):
        for answer in ((0, json.dumps({"pool": None, "boot": None, "drivers": None})),
                       (0, json.dumps({"pool": "lots", "boot": "x", "drivers": "wintun"})),
                       (0, json.dumps({"pool": 9 * GB, "boot": None, "drivers": [None, 3, ""]}))):
            self.data = pathlib.Path(tempfile.mkdtemp(dir=TMP))
            res = self.run_job(WatchHost(answer))
            self.assertIsInstance(res["summary"], str, answer)
            self.assertTrue(self.lines(), answer)


class WslMeminfo(unittest.TestCase):
    def test_reads_kb_lines_and_skips_the_rest(self):
        class H(memjobs.Host):
            windows = True

            def run(self, argv, timeout=120):
                return 0, "MemTotal: 2048 kB\nBad: x kB\nHugePages_Total: 0\nCached: 1024 kB\n\nnonsense\n"
        self.assertEqual(memjobs.meminfo(H()), {"MemTotal": 2048 * 1024, "Cached": 1024 * 1024})

    def test_a_failed_command_is_empty(self):
        class H(memjobs.Host):
            def run(self, argv, timeout=120):
                return 1, "wsl: not found"
        self.assertEqual(memjobs.meminfo(H()), {})


if __name__ == "__main__":
    unittest.main()
