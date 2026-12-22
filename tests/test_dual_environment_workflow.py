"""Behavioral tests for /api/health and the dual Main/Staging workflow."""
import importlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import board_env


def _detach_board() -> dict[str, object]:
    return {k: sys.modules.pop(k) for k in list(sys.modules) if k == "board" or k.startswith("board.")}


def _make_writable(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                mode = path.stat().st_mode
                if not (mode & stat.S_IWRITE):
                    path.chmod(mode | stat.S_IWRITE)
            except OSError:
                pass


def _cleanup_dir(directory: tempfile.TemporaryDirectory[str]) -> None:
    deadline = time.monotonic() + 3.0
    root = Path(directory.name)
    while True:
        try:
            directory.cleanup()
            return
        except PermissionError as exc:
            _make_writable(root)
            if getattr(exc, "winerror", None) not in (5, 32) or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    r = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "core.autocrlf=false", *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert r.returncode == 0, f"git {' '.join(args)} failed: {r.stderr or r.stdout}"
    return r.stdout.strip()


class HealthEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(_cleanup_dir, directory)
        self.data = Path(directory.name)
        self.enterContext(patch.dict(
            os.environ,
            BOARD_DATA=str(self.data),
            BOARD_POLICY="strict",
            BOARD_SELF_UPDATE="0",
            BOARD_SESSION="",
            BOARD_PORT="0",
            BOARD_SETTINGS=str(self.data / "board-settings.json"),
            BOARD_AUTHORITY=str(self.data / "authority.md"),
        ))
        saved = _detach_board()
        self.addCleanup(lambda: (_detach_board(), sys.modules.update(saved)))
        self.config = importlib.import_module("board.config")
        self.quiet = importlib.import_module("board.quiet")
        self.store = importlib.import_module("board.store")
        self.selfupdate = importlib.import_module("board.selfupdate")
        self.web = importlib.import_module("board.web")
        self.store.state = self.store.load()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.web.H)
        self.port = int(self.srv.server_address[1])
        self.web.HOSTS = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        self.web.ORIGINS = {f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"}
        self.selfupdate.mark_start()
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_srv)

    def _stop_srv(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()

    def _request(self, method: str, path: str, *, host: str = "") -> tuple[int, bytes]:
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {"Host": host or f"127.0.0.1:{self.port}"}
            if method == "POST":
                headers["Origin"] = f"http://127.0.0.1:{self.port}"
            conn.request(method, path, body=b"{}" if method == "POST" else None, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_health_serves_loopback_without_cookie_and_blocks_evil_host(self) -> None:
        status, raw = self._request("GET", "/api/health?probe=1")
        self.assertEqual(status, 200)
        body = json.loads(raw.decode("utf-8"))
        self.assertTrue(body["ok"])
        self.assertEqual(body["dataDir"], self.data.name)
        self.assertEqual(body["selfUpdateMode"], "manual")
        self.assertFalse(body["saveProblem"])
        self.assertTrue(body["folder"])

        evil_status, _ = self._request("GET", "/api/health", host=f"evil.example:{self.port}")
        self.assertEqual(evil_status, 403)

        post_status, _ = self._request("POST", "/api/health")
        self.assertIn(post_status, (401, 403, 404))

    def test_health_works_in_canary_and_reports_restarting_503(self) -> None:
        old = self.store.CANARY
        self.store.CANARY = True
        self.addCleanup(setattr, self.store, "CANARY", old)
        status, raw = self._request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw.decode("utf-8"))["canary"])

        self.quiet.RESTARTING.set()
        self.addCleanup(self.quiet.RESTARTING.clear)
        st_503, raw_503 = self._request("GET", "/api/health")
        self.assertEqual(st_503, 503)
        self.assertEqual(json.loads(raw_503.decode("utf-8"))["error"], "restarting")

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_health_info_reports_branch_dirty_detached_and_non_git_folder(self) -> None:
        repo = self.data / "repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        (repo / "server.py").write_text("print('ok')\n", encoding="utf-8")
        _git(repo, "add", "server.py")
        _git(repo, "commit", "-q", "-m", "init")
        sha = _git(repo, "rev-parse", "HEAD")

        old_repo, old_start = self.selfupdate.REPO, self.selfupdate.START
        self.addCleanup(lambda: (setattr(self.selfupdate, "REPO", old_repo), setattr(self.selfupdate, "START", old_start)))
        self.selfupdate.REPO = repo
        self.selfupdate.mark_start()

        with patch.dict(os.environ, BOARD_PAGE_FROM_DISK="1"):
            clean = self.selfupdate.health_info()
        self.assertEqual(clean["running"], sha[:7])
        self.assertEqual(clean["folder"], sha[:7])
        self.assertEqual(clean["branch"], "main")
        self.assertFalse(clean["dirty"])
        self.assertTrue(clean["pageFromDisk"])

        # Untracked files do not mark the checkout dirty; tracked edits do.
        (repo / "scratch.txt").write_text("untracked\n", encoding="utf-8")
        self.assertFalse(self.selfupdate.health_info()["dirty"])
        (repo / "server.py").write_text("print('edited')\n", encoding="utf-8")
        self.assertTrue(self.selfupdate.health_info()["dirty"])
        _git(repo, "checkout", "--", "server.py")

        # Detached HEAD reports branch="HEAD".
        _git(repo, "checkout", "-q", "--detach", sha)
        detached = self.selfupdate.health_info()
        self.assertEqual(detached["branch"], "HEAD")
        self.assertEqual(detached["folder"], sha[:7])
        self.assertFalse(detached["dirty"])

        # A subdirectory without .git does not walk up into the parent git repo.
        nested_plain = repo / "plain-subdir"
        nested_plain.mkdir()
        self.selfupdate.REPO = nested_plain
        plain = self.selfupdate.health_info()
        self.assertEqual(plain["folder"], "")
        self.assertEqual(plain["branch"], "")
        self.assertFalse(plain["dirty"])


class DotenvParsingTests(unittest.TestCase):
    def test_parse_dotenv_handles_quotes_comments_export_and_windows_paths(self) -> None:
        raw = (
            "\ufeff# header comment\n"
            "BOARD_PORT=7821 # inline comment\n"
            "export BOARD_DATA=C:\\ai\\_experiments\\board-staging\\data\n"
            "BOARD_TITLE=\"Staging \\\"Board\\\"\"\n"
            "BOARD_LITERAL='C:\\keep\\literal # not comment'\n"
            "INVALID-KEY=ignored\n"
        )
        parsed = board_env.parse_dotenv(raw.lstrip("\ufeff"))
        self.assertEqual(parsed["BOARD_PORT"], "7821")
        self.assertEqual(parsed["BOARD_DATA"], r"C:\ai\_experiments\board-staging\data")
        self.assertEqual(parsed["BOARD_TITLE"], 'Staging "Board"')
        self.assertEqual(parsed["BOARD_LITERAL"], r"C:\keep\literal # not comment")
        self.assertNotIn("INVALID-KEY", parsed)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".env").write_text(raw, encoding="utf-8")
            loaded = board_env.load_dir_env(root)
            self.assertEqual(loaded["BOARD_PORT"], "7821")
            self.assertEqual(board_env.env_port(root), 7821)


@unittest.skipUnless(shutil.which("git"), "needs git")
class DualEnvironmentWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(_cleanup_dir, tmp)
        self.root = Path(tmp.name)
        self.origin = self.root / "origin.git"
        self.work = self.root / "work"
        self.main_dir = self.root / "main-board"
        self.staging_dir = self.root / "staging-board"

        _git(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        _git(self.root, "clone", "-q", str(self.origin), str(self.work))
        _git(self.work, "checkout", "-q", "-b", "main")
        (self.work / "server.py").write_text("print('ok')\n", encoding="utf-8")
        (self.work / "authority.example.md").write_text("# authority\n", encoding="utf-8")
        (self.work / "policy.example.json").write_text('{"preset": "balanced"}\n', encoding="utf-8")
        (self.work / "board-settings.example.json").write_text('{"agents": "claude"}\n', encoding="utf-8")
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", "initial commit")
        _git(self.work, "push", "-q", "origin", "main")
        _git(self.work, "checkout", "-q", "-b", "staging")
        _git(self.work, "push", "-q", "origin", "staging")
        _git(self.work, "checkout", "-q", "main")
        self.v1 = _git(self.work, "rev-parse", "HEAD")

        _git(self.root, "clone", "-q", "-b", "main", str(self.origin), str(self.main_dir))
        (self.main_dir / "data").mkdir(parents=True, exist_ok=True)
        (self.main_dir / "data" / "sentinel.txt").write_text("main-only", encoding="utf-8")
        (self.main_dir / ".env").write_text("BOARD_PORT=7820\nBOARD_DATA=./data\n", encoding="utf-8")

    def test_init_update_and_promote_keep_main_and_staging_isolated(self) -> None:
        staging_port = _free_port()
        with self.assertRaises(ValueError):
            board_env.init_staging(self.staging_dir, source=str(self.origin), source_dir=self.main_dir, port=0)
        with self.assertRaises(ValueError):
            board_env.init_staging(self.main_dir, source=str(self.origin), source_dir=self.main_dir, port=staging_port)
        with self.assertRaises(ValueError):
            board_env.init_staging(
                self.staging_dir,
                source=str(self.origin),
                source_dir=self.main_dir,
                port=7820,
            )

        info = board_env.init_staging(
            self.staging_dir,
            source=str(self.origin),
            source_dir=self.main_dir,
            port=staging_port,
        )
        self.assertEqual(info["port"], staging_port)
        self.assertEqual(info["branch"], "staging")
        self.assertEqual(_git(self.staging_dir, "symbolic-ref", "--short", "HEAD"), "staging")
        self.assertNotEqual(Path(info["dataDir"]).resolve(), (self.main_dir / "data").resolve())
        self.assertFalse((Path(info["dataDir"]) / "sentinel.txt").exists())

        staging_env = board_env.load_dir_env(self.staging_dir)
        self.assertEqual(staging_env["BOARD_PORT"], str(staging_port))
        self.assertEqual(staging_env["BOARD_NO_BROWSER"], "1")
        self.assertEqual(staging_env["BOARD_PAGE_FROM_DISK"], "1")
        staging_settings = json.loads((self.staging_dir / "board-settings.json").read_text(encoding="utf-8"))
        self.assertEqual(staging_settings["self_update"], {"mode": "auto", "branch": "staging"})

        # Re-running init_staging preserves explicit user edits to self_update.mode and self_update.branch.
        staging_settings["self_update"]["mode"] = "manual"
        staging_settings["self_update"]["branch"] = "staging"
        (self.staging_dir / "board-settings.json").write_text(json.dumps(staging_settings), encoding="utf-8")
        board_env.init_staging(self.staging_dir, source=str(self.origin), source_dir=self.main_dir, port=staging_port)
        preserved = json.loads((self.staging_dir / "board-settings.json").read_text(encoding="utf-8"))
        self.assertEqual(preserved["self_update"]["mode"], "manual")
        self.assertEqual(preserved["self_update"]["branch"], "staging")

        # Advance origin/staging with v2; update_staging brings staging to v2 while main stays at v1.
        _git(self.work, "checkout", "-q", "staging")
        (self.work / "server.py").write_text("print('v2')\n", encoding="utf-8")
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", "v2 on staging")
        _git(self.work, "push", "-q", "origin", "staging")
        v2 = _git(self.work, "rev-parse", "HEAD")

        with self.assertRaises(RuntimeError):
            board_env.update_staging(self.main_dir)

        upd = board_env.update_staging(self.staging_dir)
        self.assertEqual(upd["status"], "updated")
        self.assertEqual(upd["ref"], "origin/staging")
        self.assertEqual(upd["newHead"], v2)
        self.assertEqual(_git(self.staging_dir, "symbolic-ref", "--short", "HEAD"), "staging")
        self.assertEqual(_git(self.main_dir, "rev-parse", "HEAD"), self.v1)

        # Unpromoted staging commit (not yet on origin/main) is gated by promote unless allow_unpushed=True.
        with self.assertRaises(RuntimeError):
            board_env.promote(self.staging_dir, self.main_dir, restart=False)

        # Switching to a remote feature branch by short name and back to origin/staging works.
        _git(self.work, "checkout", "-q", "-b", "feat/ui-preview")
        (self.work / "server.py").write_text("print('feature')\n", encoding="utf-8")
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", "feature commit")
        _git(self.work, "push", "-q", "origin", "feat/ui-preview")
        feat_sha = _git(self.work, "rev-parse", "HEAD")

        upd_feat = board_env.update_staging(self.staging_dir, ref="feat/ui-preview")
        self.assertEqual(upd_feat["status"], "updated")
        self.assertEqual(upd_feat["newHead"], feat_sha)
        with self.assertRaises(RuntimeError):
            board_env.promote(self.staging_dir, self.main_dir, restart=False)

        upd_back = board_env.update_staging(self.staging_dir)
        self.assertEqual(upd_back["newHead"], v2)
        self.assertEqual(_git(self.staging_dir, "symbolic-ref", "--short", "HEAD"), "staging")

        # Dirty staging blocks update (without check_only) and promote, preserving local edits.
        (self.staging_dir / "server.py").write_text("print('local edit')\n", encoding="utf-8")
        self.assertEqual(board_env.update_staging(self.staging_dir, check_only=True)["status"], "dirty-preserved")
        with self.assertRaises(RuntimeError):
            board_env.update_staging(self.staging_dir, check_only=False)
        with self.assertRaises(RuntimeError):
            board_env.promote(self.staging_dir, self.main_dir)
        _git(self.staging_dir, "checkout", "--", "server.py")

        # Explicit staging -> main promotion lands v2 on origin/main, then promote fast-forwards Main cleanly.
        _git(self.work, "checkout", "-q", "main")
        _git(self.work, "merge", "--ff-only", "staging")
        _git(self.work, "push", "-q", "origin", "main")

        promo = board_env.promote(self.staging_dir, self.main_dir, restart=False)
        self.assertEqual(promo["status"], "promoted")
        self.assertEqual(promo["oldMain"], self.v1)
        self.assertEqual(promo["newMain"], v2)
        self.assertEqual(_git(self.main_dir, "rev-parse", "HEAD"), v2)
        self.assertEqual((self.main_dir / "data" / "sentinel.txt").read_text(encoding="utf-8"), "main-only")
        self.assertEqual(board_env.promote(self.staging_dir, self.main_dir, restart=False)["status"], "current")

        # Merge-commit staging -> main promotion on origin/main also fast-forwards Main to the promotion merge commit.
        _git(self.work, "checkout", "-q", "staging")
        (self.work / "server.py").write_text("print('v3-staging')\n", encoding="utf-8")
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-q", "-m", "v3 on staging")
        _git(self.work, "push", "-q", "origin", "staging")
        v3_staging = _git(self.work, "rev-parse", "HEAD")
        self.assertEqual(board_env.update_staging(self.staging_dir)["newHead"], v3_staging)
        with self.assertRaises(RuntimeError):
            board_env.promote(self.staging_dir, self.main_dir, restart=False)

        _git(self.work, "checkout", "-q", "main")
        _git(self.work, "merge", "--no-ff", "staging", "-m", "Promote staging to main")
        _git(self.work, "push", "-q", "origin", "main")
        v3_merge = _git(self.work, "rev-parse", "HEAD")
        promo_merge = board_env.promote(self.staging_dir, self.main_dir, restart=False)
        self.assertEqual(promo_merge["status"], "promoted")
        self.assertEqual(promo_merge["oldMain"], v2)
        self.assertEqual(promo_merge["newMain"], v3_merge)
        self.assertEqual(_git(self.main_dir, "rev-parse", "HEAD"), v3_merge)

    def test_promote_guards_and_syntax_rollback(self) -> None:
        staging_port = _free_port()
        board_env.init_staging(self.staging_dir, source=str(self.origin), source_dir=self.main_dir, port=staging_port)

        # Local unpushed commit in staging: rejected by default, accepted with allow_unpushed=True.
        (self.staging_dir / "server.py").write_text("print('local-only')\n", encoding="utf-8")
        _git(self.staging_dir, "add", "server.py")
        _git(self.staging_dir, "commit", "-q", "-m", "local only")
        local_sha = _git(self.staging_dir, "rev-parse", "HEAD")

        with self.assertRaises(RuntimeError):
            board_env.promote(self.staging_dir, self.main_dir, restart=False)
        promo = board_env.promote(self.staging_dir, self.main_dir, allow_unpushed=True, restart=False)
        self.assertEqual(promo["newMain"], local_sha)
        self.assertEqual(_git(self.main_dir, "rev-parse", "HEAD"), local_sha)

        # Broken Python syntax in staging commit rolls main back on promote failure.
        (self.staging_dir / "server.py").write_text("def broken(:\n", encoding="utf-8")
        _git(self.staging_dir, "add", "server.py")
        _git(self.staging_dir, "commit", "-q", "-m", "broken syntax")
        with self.assertRaises(RuntimeError):
            board_env.promote(self.staging_dir, self.main_dir, allow_unpushed=True, restart=False)
        self.assertEqual(_git(self.main_dir, "rev-parse", "HEAD"), local_sha)

        # Dirty main or wrong branch in main blocks promote.
        (self.main_dir / "server.py").write_text("print('dirty-main')\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            board_env.promote(self.staging_dir, self.main_dir, target=local_sha, allow_unpushed=True, restart=False)
        _git(self.main_dir, "checkout", "--", "server.py")

        _git(self.main_dir, "checkout", "-q", "-b", "other-branch")
        with self.assertRaises(RuntimeError):
            board_env.promote(self.staging_dir, self.main_dir, target=local_sha, allow_unpushed=True, restart=False)

    def test_start_rejects_uninitialized_dir_and_cli_status_outputs_json(self) -> None:
        missing = self.root / "not-initialized"
        with self.assertRaises(RuntimeError):
            board_env.start_env(missing, wait_s=1.0)
        self.assertFalse(missing.exists())

        test_port = _free_port()
        (self.main_dir / ".env").write_text(f"BOARD_PORT={test_port}\nBOARD_DATA=./data\n", encoding="utf-8")
        r = subprocess.run(
            [sys.executable, "-I", str(ROOT / "scripts" / "board_env.py"), "status", "--dir", str(self.main_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=15,
        )
        payload = json.loads(r.stdout)
        self.assertEqual(payload["port"], test_port)
        self.assertFalse(payload["running"])
        self.assertEqual(payload["git"]["head"], self.v1)
        self.assertEqual(payload["git"]["branch"], "main")

    def test_start_probe_and_stop_real_server_on_isolated_port(self) -> None:
        server_dir = self.root / "live-staging-probe"
        server_dir.mkdir(parents=True, exist_ok=True)
        for item in ROOT.iterdir():
            if item.is_file() and item.suffix in (".py", ".ts", ".json", ".md"):
                shutil.copy2(item, server_dir / item.name)
        for folder in ("board", "static", "prompts"):
            if (ROOT / folder).is_dir():
                shutil.copytree(ROOT / folder, server_dir / folder, ignore=shutil.ignore_patterns("__pycache__"))
        (server_dir / "deploy" / "vps").mkdir(parents=True)
        for item in (ROOT / "deploy" / "vps").glob("*.py"):  # policy.py reads the provider CLI's name from its adapter
            shutil.copy2(item, server_dir / "deploy" / "vps" / item.name)

        port = _free_port()
        data_dir = (server_dir / "data").resolve()
        (server_dir / ".env").write_text(
            f"BOARD_PORT={port}\nBOARD_DATA={data_dir}\nBOARD_NO_BROWSER=1\n"
            f"BOARD_SELF_UPDATE=0\nBOARD_CLEANUP=0\nBOARD_PAGE_FROM_DISK=1\n",
            encoding="utf-8",
        )
        self.addCleanup(board_env.stop_env, server_dir)
        started = board_env.start_env(server_dir, wait_s=20.0)
        self.assertEqual(started["status"], "started")
        self.assertEqual(started["rootStatus"], 200)
        self.assertEqual(started["health"]["port"], port)
        self.assertEqual(started["health"]["dataDir"], "data")
        self.assertTrue(started["health"]["pageFromDisk"])

        again = board_env.start_env(server_dir, wait_s=5.0)
        self.assertEqual(again["status"], "already-running")
        self.assertEqual(again["health"]["port"], port)

        st = board_env.status_env(server_dir)
        self.assertTrue(st["running"])
        self.assertEqual(st["health"]["port"], port)

        stopped = board_env.stop_env(server_dir)
        self.assertEqual(stopped["status"], "stopped")
        self.assertFalse(board_env.status_env(server_dir)["running"])
        self.assertEqual(board_env.stop_env(server_dir)["status"], "not-running")


if __name__ == "__main__":
    unittest.main()
