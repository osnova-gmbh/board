"""The standalone engine contract (board/engines/host.py): a driver written against Host and SessionSpec runs a real agent
process through ask() without the board's store, settings or threads. Run:  python -I tests/test_engines_host.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from board.engines.caps import Capabilities  # noqa: E402
from board.engines.host import (  # noqa: E402
    AskResult, Completed, Host, Invocation, LocalHost, OneShotDriver, SessionSpec, ask,
)

# a stand-in agent CLI: reads the prompt on stdin, answers with one JSON line (the shape Claude's -p json mode prints)
AGENT = textwrap.dedent("""
    import json, os, sys, time
    prompt = sys.stdin.read()
    args = sys.argv[1:]
    if "--sleep" in args:
        time.sleep(30)
    if "--fail" in args:
        sys.stderr.write("account is signed out\\n")
        sys.exit(3)
    print(json.dumps({"result": "echo: " + prompt.strip(), "total_cost_usd": 0.25,
                      "cwd": os.getcwd(), "read_only": "--read-only" in args, "model": args[args.index("--model") + 1],
                      "extra": os.environ.get("SPEC_EXTRA", ""), "nested": os.environ.get("CLAUDECODE", "")}))
""")


def caps(name="stand-in", read_only=True):
    return Capabilities(name=name, sid_field="", account=name, runner="", work=False, own_runs=True, steerable=False,
                        read_only=read_only, compact=False, paid=False, review=False, system_prompt=False,
                        native_skills=False)


class StandInDriver:
    """A complete one-shot driver: knows its command line and its output, nothing of the board."""

    def __init__(self, script, flags=(), read_only=True):
        self.caps, self.script, self.flags = caps(read_only=read_only), str(script), list(flags)

    def invocation(self, spec, host):
        argv = [sys.executable, "-I", self.script, "--model", spec.model or "default", *self.flags]
        if spec.read_only:
            argv.append("--read-only")
        return Invocation(argv, spec.cwd, stdin=spec.prompt, timeout=spec.timeout)

    def reply(self, spec, done):
        try:
            out = json.loads(done.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return AskResult("", {})
        return AskResult(out["result"], {"cost_usd": out["total_cost_usd"], "seen": out})


class Standalone(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-host-test-"))
        self.agent = self.tmp / "agent.py"
        self.agent.write_text(AGENT, encoding="utf-8")
        self.work = self.tmp / "repo"
        self.work.mkdir()

    def test_a_driver_answers_through_a_real_process(self):
        host = LocalHost(env={**os.environ, "CLAUDECODE": "1"})
        driver = StandInDriver(self.agent)
        self.assertIsInstance(host, Host)
        self.assertIsInstance(driver, OneShotDriver)
        spec = SessionSpec("is the branch green?", str(self.work), model="m-1", env={"SPEC_EXTRA": "x"})
        text, info = ask(driver, spec, host).pair()
        self.assertEqual(text, "echo: is the branch green?")
        self.assertEqual(info["cost_usd"], 0.25)
        seen = info["seen"]
        self.assertEqual(pathlib.Path(seen["cwd"]).resolve(), self.work.resolve())
        self.assertTrue(seen["read_only"])
        self.assertEqual(seen["model"], "m-1")
        self.assertEqual(seen["extra"], "x")                # the spec's env reaches the process
        self.assertEqual(seen["nested"], "")                # the parent session's marker does not
        self.assertNotIn("error", info)
        self.assertGreaterEqual(info["secs"], 0)
        self.assertEqual([(n, s.prompt) for n, s, _ in host.calls], [("stand-in", "is the branch green?")])

    def test_a_failing_process_is_an_error_in_info_not_an_exception(self):
        host = LocalHost()
        text, info = ask(StandInDriver(self.agent, ["--fail"]), SessionSpec("q", str(self.work)), host).pair()
        self.assertEqual(text, "")
        self.assertEqual(info["error"], "account is signed out")
        self.assertEqual(len(host.calls), 1)

    def test_a_timeout_kills_the_process_and_says_so(self):
        spec = SessionSpec("q", str(self.work), timeout=1)
        text, info = ask(StandInDriver(self.agent, ["--sleep"]), spec, LocalHost()).pair()
        self.assertEqual(text, "")
        self.assertIn("timed out after 1s", info["error"])
        self.assertLess(info["secs"], 20)

    def test_a_program_that_is_not_there_is_reported(self):
        class Missing(StandInDriver):
            def invocation(self, spec, host):
                return Invocation([str(self.script) + "-gone"], spec.cwd, stdin=spec.prompt)
        text, info = ask(Missing(self.agent), SessionSpec("q", str(self.work)), LocalHost()).pair()
        self.assertEqual(text, "")
        self.assertIn("could not start", info["error"])

    def test_a_cmd_script_is_refused_before_it_starts(self):
        marker = self.tmp / "started"

        class Shim(StandInDriver):
            def invocation(self, spec, host):
                return Invocation([str(marker) + ".cmd"], spec.cwd, stdin=spec.prompt)
        host = LocalHost()
        _, info = ask(Shim(self.agent), SessionSpec("a & b", str(self.work)), host).pair()
        self.assertIn(".cmd/.bat", info["error"])
        self.assertEqual(host.calls, [])
        self.assertFalse(marker.exists())

    def test_a_driver_that_cannot_build_its_call_says_why(self):
        class Unbuilt(StandInDriver):
            def invocation(self, spec, host):
                raise RuntimeError("no model configured")
        _, info = ask(Unbuilt(self.agent), SessionSpec("q", str(self.work))).pair()
        self.assertEqual(info["error"], "no model configured")

    def test_an_engine_without_read_only_is_not_asked_a_read_only_question(self):
        _, info = ask(StandInDriver(self.agent, read_only=False), SessionSpec("q", str(self.work))).pair()
        self.assertIn("can't run read-only", info["error"])
        text, _ = ask(StandInDriver(self.agent, read_only=False), SessionSpec("q", str(self.work), read_only=False)).pair()
        self.assertEqual(text, "echo: q")

    def test_a_custom_host_starts_every_process(self):
        class Recording(LocalHost):
            def __init__(self):
                super().__init__()
                self.started = []

            def execute(self, inv):
                self.started.append(inv.argv)
                return Completed(0, json.dumps({"result": "canned", "total_cost_usd": 0}))
        host = Recording()
        text, _ = ask(StandInDriver(self.agent), SessionSpec("q", str(self.work)), host).pair()
        self.assertEqual(text, "canned")
        self.assertEqual(len(host.started), 1)
        self.assertIn("--read-only", host.started[0])


class Isolation(unittest.TestCase):
    def test_a_fresh_interpreter_runs_a_driver_without_loading_the_board(self):
        """The proof that matters: a new process imports host.py, runs a real call, and board.store, board.config and every
        board module outside board/engines are still unloaded."""
        with tempfile.TemporaryDirectory(prefix="board-host-iso-") as tmp:
            agent = pathlib.Path(tmp) / "agent.py"
            agent.write_text(AGENT, encoding="utf-8")
            code = textwrap.dedent(f"""
                import json, sys
                sys.path.insert(0, {str(HERE)!r})
                from board.engines.caps import Capabilities
                from board.engines.host import Invocation, AskResult, SessionSpec, ask
                class D:
                    caps = Capabilities("iso", "", "iso", "", False, True, False, True, False, False, False, False, False)
                    def invocation(self, spec, host):
                        return Invocation([sys.executable, "-I", {str(agent)!r}, "--model", "m"], spec.cwd, stdin=spec.prompt)
                    def reply(self, spec, done):
                        return AskResult(json.loads(done.stdout)["result"])
                r = ask(D(), SessionSpec("ping", {tmp!r}))
                loaded = sorted(m for m in sys.modules if m.startswith("board.") and not m.startswith("board.engines"))
                print(json.dumps({{"text": r.text, "loaded": loaded}}))
            """)
            env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
            p = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60, env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual(out["text"], "echo: ping")
            self.assertEqual(out["loaded"], [])


class BoardAdapter(unittest.TestCase):
    def test_the_board_host_refuses_what_the_board_refuses_and_strips_its_session(self):
        os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-host-data-"))
        from board import config
        from board.engines.base import board_host
        host = board_host()
        self.assertIsInstance(host, Host)
        self.assertEqual(host.refused("agent.CMD"), config.refused_exe("agent.CMD"))
        self.assertNotEqual(host.refused("agent.CMD"), "")
        self.assertEqual(host.refused(sys.executable), "")
        os.environ["BOARD_SESSION"] = "secret"
        try:
            self.assertNotIn("BOARD_SESSION", host.environment())
        finally:
            os.environ.pop("BOARD_SESSION", None)


if __name__ == "__main__":
    unittest.main()
