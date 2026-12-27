"""What the user or a supervisor dispatches by hand (/api/threads/new) into one of the user's production repositories is
still accepted: only the board's automatic paths stay out of them (tests/test_production_repos.py).
Run:  python -I tests/test_production_repos_manual.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-production-manual-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, decider, policy, runs, store, summaries, web
assert config.DATA == TMP / "data", "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None
agents.agents_engine = lambda: "codex"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)
REPO = "osnova-gmbh/cogit-saas-migrate"


class ManualDispatch(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": [], "orchEvents": {"pending": [], "sent": []}})
        store.procs.clear()
        self.started = []
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: self.started.append((tid, msg["text"]))),
                                (summaries, "summarize", lambda msg: None),
                                (store, "save_and_push", lambda *a, **k: None)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        self.addCleanup(setattr, policy, "FORCED", policy.FORCED)
        policy.FORCED = {"preset": "hands-off", "production_names": ["invoice processor", "cogit-saas-migrate", "ai_org"],
                         "own_orgs": ["osnova-gmbh"]}
        store.state["threads"]["ORCH"] = {"id": "ORCH", "title": "orch", "goal": "g", "cwd": str(TMP), "driver": "board",
                                          "status": "need", "run": "idle", "options": [], "needs": ""}
        self.repo = TMP / "cogit-saas-migrate"
        if not (self.repo / ".git").exists():
            self.repo.mkdir(exist_ok=True)
            subprocess.run(["git", *config.GIT_SAFE, "init", "-q"], cwd=self.repo, check=True, timeout=30)
            subprocess.run(["git", *config.GIT_SAFE, "remote", "add", "origin", f"https://github.com/{REPO}.git"],
                           cwd=self.repo, check=True, timeout=30)

    def test_a_supervisor_dispatch_into_a_production_repository_is_accepted(self):
        self.assertEqual(policy.repo_identity(str(self.repo)), REPO)
        self.assertTrue(policy.is_production_repo(REPO))
        code, out = _post("/api/threads/new", {"title": "fix the parser", "goal": "g", "cwd": str(self.repo),
                                               "first_message": "fix the parser", "size": "small"}, agent="ORCH")
        self.assertEqual(code, 200, out)
        t = store.state["threads"][out["thread"]]
        self.assertEqual(t["cwd"], str(self.repo.resolve()))
        self.assertTrue(any(m["thread"] == out["thread"] for m in store.state["messages"]))
        decisions = store.DECISIONS_LOG.read_text(encoding="utf-8") if store.DECISIONS_LOG.exists() else ""
        self.assertNotIn("production-skip", decisions)


if __name__ == "__main__":
    unittest.main()
