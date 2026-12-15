"""scripts/check_merge_losses.py: a pull request that takes out what other pull requests added is seen, one that explicitly declares
what it removes, or only adds and changes, is not.
Run:  python -I tests\\test_merge_losses.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = HERE / "scripts" / "check_merge_losses.py"


def lines(prefix, n):
    return "".join(f"{prefix} statement number {i} of the module\n" for i in range(n))


class Repo:
    def __init__(self, directory: pathlib.Path | None = None) -> None:
        self.dir = directory if directory is not None else pathlib.Path(tempfile.mkdtemp(prefix="board-merge-losses-"))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args, **kw):
        r = subprocess.run(["git", *args], cwd=self.dir, capture_output=True, text=True, check=True, **kw)
        return r.stdout.strip()

    def write(self, name, text):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")

    def commit(self, message, **files):
        for name, text in files.items():
            self.write(name.replace("__", "/"), text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def check(self, base="main", head="HEAD", body=""):
        r = subprocess.run([sys.executable, "-I", str(SCRIPT), base, head], cwd=self.dir, capture_output=True, text=True,
                           env={**os.environ, "PR_BODY": body}, check=False)
        return r.returncode, r.stdout


def older_main():
    """main with a module, a test file, then a branch that parted from it, then main gets a change worth 60 lines."""
    r = Repo()
    r.commit("start", store_py=lines("old", 30), test_store_py=lines("test", 10), other_py=lines("other", 20))
    r.git("checkout", "-q", "-b", "feature")
    r.git("checkout", "-q", "main")
    r.commit("the index", store_py=lines("old", 30) + lines("index", 60), test_index_py=lines("check", 40))
    r.git("checkout", "-q", "feature")
    return r


class Losses(unittest.TestCase):
    def test_a_branch_that_goes_back_to_an_older_copy_of_a_file_is_seen(self):
        r = older_main()
        r.commit("the feature", other_py=lines("other", 20) + lines("feature", 12))
        r.git("merge", "-q", "--no-edit", "main")
        # the merge is then 'resolved' with the older store.py and the new test deleted
        r.commit("fix up", store_py=lines("old", 30))
        r.git("rm", "-q", "test_index_py")
        r.git("commit", "-q", "-m", "tidy")
        code, out = r.check()
        self.assertEqual(code, 1, out)
        self.assertIn("store_py", out)
        self.assertIn("test_index_py", out)
        self.assertNotIn("other_py", out)

    def test_directives_in_commit_and_body_acknowledge_separate_removals(self):
        r = older_main()
        r.git("merge", "-q", "--no-edit", "main")
        r.commit("replace the index", store_py=lines("old", 30))
        r.git("rm", "-q", "test_index_py")
        r.git("commit", "-q", "-m", "drop test_index_py with it\n\nINTENTIONAL-REMOVAL: test_index_py")
        code, out = r.check(body="INTENTIONAL-REMOVAL: store_py — replace the index")
        self.assertEqual((code, out.strip()), (0, ""))

    def test_a_merge_that_takes_one_sides_file_is_seen_whatever_the_branch_ends_with(self):
        r = older_main()
        r.commit("the feature", store_py=lines("old", 30) + lines("feature", 20))      # both sides change store_py
        r.git("merge", "-q", "--no-edit", "-s", "ours", "main")                      # the merge keeps only this side
        code, out = r.check()
        self.assertEqual(code, 1, out)
        self.assertIn("merge", out)
        self.assertIn("store_py", out)
        self.assertIn("second parent", out)

    def test_a_pull_request_that_adds_changes_and_merges_main_is_not_seen(self):
        r = older_main()
        r.commit("the feature", other_py=lines("other", 20) + lines("feature", 40), new_py=lines("new", 30))
        r.git("merge", "-q", "--no-edit", "main")
        code, out = r.check()
        self.assertEqual((code, out.strip()), (0, ""))

    def test_a_rewrite_that_puts_back_what_it_takes_out_is_not_seen(self):
        r = Repo()
        r.commit("start", a_py=lines("a", 80))
        r.git("checkout", "-q", "-b", "feature")
        r.commit("rewrite", a_py=lines("new", 90))
        code, out = r.check()
        self.assertEqual((code, out.strip()), (0, ""))

    def test_a_small_removal_is_not_seen(self):
        r = Repo()
        r.commit("start", a_py=lines("a", 30), b_py=lines("b", 15))
        r.git("checkout", "-q", "-b", "feature")
        r.commit("tidy", a_py=lines("a", 12))
        r.git("rm", "-q", "b_py")
        r.git("commit", "-q", "-m", "drop it")
        code, out = r.check()
        self.assertEqual((code, out.strip()), (0, ""))


if __name__ == "__main__":
    unittest.main()
