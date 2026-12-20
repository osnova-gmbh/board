"""update-board.sh against an isolated clone, a bare upstream and an ephemeral port: the real script, git, SQLite and server."""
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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POSIX = sys.platform != "win32" and shutil.which("git") and shutil.which("sh")


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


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


@unittest.skipUnless(POSIX, "update-board.sh runs on linux and macOS")
class UpdateBoardTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="update-board-")))
        self.tmp = tmp
        subprocess.run(["git", "clone", "-q", "--bare", str(ROOT), str(tmp / "origin.git")], check=True)
        head = git(ROOT, "rev-parse", "HEAD")
        git(tmp / "origin.git", "update-ref", "refs/heads/main", head)
        git(tmp / "origin.git", "symbolic-ref", "HEAD", "refs/heads/main")
        subprocess.run(["git", "clone", "-q", str(tmp / "origin.git"), str(tmp / "board")], check=True)
        self.clone = tmp / "board"
        self.pusher = tmp / "pusher"
        subprocess.run(["git", "clone", "-q", str(tmp / "origin.git"), str(self.pusher)], check=True)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.data = tmp / "data"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        self.env.update(BOARD_PORT=str(self.port), BOARD_DATA=str(self.data), BOARD_NO_BROWSER="1", BOARD_SELF_UPDATE="0",
                        BOARD_CLEANUP="0", BOARD_SETTINGS=str(tmp / "settings.json"), BOARD_AUTHORITY=str(tmp / "authority.md"))
        # start-board.sh asks uv for a Python; hand it the interpreter running this test (it has the board's dependencies)
        shim = tmp / "bin"
        shim.mkdir()
        (shim / "uv").write_text(f'#!/bin/sh\n[ "$1 $2" = "python find" ] && echo {sys.executable}\n', encoding="utf-8")
        (shim / "uv").chmod(0o755)
        self.env["PATH"] = f"{shim}{os.pathsep}{self.env.get('PATH', '')}"
        self.server = None
        self.addCleanup(self.stop_server)

    def stop_server(self):
        for _ in range(3):
            pids = subprocess.run(["sh", "-c", f"lsof -t -iTCP:{self.port} -sTCP:LISTEN 2>/dev/null"], capture_output=True, text=True).stdout.split()
            for pid in pids:
                try:
                    os.kill(int(pid), 9)
                except OSError:
                    pass
            if self.server and self.server.poll() is None:
                self.server.kill()
            time.sleep(.2)

    def start_server(self):
        self.server = subprocess.Popen([sys.executable, "-I", "server.py"], cwd=self.clone, env=self.env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(150):
            if health(self.port):
                return
            time.sleep(.2)
        self.fail("test server did not come up")

    def update(self, *args, timeout=240):
        return subprocess.run(["sh", str(self.clone / "update-board.sh"), "--non-interactive", *args], cwd=self.clone, env=self.env,
                              capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)

    def push_commit(self, files):
        for name, text in files.items():
            (self.pusher / name).write_text(text, encoding="utf-8")
            git(self.pusher, "add", name)
        git(self.pusher, "commit", "-q", "-m", "upstream change")
        git(self.pusher, "push", "-q", "origin", "HEAD:main")
        return git(self.pusher, "rev-parse", "HEAD")

    def seed_db(self, run, pid=None):
        self.data.mkdir(exist_ok=True)
        con = sqlite3.connect(self.data / "board.db")
        con.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rev INTEGER NOT NULL, status TEXT, updated_at TEXT, owner_principal_id TEXT, body_json TEXT NOT NULL, display_id TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS permissions (id TEXT PRIMARY KEY, thread_id TEXT, seq INTEGER NOT NULL, state TEXT, created_at TEXT, body_json TEXT NOT NULL)")
        body = {"id": "T1", "run": run}
        if pid:
            body["pid"] = pid
        con.execute("INSERT OR REPLACE INTO threads (id, rev, status, updated_at, owner_principal_id, body_json, display_id) VALUES ('T1', 1, 'working', '', '', ?, 'T1')", (json.dumps(body),))
        con.commit()
        con.close()

    def test_check_mode_changes_nothing_and_reports_active_runs(self):
        self.seed_db("running")
        self.push_commit({"NOTE.txt": "x\n"})
        before = git(self.clone, "rev-parse", "HEAD")
        done = self.update("--check")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("update waiting", done.stdout)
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

    def test_broken_upstream_is_rolled_back(self):
        self.push_commit({"server.py": "def broken(:\n"})
        before = git(self.clone, "rev-parse", "HEAD")
        done = self.update()
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("rolled back", done.stderr)
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), before)

    def test_update_restarts_the_board_on_the_new_commit(self):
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
