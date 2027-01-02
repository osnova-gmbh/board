"""update-board.sh (linux, macOS) and update-board.ps1 (Windows) against an isolated clone, a bare upstream and an
ephemeral port: the real script, git, SQLite and server. The updater cases run early in file order because their
Windows process and checkout setup is among the slowest groups in the suite."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
POSIX = not WINDOWS and shutil.which("git") and shutil.which("sh")
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
RUNNABLE = bool(shutil.which("git") and (POSIX or (WINDOWS and POWERSHELL)))
# a real-shape row: the key is a UUID, the code people see is display_id and the body's id
UUID = "3188e73b-85f9-4551-b64d-34294828d68e"


def git(cwd, *args):
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd,
                          capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise AssertionError(f"git {' '.join(map(str, args))} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def health(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3) as r:
            return json.load(r)
    except OSError:
        return None


class SyntaxTest(unittest.TestCase):
    @staticmethod
    def working_bash():
        """A bash that can actually run here. On Windows, PATH often lists the WSL launcher (System32\\bash.exe)
        before Git's bash; with no distribution installed it exits 1 for every script, so it proves nothing."""
        candidates = []
        git = shutil.which("git")
        if git:
            root = Path(git).resolve().parent.parent
            candidates += [root / "usr" / "bin" / "bash.exe", root / "bin" / "bash.exe"]
        candidates += [Path(found) for found in (shutil.which("bash"),) if found]
        for candidate in candidates:
            if candidate.is_file() and subprocess.run([str(candidate), "-c", "exit 0"], capture_output=True).returncode == 0:
                return str(candidate)
        return None

    def test_script_parses(self):
        bash = self.working_bash()
        if bash is None:
            self.skipTest("no working bash on this host")
        # A relative path from the repository root, so any bash (MSYS, Git, Linux, macOS) resolves it itself.
        subprocess.run([bash, "-n", "update-board.sh"], check=True, cwd=ROOT)
        self.assertTrue(os.access(ROOT / "update-board.sh", os.X_OK))


class RunningThreadsTest(unittest.TestCase):
    def db(self, rows, cards=()):
        data = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="running-threads-")))
        con = sqlite3.connect(data / "board.db")
        con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rev INTEGER NOT NULL, status TEXT, updated_at TEXT, owner_principal_id TEXT, body_json TEXT NOT NULL, display_id TEXT)")
        con.execute("CREATE TABLE permissions (id TEXT PRIMARY KEY, thread_id TEXT, seq INTEGER NOT NULL, state TEXT, created_at TEXT, body_json TEXT NOT NULL)")
        for uid, code, run in rows:
            con.execute("INSERT INTO threads (id, rev, status, updated_at, owner_principal_id, body_json, display_id) VALUES (?, 1, 'working', '', '', ?, ?)",
                        (uid, json.dumps({"id": code, "run": run}), code))
        for n, (thread_col, body_thread) in enumerate(cards):
            con.execute("INSERT INTO permissions (id, thread_id, seq, state, created_at, body_json) VALUES (?, ?, ?, 'waiting', '', ?)",
                        (f"card{n}", thread_col, n, json.dumps({"id": f"c{n}", "thread": body_thread})))
        con.commit()
        con.close()
        return data

    def run_script(self, data, *args):
        return subprocess.run([sys.executable, "-I", str(ROOT / "scripts/running_threads.py"), "--data", str(data), *args], capture_output=True, text=True)

    def test_codes_are_printed_not_uuids(self):
        data = self.db([(UUID, "T1264", "running"), ("2d0cc77d-c76e-4f74-bb5f-9e4ba899bb92", "T653", "idle")])
        self.assertEqual(self.run_script(data).stdout.split(), ["T1264"])

    def test_waiting_card_thread_is_not_active_whichever_way_the_card_names_it(self):
        rows = [(UUID, "T1264", "running"), ("c3c8df44-e024-411e-98ae-9ece80425c03", "T1309", "running"), ("0d40863e-0f9b-43a2-81c4-46e80b0cf45c", "T423", "running")]
        data = self.db(rows, cards=[(UUID, ""), ("", "T1309")])      # one card names its thread by UUID column, one by code in the body
        self.assertEqual(self.run_script(data).stdout.split(), ["T423"])

    def test_states_by_code_and_dead_agent(self):
        data = self.db([(UUID, "T1264", "running"), ("2d0cc77d-c76e-4f74-bb5f-9e4ba899bb92", "T653", "idle")])
        self.assertEqual(self.run_script(data, "--states", "T1264,T653,T9").stdout.split(), ["T1264=running", "T653=idle"])
        con = sqlite3.connect(data / "board.db")
        con.execute("UPDATE threads SET body_json=? WHERE display_id='T1264'", (json.dumps({"id": "T1264", "run": "running", "pid": 2 ** 22 + 12345}),))
        con.commit()
        con.close()
        self.assertEqual(self.run_script(data, "--states", "T1264").stdout.split(), ["T1264=running-dead"])

    def test_missing_or_unreadable_database_exits_2(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="running-threads-")))
        self.assertEqual(self.run_script(data).returncode, 2)
        (data / "board.db").write_bytes(b"not a database" * 100)
        self.assertEqual(self.run_script(data).returncode, 2)


class ScriptSyntaxTest(unittest.TestCase):
    @unittest.skipUnless(WINDOWS and POWERSHELL, "PowerShell needed")
    def test_powershell_script_parses(self):
        code = "$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile($env:SCRIPT_UNDER_TEST,[ref]$null,[ref]$e); $e | ForEach-Object { $_.Message }; exit $e.Count"
        done = subprocess.run([POWERSHELL, "-NoProfile", "-Command", code], capture_output=True, text=True,
                              env={**os.environ, "SCRIPT_UNDER_TEST": str(ROOT / "update-board.ps1")})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


@unittest.skipUnless(RUNNABLE, "needs git and sh (linux, macOS) or PowerShell (Windows)")
class UpdateBoardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # the origin holds one commit of the files under test (tracked files, minus what a running board never reads); built
        # once, then copied for each test
        cls.template_dir = tempfile.TemporaryDirectory(prefix="update-board-template-")
        cls.addClassCleanup(cls.template_dir.cleanup)
        seed = Path(cls.template_dir.name) / "seed"
        seed.mkdir()
        skip = ("tests/", "docs/", "board-skills/", "patches/", ".github/", ".worktrees/")
        for name in git(ROOT, "ls-files").splitlines():
            src = ROOT / name
            if name.startswith(skip) or not src.is_file():
                continue
            (seed / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, seed / name)
        assert (seed / "server.py").is_file(), "git ls-files found nothing: the checkout under test is not a git work tree"
        git(seed, "init", "-q", "-b", "main")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "files under test")
        cls.template = Path(cls.template_dir.name) / "origin.git"
        git(seed, "clone", "-q", "--bare", "--no-hardlinks", str(seed), str(cls.template))

    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="update-board-")))
        self.tmp = tmp
        git(tmp, "clone", "-q", "--bare", "--no-hardlinks", str(self.template), str(tmp / "origin.git"))
        git(tmp, "-c", "core.longpaths=true", "clone", "-q", "--no-hardlinks", str(tmp / "origin.git"), str(tmp / "board"))
        self.clone = tmp / "board"
        self.pusher = tmp / "pusher"
        git(tmp, "clone", "-q", "--no-hardlinks", "--no-checkout", str(tmp / "origin.git"), str(self.pusher))
        git(self.pusher, "reset", "-q")      # index = HEAD without a working tree: a commit here changes only what the test writes
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.data = tmp / "data"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        self.env.update(BOARD_PORT=str(self.port), BOARD_DATA=str(self.data), BOARD_NO_BROWSER="1", BOARD_SELF_UPDATE="0",
                        BOARD_CLEANUP="0", BOARD_SETTINGS=str(tmp / "settings.json"), BOARD_AUTHORITY=str(tmp / "authority.md"))
        self.env.pop("UV_PROJECT_ENVIRONMENT", None)
        if sys.prefix != sys.base_prefix:
            # update-board.sh finds its interpreter with `uv python find`, which follows VIRTUAL_ENV. `uv run pytest` sets it;
            # `.venv/bin/python -m pytest` (the pre-push hook, CI) does not, and the script then picked a system Python
            # without the board's dependencies (ModuleNotFoundError: agent_engines). Name the interpreter running the test.
            self.env["VIRTUAL_ENV"] = sys.prefix
        self.server = None
        self.server_launch = ""
        self.addCleanup(self.stop_server)

    def control(self, *args):
        return subprocess.run([
            sys.executable, "-I", "-c",
            "import sys; sys.path.insert(0,'.'); from board.selfupdate import updater_cli; updater_cli()", *args,
        ], cwd=self.clone, env=dict(self.env, BOARD_CANARY="1"), capture_output=True, text=True, timeout=50)

    def stop_server(self):
        # The test might have restarted Board. Never kill a process based on a port lookup.
        info = health(self.port)
        if info and info.get("launch") and info["launch"] != self.server_launch:
            result = self.control("cleanup", info["revision"], info["launch"])
            self.assertEqual(result.returncode, 0, result.stderr)
        if self.server and self.server.poll() is None:
            if WINDOWS:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.server.pid)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            else:
                self.server.kill()
            self.server.wait(timeout=10)

    def start_server(self, *, job=None):
        self.server_launch = uuid.uuid4().hex
        self.server = subprocess.Popen([sys.executable, "-I", "server.py"], cwd=self.clone,
                                       env=dict(self.env, BOARD_UPDATE_LAUNCH=self.server_launch),
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=(subprocess.CREATE_NO_WINDOW | 0x4) if job else 0)
        if job:
            try:
                job.start(self.server)
            except BaseException:
                self.server.kill()
                self.server.wait(timeout=10)
                raise
        for _ in range(150):
            info = health(self.port)
            if info and info.get("launch") == self.server_launch:
                return info
            self.assertIsNone(self.server.poll(), "test server exited before becoming healthy")
            time.sleep(.2)
        self.fail("test server did not come up")

    def make_venv(self):
        """Windows: start-board.cmd runs `uv` without `call`, so a uv shim (a .cmd) never hands control back. A .venv in the
        clone is what the scripts use first; it borrows the running interpreter's packages (the board's dependencies)."""
        if not WINDOWS:
            return
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", "--system-site-packages", str(self.clone / ".venv")], check=True, capture_output=True)
        import site
        paths = [p for p in sys.path if "site-packages" in p] + site.getsitepackages()
        (self.clone / ".venv" / "Lib" / "site-packages" / "board_test.pth").write_text("\n".join(dict.fromkeys(paths)), encoding="utf-8")

    def update(self, *args, timeout=600):
        """args: "--check" and ("--wait-timeout", seconds), in the shell script's spelling; mapped for PowerShell."""
        if WINDOWS:
            names = {"--check": "-Check", "--wait-timeout": "-WaitTimeoutSeconds"}
            cmd = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self.clone / "update-board.ps1"), "-NonInteractive",
                   *[names[a] if a in names else a for a in args]]
        else:
            cmd = ["sh", str(self.clone / "update-board.sh"), "--non-interactive", *args]
        # A restarted server may outlive the shell. Windows pipe capture can keep waiting
        # for inherited handles after the shell exits or hits its timeout.
        stdout = self.tmp / "updater.stdout"
        stderr = self.tmp / "updater.stderr"
        with stdout.open("wb") as out, stderr.open("wb") as err:
            done = subprocess.run(cmd, cwd=self.clone, env=self.env, stdout=out, stderr=err,
                                  timeout=timeout, stdin=subprocess.DEVNULL)
        return subprocess.CompletedProcess(cmd, done.returncode, stdout.read_text(errors="replace"),
                                           stderr.read_text(errors="replace"))

    def push_commit(self, files):
        for name, text in files.items():
            (self.pusher / name).write_text(text, encoding="utf-8")
            git(self.pusher, "add", name)
        git(self.pusher, "commit", "-q", "-m", "upstream change")
        git(self.pusher, "push", "-q", "origin", "HEAD:main")
        return git(self.pusher, "rev-parse", "HEAD")

    def seed_db(self, run, pid=None):
        """A thread as the board stores it: row id a UUID, code in display_id and in the body."""
        self.data.mkdir(exist_ok=True)
        con = sqlite3.connect(self.data / "board.db")
        con.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rev INTEGER NOT NULL, status TEXT, updated_at TEXT, owner_principal_id TEXT, body_json TEXT NOT NULL, display_id TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS permissions (id TEXT PRIMARY KEY, thread_id TEXT, seq INTEGER NOT NULL, state TEXT, created_at TEXT, body_json TEXT NOT NULL)")
        body = {"id": "T1", "run": run}
        con.execute("DELETE FROM threads")
        if pid:
            body["pid"] = pid
        con.execute("INSERT OR REPLACE INTO threads (id, rev, status, updated_at, owner_principal_id, body_json, display_id) VALUES (?, 1, 'working', '', '', ?, 'T1')", (UUID, json.dumps(body)))
        con.commit()
        con.close()

    def test_check_mode_changes_nothing_and_reports_active_runs(self):
        self.seed_db("running")
        self.push_commit({"NOTE.txt": "x\n"})
        before = git(self.clone, "rev-parse", "HEAD")
        done = self.update("--check")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("update waiting", done.stdout)
        self.assertIn("active threads: T1", done.stdout)
        self.assertIn("nothing changed", done.stdout)
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), before)

    def test_dead_pid_run_is_not_active_and_live_pid_run_is(self):
        self.seed_db("running", pid=2 ** 22 + 12345)
        out = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/running_threads.py"), "--data", str(self.data)], capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "")
        self.seed_db("running", pid=os.getpid())
        out = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/running_threads.py"), "--data", str(self.data)], capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "T1")

    def test_dirty_tree_refused(self):
        (self.clone / "README.md").write_text("changed\n", encoding="utf-8")
        done = self.update("--check")
        self.assertEqual(done.returncode, 1)
        self.assertIn("uncommitted changes", done.stderr)

    def test_diverged_history_refused(self):
        (self.clone / "LOCAL.txt").write_text("local\n", encoding="utf-8")
        git(self.clone, "add", "LOCAL.txt")
        git(self.clone, "commit", "-q", "-m", "local")
        self.push_commit({"NOTE.txt": "x\n"})
        done = self.update("--check")
        self.assertEqual(done.returncode, 1)
        self.assertIn("cannot fast-forward", done.stderr)

    def test_busy_board_times_out_without_touching_the_checkout(self):
        self.start_server()
        self.seed_db("running", pid=os.getpid())
        self.push_commit({"NOTE.txt": "x\n"})
        before = git(self.clone, "rev-parse", "HEAD")
        done = self.update("--wait-timeout", "1")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("runs still going", done.stderr)
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), before)
        self.assertTrue(health(self.port))

    def test_unrelated_listener_is_left_running(self):
        before = git(self.clone, "rev-parse", "HEAD")
        self.push_commit({"NOTE.txt": "new"})
        with subprocess.Popen([sys.executable, "-I", "-m", "http.server", str(self.port), "--bind", "127.0.0.1"],
                              cwd=self.tmp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as other:
            try:
                for _ in range(100):
                    try:
                        with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                            break
                    except OSError:
                        time.sleep(.05)
                else:
                    self.fail("test listener did not start")
                done = self.update()
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn("identity", done.stderr)
                self.assertIsNone(other.poll())
                self.assertEqual(git(self.clone, "rev-parse", "HEAD"), before)
            finally:
                other.terminate()

    def test_reused_port_cannot_stop_a_different_board_start(self):
        job = None
        if WINDOWS:
            from restart_runner_cleanup import RestartJob
            job = RestartJob()
            self.addCleanup(job.close)
            self.addCleanup(job.drain)
        first = self.start_server(job=job)
        stop = self.control("stop", first["revision"], f"{first['pid']}-{first['instance']}")
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.server.wait(timeout=10)
        second = self.start_server(job=job)
        self.assertNotEqual(first["instance"], second["instance"])
        for pid in (first["pid"], second["pid"]):
            result = self.control("stop", first["revision"], f"{pid}-{first['instance']}")
            self.assertIn("process changed", result.stderr)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(health(self.port)["instance"], second["instance"])

    def test_invalid_lock_leaves_active_board_and_checkout_intact(self):
        self.start_server()
        first = health(self.port)
        self.push_commit({"uv.lock": "invalid lock file"})
        done = self.update()
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("validation failed", done.stderr)
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), first["revision"])
        self.assertEqual(health(self.port)["instance"], first["instance"])

    def test_broken_upstream_is_rolled_back(self):
        self.push_commit({"server.py": "def broken(:\n"})
        before = git(self.clone, "rev-parse", "HEAD")
        done = self.update()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("rolled back", done.stderr)
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), before)

    def test_unhealthy_live_candidate_is_stopped_and_rolled_back(self):
        self.start_server()
        before = health(self.port)
        (self.pusher / "board").mkdir()
        source = (self.clone / "board/selfupdate.py").read_text(encoding="utf-8")
        bad = self.push_commit({"board/selfupdate.py": source.replace('"ok": True,', '"ok": False,')})
        self.env["BOARD_UPDATE_HEALTH_TRIES"] = "5"
        done = self.update()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(f"health check failed on {bad[:7]}; rolled back", done.stderr)
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), before["revision"])
        restored = health(self.port)
        self.assertTrue(restored["ok"])
        self.assertEqual(restored["revision"], before["revision"])
        self.assertNotEqual(restored["instance"], before["instance"])

    def test_an_update_that_does_not_come_up_healthy_is_rolled_back_and_the_old_board_restarted(self):
        self.make_venv()
        old = self.start_server()["running"]
        before = git(self.clone, "rev-parse", "HEAD")
        # it compiles, so the syntax checks pass, but the board never starts on it
        bad = self.push_commit({"server.py": 'raise SystemExit("this commit cannot start")\n'})
        done = self.update()
        logs = "".join(f"\n--- {f.name}\n{f.read_text(errors='replace')[-3000:]}" for f in sorted((self.data / "logs").glob("*.log")))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr + logs)
        self.assertIn(f"health check failed on {bad[:7]}; rolled back to {before[:7]} and the board runs there again", done.stderr)
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), before)
        self.assertEqual(git(self.clone, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertEqual(health(self.port)["running"], old)

    @unittest.skipIf(WINDOWS, "SIGTERM is how update-board.sh stops the board; Windows ends a process without a signal")
    def test_sigterm_stops_the_board_through_its_normal_exit(self):
        self.start_server()
        self.server.terminate()
        self.assertEqual(self.server.wait(timeout=30), 0)      # exit status 0, not -15: the exit-time save ran

    def test_unreadable_database_with_a_running_board_is_not_touched(self):
        self.start_server()
        self.push_commit({"NOTE.txt": "x\n"})
        con = sqlite3.connect(self.data / "board.db")
        con.execute("ALTER TABLE threads RENAME TO threads_gone")      # the board keeps running; the read fails
        con.commit()
        con.close()
        done = self.update("--check")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("unreadable", done.stderr)

    def test_waiting_board_with_no_runs_restarts_and_the_active_thread_resumes(self):
        self.make_venv()
        # no active thread: the empty list must read as "none", not as "database unreadable"
        self.start_server()
        old = health(self.port)["running"]
        new = self.push_commit({"NOTE.txt": "new\n"})
        done = self.update()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("active threads: none", done.stdout)
        self.assertEqual(health(self.port)["running"], new[:7])
        self.assertNotEqual(old, new[:7])

    def test_stopped_board_with_a_recorded_run_is_started_and_the_thread_is_checked(self):
        self.make_venv()
        self.start_server()      # a real board writes its own schema into board.db first; then it is stopped again
        self.stop_server()
        python = sys._base_executable if WINDOWS else sys.executable
        agent = self.enterContext(subprocess.Popen([python, "-I", "-c", "import time; time.sleep(900)"],
                                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                   stderr=subprocess.DEVNULL))
        self.addCleanup(agent.kill)
        self.seed_db("running", pid=agent.pid)
        new = self.push_commit({"NOTE.txt": "new\n"})
        done = self.update()
        logs = "".join(f"\n--- {f.name}\n{f.read_text(errors='replace')[-3000:]}" for f in sorted((self.data / "logs").glob("*.log")))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr + logs)
        self.assertIn("board stopped; active threads: T1", done.stdout)
        self.assertRegex(done.stdout, r"threads that were active, now: T1=\w")
        self.assertEqual(health(self.port)["running"], new[:7])

    def test_update_restarts_the_board_on_the_new_commit(self):
        self.make_venv()
        self.start_server()
        old = health(self.port)["running"]
        new = self.push_commit({"NOTE.txt": "new\n"})
        done = self.update()
        logs = "".join(f"\n--- {f.name}\n{f.read_text(errors='replace')[-3000:]}" for f in sorted((self.data / "logs").glob("*.log")))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr + logs)
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), new)
        info = health(self.port)
        self.assertIsNotNone(info)
        self.assertEqual(info["running"], new[:7])
        self.assertNotEqual(info["running"], old)
        self.assertIn("board healthy", done.stdout)


if __name__ == "__main__":
    unittest.main()
