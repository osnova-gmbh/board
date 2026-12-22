"""A thread names a local folder, or a GitHub repository, or nothing (POST /api/threads/new): with nothing it gets its own
scratch folder under the board's data folder; a cloud thread with only "repo" gets that repository and no clone; a local
thread with only "repo" works in a clone made in the data folder; a folder that does not exist is refused; closing the
thread lets the cleanup remove the folder the board made. Real HTTP, real git, no agent is started.
Run:  python -I tests/test_thread_without_folder.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-no-folder-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ.pop("BOARD_WORK", None)        # the work folder follows the data folder: TMP/data-work
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, cleanup, config, policy, runs, store, web
assert config.DATA == TMP / "data", "tests must never touch the real data folder"
assert config.WORK == TMP / "data-work"
config.DATA.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

# "GitHub" for this file: a bare repository on disk that git reaches through the address rewrite below, so the board
# clones https://github.com/example-org/app exactly as it would from the network
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
SOURCE = TMP / "hub" / "example-org" / "app"
SOURCE.parent.mkdir(parents=True)
seed = TMP / "seed"
subprocess.run([*GIT, "init", "-q", "-b", "main", str(seed)], check=True)
(seed / "README.md").write_text("the app\n", encoding="utf-8")
subprocess.run([*GIT, "-C", str(seed), "add", "."], check=True)
subprocess.run([*GIT, "-C", str(seed), "commit", "-q", "-m", "first"], check=True)
subprocess.run([*GIT, "clone", "-q", "--bare", str(seed), str(SOURCE)], check=True)
os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.file://{TMP / 'hub'}/.insteadOf",
                  GIT_CONFIG_VALUE_0="https://github.com/")

_post = real_post.poster(web)
SCRATCH, CLONES = config.WORK / "scratch", config.WORK / "clones"


class NoFolder(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        self.started = []
        for folder in (SCRATCH, CLONES):
            cleanup.rmtree(folder) if folder.exists() else None
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append(tid)),
                                (agents, "engine_missing", lambda e: "")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)

    def new(self, agent="T99", code=200, **kw):
        body = {"title": "look into it", "goal": "an answer", "first_message": "Find out.", "engine": "claude",
                "size": "small", "cloud": False, **kw}
        got, out = _post("/api/threads/new", body, agent=agent)
        self.assertEqual(got, code, out)
        return out if code != 200 else store.state["threads"][out["thread"]]

    def close(self, tid):
        got, out = _post("/api/status", {"thread": tid, "status": "done", "by": "you"})
        self.assertEqual(got, 200, out)

    def test_a_brief_with_no_folder_gets_a_scratch_folder_and_runs(self):
        t = self.new()
        folder = pathlib.Path(t["cwd"])
        self.assertEqual(folder, SCRATCH / t["id"])
        self.assertTrue(folder.is_dir())
        self.assertEqual(list(folder.iterdir()), [])
        self.assertEqual(t["scratch"], {"path": str(folder), "kind": "scratch"})
        self.assertNotIn("cloud", t)
        self.assertEqual(self.started, [t["id"]])

    def test_two_threads_get_two_folders(self):
        a, b = self.new(), self.new()
        self.assertNotEqual(a["cwd"], b["cwd"])

    def test_a_cloud_brief_with_only_a_repository_starts_with_it_and_no_clone(self):
        t = self.new(agent="ORCH", cloud=True, repo="example-org/app")
        self.assertTrue(t["cloud"])
        self.assertEqual(t["cloudRepos"], ["https://github.com/example-org/app"])
        self.assertEqual(t["scratch"]["kind"], "scratch")          # an empty folder, never a copy of the repository
        self.assertEqual(list(pathlib.Path(t["cwd"]).iterdir()), [])
        self.assertFalse(CLONES.exists() and any(CLONES.iterdir()))
        self.assertEqual(self.started, [t["id"]])

    def test_a_local_brief_with_only_a_repository_works_in_a_clone_in_the_work_folder(self):
        t = self.new(repo="https://github.com/example-org/app")
        folder = pathlib.Path(t["cwd"])
        self.assertEqual(folder.parent.parent, CLONES)
        self.assertEqual(folder.name, "app")
        self.assertEqual((folder / "README.md").read_text(encoding="utf-8"), "the app\n")
        self.assertEqual(t["scratch"], {"path": str(folder.parent), "kind": "clone"})
        self.assertNotIn("cloud", t)
        self.assertEqual(self.started, [t["id"]])

    def test_a_folder_that_does_not_exist_is_still_refused(self):
        out = self.new(code=400, cwd=str(TMP / "nowhere"))
        self.assertIn("existing folder", out["error"])
        self.assertEqual(store.state["threads"], {})

    def test_a_folder_that_exists_is_used_as_before(self):
        t = self.new(cwd=str(TMP))
        self.assertEqual(t["cwd"], str(TMP))
        self.assertNotIn("scratch", t)

    def test_what_cannot_work_is_refused_before_anything_is_made(self):
        self.assertIn("not both", self.new(code=400, cwd=str(TMP), repo="example-org/app")["error"])
        self.assertIn("GitHub repository", self.new(code=400, repo="not a repo")["error"])
        self.assertIn("needs a GitHub repository", self.new(agent="ORCH", code=400, cloud=True)["error"])
        self.assertIn("could not clone", self.new(code=400, repo="example-org/missing")["error"])
        self.assertEqual(store.state["threads"], {})
        self.assertFalse(CLONES.exists() and any(CLONES.iterdir()))        # the failed clone left nothing behind

    def test_closing_a_scratch_thread_lets_the_cleanup_remove_its_folder(self):
        t = self.new()
        folder = pathlib.Path(t["cwd"])
        (folder / "notes.txt").write_text("x", encoding="utf-8")
        cleanup.run_once(root=TMP / "no-temp-folders", include_storage=False)
        self.assertTrue(folder.is_dir(), "a thread that is not closed keeps its folder")
        self.close(t["id"])
        self.assertFalse(folder.exists())
        self.assertTrue(store.state["threads"][t["id"]]["scratch"]["removed"])
        self.assertTrue(SCRATCH.is_dir())

    def test_the_hourly_cleanup_removes_the_folder_of_a_thread_closed_earlier(self):
        t = self.new()
        folder = pathlib.Path(t["cwd"])
        store.state["threads"][t["id"]]["status"] = "done"           # closed while the board was not looking
        cleanup.run_once(root=TMP / "no-temp-folders", include_storage=False)
        self.assertFalse(folder.exists())

    def test_a_clone_with_unpublished_work_stays_and_a_clean_one_goes(self):
        kept, clean = self.new(repo="example-org/app"), self.new(repo="example-org/app")
        work = pathlib.Path(kept["cwd"])
        (work / "new.txt").write_text("not pushed", encoding="utf-8")
        self.close(kept["id"])
        self.close(clean["id"])
        self.assertTrue((work / "new.txt").is_file())
        self.assertFalse(pathlib.Path(clean["cwd"]).exists())
        self.assertFalse(pathlib.Path(clean["scratch"]["path"]).exists())

    def test_reopening_a_closed_thread_gives_it_its_folder_again(self):
        t = self.new()
        self.close(t["id"])
        self.assertFalse(pathlib.Path(t["cwd"]).exists())
        got, out = _post("/api/status", {"thread": t["id"], "status": "need"})
        self.assertEqual(got, 200, out)
        self.assertTrue(pathlib.Path(t["cwd"]).is_dir())
        self.assertNotIn("removed", store.state["threads"][t["id"]]["scratch"])

    def test_the_cleanup_removes_only_what_the_board_made(self):
        mine = TMP / "mine"
        mine.mkdir()
        t = self.new()
        store.state["threads"][t["id"]]["scratch"]["path"] = str(mine)    # a record that points outside the work folder
        self.close(t["id"])
        self.assertTrue(mine.is_dir())

    def test_a_scratch_folder_made_inside_the_data_folder_before_is_still_removed(self):
        t = self.new()
        old = config.DATA / "scratch" / t["id"]                   # where a thread dispatched before the work folder has it
        old.mkdir(parents=True)
        store.state["threads"][t["id"]].update(cwd=str(old), scratch={"path": str(old), "kind": "scratch"})
        self.close(t["id"])
        self.assertFalse(old.exists())


def _claude_denies(path: pathlib.Path) -> list[str]:
    """The Edit deny rules the board gives a Claude run (agents.edit_rules) that cover this file. A rule is
    Edit(/<absolute path>[/**]) or a //**/ pattern; Claude's own matching for these is a path prefix or the exact file."""
    target = path.resolve().as_posix()
    hits = []
    for rule in agents.edit_rules()["deny"]:
        pat = rule[len("Edit(/"):-1]
        if pat.startswith("/**/"):
            if target.endswith("/" + pat[4:].rstrip("*").rstrip("/")) or ("/" + pat[4:].rstrip("*")) in target + "/":
                hits.append(rule)
        elif pat.endswith("/**"):
            if (target + "/").startswith(pat[:-2]):
                hits.append(rule)
        elif "*" not in pat and target == pat:
            hits.append(rule)
    return hits


class AgentsMayWorkThere(unittest.TestCase):
    """The folder the board makes is one its agents may write in: the board's own file gate (policy.file_verdict, which
    every engine's tool calls go through) allows a Write there, and none of the deny rules a Claude run gets covers it.
    The data folder itself stays closed to them. The file is then really written and the cleanup rules hold."""
    setUp = NoFolder.setUp
    new = NoFolder.new
    close = NoFolder.close

    def assert_writable(self, folder: pathlib.Path):
        target = folder / "note.txt"
        self.assertFalse(folder.resolve().is_relative_to(config.DATA.resolve()), folder)
        self.assertEqual(policy.file_verdict("Write", {"file_path": str(target)}, str(folder), str(config.DATA)).action,
                         "allow")
        self.assertEqual(_claude_denies(target), [])
        target.write_text("hello\n", encoding="utf-8")
        self.assertEqual(target.read_text(encoding="utf-8"), "hello\n")

    def test_the_data_folder_stays_closed_to_agents(self):
        inside = config.DATA / "scratch" / "T1" / "note.txt"
        self.assertEqual(policy.file_verdict("Write", {"file_path": str(inside)}, str(inside.parent),
                                             str(config.DATA)).action, "refuse")
        self.assertTrue(_claude_denies(inside))

    def test_an_agent_may_write_in_its_scratch_folder_and_closing_removes_it(self):
        t = self.new()
        folder = pathlib.Path(t["cwd"])
        self.assert_writable(folder)
        self.close(t["id"])
        self.assertFalse(folder.exists())

    def test_an_agent_may_write_in_its_clone_and_the_unpublished_file_keeps_it(self):
        t = self.new(repo="example-org/app")
        work = pathlib.Path(t["cwd"])
        self.assert_writable(work)
        self.close(t["id"])
        self.assertTrue((work / "note.txt").is_file(), "a clone with a file that exists nowhere else stays")


if __name__ == "__main__":
    unittest.main()
