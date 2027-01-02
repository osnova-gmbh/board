"""The engine table (board/engines/caps.py): the one place that says what each agent CLI can do, and the ratchet that
keeps engine names out of the rest of the code. Run:  python -I tests\test_engine_table.py
"""
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-engines-test-")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, continuity, engines, reviews, runs, steer, threads
from board.engines.base import RunContext

# Engine names written as string literals outside board/engines/, in the board's modules and runner programs. Every step
# of the migration (docs/repository-structure.md) lowers it; it never goes up. A new engine is a file in board/engines/
# and a row in caps.py, not a new comparison elsewhere: ask the capability (caps_of(x).paid), not the name.
LITERALS = re.compile(r"""["'](claude|codex|pi|antigravity|agy)["']""")
OUTSIDE = (*(f"board/runners/{n}.py" for n in ("steer_runner", "codex_runner", "cloud_runner", "codex_cloud_runner", "antigravity_cloud_runner")),
           *(f"board/gates/{n}.py" for n in ("pi_gate", "policy_hook", "perm_mcp")))
MAX_LITERALS = 47


class Table(unittest.TestCase):
    def test_every_engine_has_a_row_and_a_sid_field_unless_it_is_not_a_thread_engine(self):
        for name, c in engines.CAPS.items():
            self.assertEqual(c.name, name)
            self.assertEqual(bool(c.sid_field), c.work, name)

    def test_the_lists_the_board_used_to_keep_come_from_the_table(self):
        self.assertEqual(agents.ENGINES, ("claude", "codex", "pi", "antigravity", "fatt"))
        self.assertEqual(agents.WORK_ONLY, ("pi", "fatt"))
        self.assertEqual(continuity.PAID, ("pi", "fatt"))
        self.assertEqual(continuity.READ_ONLY_ENGINES, ("claude", "codex", "pi", "antigravity", "fatt"))
        self.assertEqual(reviews.REVIEW_ENGINES, ("claude", "codex", "pi", "antigravity"))
        self.assertEqual(runs.COMPACT_ENGINES, ("claude", "codex", "pi"))
        self.assertEqual(threads.ENGINE_SID, {"claude": "ccid", "codex": "codex_sid", "pi": "pi_sid", "antigravity": "agy_sid", "fatt": "fatt_sid"})
        self.assertEqual(continuity.SIDS, threads.ENGINE_SID)

    def test_a_cloud_session_spends_the_claude_account_and_takes_no_message(self):
        c = engines.caps_of("cloud")
        self.assertEqual(c.account, "claude")
        self.assertFalse(c.steerable or c.work or c.read_only)

    def test_engine_of_reads_the_thread(self):
        self.assertEqual(engines.engine_of({}), "claude")
        self.assertEqual(engines.engine_of({"engine": "codex"}), "codex")
        self.assertEqual(engines.engine_of({"engine": "antigravity"}), "antigravity")
        self.assertEqual(engines.engine_of({"engine": "cloud"}), "claude")      # not a thread engine
        self.assertEqual(engines.engine_of({"engine": "nonsense"}), "claude")
        self.assertEqual(steer.engine_of({"engine": "pi"}), "pi")

    def test_a_steerable_engine_names_the_program_that_drives_it(self):
        for c in engines.CAPS.values():
            self.assertEqual(bool(c.runner), c.steerable or c.name == "cloud", c.name)
        for c in engines.CAPS.values():
            if c.runner:
                self.assertTrue((HERE / c.runner).is_file(), c.runner)

    def test_an_engine_without_a_driver_says_so(self):
        with self.assertRaises(KeyError):
            engines.get("nonsense")


class PiDriver(unittest.TestCase):
    """The first engine behind the interface: what runs.start_run asks of it."""

    def ctx(self, **thread):
        t = {"id": "T1", "title": "x", "cwd": str(HERE), "effort": "high", "mode": "default", **thread}
        return RunContext("T1", t, {"id": "m1", "text": "hi"}, "r1", "do the thing")

    def plan(self, ctx):
        with mock.patch.object(config, "pi_command", return_value=["node", "cli.js"]):
            return engines.get("pi").plan_run(ctx)

    def test_a_first_run_makes_the_session_and_says_what_the_runner_keeps(self):
        c = self.ctx()
        plan = self.plan(c)
        self.assertEqual(plan.runner_engine, "pi")
        self.assertEqual(plan.exe, "node")
        self.assertTrue(c.thread["pi_sid"])
        self.assertIn(c.thread["pi_sid"], plan.args and pathlib.Path(plan.args[-1]).read_text(encoding="utf-8"))
        self.assertIn("BOARD_PI_GATE", plan.env)                                  # every tool call passes the board's gate
        self.assertTrue(plan.steer_dir.endswith("steer") and plan.stop_file.endswith("stop"))

    def test_a_thread_another_engine_worked_on_gets_its_hand_over_once(self):
        import json
        c = self.ctx(ccid="abc")
        plan = self.plan(c)
        cfg = json.loads(pathlib.Path(plan.args[-1]).read_text(encoding="utf-8"))
        self.assertIn("taking over board thread T1", cfg["text"])
        self.assertTrue(cfg["text"].endswith("do the thing"))
        again = json.loads(pathlib.Path(self.plan(c).args[-1]).read_text(encoding="utf-8"))
        self.assertEqual(again["text"], "do the thing")                              # it has its own session now

    def test_no_pi_no_plan(self):
        with mock.patch.object(config, "pi_command", return_value=[]):
            with self.assertRaises(RuntimeError):
                engines.get("pi").plan_run(self.ctx())
            self.assertIn("pi was not found", engines.get("pi").missing())
            self.assertIn("pi was not found", agents.engine_missing("pi"))

    def test_a_compaction_runs_the_runner_with_the_board_prompt(self):
        import json
        t = self.ctx(pi_sid="11111111-2222-3333-4444-555555555555").thread
        with mock.patch.object(config, "pi_command", return_value=["node", "cli.js"]):
            plan = engines.get("pi").plan_compact("T1", t, "r2", "keep the plan")
        cfg = json.loads(pathlib.Path(plan.args[-1]).read_text(encoding="utf-8"))
        self.assertTrue(cfg["compact"])
        self.assertEqual(cfg["compact_prompt"], "keep the plan")

    def test_the_limit_wording_is_its_own(self):
        sig = dict(continuity.SIGNATURES["pi"])
        self.assertIn("limit", sig)
        self.assertEqual(continuity.classify("pi", "You have hit your ChatGPT usage limit. Try again in 5 hours.").get("kind"), "limit")


class AntigravityDriver(unittest.TestCase):
    """The second engine behind the interface."""

    def ctx(self, **thread):
        t = {"id": "T1", "title": "x", "cwd": str(HERE), "effort": "high", "mode": "default", **thread}
        return RunContext("T1", t, {"id": "m1", "text": "hi"}, "r1", "do the thing", rules="THE RULES")

    def plan(self, ctx):
        with mock.patch.object(config, "agy_command", return_value="agy"):
            return engines.get("antigravity").plan_run(ctx)

    def cfg(self, plan):
        import json
        return json.loads(pathlib.Path(plan.args[-1]).read_text(encoding="utf-8"))

    def test_the_rules_go_with_the_message_and_the_hook_folder_is_named(self):
        plan = self.plan(self.ctx())
        text = self.cfg(plan)["text"]
        self.assertTrue(text.startswith("THE RULES\n\nThe user's message:\ndo the thing"))
        self.assertIn("only holds the board's check of your tool calls", text)
        self.assertEqual(plan.runner_engine, "antigravity")
        self.assertEqual(plan.exe, "agy")
        self.assertIn("BOARD_PI_GATE", plan.env)

    def test_a_thread_moved_here_gets_its_hand_over_between_the_rules_and_the_message(self):
        text = self.cfg(self.plan(self.ctx(codex_sid="abc")))["text"]
        rules, _, message = text.partition("\n\nThe user's message:\n")
        self.assertTrue(rules.startswith("THE RULES\n\nYou are taking over board thread T1"))
        self.assertTrue(message.startswith("do the thing"))
        self.assertNotIn("taking over", self.cfg(self.plan(self.ctx(codex_sid="abc", agy_sid="1234abcd-1")))["text"])

    def test_no_agy_no_plan(self):
        with mock.patch.object(config, "agy_command", return_value=""):
            with self.assertRaises(RuntimeError):
                engines.get("antigravity").plan_run(self.ctx())
            self.assertIn("agy (the Antigravity CLI) was not found", agents.engine_missing("antigravity"))

    def test_its_limit_wording_is_read_by_continuity(self):
        self.assertEqual(continuity.classify("antigravity", "You have reached your quota limit. Your quota will reset in 3h").get("kind"), "limit")


class ClaudeDriver(unittest.TestCase):
    """The third engine behind the interface: what runs.start_run asks of it."""

    def ctx(self, **thread):
        t = {"id": "T1", "title": "x", "cwd": str(HERE), "effort": "high", "mode": "default", **thread}
        return RunContext("T1", t, {"id": "m1", "text": "hi"}, "r1", "do the thing")

    def plan(self, ctx):
        with mock.patch.object(agents, "claude_args", lambda tid, t, text, run_id: ["claude", "-p", "TEXT:" + text]):
            return engines.get("claude").plan_run(ctx)

    def cfg(self, plan):
        import json
        return json.loads(pathlib.Path(plan.args[-1]).read_text(encoding="utf-8"))

    def test_a_thread_run_is_steerable_through_the_runner(self):
        plan = self.plan(self.ctx())
        self.assertEqual((plan.runner_engine, plan.exe, plan.prompt), ("claude", "", None))
        self.assertTrue(plan.args[-2].endswith("steer_runner.py"))
        cfg = self.cfg(plan)
        self.assertEqual((cfg["engine"], cfg["text"]), ("claude", "do the thing"))
        self.assertEqual(cfg["argv"], ["claude", "-p", "TEXT:do the thing"])
        self.assertTrue(plan.steer_dir.endswith("steer") and plan.stop_file.endswith("stop"))

    def test_a_probe_answers_once_with_its_message_on_stdin(self):
        plan = self.plan(self.ctx(kind="probe"))
        self.assertEqual((plan.runner_engine, plan.prompt, plan.args), ("", "do the thing", ["claude", "-p", "TEXT:do the thing"]))

    def test_opus_plans_marks_the_run_when_the_board_switches_models(self):
        with mock.patch.object(agents, "plan_switch", lambda tid, t: "claude-sonnet-5-5"):
            plan = self.plan(self.ctx())
        self.assertTrue(plan.planned)
        self.assertEqual(self.cfg(plan)["switch_model"]["to"], "claude-sonnet-5-5")
        self.assertFalse(self.plan(self.ctx()).planned)

    def test_a_thread_moved_here_gets_its_hand_over_first(self):
        text = self.cfg(self.plan(self.ctx(codex_sid="abc")))["text"]
        self.assertTrue(text.startswith("You are taking over board thread T1"))
        self.assertTrue(text.endswith("\n\nThe user's message:\ndo the thing"))
        self.assertEqual(self.cfg(self.plan(self.ctx(codex_sid="abc", ccid="c1")))["text"], "do the thing")

    def test_availability_and_limit_wording(self):
        with mock.patch.object(config, "CLAUDE", "no-such-claude-program"):
            self.assertIn("claude was not found", engines.get("claude").missing())
            self.assertIn("claude was not found", agents.engine_missing("claude"))
        self.assertEqual(continuity.classify("claude", "You've hit your 5-hour limit. Resets 3pm").get("kind"), "limit")
        self.assertEqual(continuity.classify("cloud", "You've hit your weekly limit").get("kind"), "limit")


class CodexDriver(unittest.TestCase):
    """The fourth engine behind the interface."""

    def ctx(self, **thread):
        t = {"id": "T1", "title": "x", "cwd": str(HERE), "effort": "high", "mode": "default", "engine": "codex", **thread}
        return RunContext("T1", t, {"id": "m1", "text": "hi"}, "r1", "do the thing", rules="THE RULES")

    def plan(self, ctx):
        with mock.patch.object(agents, "find_codex", lambda: "codex"), mock.patch.object(agents, "owner_access", lambda f: True):
            return engines.get("codex").plan_run(ctx)

    def cfg(self, plan):
        import json
        return json.loads(pathlib.Path(plan.args[-1]).read_text(encoding="utf-8"))

    def test_a_plain_run_is_codex_exec_with_the_board_check_and_the_rules_in_the_message(self):
        plan = self.plan(self.ctx())
        self.assertEqual(plan.args[:2], ["codex", "exec"])
        self.assertEqual(plan.runner_engine, "")
        self.assertEqual(plan.args[-1], "-")
        self.assertTrue(plan.prompt.startswith("THE RULES"))
        self.assertTrue(plan.prompt.endswith("\n\nThe user's message:\ndo the thing"))
        self.assertTrue(any(a.startswith("hooks.PreToolUse=") for a in plan.args))      # the board's command check
        self.assertIn("BOARD_PI_GATE", plan.env)

    def test_large_prompt_stays_off_the_command_line_for_fresh_and_resumed_runs(self):
        rules = 'a "quoted" board entry\n' * 2000
        for sid in ("", "s1"):
            ctx = self.ctx(codex_sid=sid)
            ctx.rules = rules
            plan = self.plan(ctx)
            self.assertEqual(plan.args[-1], "-")
            self.assertLess(len(subprocess.list2cmdline(plan.args)), 32767)
            self.assertTrue(plan.prompt.startswith(rules))
            self.assertTrue(plan.prompt.endswith("\n\nThe user's message:\ndo the thing"))

    def test_chat_name_uses_the_session_id_and_board_title_without_starting_a_turn(self):
        import io
        import json
        with mock.patch.object(agents, "find_codex", return_value="codex"), mock.patch.object(subprocess, "Popen") as start:
            server = start.return_value.__enter__.return_value
            server.stdout = io.BytesIO(b'{"id":1,"result":{}}\n{"method":"notice"}\n{"id":2,"result":{}}\n')
            title = 'Review "billing" — December'
            self.assertTrue(engines.get("codex").set_title("sid", title))
            packets = [json.loads(c.args[0]) for c in server.stdin.write.call_args_list]
            self.assertEqual([p["method"] for p in packets], ["initialize", "initialized", "thread/name/set"])
            self.assertEqual(packets[-1]["params"], {"threadId": "sid", "name": title})

    def test_a_steerable_thread_runs_through_the_runner_with_its_gate_and_skills(self):
        plan = self.plan(self.ctx(steering=True))
        self.assertTrue(plan.args[-2].endswith("codex_runner.py"))
        self.assertEqual((plan.runner_engine, plan.exe), ("codex", "codex"))
        cfg = self.cfg(plan)
        self.assertTrue(cfg["text"].endswith("\n\nThe user's message:\ndo the thing"))
        self.assertTrue(any(a.startswith("hooks.PreToolUse=") for a in cfg["gate"]))
        self.assertTrue(cfg["alive"].endswith("codex-gate-alive"))
        self.assertEqual((cfg["tier"], cfg["effort"]), ("", "medium"))   # no size: Opus-style work; no speed asked: no service tier

    def test_a_read_only_thread_is_never_steerable_and_runs_in_the_read_only_sandbox(self):
        plan = self.plan(self.ctx(steering=True, mode="plan"))
        self.assertEqual((plan.runner_engine, plan.args[:2]), ("", ["codex", "exec"]))
        self.assertIn("sandbox_mode=read-only", plan.args)

    def test_a_thread_moved_here_gets_its_hand_over_between_the_rules_and_the_message(self):
        text = self.plan(self.ctx(ccid="c1")).prompt
        rules, _, message = text.partition("\n\nThe user's message:\n")
        self.assertTrue(rules.startswith("THE RULES\n\n"))
        self.assertNotEqual(rules, "THE RULES")
        self.assertEqual(message, "do the thing")
        self.assertEqual(self.plan(self.ctx(codex_sid="s1")).prompt, "THE RULES\n\nThe user's message:\ndo the thing")

    def test_a_compaction_has_the_board_prompt_and_no_message(self):
        with mock.patch.object(agents, "find_codex", lambda: "codex"):
            plan = engines.get("codex").plan_compact("T1", self.ctx(codex_sid="s1").thread, "r2", "keep the plan")
        cfg = self.cfg(plan)
        self.assertEqual((cfg["compact"], cfg["compact_prompt"], cfg["text"], cfg["sid"]), (True, "keep the plan", "", "s1"))

    def test_availability_and_limit_wording(self):
        with mock.patch.object(agents, "find_codex", lambda: "no-such-codex-program"):
            self.assertEqual(engines.get("codex").missing(), "codex was not found on this PC")
            self.assertEqual(agents.engine_missing("codex"), "codex was not found on this PC")
        self.assertEqual(continuity.classify("codex", "You've hit your usage limit. try again at Dec 10th, 2026 10:40 AM.").get("kind"), "limit")


class OneShotCalls(unittest.TestCase):
    """Engine.ask: one read-only call, the same for every engine (the decision engine's)."""

    class R:
        def __init__(self, out, code=0, err=""):
            self.stdout, self.returncode, self.stderr = out, code, err

    def ask(self, name, out, **kw):
        import json as _json
        text = out if isinstance(out, str) else "\n".join(_json.dumps(x) for x in out)
        with mock.patch.object(subprocess, "run", return_value=self.R(text, **kw)) as run, \
                mock.patch.object(config, "refused_exe", lambda exe: ""), \
                mock.patch.object(config, "pi_command", lambda: ["pi"]), mock.patch.object(agents, "find_codex", lambda: "codex"):
            got = engines.get(name).ask("the prompt", str(HERE), effort="low")
        return got, run

    def test_claude_answers_from_its_json_result_and_gets_the_prompt_on_stdin(self):
        (final, info), run = self.ask("claude", '{"result": "DECISION: continue", "total_cost_usd": 0.5}')
        self.assertEqual((final, info["cost_usd"]), ("DECISION: continue", 0.5))
        self.assertEqual(run.call_args.kwargs["input"], "the prompt")
        self.assertNotIn("the prompt", run.call_args.args[0])
        self.assertIn("Read,Grep,Glob", run.call_args.args[0])                   # read-only tools, no shell

    def test_codex_answers_from_its_last_agent_message_in_a_read_only_sandbox(self):
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": "DECISION: complete"}},
                  {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 1}}]
        (final, info), run = self.ask("codex", events)
        self.assertEqual((final, info["usage"]["output_tokens"]), ("DECISION: complete", 1))
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertEqual(argv[-1], "-")
        self.assertIn("--ephemeral", argv)
        self.assertEqual(run.call_args.kwargs["input"], "the prompt")

    def test_pi_answers_from_the_last_assistant_message_with_read_tools_only(self):
        events = [{"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "DECISION: continue"}],
                                                       "usage": {"cost": {"total": 0.25}}}}]
        (final, info), run = self.ask("pi", events)
        self.assertEqual((final, info["cost_usd"]), ("DECISION: continue", 0.25))
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--tools") + 1], "read,grep,find,ls")

    def test_a_failed_call_says_why_and_never_raises(self):
        for name, out in (("claude", ""), ("codex", ""), ("pi", "")):
            with self.subTest(engine=name):
                (final, info), _ = self.ask(name, out, code=3)
                self.assertEqual(final, "")
                self.assertIn("3", info["error"])
        with mock.patch.object(subprocess, "run", side_effect=OSError("no program")), mock.patch.object(config, "refused_exe", lambda exe: ""):
            self.assertEqual(engines.get("claude").ask("p", str(HERE))[1]["error"], "OSError")

    def test_the_decider_calls_the_drivers(self):
        from board import decider
        with mock.patch.object(engines.get("claude"), "ask", return_value=("x", {})) as ask:
            self.assertEqual(decider.run_engine_claude("p", "c"), ("x", {}))
        self.assertEqual(ask.call_args.args, ("p", "c"))
        self.assertEqual(decider.pi_reply("") , ("", {}))


class ImportOrder(unittest.TestCase):
    def test_every_engine_module_imports_first_on_its_own(self):
        # a driver imported before the rest of the board must not trip over a circular import
        for name in ("caps", "base", "events", "gate", "oneshot", "wording", "claude", "codex", "pi", "antigravity", "fixture_agent"):
            with self.subTest(module=name):
                r = subprocess.run([sys.executable, "-c", f"import board.engines.{name}"], cwd=str(HERE), capture_output=True,
                                   text=True, timeout=120, env={**os.environ, "BOARD_DATA": os.environ["BOARD_DATA"]})
                self.assertEqual(r.returncode, 0, r.stderr[-400:])


class OneWording(unittest.TestCase):
    """The limit wording is in engines/wording.py; the readers use it and do not keep a copy."""

    def test_the_notice_pattern_is_the_one_in_wording_and_the_claude_signature_is_part_of_it(self):
        from board import limits
        from board.engines import wording
        self.assertIs(limits.NOTICE, wording.NOTICE)
        claude_limit = wording.SIGNATURES["claude"][0][1]
        for text in ("You've hit your 5-hour limit", "weekly limit reached", "You've reached your session limit"):
            self.assertTrue(claude_limit.search(text) and wording.NOTICE.search(text), text)
        for text in ("You have exhausted your quota on this model", "model x is out of quota until 4pm"):
            self.assertTrue(wording.NOTICE.search(text), text)       # the Antigravity CLI's: only in the notice pattern

    def test_the_codex_try_again_time_is_read_from_wording(self):
        from board import textrules
        said = "Error: You've hit your usage limit. Upgrade to Pro or try again at Dec 10th, 2026 10:40 AM."
        self.assertEqual(textrules.usage_limit_at(said), "Dec 10th, 2026 10:40 AM")
        self.assertEqual(textrules.usage_limit_at("nothing here"), "")

    def test_the_one_shot_calls_say_limit_by_the_same_words(self):
        from board.engines import wording
        for text in ("usage limit", "limit reached", "rate limit exceeded"):
            self.assertTrue(wording.SAYS_LIMIT.search(text), text)
        self.assertFalse(wording.SAYS_USAGE_LIMIT.search("rate limit"))
        events = [{"type": "turn.failed", "error": {"message": "You've hit your usage limit. try again at Dec 10th, 2026 10:40 AM."}}]
        with mock.patch.object(subprocess, "run", return_value=OneShotCalls.R("\n".join(__import__("json").dumps(e) for e in events))), \
                mock.patch.object(config, "refused_exe", lambda exe: ""), mock.patch.object(agents, "find_codex", lambda: "codex"):
            final, info = engines.get("codex").ask("p", str(HERE))
        self.assertEqual((final, info["error"], info["usage_limit"]), ("", "usage limit", "Dec 10th, 2026 10:40 AM"))


class CommandLines(unittest.TestCase):
    """The command lines every caller gets from the drivers: runs, reviews, summaries, compaction."""

    def test_agents_keeps_only_wrappers_of_the_builders_that_moved(self):
        import inspect
        for name in ("claude_args", "claude_settings", "claude_version", "hook_fails_closed", "codex_exec_args", "codex_gate"):
            src = inspect.getsource(getattr(agents, name))
            self.assertIn("engines.get(", src, name)
            self.assertLess(len(src.splitlines()), 8, name)

    def test_a_claude_review_is_a_full_agent_with_a_fresh_saved_conversation(self):
        args = engines.get("claude").review_args("claude-opus-5-5", "high", "review-rules.md")
        self.assertEqual(args[:2], [config.CLAUDE, "-p"])
        self.assertEqual(args[args.index("--permission-mode") + 1], "auto")
        self.assertNotIn("--no-session-persistence", args)                     # saved: the orchestrator may ask it more
        self.assertEqual(args[args.index("--model") + 1], "claude-opus-5-5")
        self.assertIn("SendMessage,ListAgents,Edit,MultiEdit,Write,NotebookEdit", args)

    def test_a_codex_review_is_a_workspace_write_agent_in_the_reviewed_folder(self):
        rt = {"engine": "codex", "tier": "fast"}
        with mock.patch.object(agents, "find_codex", lambda: "codex"), mock.patch.object(agents, "owner_access", lambda f: True):
            args = engines.get("codex").review_args(rt, {"cwd": str(HERE)}, "m", "high", "the review")
        self.assertEqual((args[:2], args[-1]), (["codex", "exec"], "the review"))
        self.assertEqual(args[args.index("-s") + 1], "workspace-write")
        self.assertEqual(args[args.index("-C") + 1], str(HERE))

    def test_the_summary_call_has_no_tools_and_no_session(self):
        args = engines.get("claude").summary_args("claude-haiku-5-5", "low")
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertIn("--no-session-persistence", args)
        self.assertEqual(args[args.index("--max-turns") + 1], "1")

    def test_a_compaction_resumes_the_conversation_with_the_board_prompt(self):
        args = engines.get("claude").compact_args("T1", {"ccid": "c1", "effort": "high", "cwd": str(HERE)}, "keep the plan")
        self.assertEqual(args[:3], [config.CLAUDE, "-p", "/compact keep the plan"])
        self.assertEqual(args[args.index("--resume") + 1], "c1")
        i = args.index("--output-format")        # json omits compact_boundary and model_usage_since_last_result
        self.assertEqual(args[i:i + 3], ["--output-format", "stream-json", "--verbose"])

    def test_the_codex_exec_line_is_the_boards_own(self):
        t = {"id": "T1", "cwd": str(HERE), "effort": "high"}
        with mock.patch.object(agents, "find_codex", lambda: "codex"):
            args = agents.codex_exec_args(t, "m", "go", ["-c", "features.hooks=true"])
        self.assertEqual(args[:2], ["codex", "exec"])
        for want in ("approval_policy=never", "--ignore-rules", "sandbox_mode=workspace-write", "features.hooks=true"):
            self.assertIn(want, args)
        self.assertEqual(args[-1], "go")


class CloudDriver(unittest.TestCase):
    """A cloud session: planned like any run, and read by the board's command check after the fact."""

    def ctx(self, **thread):
        t = {"id": "T1", "title": "x", "cwd": str(HERE), "effort": "high", "mode": "default", "cloud": True, **thread}
        return RunContext("T1", t, {"id": "m1", "text": "hi"}, "r1", "do the thing")

    def test_a_run_goes_to_the_runner_with_the_session_config(self):
        import json
        from board import cloud
        ctx = self.ctx()
        with mock.patch.object(cloud, "run_config", lambda tid, t, text: {"repos": ["https://github.com/o/r"], "text": text}):
            plan = engines.get(engines.CLOUD).plan_run(ctx)
        self.assertTrue(plan.args[-2].endswith("cloud_runner.py"))
        cfg = json.loads(pathlib.Path(plan.args[-1]).read_text(encoding="utf-8"))
        self.assertEqual(cfg["text"], "do the thing")                                       # a brand-new thread's task goes out alone
        self.assertEqual((plan.runner_engine, plan.exe), ("", ""))                          # nothing to steer into

    def test_a_new_session_of_a_thread_that_ran_before_is_told_where_it_stands(self):
        import json
        from board import cloud, store
        ctx = self.ctx()
        earlier = {"id": "m0", "thread": "T1", "text": "start", "answer": "did the first part"}
        store.state["messages"].append(earlier)
        self.addCleanup(store.state["messages"].remove, earlier)
        with mock.patch.object(cloud, "run_config", lambda tid, t, text: {"repos": ["https://github.com/o/r"], "text": text}):
            plan = engines.get(engines.CLOUD).plan_run(ctx)
        cfg = json.loads(pathlib.Path(plan.args[-1]).read_text(encoding="utf-8"))
        self.assertTrue(cfg["text"].endswith("\n\nThe user's message:\ndo the thing"))

    def test_a_thread_whose_folder_has_no_github_remote_does_not_start(self):
        from board import cloud
        with mock.patch.object(cloud, "run_config", lambda tid, t, text: {"repos": []}):
            with self.assertRaises(RuntimeError) as e:
                engines.get(engines.CLOUD).plan_run(self.ctx())
        self.assertIn("no GitHub repository", str(e.exception))

    def check(self, command, thread=None):
        from board import store
        t = self.ctx(**(thread or {})).thread
        msg = {"id": "m1", "thread": "T1", "live": ""}
        with mock.patch.object(store, "log_decision") as log, mock.patch("board.events.record_event") as ev:
            step = engines.get(engines.CLOUD).check_step("T1", t, msg, command)
        return step, msg, log, ev

    def test_a_step_the_policy_keeps_back_is_recorded_said_and_handed_over(self):
        step, msg, log, ev = self.check("git push origin main")
        self.assertIsNotNone(step)
        self.assertIn(step["action"], ("user", "orchestrator"))
        self.assertEqual(msg["cloudSteps"][0]["command"], "git push origin main")
        self.assertIn("after the fact", msg["live"])
        self.assertEqual(log.call_args.args[0]["decision"], "cloud-step")
        self.assertEqual(ev.call_args.args[:2], ("T1", "handoff"))

    def test_a_step_nobody_decides_is_not_a_finding(self):
        step, msg, log, ev = self.check("git status")
        self.assertIsNone(step)
        self.assertEqual((msg.get("cloudSteps"), log.called, ev.called), (None, False, False))

    def test_a_command_the_rules_cannot_read_is_left_to_the_local_check(self):
        from board import policy
        with mock.patch.object(policy, "command_verdict", side_effect=ValueError("x")):
            step, _, log, _ = self.check("whatever")
        self.assertIsNone(step)
        self.assertFalse(log.called)

    def test_a_thread_that_holds_the_users_yes_is_not_moved_to_the_cloud(self):
        from board import cloud, policy, store
        cls = next(iter(policy.BY_ID))
        t = {"id": "T9", "title": "x", "cwd": str(HERE), "engine": "claude", "kind": "work", "run": "idle",
             "goAheads": {"user": {cls: {"why": "the user said yes"}}}}
        with mock.patch.dict(store.state["threads"], {"T9": t}):
            why = cloud.set_cloud("T9", True)
            self.assertIn("no command check of the board", why)
            self.assertFalse(t.get("cloud"))
            t["goAheads"] = {}
            self.assertEqual(cloud.set_cloud("T9", True), "")
            self.assertTrue(t.get("cloud"))


class Ratchet(unittest.TestCase):
    def test_engine_names_stay_out_of_the_rest_of_the_code(self):
        files = [*(HERE / "board").glob("*.py"), *(HERE / "board" / "core").glob("*.py"), *(HERE / n for n in OUTSIDE)]
        count = sum(len(LITERALS.findall(f.read_text(encoding="utf-8"))) for f in files)
        self.assertLessEqual(count, MAX_LITERALS,
                             f"{count} engine names written as strings outside board/engines/ (the limit is {MAX_LITERALS}): "
                             "ask the table (board/engines/caps.py) for the capability instead, and lower MAX_LITERALS "
                             "when you remove some")


if __name__ == "__main__":
    unittest.main()
