"""A thread parks with a LEFT list: the orchestrator sees who already works in the same repository, hands an owned item
to its owner instead of starting a copy, and an item nobody owns still becomes a thread whose pull request goes to
staging. Rebuilt from 22 Dec: T2035's LEFT list led to T2108 (a skills sync whose pull request went straight into main)
and T2109 (a client pin), while T2115 and another worker already had that work.
Run:  python -I tests/test_followup_no_copies.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-followup-copies-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, events, ghcalls, orch, runs, store, web
assert config.DATA == TMP / "data", "tests must never touch the real data folder"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

post = real_post.poster(web)
REPO = "osnova-gmbh/skills"
LEFT = ("sync the board skills into the skills repository; pin the client to the current release; "
        "add the changelog entry for the skills sync")


def git(cwd, *args):
    subprocess.run(["git", *config.GIT_SAFE, "-C", str(cwd), *args], check=True, capture_output=True, text=True)


def clone(name, *, staging):
    """A folder that is a clone of github.com/<REPO>, with origin/staging when the repository has one."""
    path = TMP / name
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "init")
    git(path, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
    if staging:
        git(path, "update-ref", "refs/remotes/origin/staging", "HEAD")
    return str(path)


CWD = clone("skills", staging=True)
OPEN_PRS = [
    {"number": 41, "title": "Pin the client to 2.4", "headRefName": "pin-client", "baseRefName": "staging",
     "author": {"login": "board-worker"}},
    {"number": 42, "title": "Docs: skills index", "headRefName": "docs-index", "baseRefName": "main",
     "author": {"login": "someone-else"}},
]


def decisions(kind):
    path = pathlib.Path(store.DECISIONS_LOG)
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()] if path.exists() else []
    return [r for r in rows if r.get("decision") == kind]


class FollowUpNoCopies(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        th = {
            "ORCH": {"id": "ORCH", "title": "orchestrator", "goal": "g", "status": "working", "run": "idle",
                     "cwd": CWD, "driver": "board"},
            "T2035": {"id": "T2035", "title": "board skills and client follow-through", "status": "waiting",
                      "run": "idle", "cwd": CWD, "driver": "board", "left": LEFT, "needs": "nothing",
                      "parked": {"on": "orchestrator", "why": "its LEFT list is work for other threads",
                                 "note": LEFT}},
            "T2115": {"id": "T2115", "title": "skills sync", "goal": "sync the board skills into the skills repository",
                      "status": "working", "run": "running", "cwd": CWD, "driver": "board"},
            "T2116": {"id": "T2116", "title": "client pin", "goal": "pin the client to the current release",
                      "status": "waiting", "run": "idle", "cwd": CWD, "driver": "board",
                      "pr": {"repo": REPO, "number": 41, "branch": "pin-client", "state": "OPEN"}},
        }
        msgs = [
            {"id": "m2035", "thread": "T2035", "principal": "orchestrator", "text": "board skills", "state": "answered",
             "at": store.now(), "answer": f"DONE: skills checked\nLEFT: {LEFT}\nNEEDS YOU: nothing\nGOAL REACHED: no"},
            {"id": "m2115", "thread": "T2115", "principal": "supervisor:claude-desktop", "text": "skills sync",
             "state": "running", "at": store.now()},
            {"id": "m2116", "thread": "T2116", "principal": "supervisor:claude-desktop", "text": "client pin",
             "state": "answered", "at": store.now(), "answer": "PR #41 open"},
        ]
        store.state.update({"threads": th, "messages": msgs, "permissions": []})
        self.started, self.gh = [], []

        def runner(args, cwd, timeout):
            self.gh.append(args)
            if args[:2] == ["pr", "list"] and args[args.index("-R") + 1] == REPO:
                return 0, json.dumps(OPEN_PRS), ""
            return 1, "", "not found"
        for mod, name, fn in ((store, "save_and_push", lambda *a, **k: None),
                              (runs, "start_run", lambda tid, msg: self.started.append(tid)),
                              (ghcalls, "RUNNER", runner)):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fn)
        ghcalls.reset()

    def events_text(self):
        events.events_box()["pending"] = []
        self.assertTrue(events.record_event("T2035", "park", "waits: its LEFT list is work for other threads"))
        text = orch.flush_events(now_s=time.time() + 10 ** 6)
        self.assertIsNotNone(text, "the events message went to the orchestrator")
        return text

    def test_the_orchestrator_hears_who_already_works_in_the_repository(self):
        text = self.events_text()
        print(text)
        self.assertIn("Open work per repository (board facts)", text)
        self.assertIn(f"{REPO} (a follow-up pull request goes to `staging`)", text)
        self.assertIn('T2115 "skills sync" [working; work given by a supervisor (claude-desktop)]', text)
        self.assertIn('T2116 "client pin" [idle; work given by a supervisor (claude-desktop); PR #41]', text)
        self.assertIn('#41 "Pin the client to 2.4" pin-client -> staging [owned by T2116]', text)
        self.assertIn("#42 \"Docs: skills index\" docs-index -> main [no board thread owns it; opened by someone-else]", text)
        self.assertIn('T2035 "board skills and client follow-through" [waits; work given by the orchestrator] (an event above is about this thread)', text)
        self.assertEqual(1, sum(a[:2] == ["pr", "list"] for a in self.gh), "one look at GitHub per repository")
        orch_msg = [m for m in store.state["messages"] if m["thread"] == "ORCH"][-1]
        self.assertEqual(text, orch_msg["text"])

    def test_owned_items_spawn_nothing_and_their_owners_hear_it_an_uncovered_one_spawns_against_staging(self):
        before = set(store.state["threads"])
        code, out = post("/api/threads/covered", {"thread": "T2035", "item": "sync the board skills into the skills repository",
                                                  "owner": "T2115", "why": "its goal is this sync"}, agent="ORCH")
        print("covered by thread:", code, out)
        self.assertEqual((200, "T2115"), (code, out["sent_to"]))
        code, out = post("/api/threads/covered", {"thread": "T2035", "item": "pin the client to the current release",
                                                  "owner": f"{REPO}#41", "why": "PR #41 pins it"}, agent="ORCH")
        print("covered by pull request:", code, out)
        self.assertEqual((200, "T2116"), (code, out["sent_to"]), "a pull request's owner is the board thread bound to it")
        self.assertEqual(before, set(store.state["threads"]), "an owned item spawns no thread")
        for owner, item in (("T2115", "sync the board skills"), ("T2116", "pin the client")):
            got = [m for m in store.state["messages"] if m["thread"] == owner and m.get("orch_kind") == "covered"]
            self.assertEqual(1, len(got), owner)
            self.assertIn(f'T2035 "board skills and client follow-through" lists as still open: "{item}', got[0]["text"])
            self.assertIn("no go-ahead for any step", got[0]["text"])
        logged = decisions("followup-covered")
        self.assertEqual([("T2115", "T2115"), (f"{REPO}#41", "T2116")], [(r["owner"], r["sentTo"]) for r in logged[-2:]])

        code, out = post("/api/threads/new", {"title": "skills changelog entry", "cwd": CWD, "size": "small",
                                              "first_message": "Add the changelog entry for the skills sync.\nTest: the light check",
                                              "follow_up_of": {"thread": "T2035"}, "cloud": False}, agent="ORCH")
        print("uncovered item:", code, out)
        self.assertEqual(200, code, out)
        new = out["thread"]
        self.assertEqual({"thread": "T2035"}, store.state["threads"][new]["followUpOf"])
        first = next(m for m in store.state["messages"] if m["thread"] == new)
        self.assertIn("Pull request: open it against `staging` (`gh pr create --base staging`)", first["text"])
        self.assertIn("never straight into main", first["text"])

    def test_a_pull_request_no_board_thread_owns_is_logged_and_named_back(self):
        code, out = post("/api/threads/covered", {"thread": "T2035", "item": "write the skills index docs",
                                                  "owner": f"{REPO}#42"}, agent="ORCH")
        self.assertEqual(200, code, out)
        self.assertEqual("", out["sent_to"])
        self.assertIn("name it in your reply", out["note"])
        self.assertEqual([], [m for m in store.state["messages"] if m.get("orch_kind") == "covered"])
        self.assertEqual("", decisions("followup-covered")[-1]["sentTo"])

    def test_only_the_orchestrator_hands_items_over_and_a_closed_owner_is_refused(self):
        code, _ = post("/api/threads/covered", {"thread": "T2035", "item": "x", "owner": "T2115"}, agent="T2116")
        self.assertEqual(403, code)
        store.state["threads"]["T2115"]["status"] = "done"
        code, out = post("/api/threads/covered", {"thread": "T2035", "item": "x", "owner": "T2115"}, agent="ORCH")
        self.assertEqual(400, code)
        self.assertIn("start the follow-up", out["error"])

    def test_a_follow_up_in_a_repository_without_staging_gets_no_base_line(self):
        cwd = clone(f"no-staging-{time.time_ns()}", staging=False)
        code, out = post("/api/threads/new", {"title": "plain follow-up", "cwd": cwd, "size": "small", "cloud": False,
                                              "first_message": "Do it.\nTest: the light check",
                                              "follow_up_of": {"thread": "T2035"}}, agent="ORCH")
        self.assertEqual(200, code, out)
        first = next(m for m in store.state["messages"] if m["thread"] == out["thread"])
        self.assertNotIn("Pull request: open it against", first["text"])

    def test_the_orchestrators_prompt_keeps_the_rule(self):
        text = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
        self.assertIn("No copies of handed-out work", text)
        self.assertIn("/api/threads/covered", text)


if __name__ == "__main__":
    unittest.main()
