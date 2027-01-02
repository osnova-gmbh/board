"""The per-user AppData layout (board/appdata.py, docs/appdata-layout.md): where the folders are on Linux, macOS and
Windows, that BOARD_DATA keeps its old meaning, and the first-run copy of a checkout's legacy data/ folder: real files,
a real SQLite database in WAL mode, a real lock held by another process, and fresh interpreters importing the board.
Run:  python -I tests/test_appdata.py
"""
import json
import os
import pathlib
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from board import appdata

LOCK_HOLDER = r"""
import sys, pathlib
f = open(pathlib.Path(sys.argv[1]) / "board.lock", "a+", encoding="utf-8")
if sys.platform == "win32":
    import msvcrt
    f.seek(0)
    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print("locked", flush=True)
sys.stdin.readline()
"""


def child_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_DOTENV="0", **extra)
    return env


def run_board_python(code: str, **env: str) -> dict:
    """A fresh interpreter that imports the board the way server.py does, printing one JSON line."""
    out = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(HERE)!r})\n{code}"],
                         capture_output=True, text=True, timeout=120, env=child_env(**env), cwd=str(HERE))
    if out.returncode != 0:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout.strip().splitlines()[-1])


class AppDataTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-appdata-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "checkout"
        self.legacy = self.repo / "data"
        self.root = self.tmp / "home" / ".board"
        self.env = {"BOARD_APPDATA": str(self.root)}

    def make_legacy(self) -> None:
        """A legacy data/ folder as a running board leaves it: a WAL-mode database with rows still in the WAL."""
        (self.legacy / "runtime").mkdir(parents=True)
        (self.legacy / "archive" / "2026").mkdir(parents=True)
        (self.legacy / "context").mkdir()
        (self.legacy / "runtime" / "hook.py").write_text("print('hook')\n", encoding="utf-8")
        (self.legacy / "archive" / "2026" / "t1.json").write_text('{"id": "t1"}\n', encoding="utf-8")
        (self.legacy / "usage.jsonl").write_text('{"tokens": 12}\n{"tokens": 30}\n', encoding="utf-8")
        (self.legacy / "context" / "index.md").write_text("# private index\n", encoding="utf-8")
        (self.legacy / "context" / "master-profile.md").write_text("# profile\n", encoding="utf-8")
        (self.legacy / "board.lock").write_text("", encoding="utf-8")
        self.db = sqlite3.connect(str(self.legacy / "board.db"))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA wal_autocheckpoint=0")
        self.db.execute("CREATE TABLE migration_probe (id TEXT PRIMARY KEY, title TEXT)")
        self.db.executemany("INSERT INTO migration_probe VALUES (?, ?)", [("t1", "first"), ("t2", "second")])
        self.db.commit()                                  # committed, but only in board.db-wal (no checkpoint)
        self.addCleanup(self.db.close)

    def legacy_snapshot(self) -> dict[str, bytes]:
        return {p.relative_to(self.legacy).as_posix(): p.read_bytes()
                for p in sorted(self.legacy.rglob("*")) if p.is_file() and p.name != appdata.LEGACY_NOTE and not p.name.endswith("-shm")}   # -shm: SQLite's shared-memory index, rewritten by any reader


class PlatformRoots(AppDataTest):
    def test_linux_and_macos_root_is_dot_board_in_home(self):
        for platform in ("linux", "darwin"):
            root = appdata.root_for(platform, {}, "/home/person")
            self.assertEqual(root.as_posix(), "/home/person/.board")
            self.assertEqual((root / "data" / "board.db").as_posix(), "/home/person/.board/data/board.db")

    def test_windows_root_is_appdata_board(self):
        root = appdata.root_for("win32", {"APPDATA": r"D:\Profiles\person\AppData\Roaming"}, r"D:\Profiles\person")
        self.assertEqual(str(root), r"D:\Profiles\person\AppData\Roaming\board")
        self.assertEqual(str(root / "context" / "index.md"), r"D:\Profiles\person\AppData\Roaming\board\context\index.md")

    def test_windows_without_appdata_falls_back_to_roaming_under_home(self):
        root = appdata.root_for("win32", {}, r"D:\Profiles\person")
        self.assertEqual(str(root), r"D:\Profiles\person\AppData\Roaming\board")

    def test_board_appdata_names_another_root_on_every_platform(self):
        self.assertEqual(appdata.root_for("linux", {"BOARD_APPDATA": "/srv/b"}, "/home/person").as_posix(), "/srv/b")
        self.assertEqual(str(appdata.root_for("win32", {"BOARD_APPDATA": r"E:\b", "APPDATA": r"C:\x"}, r"C:\h")), r"E:\b")

    def test_default_root_on_this_machine_uses_home(self):
        env = {"HOME": str(self.tmp), "USERPROFILE": str(self.tmp), "APPDATA": str(self.tmp / "Roaming")}
        expected = self.tmp / "Roaming" / "board" if sys.platform == "win32" else self.tmp / ".board"
        self.assertEqual(appdata.default_root(env), expected)


class Resolution(AppDataTest):
    def test_board_data_keeps_the_flat_legacy_layout(self):
        data = self.tmp / "vps" / "board-data"
        layout = appdata.resolve(self.repo, {"BOARD_DATA": str(data), **self.env})
        self.assertFalse(layout.hybrid)
        self.assertEqual((layout.data, layout.context), (data, data / "context"))

    def test_board_data_named_data_without_a_marker_stays_flat(self):
        data = self.tmp / "tests" / "data"
        self.assertFalse(appdata.resolve(self.repo, {"BOARD_DATA": str(data)}).hybrid)

    def test_board_data_pointing_into_a_marked_root_is_the_hybrid_layout(self):
        appdata.ensure(appdata.hybrid(self.root))
        layout = appdata.resolve(self.repo, {"BOARD_DATA": str(self.root / "data")})
        self.assertTrue(layout.hybrid)
        self.assertEqual(layout.context, self.root / "context")
        self.assertEqual(layout.threads, self.root / "threads")

    def test_fresh_checkout_uses_the_appdata_root(self):
        layout = appdata.resolve(self.repo, self.env)
        self.assertEqual((layout.hybrid, layout.data), (True, self.root / "data"))

    def test_unmigrated_legacy_folder_is_used_until_copied(self):
        self.make_legacy()
        layout = appdata.resolve(self.repo, self.env)
        self.assertEqual((layout.hybrid, layout.data), (False, self.legacy))

    def test_packaged_install_keeps_its_folder(self):
        pkg = self.tmp / "xdg" / "board"
        self.assertEqual(appdata.resolve(self.repo, self.env, packaged_data=pkg).data, pkg)

    def test_resolve_changes_nothing_on_disk(self):
        appdata.resolve(self.repo, self.env)
        self.assertFalse(self.root.exists())


class FirstRun(AppDataTest):
    def test_fresh_first_run_creates_the_layout_and_its_marker(self):
        layout = appdata.prepare(self.repo, self.env)
        for name in appdata.SUBDIRS:
            self.assertTrue((self.root / name).is_dir(), name)
        self.assertEqual(appdata.read_marker(self.root)["layout"], appdata.LAYOUT_VERSION)
        self.assertEqual(layout.data, self.root / "data")
        self.assertFalse(self.legacy.exists())

    def test_legacy_data_is_copied_verified_and_left_in_place(self):
        self.make_legacy()
        before = self.legacy_snapshot()
        layout = appdata.prepare(self.repo, self.env)
        self.assertTrue(layout.hybrid)
        self.assertEqual((self.root / "data" / "usage.jsonl").read_text(encoding="utf-8"), '{"tokens": 12}\n{"tokens": 30}\n')
        self.assertTrue((self.root / "data" / "runtime" / "hook.py").is_file())
        self.assertTrue((self.root / "data" / "archive" / "2026" / "t1.json").is_file())
        self.assertEqual((self.root / "context" / "index.md").read_text(encoding="utf-8"), "# private index\n")
        self.assertTrue((self.root / "context" / "master-profile.md").is_file())
        self.assertFalse((self.root / "data" / "context").exists())
        self.assertFalse((self.root / "data" / "board.lock").exists())      # a lock belongs to its own folder
        self.assertFalse((self.root / "data" / "board.db-wal").exists())    # folded into the copy
        copy = sqlite3.connect(str(self.root / "data" / "board.db"))
        try:
            self.assertEqual(copy.execute("SELECT id, title FROM migration_probe ORDER BY id").fetchall(),
                             [("t1", "first"), ("t2", "second")])
        finally:
            copy.close()
        self.assertEqual(self.legacy_snapshot(), before)                      # nothing deleted or changed
        self.assertIn(str(self.root), (self.legacy / appdata.LEGACY_NOTE).read_text(encoding="utf-8"))
        marker = appdata.read_marker(self.root)
        self.assertEqual(pathlib.Path(marker["migrated_from"]), self.legacy)
        self.assertEqual(appdata.checkout_data(self.repo, self.env), self.root / "data")

    def test_second_run_never_copies_again(self):
        self.make_legacy()
        appdata.prepare(self.repo, self.env)
        (self.root / "data" / "usage.jsonl").write_text("newer\n", encoding="utf-8")
        (self.legacy / "usage.jsonl").write_text("older edit\n", encoding="utf-8")
        layout = appdata.prepare(self.repo, self.env)
        self.assertEqual(layout.data, self.root / "data")
        self.assertEqual((self.root / "data" / "usage.jsonl").read_text(encoding="utf-8"), "newer\n")

    def test_a_board_still_running_on_the_legacy_folder_blocks_the_copy(self):
        self.make_legacy()
        holder = subprocess.Popen([sys.executable, "-I", "-c", LOCK_HOLDER, str(self.legacy)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            self.assertTrue(appdata.legacy_locked(self.legacy))
            layout = appdata.prepare(self.repo, self.env)
            self.assertEqual((layout.hybrid, layout.data), (False, self.legacy))
            self.assertFalse(appdata.is_hybrid_root(self.root))
            self.assertFalse((self.root / "data" / "board.db").exists())
        finally:
            holder.stdin.close()
            holder.wait(timeout=30)
            holder.stdout.close()
        self.assertFalse(appdata.legacy_locked(self.legacy))
        self.assertTrue(appdata.prepare(self.repo, self.env).hybrid)         # the next start copies it

    def test_data_already_in_the_root_is_never_merged_into(self):
        self.make_legacy()
        (self.root / "data").mkdir(parents=True)
        (self.root / "data" / "board.db").write_bytes(b"someone else's")
        result = appdata.migrate(self.legacy, self.root)
        self.assertEqual(result, {"migrated": False, "reason": "root-not-empty"})
        self.assertEqual((self.root / "data" / "board.db").read_bytes(), b"someone else's")
        self.assertEqual(appdata.prepare(self.repo, self.env).data, self.legacy)

    def test_board_data_set_means_no_copy_at_all(self):
        self.make_legacy()
        data = self.tmp / "isolated"
        layout = appdata.prepare(self.repo, {"BOARD_DATA": str(data), **self.env})
        self.assertEqual((layout.hybrid, layout.data), (False, data))
        self.assertFalse(self.root.exists())
        self.assertFalse(data.exists())                                      # the board makes its own folder

    def test_a_corrupt_database_stops_the_copy_and_keeps_legacy(self):
        self.legacy.mkdir(parents=True)
        (self.legacy / "board.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 200)
        layout = appdata.prepare(self.repo, self.env)
        self.assertEqual(layout.data, self.legacy)
        self.assertFalse(appdata.is_hybrid_root(self.root))


class ConfigInAFreshProcess(AppDataTest):
    def test_config_and_context_layer_follow_the_hybrid_layout(self):
        appdata.ensure(appdata.hybrid(self.root))
        got = run_board_python(
            "import json; from board import config, context_layer\n"
            "print(json.dumps({'data': str(config.DATA), 'context': str(config.CONTEXT_DIR),"
            " 'profiles': str(config.PROFILES_DIR), 'threads': str(config.THREADS_DIR),"
            " 'index': str(context_layer.default_path())}))",
            BOARD_DATA=str(self.root / "data"))
        self.assertEqual(pathlib.Path(got["data"]), self.root / "data")
        self.assertEqual(pathlib.Path(got["context"]), self.root / "context")
        self.assertEqual(pathlib.Path(got["profiles"]), self.root / "profiles")
        self.assertEqual(pathlib.Path(got["threads"]), self.root / "threads")
        self.assertEqual(pathlib.Path(got["index"]), self.root / "context" / "index.md")

    def test_config_with_a_plain_board_data_is_unchanged(self):
        data = self.tmp / "plain"
        got = run_board_python(
            "import json; from board import config, context_layer\n"
            "print(json.dumps({'data': str(config.DATA), 'index': str(context_layer.default_path())}))",
            BOARD_DATA=str(data), BOARD_APPDATA=str(self.root))
        self.assertEqual(pathlib.Path(got["data"]), data)
        self.assertEqual(pathlib.Path(got["index"]), data / "context" / "index.md")
        self.assertFalse(self.root.exists())

    def test_agents_cannot_write_into_the_hybrid_context_folder(self):
        appdata.ensure(appdata.hybrid(self.root))
        work = self.tmp / "work"
        work.mkdir()
        got = run_board_python(
            "import json; from board import policy\n"
            f"v = policy.file_verdict('Write', {{'file_path': {str(self.root / 'context' / 'index.md')!r}}}, {str(work)!r})\n"
            "print(json.dumps({'decision': v.action}))",
            BOARD_DATA=str(self.root / "data"), BOARD_POLICY="balanced")
        self.assertEqual(got["decision"], "refuse")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def board_checkout(dst: pathlib.Path) -> pathlib.Path:
    """A real copy of the board's code, so server.py runs with dst as its checkout (dst/data, dst/.env)."""
    dst.mkdir(parents=True, exist_ok=True)
    for src in HERE.iterdir():
        if src.is_file() and src.suffix in (".py", ".json", ".md") and src.name not in (
                "board-settings.json", "policy.json", "authority.md"):
            shutil.copy2(src, dst / src.name)
    for folder in ("board", "static", "prompts"):
        shutil.copytree(HERE / folder, dst / folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (dst / "deploy" / "vps").mkdir(parents=True)
    for src in (HERE / "deploy" / "vps").glob("*.py"):
        shutil.copy2(src, dst / "deploy" / "vps" / src.name)
    return dst


class ServerStart(AppDataTest):
    """server.py itself, started the way the user starts it, in a copied checkout with a fake home folder."""

    def start(self, checkout: pathlib.Path, port: int) -> subprocess.Popen:
        home = self.tmp / "home"
        home.mkdir(exist_ok=True)
        env = child_env(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "AppData" / "Roaming"),
                        BOARD_PORT=str(port), BOARD_NO_BROWSER="1", BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0",
                        BOARD_SETTINGS=str(self.tmp / "settings.json"))
        env.pop("BOARD_DOTENV")                           # the checkout's .env is read, as on a real start
        log = open(self.tmp / f"server-{port}.log", "wb")
        self.addCleanup(log.close)
        proc = subprocess.Popen([sys.executable, "-I", "server.py"], cwd=str(checkout), env=env, stdout=log, stderr=log)
        self.addCleanup(self.stop, proc)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                    if r.status == 200:
                        return proc
            except OSError:
                time.sleep(0.2)
        raise AssertionError((self.tmp / f"server-{port}.log").read_text(errors="replace"))

    @staticmethod
    def stop(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=15)

    def home_root(self) -> pathlib.Path:
        home = self.tmp / "home"
        return home / "AppData" / "Roaming" / "board" if sys.platform == "win32" else home / ".board"

    def test_first_start_copies_legacy_data_and_runs_from_the_appdata_folder(self):
        self.repo = board_checkout(self.tmp / "checkout")
        self.legacy = self.repo / "data"
        self.make_legacy()
        self.db.close()
        root = self.home_root()
        proc = self.start(self.repo, free_port())
        self.assertTrue(appdata.is_hybrid_root(root))
        self.assertTrue(appdata.legacy_locked(root / "data"))             # the running board holds the new folder
        self.assertFalse(appdata.legacy_locked(self.legacy))
        self.assertEqual((root / "context" / "index.md").read_text(encoding="utf-8"), "# private index\n")
        self.assertTrue((self.legacy / appdata.LEGACY_NOTE).is_file())
        self.assertTrue((self.legacy / "usage.jsonl").is_file())          # kept
        self.stop(proc)
        proc = self.start(self.repo, free_port())                         # a second start: same folder, no new copy
        self.assertTrue(appdata.legacy_locked(root / "data"))
        self.assertEqual(appdata.read_marker(root)["files"], len(appdata._plan(self.legacy)))

    def test_board_data_in_the_checkout_env_wins_over_the_appdata_folder(self):
        self.repo = board_checkout(self.tmp / "checkout")
        data = self.tmp / "staging-data"
        (self.repo / ".env").write_text(f"BOARD_DATA={data}\n", encoding="utf-8")
        self.start(self.repo, free_port())
        self.assertTrue(appdata.legacy_locked(data))
        self.assertFalse(self.home_root().exists())


class ThreadIndex(AppDataTest):
    def test_threads_are_uuid_folders_with_a_date_index(self):
        threads = self.root / "threads"
        a, b, c = ("0f8e9a52-1c1b-4d3e-9a0c-6f0c2b7d1e11", "5b1c3d2e-7f4a-4b8c-9d0e-1f2a3b4c5d6e",
                   "9c8b7a6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d")
        appdata.record_thread(threads, a, "2026-12-31")
        appdata.record_thread(threads, b, "2027-01-01T09:00:00Z")
        appdata.record_thread(threads, c, 1798848000.0)               # 2027-01-02 00:00 UTC
        appdata.record_thread(threads, b, "2027-01-01")               # idempotent
        self.assertTrue((threads / a).is_dir())
        index = json.loads((threads / appdata.DATE_INDEX).read_text(encoding="utf-8"))
        self.assertEqual(index, {"2026-12-31": [a], "2027-01-01": [b], "2027-01-02": [c]})
        self.assertEqual(appdata.threads_between(threads, "2027-01-01"), [b])
        self.assertEqual(appdata.threads_between(threads, "2026-12-01", "2027-01-01"), [a, b])
        (threads / appdata.DATE_INDEX).unlink()
        rebuilt = appdata.rebuild_date_index(threads)
        self.assertEqual(sorted(t for day in rebuilt.values() for t in day), sorted([a, b, c]))

    def test_thread_ids_cannot_leave_the_threads_folder(self):
        for bad in ("", "..", "../x", r"..\x", "a/b", "C:x", " pad"):
            with self.assertRaises(ValueError, msg=bad):
                appdata.thread_dir(self.root / "threads", bad)


if __name__ == "__main__":
    unittest.main()
