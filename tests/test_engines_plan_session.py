"""Each engine driver plans its run from a standalone SessionSpec and a Host it is handed (board/engines/base.py:
plan_session, RunContext.run_dir/runner_args): the run's folder and its runner come from the host, the spec's folder,
model, effort, plan mode and conversation id land on the planned thread, and the board's own host keeps today's paths.
Every case runs in a fresh Python with its own BOARD_DATA and stand-in agent programs.
Run:  python -I tests/test_engines_plan_session.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

# A host that is not the board: its own run folders and runner folder, every question it is asked kept in a list.
HOST = textwrap.dedent("""
    import pathlib, sys
    from board.engines.base import RunHost, Host
    from board.engines.host import Completed, LocalHost

    class RecordingHost(LocalHost):
        def __init__(self, root, runners):
            super().__init__()
            self.root, self.runners, self.asked = pathlib.Path(root), pathlib.Path(runners), []
        def refused(self, exe):
            self.asked.append(("refused", exe))
            return "refused by the test host" if exe.endswith("refused-agent") else ""
        def execute(self, inv):
            raise AssertionError("planning a run never starts a process")
        def run_dir(self, tid, run_id):
            self.asked.append(("run_dir", tid, run_id))
            return self.root / f"{tid}--{run_id}"
        def runner(self, name):
            self.asked.append(("runner", name))
            return str(self.runners / name)
        def python(self):
            return sys.executable

    assert isinstance(RecordingHost("a", "b"), RunHost) and isinstance(RecordingHost("a", "b"), Host)
""")


def stub(folder: pathlib.Path, name: str) -> str:
    """A stand-in agent program (never started: a plan only names it)."""
    path = folder / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


class PlanSession(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="plan-session-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.hostdir = self.tmp / "host-runs"
        self.runners = self.tmp / "host-runners"
        bins = self.tmp / "bin"
        bins.mkdir()
        self.env = {**os.environ, "BOARD_DATA": str(self.data), "BOARD_SETTINGS": str(self.data / "settings.json"),
                    "BOARD_AUTHORITY": str(self.data / "authority.md"), "BOARD_POLICY": "strict", "BOARD_CANARY": "0",
                    "BOARD_SELF_UPDATE": "0", "BOARD_CLAUDE": stub(bins, "claude"), "BOARD_AGY": stub(bins, "agy"),
                    "BOARD_PI": stub(bins, "pi"), "BOARD_FIXTURE_AGENT": "1",
                    "PATH": str(bins) + os.pathsep + os.environ.get("PATH", "")}
        for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "BOARD_FIXTURE_CORPUS", "BOARD_FIXTURE_DECIDER_MODE"):
            self.env.pop(key, None)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_py(self, body: str) -> dict:
        """Run body after the RecordingHost definition; it prints one JSON line, returned here."""
        code = (f"import sys, json, pathlib\nsys.path.insert(0, {str(ROOT)!r})\n{HOST}\n"
                f"host = RecordingHost({str(self.hostdir)!r}, {str(self.runners)!r})\n"
                f"work = {str(self.work)!r}\n{textwrap.dedent(body)}")
        p = subprocess.run([sys.executable, "-I", "-c", code], cwd=str(ROOT), env=self.env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=90)
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        return json.loads(p.stdout.strip().splitlines()[-1])

    def assert_runner_plan(self, out: dict, tid: str, run_id: str, runner: str) -> dict:
        """The plan starts the host's runner on a run.json in the host's run folder; returns that run.json."""
        folder = self.hostdir / f"{tid}--{run_id}"
        self.assertEqual(out["args"][1:], ["-I", str(self.runners / runner), str(folder / "run.json")])
        self.assertIn(["run_dir", tid, run_id], out["asked"])
        self.assertIn(["runner", runner], out["asked"])
        self.assertFalse((self.data / "runs" / f"{tid}-{run_id}" / "run.json").exists(),
                         "the board's own run folder stays empty when another host plans the run")
        cfg = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["cwd"], str(self.work))
        if "stop_file" in cfg:
            self.assertEqual(out["stop_file"], str(folder / "stop"))
        return cfg

    def test_claude_plans_its_steerable_run_through_the_host(self) -> None:
        out = self.run_py("""
            from board import engines
            from board.engines.base import SessionSpec, plan_session
            driver = engines.get(engines.CLAUDE)
            spec = SessionSpec("summarize the repo", work, model="claude-sonnet-5-6", effort="high", read_only=False)
            plan, t = plan_session(driver, spec, host, tid="T1", run_id="r1", thread={"id": "T1", "title": "x"})
            print(json.dumps({"args": plan.args, "stop_file": plan.stop_file, "runner": plan.runner_engine,
                              "asked": host.asked, "thread": t}))
        """)
        cfg = self.assert_runner_plan(out, "T1", "r1", "steer_runner.py")
        self.assertEqual(out["runner"], "claude")
        self.assertEqual(cfg["text"], "summarize the repo")
        self.assertEqual(cfg["argv"][0], self.env["BOARD_CLAUDE"])
        self.assertEqual(cfg["argv"][cfg["argv"].index("--model") + 1], "claude-sonnet-5-6")
        self.assertEqual(out["thread"]["cwd"], str(self.work))

    def test_claude_resumes_the_spec_session_and_read_only_runs_in_plan_mode(self) -> None:
        out = self.run_py("""
            from board import engines
            from board.engines.base import SessionSpec, plan_session
            spec = SessionSpec("look only", work, session_id="", read_only=True)
            plan, t = plan_session(engines.get(engines.CLAUDE), spec, host, tid="T2", run_id="r2")
            print(json.dumps({"args": plan.args, "stop_file": plan.stop_file, "asked": host.asked, "thread": t}))
        """)
        cfg = self.assert_runner_plan(out, "T2", "r2", "steer_runner.py")
        self.assertEqual(out["thread"]["mode"], "plan")
        self.assertEqual(cfg["argv"][cfg["argv"].index("--permission-mode") + 1], "plan")

    def test_codex_steerable_run_goes_to_the_host_runner(self) -> None:
        out = self.run_py("""
            from board import engines
            from board.engines.base import SessionSpec, plan_session
            spec = SessionSpec("fix the test", work, model="gpt-5.5-codex", effort="medium", read_only=False,
                               env={"SPEC_ONLY": "1"})
            plan, t = plan_session(engines.get(engines.CODEX), spec, host, tid="T3", run_id="r3",
                                   thread={"id": "T3", "steering": True, "codex_sid": "s-1"}, rules="RULES")
            print(json.dumps({"args": plan.args, "stop_file": plan.stop_file, "runner": plan.runner_engine,
                              "env": sorted(plan.env), "asked": host.asked, "thread": t}))
        """)
        cfg = self.assert_runner_plan(out, "T3", "r3", "codex_runner.py")
        self.assertEqual(out["runner"], "codex")
        self.assertTrue(cfg["text"].startswith("RULES"))
        self.assertIn("fix the test", cfg["text"])
        self.assertIn("SPEC_ONLY", out["env"])               # the spec's environment goes with the plan
        self.assertIn("BOARD_PI_GATE", out["env"])           # under the driver's own (the board's command check)

    def test_codex_plain_exec_plan_needs_no_run_folder(self) -> None:
        out = self.run_py("""
            from board import engines
            from board.engines.base import SessionSpec, plan_session
            plan, t = plan_session(engines.get(engines.CODEX), SessionSpec("read it", work), host, tid="T4", run_id="r4",
                                   thread={"id": "T4", "codex_sid": "s-2"})
            print(json.dumps({"args": plan.args, "prompt": plan.prompt, "asked": host.asked}))
        """)
        self.assertEqual(out["args"][-1], "-")                   # exec reads the prompt on stdin
        self.assertIn("read it", out["prompt"])
        self.assertNotIn(["runner", "codex_runner.py"], out["asked"])

    def test_pi_starts_a_session_on_the_planned_thread(self) -> None:
        out = self.run_py("""
            from board import engines
            from board.engines.base import SessionSpec, plan_session
            spec = SessionSpec("hello pi", work, model="deepseek/deepseek-v4", read_only=False)
            plan, t = plan_session(engines.get(engines.PI), spec, host, tid="T5", run_id="r5")
            print(json.dumps({"args": plan.args, "stop_file": plan.stop_file, "exe": plan.exe, "asked": host.asked,
                              "thread": t}))
        """)
        cfg = self.assert_runner_plan(out, "T5", "r5", "steer_runner.py")
        self.assertTrue(out["thread"]["pi_sid"])                   # the driver's new conversation, on the returned thread
        self.assertEqual(cfg["argv"][cfg["argv"].index("--session-id") + 1], out["thread"]["pi_sid"])
        self.assertEqual(cfg["argv"][cfg["argv"].index("--model") + 1], "deepseek/deepseek-v4")

    def test_pi_resumes_the_spec_session(self) -> None:
        out = self.run_py("""
            from board import engines
            from board.engines.base import SessionSpec, plan_session
            spec = SessionSpec("again", work, session_id="pi-session-7", read_only=False)
            plan, t = plan_session(engines.get(engines.PI), spec, host, tid="T6", run_id="r6")
            print(json.dumps({"args": plan.args, "stop_file": plan.stop_file, "asked": host.asked, "thread": t}))
        """)
        cfg = self.assert_runner_plan(out, "T6", "r6", "steer_runner.py")
        self.assertEqual(out["thread"]["pi_sid"], "pi-session-7")
        self.assertEqual(cfg["argv"][cfg["argv"].index("--session-id") + 1], "pi-session-7")
        self.assertEqual(cfg["text"], "again")

    def test_antigravity_puts_its_hook_folder_in_the_host_run_folder(self) -> None:
        out = self.run_py("""
            from board import engines
            from board.engines.base import SessionSpec, plan_session
            spec = SessionSpec("plan only", work, model="gemini-4-pro", effort="low", session_id="0123abcd-0000")
            plan, t = plan_session(engines.get(engines.ANTIGRAVITY), spec, host, tid="T7", run_id="r7", rules="RULES")
            print(json.dumps({"args": plan.args, "stop_file": plan.stop_file, "exe": plan.exe, "asked": host.asked,
                              "thread": t}))
        """)
        cfg = self.assert_runner_plan(out, "T7", "r7", "steer_runner.py")
        argv = cfg["argv"]
        hooks = pathlib.Path(argv[argv.index("--add-dir") + 1])
        self.assertEqual(hooks, self.hostdir / "T7--r7" / "agy-gate")
        self.assertTrue((hooks / ".agents" / "hooks.json").is_file())
        self.assertEqual(argv[argv.index("--conversation") + 1], "0123abcd-0000")
        self.assertEqual(argv[argv.index("--mode") + 1], "plan")
        self.assertEqual(out["exe"], self.env["BOARD_AGY"])
        self.assertTrue(cfg["text"].startswith("RULES"))

    def test_fixture_agent_plan_runs_through_the_host_runner(self) -> None:
        out = self.run_py("""
            import subprocess
            from board import config, engines
            from board.engines.base import SessionSpec, plan_session
            host.runners = config.RUNNERS               # runners import the board: this host starts the board's own
            spec = SessionSpec("check stream", work, model="fixture-small", read_only=False)
            plan, t = plan_session(engines.get(engines.FIXTURE), spec, host, tid="T8", run_id="r8")
            p = subprocess.run(plan.args, cwd=work, capture_output=True, text=True, encoding="utf-8", timeout=40)
            print(json.dumps({"args": plan.args, "stop_file": plan.stop_file, "asked": host.asked, "thread": t,
                              "runners": str(config.RUNNERS), "rc": p.returncode, "lines": len([x for x in p.stdout.splitlines() if x.strip()]),
                              "err": p.stderr[-500:]}))
        """)
        self.runners = pathlib.Path(out["runners"])
        self.assert_runner_plan(out, "T8", "r8", "steer_runner.py")
        self.assertTrue(out["thread"]["fixture_sid"])
        self.assertEqual(out["rc"], 0, out["err"])
        self.assertGreater(out["lines"], 0)                       # the planned run really ran and streamed

    def test_board_host_keeps_the_board_run_folders(self) -> None:
        out = self.run_py("""
            from board import config, engines
            from board.engines.base import RunContext, SessionSpec, board_host, plan_session
            from board.engines.base import BoardHost
            from board.engines.host import LocalHost
            t = {"id": "T9", "cwd": work}
            plan = engines.get(engines.CLAUDE).plan_run(RunContext("T9", t, {"id": "m", "text": "hi"}, "r9", "hi"))
            plan2, _ = plan_session(engines.get(engines.PI), SessionSpec("x", work, read_only=False), BoardHost(),
                                    tid="T10", run_id="r10")
            try:
                plan_session(engines.get(engines.PI), SessionSpec("x", work, read_only=False), LocalHost(),
                             tid="T13", run_id="r13")
                local_host = "planned"
            except TypeError as exc:
                local_host = str(exc)
            ctx = RunContext("T11", {}, {}, "r11", "", host=board_host())
            print(json.dumps({"args": plan.args, "args2": plan2.args, "dir": str(ctx.run_dir()),
                              "data": str(config.DATA), "runners": str(config.RUNNERS),
                              "refused": ctx.refused("x.cmd"), "local": local_host}))
        """)
        data, runners = pathlib.Path(out["data"]), pathlib.Path(out["runners"])
        self.assertEqual(out["args"][1:], ["-I", str(runners / "steer_runner.py"), str(data / "runs" / "T9-r9" / "run.json")])
        # a host that keeps no run folders of its own (LocalHost) is refused, never planned into the board's silently
        self.assertIn("not a RunHost", out["local"])
        # the board's own host plans into the board's run folders
        self.assertEqual(out["args2"][1:], ["-I", str(runners / "steer_runner.py"), str(data / "runs" / "T10-r10" / "run.json")])
        self.assertEqual(out["dir"], str(data / "runs" / "T11-r11"))
        self.assertTrue(out["refused"])                            # the board refuses .cmd programs

    def test_context_refused_asks_the_handed_host(self) -> None:
        out = self.run_py("""
            from board.engines.base import RunContext
            ctx = RunContext("T12", {}, {}, "r12", "", host=host)
            print(json.dumps({"no": ctx.refused("/x/refused-agent"), "yes": ctx.refused("/x/agent"), "asked": host.asked}))
        """)
        self.assertEqual(out["no"], "refused by the test host")
        self.assertEqual(out["yes"], "")
        self.assertEqual(out["asked"], [["refused", "/x/refused-agent"], ["refused", "/x/agent"]])


if __name__ == "__main__":
    unittest.main()
