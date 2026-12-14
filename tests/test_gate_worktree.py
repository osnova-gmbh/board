"""The review gate measures the worktree the thread's latest work happened in (reviewgate.worked_worktree).

14 Dec: a security review measured .worktrees/queue-card for a thread whose latest work was in .worktrees/ci-watch.
The gate took the worktree named last anywhere in the thread's messages; the run's own report named neither, and the
messages last named queue-card only to say it stays unused. Now the thread's own tool calls in its newest runs say
where it worked; the words count only when no run touched any worktree.
Run:  python -I tests\\test_gate_worktree.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

# resolved: on Windows runners the temp folder is C:/Users/RUNNER~1/..., and the gate names a worktree by its long path
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-gate-wt-")).resolve()
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, reviewgate, store
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=ENV)


REPO = TMP / "repo"
REPO.mkdir()
git(REPO, "init", "-q", "-b", "main")
(REPO / "a.py").write_text("x = 1\n", encoding="utf-8")
git(REPO, "add", "a.py")
git(REPO, "commit", "-q", "-m", "start")
WT = {}
for name, branch in (("ci-watch", "fix/forks-quoted"), ("queue-card", "fix/queue-and-card"), ("ci-watch2", "fix/other")):
    WT[name] = (REPO / ".worktrees" / name).as_posix()
    git(REPO, "worktree", "add", "-q", "-b", branch, WT[name], "main")
    (pathlib.Path(WT[name]) / f"{name}.py").write_text("y = 2\n", encoding="utf-8")   # each has a change of its own
win = lambda p: p.replace("/", "\\")


def tool_use(name, **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "x", "name": name, "input": inp}]}}


def prose(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


class WorkedWorktree(unittest.TestCase):
    def setUp(self):
        self.logs = TMP / "data" / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        for f in self.logs.glob("*.jsonl"):
            f.unlink()
        self.addCleanup(setattr, config, "LOGS", config.LOGS)
        config.LOGS = self.logs
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        self.n = 0
        # what the thread's messages say: its worktree first, then the other one, named last, only to leave it alone
        self.t = {"id": "T1", "cwd": str(REPO), "created": "2026-12-13T00:00:00Z"}
        store.state["threads"]["T1"] = self.t
        store.state["messages"] += [
            {"id": "m1", "thread": "T1", "state": "answered", "at": "2026-12-13T00:00:00Z",
             "text": f"Work in {WT['ci-watch']} on fix/forks-quoted.", "answer": "Started.\nDONE: x"},
            {"id": "m2", "thread": "T1", "state": "answered", "at": "2026-12-13T01:00:00Z",
             "text": "Leave the branch fix/queue-and-card and the .worktrees/queue-card worktree where they are.",
             "answer": "My unused .worktrees/queue-card worktree stays.\nDONE: fixed the forks\nLEFT: nothing"}]

    def run_log(self, *events):
        self.n += 1
        f = self.logs / f"T1-run{self.n}.jsonl"
        f.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        t = time.time() - 100 + self.n
        os.utime(f, (t, t))
        return f

    def assertSamePath(self, got, want):
        """One folder, however Windows spells it: git prints C:/Users/runneradmin/... where the temp folder reads
        C:/Users/RUNNER~1/... (a short 8.3 name); realpath gives both their long form."""
        def norm(x):
            return os.path.normcase(os.path.realpath(str(x))) if x else x
        self.assertEqual(norm(got), norm(want))

    def measured(self):
        return reviewgate.work_of("T1", self.t).get("where")

    def test_the_old_rule_takes_the_worktree_named_last(self):
        texts, _ = reviewgate.thread_texts("T1")
        self.assertSamePath(reviewgate.named_worktree(str(REPO), texts)[0], WT["queue-card"])

    def test_the_worktree_the_latest_run_edited_in_is_measured(self):
        self.run_log(tool_use("Bash", command=f"cd {WT['ci-watch']} && git status"),
                     tool_use("Edit", file_path=win(WT["ci-watch"]) + "\\board\\ciwatch.py", old_string="a", new_string="b"),
                     prose("the .worktrees/queue-card worktree stays where it is"))    # words in a run count for nothing
        self.assertSamePath(self.measured(), WT["ci-watch"])

    def test_a_run_that_only_reported_is_passed_over_for_the_run_that_worked(self):
        self.run_log(tool_use("Write", file_path=WT["ci-watch"] + "/tests/test_x.py", content="z"))
        self.run_log(tool_use("Bash", command=f"git -C {REPO.as_posix()} log -1"))         # read-only, no worktree
        self.assertSamePath(self.measured(), WT["ci-watch"])

    def test_edits_outweigh_a_look_at_another_worktree(self):
        self.run_log(tool_use("Bash", command=f"cd {WT['queue-card']} && git log -1"),
                     tool_use("Bash", command=f"cd {WT['queue-card']} && git status"),
                     tool_use("Edit", file_path=WT["ci-watch"] + "/board/ciwatch.py", old_string="a", new_string="b"))
        self.assertSamePath(self.measured(), WT["ci-watch"])

    def test_a_longer_name_that_starts_the_same_is_another_worktree(self):
        self.run_log(tool_use("Bash", command=f"cd {WT['ci-watch2']} && python -I tests/x.py"))
        self.assertSamePath(self.measured(), WT["ci-watch2"])

    def test_a_codex_run_counts_too(self):
        self.run_log({"type": "item.started", "item": {"id": "c1", "type": "command_execution",
                                                       "command": f"git -C {WT['ci-watch']} diff"}})
        self.assertSamePath(self.measured(), WT["ci-watch"])

    def test_the_log_the_threads_row_names_comes_first(self):
        older = self.run_log(tool_use("Edit", file_path=WT["ci-watch"] + "/a.py", old_string="a", new_string="b"))
        self.run_log(tool_use("Edit", file_path=WT["queue-card"] + "/a.py", old_string="a", new_string="b"))
        self.t["log"] = str(older)
        self.assertSamePath(self.measured(), WT["ci-watch"])

    def test_without_a_run_in_any_worktree_the_words_decide_as_before(self):
        self.run_log(tool_use("Read", file_path=str(REPO / "a.py")))
        self.assertSamePath(self.measured(), WT["queue-card"])


if __name__ == "__main__":
    unittest.main()
