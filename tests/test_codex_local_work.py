"""T902 regression cases with a real Board HTTP listener, gate, Git worktree and run reader."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

TMP = Path(tempfile.mkdtemp(prefix="board-t902-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]

from board.runners import codex_runner
from board import agents, app, config, decisions, permissions, reviewgate, reviews, runs, steps, store, web


class LocalCodex(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(dir=TMP))
        self.t = {"id": "T902", "engine": "codex", "title": "local", "goal": "edit", "driver": "board",
                  "status": "working", "cwd": str(self.repo), "run": "running", "runId": "r1", "pid": os.getpid()}
        store.state.update(threads={"T902": self.t}, messages=[], permissions=[])

    def test_patch_bridge(self):
        with app.Server(("127.0.0.1", 0), web.H) as server:
            port = server.server_port
            host = f"127.0.0.1:{port}"
            web.HOSTS.add(host)
            web.ORIGINS.add("http://" + host)
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
            try:
                gate = json.loads(agents.pi_gate("T902", "r1")["BOARD_PI_GATE"])
                gate["rules"].update(port=port, card_wait=3)
                env = dict(os.environ, BOARD_PI_GATE=json.dumps(gate))
                params = {"threadId": "s", "turnId": "u", "itemId": "i"}
                patches = {("s", "u", "i"): [{"path": "module/file.py", "kind": {"type": "update"}}]}
                modern = "item/fileChange/requestApproval"
                reply, reason = codex_runner.patch_response(modern, params, patches, self.t, env)
                self.assertEqual(reply, "accept", reason)
                self.assertEqual(codex_runner.patch_response(modern, params, patches, self.t, env)[0], "decline")
                legacy = {"fileChanges": {"other.py": {"type": "update", "move_path": "new.py"}}}
                reply, reason = codex_runner.patch_response("applyPatchApproval", legacy, {}, self.t, env)
                self.assertEqual(reply, "approved", reason)
                cards = store.state["permissions"]
                self.assertEqual([p["input"]["file_path"] for p in cards], ["module/file.py", "other.py", "new.py"])
                self.assertTrue(all(p["state"] == "allowed" for p in cards))
                bad = [{"path": "ok.py", "kind": {"movePath": str(config.DATA / "board.db")}}]
                self.assertFalse(codex_runner.patch_decision(bad, self.t, env)[0])
                self.assertFalse(codex_runner.patch_decision([], self.t, env)[0])
                outside = {"tool": "Edit", "input": {"file_path": str(TMP / "other")}}
                self.assertEqual(permissions.route(self.t, outside)[0], "card")
            finally:
                server.shutdown()
                web.HOSTS.discard(host)
                web.ORIGINS.discard("http://" + host)

    def test_only_denied_user_card_is_a_refusal(self):
        card = {"thread": "T902", "run": "r1", "tool": "Edit", "input": {"file_path": "x"},
                "message": "patch rejected by user", "state": "denied", "auto": True, "by": "policy"}
        store.state["permissions"].append(card)
        with store.lock:
            permissions.card_answered(card, False)
            card.update(state="waiting", auto=False, by="user")
            permissions.card_answered(card, False)
            self.assertFalse(decisions.refused_now(self.t))
            card.update(state="denied")
            permissions.card_answered(card, False)
            self.assertTrue(decisions.refused_now(self.t))

    def test_command_evidence(self):
        for tool in ("PowerShell", "Bash"):
            command = "echo " + "abc" * 8000 + "\necho last"
            req = {"tool": tool, "input": {"command": command}}
            self.assertFalse(permissions.request_limit_error(req))
            self.assertIn(command, steps.step_prompt("T902", self.t, req, ["flagged-step"], []))
            self.assertEqual(len(permissions.step_text(req, 400)), 400)
            req["input"]["command"] = "x" * (permissions.COMMAND_LIMIT + 1)
            self.assertEqual(permissions.route(self.t, req)[0], "deny")

    def test_unpushed_worktree(self):
        def git(*args):
            subprocess.run(["git", *config.GIT_SAFE, "-C", str(self.repo), *args], check=True)

        tree = TMP / "linked"
        git("init", "-b", "main")
        git("-c", "user.name=Board", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "base")
        git("worktree", "add", "-b", "work", str(tree))
        (tree / "local.py").write_text("print(1)")
        self.t["branch"] = "work"
        seen = reviewgate.snapshot("T902", self.t)
        folder = reviews.local_review_folder(self.t, seen)
        self.assertTrue(Path(folder).samefile(tree))
        rt = {"cwd": folder, "engine": "codex", "reviewLocal": True, "kind": "review", "run": "idle"}
        store.state["threads"]["R"] = rt
        reviews.place_review("R")
        self.assertFalse(rt.get("cloud"))
        self.assertEqual(rt["mode"], "plan")

    def test_windows_failure_stops_retry(self):
        msg = {"id": "m", "thread": "T902", "state": "running", "text": "edit", "at": store.now()}
        store.state["messages"].append(msg)
        self.t.pop("pid")
        self.t.pop("runId")
        log = TMP / "T902-r1.jsonl"
        error = "CreateProcess: app runtime provisioning service is unavailable; refusing helper fallback"
        log.write_text(json.dumps({"type": "turn.failed", "error": error}) + "\n", encoding="utf-8")
        runs.read_run("T902", msg, 999999, log)
        self.assertEqual(msg["state"], "failed")
        self.assertIn("Restart", self.t["needs"])
        self.assertNotIn("autoContinue", self.t)
        self.assertFalse(runs.sandbox_failure({"type": "agent_message", "text": error}))
