"""Wave 3B process and skills regressions. No live agent or cloud account required."""
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="board-wave3b-test-"))
HERE = Path(__file__).resolve().parents[1]
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(HERE))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import cleanup, cloud, config, policy, runs, skills_check, store
from board.engines.base import json_line

assert config.DATA == TMP


class Processes(unittest.TestCase):
    def setUp(self):
        store.state.update(threads={}, messages=[])
        store.procs.clear()
        self.addCleanup(store.procs.clear)
        for obj, attr in [(store, "save_and_push"), (store, "save_soon"), (store, "log_decision"), (runs.usage, "record_start")]:
            self.enterContext(mock.patch.object(obj, attr))
        self.t, self.msg = self.thread("T1")

    def thread(self, tid):
        t = {"id": tid, "engine": "claude", "title": tid, "cwd": str(TMP), "run": "idle", "status": "idle", "options": [], "ccid": "test"}
        m = {"id": tid, "text": "/compact", "compact": True, "state": "queued", "thread": tid, "at": store.now()}
        store.state["threads"][tid] = t
        store.state["messages"].append(m)
        return t, m

    def test_simultaneous_starts_reserve_before_spawn(self):
        admitted, release = threading.Event(), threading.Event()

        def hold(tid, msg):
            admitted.set()
            self.assertTrue(release.wait(5))

        with mock.patch.object(runs, "start_compact", side_effect=hold) as start, mock.patch.object(runs, "local_cap", return_value=1):
            with ThreadPoolExecutor(12) as pool:
                first = pool.submit(runs.start_run, "T1", self.msg)
                try:
                    self.assertTrue(admitted.wait(3))
                    others = [pool.submit(runs.start_run, tid, self.thread(tid)[1]) for tid in map(str, range(10))]
                    for other in others:
                        other.result(timeout=3)
                    self.assertEqual(start.call_count, 1)
                    self.assertEqual(runs.local_running(), 1)
                finally:
                    release.set()
                first.result()
            self.assertEqual(runs.local_running(), 0)

    def test_helper_budget(self):
        slots = threading.BoundedSemaphore(2)
        with mock.patch.object(runs, "_helper_slots", slots):
            for engine in ("claude", "pi", "antigravity", "codex"):
                self.assertTrue(hasattr(runs.engines.get(engine).ask, "__wrapped__"))
            with slots, slots, ThreadPoolExecutor(1) as pool:
                entered = threading.Event()
                task = pool.submit(runs._bounded_helper(entered.set))
                try:
                    self.assertFalse(entered.wait(.1))
                finally:
                    slots.release()
                    task.result(2)
                    slots.acquire()

    def test_compact_log_and_unlocked_spawn(self):
        def spawn(*args):
            self.assertFalse(store.lock._is_owned())
            return SimpleNamespace(pid=999999)
        with mock.patch.object(runs, "compact_blocked", return_value=""), mock.patch.object(runs, "spawn", side_effect=spawn), \
                mock.patch.object(threading, "Thread"):
            runs.start_run("T1", self.msg)
        self.assertTrue(self.t["log"].endswith("-compact.jsonl"))

    def test_compact_failure_frees_reservation(self):
        with mock.patch.object(runs, "compact_blocked", return_value=""), mock.patch.object(runs, "spawn", side_effect=OSError), \
                mock.patch.object(runs, "free_slots", side_effect=lambda: self.assertEqual(runs.local_running(), 0)) as free:
            runs.start_run("T1", self.msg)
        free.assert_called_once()
        self.assertEqual(self.msg["state"], "failed")

    def test_transcript_error_does_not_wedge_turn(self):
        self.t.update(run="running")
        self.msg.update(state="running", compact=False, text="go")
        error = UnicodeEncodeError("utf8", "\ud800", 0, 1, "surrogate")
        with mock.patch.object(runs, "tail", return_value=['{"type":"result","result":"ok"}']), \
                mock.patch.object(runs.continuity, "record_turn", side_effect=error), mock.patch.object(threading, "Thread"), \
                self.assertLogs(level="ERROR"):
            runs._read_run("T1", self.msg, 0, TMP / "T1-end.jsonl", runs.RunActivity(), runs.steer.ReplyWatch())
        self.assertEqual(self.t["run"], "idle")

    def test_stop_rechecks_identity_and_handles_failed_write(self):
        self.t.update(runner=True, stopFile=str(TMP / "stop"), pidStarted=12)
        proc = store.procs["T1"] = SimpleNamespace(pid=55)
        with mock.patch.object(threading, "Timer") as timer, mock.patch.object(runs, "kill_tree") as kill, \
                mock.patch.object(runs.peers, "started", side_effect=[13, 12]):
            runs.stop_run("T1")
            timer.call_args.args[1]()
            kill.assert_not_called()
            with mock.patch.object(Path, "write_text", side_effect=OSError):
                runs.stop_run("T1")
            kill.assert_called_once_with(proc)

    def test_windows_job_then_bounded_taskkill(self):
        proc = mock.Mock(pid=44)
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(runs.peers, "terminate_job") as job, \
                mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("taskkill", 15)) as run:
            runs.kill_tree(proc)
            job.assert_called_once_with(44)
            run.assert_called_once_with(["taskkill", "/PID", "44", "/T", "/F"], capture_output=True, timeout=15)

    def test_active_done_thread_stays_protected(self):
        folder = TMP / "board-testrun-abcdefgh"
        folder.mkdir(exist_ok=True)
        self.t.update(status="done", run="running", cwd=str(folder))
        with mock.patch.object(cleanup, "protected", return_value=[]):
            self.assertNotIn(folder, dict(cleanup.candidates(TMP, store.state, time.time() + 200000, set())))

    def test_real_worktree_cleanup_protects_dirty_and_locked(self):
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root) / "main"
            repo.mkdir()
            tree = Path(root) / "board-testrun-abcdefgh"

            def git(*args):
                return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

            git("init")
            git("-c", "user.name=Board", "-c", "user.email=board@example.com", "commit", "--allow-empty", "-m", "fixture")
            git("worktree", "add", "-b", "test-tree", str(tree))
            with mock.patch.object(config, "HERE", repo):
                dirty = tree / "keep"
                dirty.write_text("unsaved", encoding="utf-8")
                cleanup._remove(tree, 42)
                self.assertTrue(dirty.exists())
                dirty.unlink()
                git("worktree", "lock", str(tree))
                cleanup._remove(tree, 42)
                self.assertTrue(tree.exists())
                git("worktree", "unlock", str(tree))
                self.assertEqual(cleanup._remove(tree, 42), 42)
                self.assertFalse(tree.exists())
                self.assertNotIn(tree.name.encode(), git("worktree", "list").stdout)

    def test_local_read_cannot_complete_plugin_task(self):
        self.t.update(run="running")
        self.msg.update(state="running", compact=False, text="/core:review-work")
        events = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read",
                                                                 "input": {"file_path": "SKILL.md"}}]}},
                  {"type": "result", "result": "done"}]
        with mock.patch.object(runs, "tail", return_value=map(json.dumps, events)), mock.patch.object(threading, "Thread"):
            runs._read_run("T1", self.msg, 0, TMP / "T1-check.jsonl", runs.RunActivity(), runs.steer.ReplyWatch())
        self.assertEqual(self.msg["skillReceipts"], {"core:review-work": False})
        self.assertEqual(self.msg["state"], "failed")

    def test_read_only_codex_keeps_skill_links(self):
        self.t.update(engine="codex", mode="plan", steering=True, codex_sid="old")
        self.msg.update(text="/check")
        refs = [{"name": "check", "path": str(TMP / "check/SKILL.md")}]
        gate = {"alive": str(TMP / "alive"), "env": {}, "args": []}
        with mock.patch.object(runs.agents, "skill_refs", return_value=refs), mock.patch.object(runs.agents, "owner_access"), \
                mock.patch.object(runs.agents, "codex_gate", return_value=gate), mock.patch.object(runs.agents, "find_codex", return_value="codex"):
            plan = runs.engines.get("codex").plan_run(runs.RunContext("T1", self.t, self.msg, "abc", "/check"))
        self.assertIn(refs[0]["path"], plan.prompt)
        self.assertFalse(plan.runner_engine)

    def test_windows_job_handle_is_released_once(self):
        import ctypes
        kernel = mock.Mock()
        peers = runs.peers
        with mock.patch.dict(peers._jobs, {12: "T1"}), mock.patch.dict(peers._job_roots, {12: 55}), \
                mock.patch.object(sys, "platform", "win32"), mock.patch.object(ctypes, "WinDLL", return_value=kernel, create=True):
            self.assertTrue(peers.terminate_job(55))
            self.assertFalse(peers.terminate_job(55))
            kernel.TerminateJobObject.assert_called_once()
            kernel.CloseHandle.assert_called_once()
            self.assertNotIn(12, peers._jobs)

    def test_posix_tree_uses_owned_group(self):
        proc = mock.Mock(pid=44)
        with mock.patch.object(sys, "platform", "linux"), mock.patch.object(os, "getpgid", return_value=44, create=True), \
                mock.patch.object(os, "getpgrp", return_value=12, create=True), mock.patch.object(os, "killpg", create=True) as kill, \
                mock.patch.object(runs.signal, "SIGKILL", 9, create=True):
            runs.kill_tree(proc)
            kill.assert_called_once_with(44, 9)
            proc.kill.assert_not_called()

    def test_windows_merge_budget_and_replay(self):
        for platform, seconds in [("nt", 25), ("posix", 8)]:
            with mock.patch.object(policy.os, "name", platform), mock.patch.object(time, "monotonic", return_value=10):
                with policy.gh_memo() as memo:
                    self.assertEqual(memo["deadline"], 10 + seconds)
                with policy.gh_memo(memo) as replay:
                    self.assertEqual(replay["deadline"], 0)


class Runner(unittest.TestCase):
    def setUp(self):
        # Exercise the actual script with an app-server that immediately closes stdout.
        cfg = TMP / "runner.json"
        cfg.write_text(json.dumps({"codex": "fake", "cwd": str(TMP), "steer_dir": str(TMP / "steer"),
                                   "stop_file": str(TMP / "runner-stop")}), encoding="utf-8")
        server = mock.Mock(stdin=io.StringIO(), stdout=io.StringIO(), pid=999999)
        with mock.patch.object(sys, "argv", ["codex_runner.py", str(cfg)]), mock.patch.object(subprocess, "Popen", return_value=server), \
                mock.patch.object(sys, "stdout", io.StringIO()), mock.patch.object(os, "killpg", create=True):
            self.rpc = runpy.run_path(str(HERE / "board" / "runners" / "codex_runner.py"), run_name="__main__")["request"].__globals__

    def test_eof_fails_all_waiters(self):
        events = {n: threading.Event() for n in range(5)}
        self.rpc["pending"].update(events)
        self.rpc["reader"]()
        self.assertTrue(all(e.is_set() for e in events.values()))
        self.assertTrue(all("error" in self.rpc["results"][n] for n in events))
        self.assertFalse(self.rpc["pending"])
        with self.assertRaisesRegex(RuntimeError, "closed"):
            self.rpc["request"]("late", {})

    def test_frames_remain_serialized_through_flush(self):
        calls = []
        def write(line):
            calls.append(json.loads(line)["id"])
            time.sleep(.002)
        self.rpc["SRV_IN"] = SimpleNamespace(write=write, flush=lambda: calls.append("flush"))
        with ThreadPoolExecutor(10) as pool:
            list(pool.map(self.rpc["send"], [{"id": n} for n in range(30)]))
        self.assertEqual(calls[1::2], ["flush"] * 30)
        self.assertEqual(sorted(calls[::2]), list(range(30)))

    def test_windows_script_and_trust_cache(self):
        with mock.patch.dict(self.rpc, known_shell=lambda path: True), mock.patch.object(os, "name", "nt"):
            self.assertEqual(self.rpc["command_body"](r'pwsh.exe -Command "cd C:\work\repo"'), r"cd C:\work\repo")
        home = TMP / "codex-home"
        home.mkdir(exist_ok=True)
        self.rpc["env"]["CODEX_HOME"] = str(home)
        responses = '{"id":1,"result":{}}\n{"id":2,"result":{"data":[{"hooks":[{"source":"sessionFlags","eventName":"preToolUse","key":"k","currentHash":"h"}]}]}}\n'
        with mock.patch.object(subprocess, "Popen", side_effect=lambda *a, **k: mock.Mock(stdin=io.StringIO(), stdout=io.StringIO(responses))) as start, \
                mock.patch.dict(self.rpc, kill_tree=lambda p: None):
            for _ in range(2):
                self.assertIn("trusted_hash", self.rpc["trusted_hooks_option"]())
            self.assertEqual(start.call_count, 1)
            (home / "config.toml").write_text("# changed", encoding="utf-8")
            self.rpc["trusted_hooks_option"]()
            self.assertEqual(start.call_count, 2)


class Skills(unittest.TestCase):
    def test_discovery_and_preflight(self):
        home = TMP / "home"
        plugin = home / ".claude/plugins/cache/core-skillplane/core/1.0/skills/review-work"
        for folder in [plugin, home / ".agents/skills/check", home / ".pi/agent/skills/pi-test", home / ".gemini/antigravity/skills/agy"]:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "SKILL.md").write_text("Check the output.", encoding="utf-8")
        (home / ".agents/skills/broken").mkdir(exist_ok=True)
        with mock.patch.object(Path, "home", return_value=home), mock.patch.dict(os.environ, BOARD_CORE_PLUGIN="", CLAUDE_CONFIG_DIR="", PI_CODING_AGENT_DIR=""):
            inventory = skills_check.local_skills_status()
            self.assertIn("SKILL.md", skills_check.link_text("pi", "/pi-test", []))
            self.assertIn("SKILL.md", skills_check.link_text("antigravity", "/agy", []))
            prompt = skills_check.link_text("claude", "/core:review-work", [{"name": "review-work", "path": "SKILL.md"}])
            self.assertIn("native Skill", prompt)
            self.assertNotIn("SKILL.md", prompt)
            self.assertTrue(all(row["count"] for row in inventory.values()))
            self.assertIn("broken", str(inventory["codex"]["issues"]))
            thread = {"cloudSkills": ["core"], "cloudSid": "old", "cloudModel": cloud.MODEL}
            self.assertTrue(skills_check.cloud_skills_status(thread)["verifiable"])
            self.assertEqual(cloud.session(thread), "")
            thread["cloudSessionSkills"] = ["core"]
            self.assertEqual(cloud.session(thread), "old")
            with mock.patch.dict(os.environ, BOARD_CORE_PLUGIN=str(home / "missing")):
                self.assertFalse(skills_check.cloud_skills_status(thread)["ok"])
                self.assertTrue(skills_check.cloud_skills_status({})["ok"])
        for engine, source in [("codex", "environment"), ("antigravity", "project")]:
            t = {"cloudProvider": engine, "cloudEnv": "prod"}
            check = skills_check.cloud_skills_status(t)
            self.assertEqual((check["source"], check["environment"], check["verifiable"], check["ok"]), (source, "prod", False, True))
            self.assertFalse(skills_check.cloud_skills_status(dict(t, cloudSkills=["core"]))["ok"])

    def test_native_receipts_only_in_first_turn(self):
        skill = "core:review-work"
        call = {"type": "tool_use", "name": "Skill", "input": {"skill": skill}}
        end = {"type": "result", "result": "ok"}
        verify = skills_check.verify_turn1_skill_receipt
        self.assertTrue(verify([{"type": "assistant", "message": {"content": [call]}}, end], skill))
        self.assertTrue(verify([("time", "tool_use Skill", json.dumps(call["input"]))], skill))
        self.assertFalse(verify([call, {"type": "tool_result", "content": "Unknown skill"}], skill))
        self.assertFalse(verify([dict(call, name="Read", input={"file_path": "review-work/SKILL.md"})], skill))
        self.assertFalse(verify([end, call], skill))
        self.assertFalse(verify([call], "other"))
        self.assertEqual(json.loads(json_line({"text": "é\ud800"})), {"text": "é?"})


if __name__ == "__main__":
    unittest.main()
