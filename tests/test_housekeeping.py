"""The board's housekeeping (board/housekeeping.py, board/memjobs.py): one registry of jobs with what each may touch,
its schedule, last run and a log line per action; memory jobs that free what finished owners left (Docker's VM page
cache, exited containers and their leftovers, orphan agent processes, finished tests) and a kernel-memory watch that
only reports. This PC is a fake here: Docker, WSL, PowerShell and the process table answer from fixtures, and
nothing is ever stopped or removed for real.
Run:  python -I -m pytest tests/test_housekeeping.py
"""
import datetime
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-housekeeping-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, housekeeping, memjobs, policy, web
assert config.DATA == TMP, "tests must never touch the real data folder"

NOW = datetime.datetime(2026, 12, 22, 20, 0, tzinfo=datetime.UTC).timestamp()
GB = memjobs.GB
HOUR = 3600


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


class FakeHost(memjobs.Host):
    """This PC as a fixture: commands answer from what a test set, processes from a list; stops only take a process
    off that list."""

    def __init__(self, windows=True):
        self.windows = windows
        self.calls, self.answers, self.ps, self.stopped = [], [], [], []
        self.procs = []
        self.table_readable = True

    def now(self):
        return NOW

    def on(self, *prefix, out="", code=0):
        self.answers.append((list(prefix), (code, out)))

    def on_ps(self, part, out="", code=0):
        self.ps.append((part, (code, out)))

    def run(self, argv, timeout=120):
        self.calls.append(list(argv))
        best = None
        for prefix, ans in self.answers:
            if argv[:len(prefix)] == prefix and (best is None or len(prefix) > len(best[0])):
                best = (prefix, ans)
        return best[1] if best else (1, "no such fixture")

    def powershell(self, script, timeout=120):
        self.calls.append(["powershell", script])
        return next((ans for part, ans in self.ps if part in script), (1, ""))

    def processes(self):
        return list(self.procs) if self.table_readable else None

    def stop(self, pid):
        self.stopped.append(pid)
        self.procs = [p for p in self.procs if p.pid != pid]
        return True

    def commands(self, *head):
        return [c for c in self.calls if c[:len(head)] == list(head)]


def ctx_for(host, threads, **kw):
    return memjobs.Ctx(host=host, threads=threads, data=TMP, here=HERE, **kw)


def threads_fixture():
    wt = TMP / "worktrees"
    return {
        "T1": {"status": "done", "run": "idle", "cwd": str(TMP / "project")},
        "T2": {"status": "working", "run": "running", "cwd": str(TMP / "project")},
        "T3": {"status": "done", "run": "idle", "cwd": str(TMP / "project"),
               "localWorktree": {"path": str(wt / "T3"), "branch": "board/T3"}},
        "T4": {"status": "need", "run": "idle", "cwd": str(TMP / "project"),
               "localWorktree": {"path": str(wt / "T4"), "branch": "board/T4"}},
        "T6": {"status": "done", "run": "idle", "cwd": str(TMP / "project")},
    }


# ---- Docker's VM page cache -------------------------------------------------------------------------------------------

def vm_fixture(host, private_gb, containers_mb, cached_gb):
    host.on_ps("vmmemWSL", json.dumps({"Name": "vmmemWSL", "PrivateMemorySize64": int(private_gb * GB)}))
    host.on("docker", "version", out="29.8.0\n")
    host.on("docker", "stats", out="\n".join(json.dumps({"Name": f"c{i}", "MemUsage": f"{containers_mb / 2}MiB / 39.17GiB"})
                                              for i in range(2)))
    host.on("wsl", "-d", "docker-desktop", "cat", out=f"MemTotal: 41072808 kB\nMemFree: 2000000 kB\n"
                                                      f"Buffers: 100000 kB\nCached: {int(cached_gb * 1024 * 1024)} kB\n")
    host.on("wsl", "-d", "docker-desktop", "-u", "root", out="")


class DockerVmCache(unittest.TestCase):
    def test_the_page_cache_is_dropped_when_the_vm_holds_far_more_than_its_containers_use(self):
        host = FakeHost()
        vm_fixture(host, private_gb=26, containers_mb=4500, cached_gb=18)
        logged = []
        res = memjobs.docker_vm_cache(ctx_for(host, {}, log=logged.append), dry=False)
        drops = host.commands("wsl", "-d", "docker-desktop", "-u", "root")
        self.assertEqual(drops, [["wsl", "-d", "docker-desktop", "-u", "root", "sh", "-c",
                                  "sync; echo 1 > /proc/sys/vm/drop_caches"]])
        self.assertTrue(res["actions"][0]["ok"])
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0]["action"]["do"], "drop the page cache in the Docker VM")
        self.assertFalse([c for c in host.calls if c[:2] == ["docker", "stop"] or c[:2] == ["docker", "kill"]])

    def test_a_dry_run_lists_the_drop_and_runs_nothing_that_changes(self):
        host = FakeHost()
        vm_fixture(host, private_gb=26, containers_mb=4500, cached_gb=18)
        res = memjobs.docker_vm_cache(ctx_for(host, {}), dry=True)
        self.assertEqual([a["would"] for a in res["actions"]], [True])
        self.assertEqual(host.commands("wsl", "-d", "docker-desktop", "-u", "root"), [])

    def test_a_vm_close_to_what_its_containers_use_is_left(self):
        host = FakeHost()
        vm_fixture(host, private_gb=8, containers_mb=4500, cached_gb=2.5)
        res = memjobs.docker_vm_cache(ctx_for(host, {}), dry=False)
        self.assertEqual(res["actions"], [])
        self.assertIn("not far enough", res["left"][0]["why"])
        self.assertEqual(host.commands("wsl", "-d", "docker-desktop", "-u", "root"), [])

    def test_memory_linux_counts_free_gets_a_recommendation_and_no_settings_change(self):
        host = FakeHost()
        host.on_ps("vmmemWSL", json.dumps({"Name": "vmmemWSL", "PrivateMemorySize64": 20 * GB}))
        host.on("docker", "version", out="29\n")
        host.on("docker", "stats", out=json.dumps({"MemUsage": "2GiB / 39GiB"}))
        host.on("wsl", "-d", "docker-desktop", "cat", out="MemTotal: 41000000 kB\nMemFree: 30000000 kB\nCached: 1000000 kB\n")
        res = memjobs.docker_vm_cache(ctx_for(host, {}), dry=True)
        self.assertTrue(any("autoMemoryReclaim" in n and "not changed" in n for n in res["notes"]), res["notes"])
        self.assertFalse([c for c in host.calls if any(".wslconfig" in str(x) for x in c)])


# ---- Docker leftovers --------------------------------------------------------------------------------------------------

def container(cid, name, labels, ended_ago, status="exited"):
    return {"Id": cid * 64, "Name": "/" + name, "Config": {"Labels": labels, "Image": "img"}, "Created": iso(NOW - 10 * HOUR),
            "State": {"Status": status, "Running": status == "running", "FinishedAt": iso(NOW - ended_ago)}}


def docker_fixture(host, containers, volumes=(), images=(), cache="0B"):
    host.on("docker", "version", out="29\n")
    host.on("docker", "ps", "-a", out="\n".join(json.dumps({"ID": c["Id"][:12]}) for c in containers))
    host.on("docker", "container", "inspect", out=json.dumps(list(containers)))
    host.on("docker", "images", out="\n".join(json.dumps({"ID": i["Id"][:12]}) for i in images))
    host.on("docker", "image", "inspect", out=json.dumps(list(images)))
    host.on("docker", "volume", "ls", out="\n".join(json.dumps({"Name": v["Name"]}) for v in volumes))
    host.on("docker", "volume", "inspect", out=json.dumps(list(volumes)))
    host.on("docker", "system", "df", out=json.dumps({"Type": "Build Cache", "Reclaimable": cache}))
    for head in (("docker", "rm"), ("docker", "image", "rm"), ("docker", "volume", "rm")):
        host.on(*head, out="ok")
    host.on("docker", "builder", "prune", out="Total:\t4.04GB\n")


class DockerLeftovers(unittest.TestCase):
    def run_job(self, containers=(), volumes=(), images=(), cache="0B", threads=None, dry=False):
        host = FakeHost()
        docker_fixture(host, containers, volumes, images, cache)
        logged = []
        res = memjobs.docker_leftovers(ctx_for(host, threads_fixture() if threads is None else threads,
                                               log=logged.append), dry=dry)
        return host, res, logged

    def removed(self, host):
        return [c[-1] for c in host.commands("docker", "rm")]

    def test_only_exited_containers_of_finished_owners_go_after_ten_minutes(self):
        wt = str(TMP / "worktrees" / "T3" / "infra")
        cs = [
            container("a", "done-thread-db", {"board.thread": "T1"}, ended_ago=HOUR),
            container("b", "working-thread-db", {"board.thread": "T2"}, ended_ago=HOUR),
            container("c", "board-t3-api-1", {"com.docker.compose.project": "board-t3"}, ended_ago=2 * HOUR),
            container("d", "worktree-api-1", {"com.docker.compose.project.working_dir": wt}, ended_ago=HOUR),
            container("e", "just-ended", {"board.thread": "T1"}, ended_ago=120),
            container("f", "nobodys", {}, ended_ago=50 * HOUR),
            container("g", "shared-folder-db", {"com.docker.compose.project.working_dir": str(TMP / "project" / "infra")},
                      ended_ago=50 * HOUR),
            container("h", "other-board", {"board.thread": "T999"}, ended_ago=50 * HOUR),
            container("i", "needs-you-thread", {"com.docker.compose.project.working_dir": str(TMP / "worktrees" / "T4")},
                      ended_ago=50 * HOUR),
        ]
        host, res, logged = self.run_job(cs)
        self.assertEqual(sorted(self.removed(host)), ["aaaaaaaaaaaa", "cccccccccccc", "dddddddddddd"])
        self.assertTrue(all(c[:3] == ["docker", "rm", "-v"] for c in host.commands("docker", "rm")))
        left = {x["name"]: x["why"] for x in res["left"]}
        self.assertEqual(left["working-thread-db"], "its owner is not finished")
        self.assertEqual(left["needs-you-thread"], "its owner is not finished")
        self.assertIn("less than 10 minutes", left["just-ended"])
        self.assertIn("no owner", left["nobodys"])
        self.assertIn("who started it can't be told", left["shared-folder-db"])
        self.assertIn("no thread of this board", left["other-board"])
        self.assertEqual(len(logged), 3)                 # one decision-log line per action
        self.assertTrue(all(e["action"]["ok"] for e in logged))

    def test_running_containers_are_never_stopped_or_removed(self):
        cs = [container("r", "live-db", {"board.thread": "T1"}, ended_ago=HOUR, status="running")]
        host, _res, _ = self.run_job(cs)
        self.assertEqual(self.removed(host), [])
        self.assertFalse(host.commands("docker", "stop") or host.commands("docker", "kill"))
        ps = host.commands("docker", "ps")[0]
        self.assertIn("status=exited", ps)
        self.assertNotIn("status=running", ps)

    def test_a_protected_systems_containers_stay_whatever_their_owner(self):
        cs = [container("p", "invoice-managed-worker-1", {"board.thread": "T1",
                                                          "com.docker.compose.project.working_dir": "C:/work/cogit-invoice-processor"},
                        ended_ago=50 * HOUR),
              container("q", "lexware-sync", {"board.thread": "T1"}, ended_ago=50 * HOUR)]
        host, res, _ = self.run_job(cs)
        self.assertEqual(self.removed(host), [])
        self.assertEqual([x["why"].startswith("a protected system's") for x in res["left"]], [True, True])

    def test_unreadable_threads_prove_no_owner(self):
        cs = [container("a", "done-thread-db", {"board.thread": "T1"}, ended_ago=HOUR)]
        host = FakeHost()
        docker_fixture(host, cs)
        res = memjobs.docker_leftovers(ctx_for(host, None), dry=False)
        self.assertEqual(host.commands("docker", "rm"), [])
        self.assertTrue(res["left"])

    def test_anonymous_volumes_no_container_uses_go_named_ones_never(self):
        anon_old = {"Name": "a" * 64, "Labels": {"com.docker.volume.anonymous": ""}, "CreatedAt": iso(NOW - HOUR)}
        anon_new = {"Name": "b" * 64, "Labels": {"com.docker.volume.anonymous": ""}, "CreatedAt": iso(NOW - 60)}
        named = {"Name": "pgdata", "Labels": {}, "CreatedAt": iso(NOW - 900 * HOUR)}
        named_hex = {"Name": "c" * 64, "Labels": {}, "CreatedAt": iso(NOW - 900 * HOUR)}
        host, res, _ = self.run_job(volumes=[anon_old, anon_new, named, named_hex])
        self.assertEqual([c[-1] for c in host.commands("docker", "volume", "rm")], ["a" * 64])
        self.assertNotIn("--filter", host.commands("docker", "volume", "rm")[0])
        targets = [x["target"] for x in res["left"]]
        self.assertEqual(targets, ["b" * 12])          # the named ones are not even candidates
        self.assertIn("dangling=true", host.commands("docker", "volume", "ls")[0])

    def test_dangling_images_and_build_cache_of_finished_builds_go(self):
        old = {"Id": "sha256:" + "d" * 64, "Created": iso(NOW - 5 * HOUR), "Size": 2 * GB, "Config": {"Labels": {}}}
        fresh = {"Id": "sha256:" + "e" * 64, "Created": iso(NOW - 60), "Size": GB, "Config": {"Labels": {}}}
        live = {"Id": "sha256:" + "f" * 64, "Created": iso(NOW - 5 * HOUR), "Size": GB, "Config": {"Labels": {"board.thread": "T2"}}}
        host, res, _ = self.run_job(images=[old, fresh, live], cache="4.043GB")
        self.assertEqual(host.commands("docker", "image", "rm"), [["docker", "image", "rm", "d" * 12]])
        self.assertEqual(host.commands("docker", "builder", "prune"), [["docker", "builder", "prune", "-f", "--filter", "until=24h"]])
        self.assertEqual(res["freedBytes"], 2 * GB + memjobs.size_bytes("4.04GB"))

    def test_a_dry_run_lists_everything_and_changes_nothing(self):
        cs = [container("a", "done-thread-db", {"board.thread": "T1"}, ended_ago=HOUR)]
        anon = {"Name": "a" * 64, "Labels": {"com.docker.volume.anonymous": ""}, "CreatedAt": iso(NOW - HOUR)}
        host, res, logged = self.run_job(cs, volumes=[anon], cache="2GB", dry=True)
        self.assertEqual([a["do"] for a in res["actions"]],
                         ["remove exited container", "remove unused anonymous volume", "prune unused build cache"])
        changing = [c for c in host.calls if c[:2] == ["docker", "rm"] or c[1:3] in (["volume", "rm"], ["image", "rm"], ["builder", "prune"])]
        self.assertEqual(changing, [])
        self.assertEqual(logged, [])

    def test_docker_that_is_not_running_is_a_note_not_an_error(self):
        host = FakeHost()
        res = memjobs.docker_leftovers(ctx_for(host, threads_fixture()), dry=False)
        self.assertEqual(res["notes"], ["Docker is not running"])
        self.assertEqual(res["error"], "")


# ---- orphan processes ---------------------------------------------------------------------------------------------------

def claude_run(tid, data=TMP, interactive=False):
    settings = json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"args": ["policy_hook.py", "--board-data", str(data),
                                                                          "--board-thread", tid, "--board-run", "r1"]}]}]}})
    flag = "" if interactive else "-p "
    return f'"C:\\Users\\person\\.local\\bin\\claude.exe" {flag}--settings "{settings.replace(chr(34), chr(92) + chr(34))}"'


def runner(tid):
    return f"C:\\board\\.venv\\Scripts\\python.exe -I C:\\board\\steer_runner.py {TMP}\\runs\\{tid}-1a2b3c4d\\run.json"


def proc(pid, name, cmd, age_s, ppid=4242, exe="", mem=300 * 1024 * 1024):
    return memjobs.Proc(pid, ppid, name, cmd, NOW - age_s, exe or f"C:\\bin\\{name}", mem)


class OrphanProcesses(unittest.TestCase):
    def run_job(self, procs, threads=None, dry=False, **kw):
        host = FakeHost()
        host.procs = [proc(1, "System", "", 99 * HOUR, ppid=0), *procs]
        logged = []
        res = memjobs.orphan_processes(ctx_for(host, threads_fixture() if threads is None else threads,
                                               log=logged.append, **kw), dry=dry)
        return host, res, logged

    def test_an_orphan_this_board_started_for_a_done_or_removed_thread_is_stopped(self):
        ps = [proc(101, "claude.exe", claude_run("T1"), 2 * HOUR),                 # done thread, hook marks
              proc(102, "python.exe", runner("T77"), 2 * HOUR),                    # thread no longer on the board
              proc(103, "node.exe", f"node C:\\x\\cli.js {TMP / 'worktrees' / 'T3'}\\app", 2 * HOUR)]   # worktree of done T3
        host, res, logged = self.run_job(ps)
        self.assertEqual(sorted(host.stopped), [101, 102, 103])
        self.assertEqual(len(logged), 3)
        self.assertIn("no longer on the board", next(a["why"] for a in res["actions"] if a["target"] == 102))

    def test_live_threads_young_processes_and_unmarked_ones_are_left(self):
        ps = [proc(201, "claude.exe", claude_run("T2"), 2 * HOUR),                 # working thread
              proc(202, "python.exe", runner("T4"), 2 * HOUR),                     # waits on the user
              proc(203, "claude.exe", claude_run("T1"), 10 * 60),                  # done, but 10 minutes old
              proc(204, "python.exe", "python -m http.server 8000", 9 * HOUR),     # nothing says the board started it
              proc(205, "claude.exe", claude_run("T1", data=TMP / "other-board"), 9 * HOUR),   # another board's run
              proc(206, "python.exe", runner("T6"), 2 * HOUR)]                     # done, but its run is going again
        host, res, _ = self.run_job(ps, busy={"T6"})
        self.assertEqual(host.stopped, [])
        why = {x["target"]: x["why"] for x in res["left"]}
        self.assertEqual(why[201], "its thread is not done")
        self.assertEqual(why[202], "its thread is not done")
        self.assertEqual(why[203], "younger than 30 minutes")
        self.assertEqual(why[204], "nothing says this board started it")
        self.assertEqual(why[205], "nothing says this board started it")
        self.assertEqual(why[206], "its thread is not done")

    def test_a_process_whose_parent_lives_is_no_orphan(self):
        parent = proc(300, "python.exe", runner("T1"), 3 * HOUR)
        child = proc(301, "claude.exe", claude_run("T1"), 2 * HOUR, ppid=300)
        host, res, _ = self.run_job([parent, child])
        self.assertEqual(host.stopped, [300])            # the orphan runner; stopping it takes its tree along
        self.assertNotIn(301, [x["target"] for x in res["actions"] + res["left"]])

    def test_a_reused_parent_number_counts_as_gone(self):
        newer_parent = proc(400, "explorer.exe", "explorer", 60)
        child = proc(401, "claude.exe", claude_run("T1"), 2 * HOUR, ppid=400)
        host, _, _ = self.run_job([newer_parent, child])
        self.assertEqual(host.stopped, [401])

    def test_never_the_claude_app_an_interactive_session_this_board_or_a_live_run(self):
        me = os.getpid()
        ps = [proc(501, "claude.exe", "\"C:\\Users\\person\\AppData\\Local\\AnthropicClaude\\app-1.2\\claude.exe\" --type=renderer",
                   9 * HOUR, exe="C:\\Users\\person\\AppData\\Local\\AnthropicClaude\\app-1.2\\claude.exe"),
              proc(502, "claude.exe", claude_run("T1", interactive=True), 9 * HOUR),
              proc(me, "python.exe", runner("T1"), 9 * HOUR),
              proc(503, "python.exe", runner("T1"), 9 * HOUR)]
        host, res, _ = self.run_job(ps, live_runs={503: "T1"})
        self.assertEqual(host.stopped, [])
        why = {x["target"]: x["why"] for x in res["left"]}
        self.assertEqual(why[501], "the Claude app or an interactive Claude session")
        self.assertEqual(why[502], "the Claude app or an interactive Claude session")
        self.assertNotIn(me, why)
        self.assertNotIn(503, why)

    def test_a_protected_systems_process_is_never_stopped(self):
        ps = [proc(601, "python.exe", runner("T1") + " C:\\work\\cogit-invoice\\worker.py", 9 * HOUR),
              proc(602, "node.exe", claude_run("T1") + " --mcp lexware", 9 * HOUR)]
        host, res, _ = self.run_job(ps, settings={"protect": ["mcp lexware"]})
        self.assertEqual(host.stopped, [])
        self.assertEqual([x["why"].startswith("a protected system's") for x in res["left"]], [True, True])

    def test_a_number_that_went_to_another_process_before_the_stop_is_not_stopped(self):
        host = FakeHost()
        orphan = proc(701, "claude.exe", claude_run("T1"), 2 * HOUR)
        host.procs = [orphan]
        reads = iter([[orphan], [proc(701, "notepad.exe", "notepad", 5)]])
        host.processes = lambda: next(reads)
        res = memjobs.orphan_processes(ctx_for(host, threads_fixture()), dry=False)
        self.assertEqual(host.stopped, [])
        self.assertFalse(res["actions"][0]["ok"])
        self.assertIn("another process", res["actions"][0]["detail"])

    def test_unreadable_threads_or_process_table_stop_nothing(self):
        host = FakeHost()
        host.procs = [proc(801, "claude.exe", claude_run("T1"), 2 * HOUR)]
        res = memjobs.orphan_processes(ctx_for(host, None), dry=False)
        self.assertEqual(res["left"][0]["why"], "the threads can't be read")
        host2 = FakeHost()
        host2.table_readable = False
        res2 = memjobs.orphan_processes(ctx_for(host2, None), dry=False)
        self.assertEqual(host.stopped, [])
        self.assertTrue(res2["error"])

    def test_a_run_limited_to_one_owner_leaves_every_other_orphan(self):
        ps = [proc(111, "claude.exe", claude_run("T1"), 2 * HOUR), proc(112, "python.exe", runner("T77"), 2 * HOUR)]
        host, res, logged = self.run_job(ps, only_owner="T77")
        self.assertEqual(host.stopped, [112])
        self.assertEqual([x["why"] for x in res["left"]], ["not T77's (this run is limited to it)"])
        self.assertEqual(len(logged), 1)

    def test_a_dry_run_lists_the_orphan_and_stops_nothing(self):
        host, res, logged = self.run_job([proc(901, "claude.exe", claude_run("T1"), 2 * HOUR)], dry=True)
        self.assertEqual(host.stopped, [])
        self.assertEqual([(a["target"], a["would"]) for a in res["actions"]], [(901, True)])
        self.assertEqual(logged, [])


# ---- finished tests --------------------------------------------------------------------------------------------------

class FinishedTests(unittest.TestCase):
    def run_job(self, procs, dry=False):
        host = FakeHost()
        host.procs = list(procs)
        res = memjobs.finished_tests(ctx_for(host, threads_fixture()), dry=dry)
        return host, res

    def test_a_browser_whose_playwright_driver_is_gone_is_stopped_at_its_root(self):
        exe = "C:\\Users\\person\\AppData\\Local\\ms-playwright\\chromium-1200\\chrome-win\\chrome.exe"
        main = proc(10, "chrome.exe", f'"{exe}" --remote-debugging-pipe --user-data-dir=C:\\T\\playwright_chromiumdev_profile-x',
                    HOUR, exe=exe)
        renderer = proc(11, "chrome.exe", f'"{exe}" --type=renderer', HOUR, ppid=10, exe=exe)
        users_chrome = proc(12, "chrome.exe", '"C:\\Program Files\\Google\\Chrome\\chrome.exe"', 9 * HOUR)
        host, res = self.run_job([main, renderer, users_chrome])
        self.assertEqual(host.stopped, [10])
        self.assertIn("driver is gone", res["actions"][0]["why"])

    def test_a_pytest_of_a_finished_thread_goes_one_nothing_ties_stays(self):
        wt = TMP / "worktrees" / "T3"
        mine = proc(20, "python.exe", f"{wt}\\.venv\\Scripts\\python.exe -m pytest tests -x", HOUR)
        worker = proc(21, "python.exe", f"{wt}\\.venv\\Scripts\\python.exe -c from xdist.remote import main", HOUR, ppid=20)
        anon = proc(22, "python.exe", "python -m pytest tests", HOUR)
        live_parent = proc(23, "claude.exe", claude_run("T2"), HOUR)
        running = proc(24, "python.exe", "python -m pytest tests/test_x.py", HOUR, ppid=23)
        host, res = self.run_job([mine, worker, anon, live_parent, running])
        self.assertEqual(host.stopped, [20])
        why = {x["target"]: x["why"] for x in res["left"]}
        self.assertIn("nothing ties it to a finished thread", why[22])
        self.assertNotIn(24, why)                         # its agent still runs: the test run goes on

    def test_a_running_threads_orphaned_test_is_left(self):
        wt = TMP / "worktrees" / "T4"
        host, res = self.run_job([proc(30, "python.exe", f"{wt}\\.venv\\Scripts\\python.exe -m pytest", HOUR)])
        self.assertEqual(host.stopped, [])
        self.assertEqual(res["left"][0]["why"], "its thread is not done")


# ---- kernel memory ------------------------------------------------------------------------------------------------------

def pool_fixture(host, pool_gb):
    host.on_ps("PoolNonpagedBytes", json.dumps({"pool": int(pool_gb * GB), "boot": NOW - 18.7 * HOUR,
                                                "drivers": ["wintun|Wintun Userspace Tunnel", "VMSP|Hyper-V switch",
                                                            "WdFilter|Defender filter", "RasAgileVpn|WAN Miniport",
                                                            "disk|Disk Driver"]}))


class KernelMemory(unittest.TestCase):
    def setUp(self):
        self.log = TMP / housekeeping.LOG_NAME
        self.log.unlink(missing_ok=True)

    def test_a_big_pool_is_reported_once_a_day_and_nothing_is_stopped(self):
        host = FakeHost()
        pool_fixture(host, 21.6)
        ctx = housekeeping.context(host=host, threads={})
        first = housekeeping.run("kernel-memory", dry=False, ctx=ctx)
        second = housekeeping.run("kernel-memory", dry=False, ctx=housekeeping.context(host=host, threads={}))
        self.assertEqual(len(first["actions"]), 1)
        note = first["notes"][0]
        for part in ("21.6 GB", "18.7 h", "reboot", "network or VPN tunnel: wintun", "Hyper-V virtual switch: VMSP",
                     "Defender: WdFilter"):
            self.assertIn(part, note)
        self.assertNotIn("RasAgileVpn", note)
        self.assertEqual(second["actions"], [])
        self.assertEqual(second["left"][0]["why"], "noted already today")
        lines = housekeeping.read_log()
        self.assertEqual(len([e for e in lines if e.get("note")]), 1)
        self.assertEqual(len([e for e in lines if e.get("action")]), 1)
        self.assertEqual(host.stopped, [])
        self.assertEqual([c for c in host.calls if c[0] != "powershell"], [])

    def test_a_small_pool_says_nothing(self):
        host = FakeHost()
        pool_fixture(host, 1.2)
        res = memjobs.kernel_memory(ctx_for(host, {}), dry=False)
        self.assertEqual((res["actions"], res["notes"]), ([], []))
        self.assertEqual(res["measured"]["nonPagedPoolBytes"], int(1.2 * GB))


# ---- the registry, its log, settings and schedule -----------------------------------------------------------------------

class Registry(unittest.TestCase):
    def setUp(self):
        (TMP / housekeeping.LOG_NAME).unlink(missing_ok=True)
        (TMP / "cleanup.jsonl").unlink(missing_ok=True)

    def test_every_job_says_what_it_may_touch_its_schedule_and_last_run(self):
        (TMP / "cleanup.jsonl").write_text(json.dumps({"at": "2026-12-22T19:00:00Z", "folders": 3, "bytes": 5 * 1024 ** 2,
                                                       "boards": 1}) + "\n", encoding="utf-8")
        v = housekeeping.view()
        names = [j["name"] for j in v["jobs"]]
        self.assertEqual(names, ["disk-cleanup", "docker-vm-cache", "docker-leftovers", "orphan-processes",
                                 "finished-tests", "kernel-memory", "old-work-copies", "old-scratch", "old-backups",
                                 "scheduled-tasks"])
        for j in v["jobs"]:
            self.assertTrue(j["touches"] and j["never"] and j["schedule"], j)
        disk = v["jobs"][0]
        self.assertEqual(disk["lastRun"]["result"], "removed 3 folder(s), 5 MB freed, stopped 1 test board(s)")
        self.assertTrue(disk["on"])
        self.assertEqual([j["on"] for j in v["jobs"][1:9]], [False] * 8)      # the memory and folder jobs wait to be switched on
        self.assertIn("cogit-invoice", v["protected"])

    def test_a_real_run_logs_each_action_and_its_summary_a_dry_run_nothing(self):
        host = FakeHost()
        host.procs = [proc(101, "claude.exe", claude_run("T1"), 2 * HOUR)]
        dry = housekeeping.run("orphan-processes", dry=True, ctx=housekeeping.context(host=host, threads=threads_fixture()))
        self.assertEqual(housekeeping.read_log(), [])
        self.assertEqual(dry["summary"], "would do 1 action(s), about 0.29 GB held")
        real = housekeeping.run("orphan-processes", dry=False, ctx=housekeeping.context(host=host, threads=threads_fixture()))
        lines = housekeeping.read_log()
        self.assertEqual([("action" in e, e.get("run", False)) for e in lines], [(True, False), (False, True)])
        self.assertEqual(lines[0]["action"]["target"], 101)
        self.assertEqual(lines[0]["action"]["owner"], "T1")
        self.assertEqual(real["summary"], "did 1 action(s), 0.29 GB freed")
        last = housekeeping.view()["jobs"][3]["lastRun"]
        self.assertEqual(last["result"], real["summary"])
        self.assertEqual(housekeeping.view()["actions"][0]["do"], "stop orphan process")

    def test_memory_jobs_run_on_schedule_only_when_switched_on(self):
        cfg = {"jobs": {"orphan-processes": True, "kernel-memory": "yes", "scheduled-tasks": True}}
        self.assertEqual(housekeeping.due(NOW, cfg, {}), ["orphan-processes"])
        self.assertEqual(housekeeping.due(NOW, cfg, {"orphan-processes": NOW - 60}), [])
        self.assertEqual(housekeeping.due(NOW, cfg, {"orphan-processes": NOW - 900}), ["orphan-processes"])
        self.assertEqual(housekeeping.due(NOW, {}, {}), [])
        os.environ["BOARD_HOUSEKEEPING"] = "0"
        try:
            self.assertEqual(housekeeping.due(NOW, cfg, {}), [])
        finally:
            del os.environ["BOARD_HOUSEKEEPING"]

    def test_a_job_that_breaks_reports_its_error_and_logs_it(self):
        class Broken(FakeHost):
            def processes(self):
                raise RuntimeError("table on fire")
        res = housekeeping.run("orphan-processes", dry=False, ctx=housekeeping.context(host=Broken(), threads={}))
        self.assertIn("table on fire", res["error"])
        self.assertIn("table on fire", housekeeping.read_log()[-1]["error"])

    def test_the_threads_are_read_from_the_boards_database_without_changing_it(self):
        folder = pathlib.Path(tempfile.mkdtemp(prefix="board-housekeeping-db-", dir=TMP))
        con = sqlite3.connect(folder / "board.db")
        con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, display_id TEXT, body_json TEXT)")
        con.execute("INSERT INTO threads VALUES (?, ?, ?)", ("u1", "T9", json.dumps({"status": "done"})))
        con.commit()
        con.close()
        before = (folder / "board.db").stat().st_mtime_ns, (folder / "board.db").read_bytes()
        self.assertEqual(housekeeping.read_threads(folder), {"T9": {"status": "done"}})
        self.assertEqual(((folder / "board.db").stat().st_mtime_ns, (folder / "board.db").read_bytes()), before)
        self.assertIsNone(housekeeping.read_threads(folder / "missing"))

    def test_scheduled_tasks_are_listed_and_the_protected_ones_marked_never_changed(self):
        host = FakeHost()
        host.on_ps("Get-ScheduledTask", json.dumps([
            {"TaskName": "Cogit-Invoice-Supplier-Downloads", "TaskPath": "\\", "State": "Disabled"},
            {"TaskName": "Cogit-Lexware-Quarantine-Releaser", "TaskPath": "\\", "State": "Disabled"},
            {"TaskName": "board-nightly-video-review", "TaskPath": "\\", "State": "Ready"},
            {"TaskName": "OneDrive Standalone Update Task", "TaskPath": "\\", "State": "Ready"}]))
        res = housekeeping.run("scheduled-tasks", dry=False, ctx=ctx_for(host, {}))
        self.assertEqual([t["name"] for t in res["tasks"]], ["\\Cogit-Invoice-Supplier-Downloads",
                                                             "\\Cogit-Lexware-Quarantine-Releaser", "\\board-nightly-video-review"])
        self.assertEqual([bool(t.get("protected")) for t in res["tasks"]], [True, True, False])
        self.assertEqual(len(host.calls), 1)                 # one read, nothing run, changed or enabled
        self.assertNotIn("Enable-ScheduledTask", host.calls[0][1])
        self.assertEqual(housekeeping.read_log(), [])


class CommandLine(unittest.TestCase):
    def cli(self, *args):
        env = {**os.environ, "BOARD_DATA": str(TMP), "BOARD_HOUSEKEEPING": "0"}
        return subprocess.run([sys.executable, "-I", str(HERE / "scripts" / "housekeeping.py"), *args], capture_output=True,
                              text=True, encoding="utf-8", timeout=120, env=env, cwd=str(HERE))

    def test_list_names_every_job_with_its_schedule(self):
        r = self.cli("list")
        self.assertEqual(r.returncode, 0, r.stderr)
        for name in housekeeping.BY_NAME:
            self.assertIn(name, r.stdout)
        self.assertIn("may touch:", r.stdout)
        r = self.cli("list", "--json")
        self.assertEqual(len(json.loads(r.stdout)["jobs"]), len(housekeeping.JOBS))

    def test_an_unknown_job_is_refused(self):
        r = self.cli("dry-run", "everything")
        self.assertEqual(r.returncode, 2)
        self.assertIn("job must be one of", r.stderr)


class Route(unittest.TestCase):
    """GET /api/housekeeping: read only, open to the page and to a supervisor or agent without the cookie."""

    def get(self):
        out = {}

        class Req(web.H):
            def __init__(self):
                self.path = "/api/housekeeping"
                self.headers = {"Host": f"127.0.0.1:{config.PORT}"}

            def _agent(self):
                return "T5"

            def _agent_refused(self, *a):
                out["refused"] = True

            def _json(self, code, obj):
                out["r"] = (code, obj)

        Req().do_GET()
        return out

    def test_the_registry_is_read_without_the_cookie_and_holds_no_command_lines(self):
        (TMP / housekeeping.LOG_NAME).write_text(json.dumps(
            {"at": "x", "job": "orphan-processes", "action": {"do": "stop orphan process", "target": 5, "ok": True,
                                                             "detail": "secret command line"}}) + "\n", encoding="utf-8")
        out = self.get()
        code, body = out["r"]
        self.assertEqual(code, 200, body)
        self.assertNotIn("refused", out)
        self.assertEqual(set(body), {"jobs", "actions", "left", "notes", "protected"})
        self.assertNotIn("secret command line", json.dumps(body))
        self.assertIn("/api/housekeeping", web.AGENT_READS)
        self.assertEqual(policy.board_own(f"curl -s http://127.0.0.1:{config.PORT}/api/housekeeping"), [])


class TheSchedule(unittest.TestCase):
    """Last in this file: it loads the board itself (board.app), after which the jobs log into its decision log too."""

    def test_a_test_board_never_starts_the_memory_jobs(self):
        from board import app
        self.assertFalse(app.start_housekeeping())          # this data folder is in the temp folder: a test board
        started = time.monotonic()
        housekeeping.loop()                                 # returns at once on a test board, never sleeps into a round
        self.assertLess(time.monotonic() - started, 5)


if __name__ == "__main__":
    unittest.main()
