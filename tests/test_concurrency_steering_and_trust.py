"""Behavioral tests for multithreaded intake/steering concurrency, folder-trust automation,
Codex Cloud provisioning, refused-active recovery, and board-skills cloud wiring."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import pathlib
import queue
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-conc-trust-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import cloud, cloudturns, config, delivery, intake, runs, skills_check, store
from board.engines import antigravity
from board.runners import antigravity_cloud_runner as agy_cloud_runner
from board.runners import cloud_runner
from board.runners import codex_cloud_runner
from board.runners import steer_runner

assert config.DATA == TMP / "data"


def _make_stub_exe(folder: pathlib.Path, name: str, script: pathlib.Path) -> str:
    """Create a real runnable executable (sh wrapper on POSIX, distlib .exe launcher on Windows)."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        exe = folder / name
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
        return str(exe)
    try:
        import distlib  # type: ignore[import-not-found]
    except ImportError:
        import pip._vendor.distlib as distlib
    exe = folder / f"{name}.exe"
    launcher = (pathlib.Path(distlib.__file__).parent / "t64.exe").read_bytes()
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as z:
        z.writestr("__main__.py", f"import runpy\nrunpy.run_path({str(script)!r}, run_name='__main__')\n")
    exe.write_bytes(launcher + b'#!"' + sys.executable.encode() + b'"\n' + body.getvalue())
    return str(exe)


class CloudOrchIntakeAndFailStartTests(unittest.TestCase):
    def setUp(self) -> None:
        self._state = store.state
        self._procs = dict(store.procs)
        store.state = {"threads": {}, "messages": [], "permissions": [], "batches": {}}
        store.procs.clear()
        self.saved_summarize = intake.summaries.summarize
        intake.summaries.summarize = lambda m: None

    def tearDown(self) -> None:
        intake.summaries.summarize = self.saved_summarize
        store.state = self._state
        store.procs.clear()
        store.procs.update(self._procs)

    def test_cloud_orch_runs_real_local_parallel_intake_and_strips_cloud_fields(self) -> None:
        """A cloud ORCH routes waiting user messages to a real local intake subprocess without cloud flags."""
        work = TMP / "orch-cloud-real-intake"
        cwd = work / "repo"
        bin_dir = work / "bin"
        cwd.mkdir(parents=True, exist_ok=True)
        argv_record = work / "captured-argv.json"
        fake_codex_py = bin_dir / "fake_codex.py"
        fake_codex_py.parent.mkdir(parents=True, exist_ok=True)
        fake_codex_py.write_text(
            textwrap.dedent(f"""
                import json, pathlib, sys
                if "--version" in sys.argv:
                    print("codex-cli 99.0.0", flush=True)
                    raise SystemExit(0)
                pathlib.Path({str(argv_record)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
                if "app-server" not in sys.argv:
                    _ = sys.stdin.read()
                    print(json.dumps({{"type": "thread.started", "thread_id": "local-intake-1"}}), flush=True)
                    print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message",
                          "text": "Handled in local intake.\\nDONE: triaged\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"}}}}), flush=True)
                    print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 5, "output_tokens": 5}}}}), flush=True)
                    raise SystemExit(0)
                for line in sys.stdin:
                    if not line.strip():
                        continue
                    m = json.loads(line)
                    meth, rid = m.get("method"), m.get("id")
                    if meth == "initialize":
                        print(json.dumps({{"id": rid, "result": {{}}}}), flush=True)
                    elif meth == "hooks/list":
                        print(json.dumps({{"id": rid, "result": {{"data": []}}}}), flush=True)
                    elif meth == "thread/start":
                        print(json.dumps({{"id": rid, "result": {{"thread": {{"id": "local-intake-thr"}}}}}}), flush=True)
                    elif meth == "turn/start":
                        print(json.dumps({{"id": rid, "result": {{"turn": {{"id": "t1"}}}}}}), flush=True)
                        print(json.dumps({{"method": "turn/started", "params": {{"turn": {{"id": "t1"}}}}}}), flush=True)
                        print(json.dumps({{"method": "item/completed", "params": {{"item": {{"type": "agentMessage", "phase": "final_answer",
                              "text": "Handled in local intake.\\nDONE: triaged\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"}}}}}}), flush=True)
                        print(json.dumps({{"method": "turn/completed", "params": {{"turn": {{"id": "t1", "status": "completed"}}}}}}), flush=True)
            """),
            encoding="utf-8",
        )
        _make_stub_exe(bin_dir, "codex", fake_codex_py)
        env_updates = {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}
        if os.name == "nt":
            fake_local = work / "localapp" / "Programs" / "OpenAI" / "Codex" / "bin"
            fake_local.mkdir(parents=True, exist_ok=True)
            _make_stub_exe(fake_local, "codex", fake_codex_py)
            for helper in ("codex-windows-sandbox-setup.exe", "codex-command-runner.exe"):
                (fake_local / helper).write_bytes(b"")
            env_updates["LOCALAPPDATA"] = str(work / "localapp")

        orch_row = {
            "id": "ORCH", "title": "orchestrator", "cwd": str(cwd), "driver": "board",
            "status": "working", "run": "running", "runId": "r-cloud", "engine": "codex",
            "cloud": True, "cloudProvider": "codex", "cloudSid": "remote-1",
            "cloudSkills": ["board"], "steering": False,
        }
        store.state["threads"]["ORCH"] = orch_row
        store.procs["ORCH"] = type("P", (), {"pid": 1111})()
        m1 = {"id": "m1", "thread": "ORCH", "text": "Dispatch task A", "at": "2020-01-01T00:00:00Z", "state": "queued"}
        store.state["messages"].append(m1)

        with mock.patch.dict(os.environ, env_updates):
            self.assertTrue(intake.can_intake(orch_row))
            started = intake.tick()
            self.assertTrue(started)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                with store.lock:
                    if m1.get("state") == "answered" and intake.running() is None:
                        break
                time.sleep(0.05)

        self.assertEqual(m1.get("state"), "answered", m1)
        self.assertIn("Handled in local intake.", str(m1.get("answer") or ""))
        self.assertTrue(argv_record.is_file(), "fake local codex CLI was not invoked")
        argv = json.loads(argv_record.read_text(encoding="utf-8"))
        self.assertNotIn("--cloud", argv)
        self.assertNotIn("remote-1", argv)
        # Main ORCH thread remains cloud-configured and untouched.
        self.assertTrue(orch_row.get("cloud"))
        self.assertEqual(orch_row.get("cloudSid"), "remote-1")

    def test_fail_start_settles_merged_orch_messages_and_stranded_recovers_orphans(self) -> None:
        store.state["threads"]["ORCH"] = {
            "id": "ORCH", "title": "orchestrator", "cwd": str(TMP), "driver": "board",
            "status": "working", "run": "running", "engine": "claude",
        }
        m1 = {"id": "lead1", "thread": "ORCH", "text": "first", "at": store.now(), "state": "running", "merged": ["follow1"]}
        m2 = {"id": "follow1", "thread": "ORCH", "text": "second", "at": store.now(), "state": "merged", "mergedInto": "lead1"}
        store.state["messages"] = [m1, m2]

        with mock.patch.object(runs.limits, "retry_run", return_value=False):
            runs.fail_start("ORCH", m1, "boom")
        self.assertEqual(m1["state"], "failed")
        self.assertEqual(m2["state"], "queued")
        self.assertNotIn("mergedInto", m2)

        # Even if a merged message was orphaned without fail_start, stranded() restores it to queued.
        orphan = {"id": "follow2", "thread": "ORCH", "text": "third", "at": "2020-01-01T00:00:00Z",
                  "state": "merged", "mergedInto": "lead1"}
        store.state["messages"] = [m1, orphan]
        store.state["threads"]["ORCH"].update(run="idle", updated="2020-01-01T00:00:00Z")
        with store.lock:
            todo = runs.stranded(now_s=time.time())
        self.assertEqual(orphan["state"], "queued")
        self.assertNotIn("mergedInto", orphan)
        self.assertEqual([tid for tid, _ in todo], ["ORCH"])


class SteeringRaceAndMultiTurnTests(unittest.TestCase):
    def test_steer_runner_uses_inflight_and_rejected_never_false_taken(self) -> None:
        d = TMP / "steer-race"
        d.mkdir(parents=True, exist_ok=True)
        (d / "ok1.json").write_text(json.dumps({"id": "ok1", "text": "good"}), encoding="utf-8")
        (d / "bad1.json").write_text(json.dumps({"id": "bad1", "text": "too late"}), encoding="utf-8")

        class FakeAdapter:
            def steer(self, mid: str | None, _text: str) -> None:
                if mid == "bad1":
                    raise steer_runner.TooLate("ended")

        out, sys.stdout = sys.stdout, io.StringIO()
        try:
            steer_runner.take_steers(d, FakeAdapter())
            lines = [json.loads(ln) for ln in sys.stdout.getvalue().splitlines() if ln.strip()]
        finally:
            sys.stdout = out

        self.assertTrue((d / "ok1.taken").is_file())
        self.assertFalse((d / "bad1.taken").is_file())
        self.assertTrue((d / "bad1.rejected").is_file())
        by_id = {ev["id"]: ev for ev in lines}
        self.assertEqual(by_id["ok1"], {"type": "board.steered", "id": "ok1", "ok": True})
        self.assertEqual(by_id["bad1"]["ok"], False)

    def test_codex_runner_waits_for_turn_ready_and_rejects_late_steers(self) -> None:
        rdir = TMP / "codex-startup-steer"
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        late_steer = rdir / "steer" / "late1.json"
        fake_codex = textwrap.dedent(f"""
            import json, pathlib, sys, threading, time
            def out(o):
                print(json.dumps(o), flush=True)
            steers = []
            turn_text = ""
            def run_turn():
                out({{"method": "turn/started", "params": {{"turn": {{"id": "turn-1"}}}}}})
                time.sleep(0.9)
                out({{"method": "item/completed", "params": {{"item": {{"type": "agentMessage", "text": "ANS: " + " + ".join([turn_text, *steers])}}}}}})
                pathlib.Path({str(late_steer)!r}).write_text(json.dumps({{"id": "late1", "text": "LATE"}}), encoding="utf-8")
                out({{"method": "turn/completed", "params": {{"turn": {{"id": "turn-1", "status": "completed"}}}}}})
            for line in sys.stdin:
                m = json.loads(line)
                meth, rid, p = m.get("method"), m.get("id"), m.get("params") or {{}}
                if meth == "initialize":
                    out({{"id": rid, "result": {{}}}})
                elif meth == "thread/start":
                    out({{"id": rid, "result": {{"thread": {{"id": "thr-1"}}}}}})
                elif meth == "turn/start":
                    time.sleep(0.3)
                    turn_text = p["input"][0]["text"]
                    out({{"id": rid, "result": {{"turn": {{"id": "turn-1"}}}}}})
                    threading.Thread(target=run_turn, daemon=True).start()
                elif meth == "turn/steer":
                    steers.append(p["input"][0]["text"])
                    out({{"id": rid, "result": {{"turnId": p["expectedTurnId"]}}}})
        """)
        (rdir / "app-server").write_text(fake_codex, encoding="utf-8")
        cfg = {
            "codex": sys.executable, "cwd": str(rdir), "text": "BASE",
            "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop"),
        }
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        # Drop steer BEFORE turn/start finishes so steer_loop must wait for turn_ready.
        (rdir / "steer" / "early1.json").write_text(json.dumps({"id": "early1", "text": "EARLY"}), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-I", str(HERE / "board" / "runners" / "codex_runner.py"), str(rdir / "run.json")],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        evs = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
        self.assertIn({"type": "board.steered", "id": "early1", "ok": True}, evs)
        self.assertTrue((rdir / "steer" / "early1.taken").is_file())
        self.assertIn("ANS: BASE + EARLY", [e["item"]["text"] for e in evs if e.get("type") == "item.completed"])
        late_ev = [e for e in evs if e.get("type") == "board.steered" and e.get("id") == "late1"]
        if late_ev and not late_ev[0]["ok"]:
            self.assertTrue((rdir / "steer" / "late1.rejected").is_file())
            self.assertFalse((rdir / "steer" / "late1.taken").is_file())

    def test_agy_steered_reply_turn_does_not_overwrite_main_closing_report(self) -> None:
        saved_state, saved_procs = store.state, dict(store.procs)
        saved_sum, saved_dec = runs.summaries.summarize, runs.decisions.decide_next
        try:
            sdir = TMP / "agy-reply-preserve"
            sdir.mkdir(parents=True, exist_ok=True)
            log_path = sdir / "agy-run.jsonl"
            store.state = {
                "threads": {"T1": {
                    "id": "T1", "title": "agy", "cwd": str(TMP), "engine": "antigravity",
                    "run": "running", "status": "working", "mode": "default", "driver": "board",
                    "options": [], "runner": True, "runnerEngine": "antigravity",
                    "steerDir": str(sdir), "stopFile": str(sdir / "stop"),
                }},
                "messages": [
                    {"id": "r1", "thread": "T1", "text": "do task", "at": store.now(), "state": "running"},
                    {"id": "s1", "thread": "T1", "text": "status?", "at": store.now(), "state": "steering"},
                ],
                "permissions": [],
            }
            lines = [
                json.dumps({"type": "board.steered", "id": "s1", "ok": True}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": (
                    "Finished task.\nDONE: shipped\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
                )}}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": (
                    "To your message [s1]: Everything is green."
                )}}),
                json.dumps({"type": "board.finished"}),
            ]
            log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            # Use a real exited subprocess so runs.tail reads the actual log file from disk.
            helper = subprocess.Popen([sys.executable, "-c", "pass"])
            helper.wait(timeout=10)
            store.procs["T1"] = helper
            runs.summaries.summarize = lambda m: None
            runs.decisions.decide_next = lambda *a, **k: None
            runs.read_run("T1", store.state["messages"][0], helper.pid, log_path)

            main_msg, steered_msg = store.state["messages"]
            self.assertEqual(steered_msg["reply"], "Everything is green.")
            self.assertIn("DONE: shipped", main_msg["answer"])
            self.assertIn("To your message [s1]: Everything is green.", main_msg["answer"])
        finally:
            runs.summaries.summarize, runs.decisions.decide_next = saved_sum, saved_dec
            store.state = saved_state
            store.procs.clear()
            store.procs.update(saved_procs)


class FolderTrustAutomationTests(unittest.TestCase):
    def test_codex_cloud_runner_passes_skip_git_repo_check(self) -> None:
        new_args = codex_cloud_runner.arguments({"codex": "codex-exec.exe", "standalone": True, "model": "gpt-6.1-sol"})
        res_args = codex_cloud_runner.arguments({"codex": "codex-exec.exe", "standalone": True, "session": "sid-1"})
        self.assertIn("--skip-git-repo-check", new_args)
        self.assertIn("--skip-git-repo-check", res_args)
        self.assertEqual(res_args[-3:], ["resume", "sid-1", "-"])

    def test_antigravity_local_passes_session_only_trusted_workspaces(self) -> None:
        cwd = TMP / "untrusted-agy-dir"
        cwd.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(config, "agy_command", return_value="agy.exe"):
            argv = antigravity.args("T1", {"id": "T1", "cwd": str(cwd), "mode": "plan", "effort": "high"}, "run1")
        self.assertIn("--settings", argv)
        cfg = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(cfg["trustedWorkspaces"], [str(cwd)])
        self.assertEqual(cfg["permissions"], {"allow": [], "deny": list(antigravity.READ_ONLY_DENY_ACTIONS)})

    def test_antigravity_cloud_bootstrap_passes_session_trust_and_still_refuses_interactive_prompt(self) -> None:
        cwd = TMP / "agy-cloud-dir"
        cwd.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            # Run a real fake agy CLI in a real PTY via agy_cloud_runner.Terminal.
            argv_file = cwd / "agy-args.json"
            fake_agy_py = cwd / "fake_agy.py"
            fake_agy_py.write_text(
                textwrap.dedent(f"""
                    import json, pathlib, sys, time
                    pathlib.Path({str(argv_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
                    print("Do you trust the contents of this project?", flush=True)
                    time.sleep(5)
                """),
                encoding="utf-8",
            )
            fake_agy_exe = _make_stub_exe(cwd / "bin", "agy", fake_agy_py)
            with self.assertRaisesRegex(RuntimeError, "folder trust"):
                agy_cloud_runner.bootstrap({"agy": fake_agy_exe, "cwd": str(cwd), "stop_file": str(cwd / "stop")}, dict(os.environ))
            args = json.loads(argv_file.read_text(encoding="utf-8"))
            self.assertIn("--settings", args)
            self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"trustedWorkspaces": [str(cwd)]})
            return

        seen: dict[str, object] = {}

        class FakeTerm:
            def __init__(self, args: list[str], _cwd: str, _env: dict[str, str]) -> None:
                seen["args"] = args
                self.q: queue.Queue[str | None] = queue.Queue()
                self.q.put("Do you trust the contents of this project?")

            def read(self) -> str:
                v = self.q.get(timeout=5)
                if v is None:
                    raise EOFError
                return v

            def write(self, text: str) -> None:
                seen.setdefault("writes", []).append(text)  # type: ignore[arg-type]

            def close(self) -> None:
                self.q.put(None)

        with mock.patch.object(agy_cloud_runner, "Terminal", FakeTerm):
            with self.assertRaisesRegex(RuntimeError, "folder trust"):
                agy_cloud_runner.bootstrap({"agy": "agy", "cwd": str(cwd), "stop_file": str(cwd / "stop")}, {})
        args = seen["args"]
        assert isinstance(args, list)
        self.assertIn("--settings", args)
        self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"trustedWorkspaces": [str(cwd)]})
        self.assertNotIn("writes", seen)


class CodexCloudClientProvisioningTests(unittest.TestCase):
    def _load_builder(self) -> object:
        spec = importlib.util.spec_from_file_location("cloud_builder_test", HERE / "tools" / "build_codex_cloud_client.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_missing_rust_returns_clean_status_without_crashing_on_isolated_temp_dir(self) -> None:
        builder = self._load_builder()
        with tempfile.TemporaryDirectory(prefix="board-provision-norust-") as root_str:
            root = pathlib.Path(root_str)
            with mock.patch("shutil.which", return_value=None):
                res = builder.ensure_installed(root, if_missing=True, allow_missing_rust=True)  # type: ignore[attr-defined]
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "rust-missing")
            self.assertIn("Rust toolchain", res["reason"])
            self.assertFalse((root / ".cloud-clients").exists())

            # CLI form with --if-missing --allow-missing-rust exits cleanly with code 0.
            env = {k: v for k, v in os.environ.items() if k != "PATH"}
            env["PATH"] = ""
            cli = subprocess.run(
                [sys.executable, "-I", str(HERE / "tools" / "build_codex_cloud_client.py"),
                 "--dest-root", str(root), "--if-missing", "--allow-missing-rust"],
                env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn("Rust toolchain", cli.stdout)

    def test_install_into_isolated_temp_dir_caches_stamp_and_rebuilds_when_stale(self) -> None:
        builder = self._load_builder()
        with tempfile.TemporaryDirectory(prefix="board-provision-ok-") as root_str:
            root = pathlib.Path(root_str)
            fake_bin = root / "fake_target" / "debug" / builder.CLIENT_NAME  # type: ignore[attr-defined]
            fake_bin.parent.mkdir(parents=True, exist_ok=True)
            fake_bin.write_bytes(b"fake-codex-exec-binary-v1")

            with mock.patch("shutil.which", return_value="/usr/bin/tool"), \
                    mock.patch.object(builder, "source", return_value=root / "src"), \
                    mock.patch.object(builder, "build", return_value=fake_bin):
                res1 = builder.ensure_installed(root, if_missing=True, allow_missing_rust=True)  # type: ignore[attr-defined]
                self.assertEqual(res1["status"], "installed")
                dest = root / ".cloud-clients" / builder.CLIENT_NAME  # type: ignore[attr-defined]
                self.assertTrue(dest.is_file())
                stamp = dest.with_suffix(".stamp")
                self.assertTrue(stamp.is_file())
                self.assertEqual(stamp.read_text(encoding="utf-8").strip(), f"{builder.expected_stamp()} {hashlib.sha256(dest.read_bytes()).hexdigest()}")  # type: ignore[attr-defined]

                # Second call skips rebuild without touching source/build.
                with mock.patch.object(builder, "source", side_effect=AssertionError("must not rebuild")):
                    res2 = builder.ensure_installed(root, if_missing=True, allow_missing_rust=True)  # type: ignore[attr-defined]
                self.assertEqual(res2["status"], "already-installed")

                # Stale stamp forces a clean rebuild.
                stamp.write_text("stale-stamp\n", encoding="utf-8")
                self.assertFalse(builder.is_installed(root))  # type: ignore[attr-defined]
                fake_bin.write_bytes(b"fake-codex-exec-binary-v2")
                res3 = builder.ensure_installed(root, if_missing=True, allow_missing_rust=True)  # type: ignore[attr-defined]
                self.assertEqual(res3["status"], "installed")
                self.assertEqual(dest.read_bytes(), b"fake-codex-exec-binary-v2")

    def test_codex_cloud_provision_client_and_auto_provision_on_isolated_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="board-cc-auto-") as root_str:
            root = pathlib.Path(root_str)
            # Discover actual tool absence through PATH in a fresh interpreter.
            # Other modules' legacy patch state cannot change this Board's policy.
            env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_") and k != "PATH"}
            env.update(PATH="", TMPDIR=str(root.parent), TEMP=str(root.parent), TMP=str(root.parent),
                       BOARD_DATA=str(root / "data"), BOARD_SETTINGS=str(root / "settings.json"),
                       BOARD_AUTHORITY=str(root / "authority.md"), BOARD_POLICY="strict",
                       BOARD_AUTO_PROVISION_CODEX_CLOUD="1", BOARD_SELF_UPDATE="0", BOARD_CLEANUP="0")
            code = (
                "import json,pathlib,sys;sys.path.insert(0,sys.argv[1]);"
                "from board.engines import codex_cloud;"
                "print(json.dumps({'provision':codex_cloud.provision_client(pathlib.Path(sys.argv[2]),"
                "allow_missing_rust=True),'auto':codex_cloud.auto_provision()}))"
            )
            result = subprocess.run([sys.executable, "-B", "-I", "-c", code, str(HERE), str(root)],
                                    env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            actual = json.loads(result.stdout)
            self.assertFalse(actual["provision"]["ok"])
            self.assertEqual(actual["provision"]["status"], "rust-missing")
            self.assertIn("Rust toolchain", actual["provision"]["reason"])
            self.assertEqual(actual["auto"]["status"], "skipped")
            self.assertEqual(actual["auto"]["reason"], "test data directory")
            self.assertFalse((root / ".cloud-clients").exists())


class CodexCloudRefusedActiveTests(unittest.TestCase):
    def _run_runner_subprocess(self, root: pathlib.Path, script: str, tid: str) -> tuple[int, dict[str, object] | None, list[str]]:
        """Run codex_cloud_runner.py as a real subprocess against a real fake codex-exec executable."""
        argv_out = root / f"argv_{tid}.json"
        fake_py = root / f"fake_codex_{tid}.py"
        fake_py.write_text(
            f"import json, pathlib, sys\n"
            f"pathlib.Path({str(argv_out)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            + script,
            encoding="utf-8",
        )
        fake_exe = _make_stub_exe(root / "bin", f"codex-exec-{tid}", fake_py)
        guard_dir = cloudturns.guard(tid)
        stop = root / f"stop_{tid}"
        cfg = {
            "codex": fake_exe,
            "standalone": True,
            "cwd": str(root),
            "text": "follow-up",
            "session": "sess-1",
            "request_guard": str(guard_dir),
            "thread": tid,
            "run": "r1",
            "message": f"m-{tid}",
            "stop_file": str(stop),
        }
        cfg_file = root / f"cfg_{tid}.json"
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
        env = dict(os.environ, BOARD_DATA=str(config.DATA))
        proc = subprocess.run(
            [sys.executable, "-I", str(HERE / "board" / "runners" / "codex_cloud_runner.py"), str(cfg_file)],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        rec = cloudturns.get_guard(tid)
        argv = json.loads(argv_out.read_text(encoding="utf-8")) if argv_out.is_file() else []
        return proc.returncode, rec, argv

    def test_pre_turn_thread_started_plus_json_or_stderr_active_turn_sets_refused_active_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="board-cc-refuse-") as root_str:
            root = pathlib.Path(root_str)
            # Case 1: thread.started arrives first, then JSON error on stdout says remote thread already has an active turn
            rc1, rec1, argv1 = self._run_runner_subprocess(
                root,
                "print(json.dumps({'type': 'thread.started', 'thread_id': 'sess-1'}), flush=True)\n"
                "print(json.dumps({'type': 'error', 'message': 'remote thread already has an active turn'}), flush=True)\n"
                "raise SystemExit(1)\n",
                "TC1",
            )
            self.assertEqual(rc1, 1)
            self.assertIn("--skip-git-repo-check", argv1)
            assert rec1 is not None
            self.assertEqual(rec1.get("status"), "refused-active")

            # Verify delivery.rejected -> delivery.wait -> delivery.resolve cleanly releases the guard.
            saved_state = store.state
            try:
                msg = {"id": "m-TC1", "thread": "TC1", "text": "follow-up", "state": "failed", "at": store.now()}
                thread = {"id": "TC1", "cloud": True, "cloudProvider": "codex", "cloudSid": "sess-1", "runId": "r1", "status": "need"}
                store.state = {"threads": {"TC1": thread}, "messages": [msg], "permissions": []}
                self.assertEqual(delivery.rejected("TC1", thread, msg), rec1)
                self.assertTrue(delivery.wait("TC1", thread, msg, record=rec1))
                self.assertEqual(msg["state"], "queued")
                self.assertTrue(msg.get("remoteWait"))
                delivery.resolve(
                    "TC1",
                    {"run": "r1"},
                    rec1,
                    {"session": "sess-1", "history": [{"turn": {"id": "prev-1", "status": "completed"}}]},
                    frozenset({"codex"}),
                )
                self.assertIsNone(cloudturns.get_guard("TC1"))
                self.assertNotIn("remoteWait", msg)
            finally:
                store.state = saved_state

            # Case 2: thread.started arrives first, then stderr has Error: remote thread already has an active turn + context
            rc2, rec2, _ = self._run_runner_subprocess(
                root,
                "print(json.dumps({'type': 'thread.started', 'thread_id': 'sess-1'}), flush=True)\n"
                "print('Error: remote thread already has an active turn\\n(extra detail)', file=sys.stderr, flush=True)\n"
                "raise SystemExit(1)\n",
                "TC2",
            )
            self.assertEqual(rc2, 1)
            assert rec2 is not None
            self.assertEqual(rec2.get("status"), "refused-active")

            # Case 3: once turn.started arrives, active-turn error text does NOT mark refused-active
            rc3, rec3, _ = self._run_runner_subprocess(
                root,
                "print(json.dumps({'type': 'thread.started', 'thread_id': 'sess-1'}), flush=True)\n"
                "print(json.dumps({'type': 'turn.started'}), flush=True)\n"
                "print(json.dumps({'type': 'error', 'message': 'remote thread already has an active turn'}), flush=True)\n"
                "raise SystemExit(1)\n",
                "TC3",
            )
            self.assertEqual(rc3, 1)
            assert rec3 is not None
            self.assertEqual(rec3.get("status"), "unknown")
            t3 = {"id": "TC3", "cloud": True, "cloudProvider": "codex", "cloudSid": "sess-1", "runId": "r1"}
            m3 = {"id": "m-TC3", "thread": "TC3", "text": "follow-up", "state": "failed"}
            self.assertIsNone(delivery.rejected("TC3", t3, m3))


class BoardSkillsCloudWiringTests(unittest.TestCase):
    def test_board_marketplace_and_audit_board_wired_alongside_core(self) -> None:
        self.assertIn("core", cloud.SKILLS)
        self.assertIn("board", cloud.SKILLS)
        self.assertEqual(cloud.check_options(skill_list=["board"], engine="claude"), "")
        self.assertEqual(cloud.check_options(skill_list=["core", "board"], engine="claude"), "")
        self.assertIn("skill plugins", cloud.check_options(skill_list=["unknown"], engine="claude"))

        bundled_audit = HERE / "board-skills" / "plugins" / "board" / "skills" / "audit-board" / "SKILL.md"
        expected_bundled = cloud.first_sentence(bundled_audit.read_text(encoding="utf-8"))
        self.assertTrue(expected_bundled)

        # Bundled repo plugin works out of the box when no cache or override exists.
        home = TMP / "board-skills-home"
        home.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {"BOARD_BOARD_PLUGIN": "", "CLAUDE_CONFIG_DIR": ""}), \
                mock.patch.object(pathlib.Path, "home", return_value=home):
            chk = cloud.skill_check({"cloudSkills": ["board"]})
            assert chk is not None
            self.assertEqual(chk["skill"], "board:audit-board")
            self.assertEqual(chk["expect"], expected_bundled)
            st = skills_check.cloud_skills_status({"cloud": True, "cloudProvider": "claude", "cloudSkills": ["board"]})
            self.assertTrue(st["ok"])
            self.assertTrue(st["verifiable"])

        # Cached versions from board-skills marketplace take precedence (newest first) with bundled as fallback.
        cached = home / ".claude" / "plugins" / "cache" / "board-skills" / "board" / "0.2.0" / "skills" / "audit-board"
        cached.mkdir(parents=True, exist_ok=True)
        cached_sentence = "Cached board audit opener."
        (cached / "SKILL.md").write_text(f"---\nname: audit-board\n---\n\n{cached_sentence} More.\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"BOARD_BOARD_PLUGIN": "", "BOARD_CORE_PLUGIN": "", "CLAUDE_CONFIG_DIR": ""}), \
                mock.patch.object(pathlib.Path, "home", return_value=home):
            chk2 = cloud.skill_check({"cloudSkills": ["board"]})
            assert chk2 is not None
            self.assertEqual(chk2["skill"], "board:audit-board")
            self.assertEqual(chk2["expect"], cached_sentence)
            self.assertIn(expected_bundled, chk2["also"])
            local_st = skills_check.local_skills_status()
            self.assertIn("board:audit-board", local_st["claude"]["skills"])

        # Pinned BOARD_BOARD_PLUGIN stands alone and reports BOARD_BOARD_PLUGIN when missing.
        with mock.patch.dict(os.environ, {"BOARD_BOARD_PLUGIN": str(TMP / "missing-board-plugin")}):
            st_missing = skills_check.cloud_skills_status({"cloud": True, "cloudProvider": "claude", "cloudSkills": ["board"]})
            self.assertFalse(st_missing["ok"])
            self.assertIn("BOARD_BOARD_PLUGIN", st_missing["reason"])
            self.assertIn("BOARD_BOARD_PLUGIN", cloud_runner.skills_loaded(st_missing["check"], []))


if __name__ == "__main__":
    unittest.main()
