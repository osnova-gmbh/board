"""One event shape for every engine's log lines (board/engines/events.py): the same thing said in Claude's stream-json
and in the shape of `codex exec --json` (which the runners also write Pi, Antigravity and the Codex app-server in) gives
the same events, and the readers that used to branch on the shape (RunActivity, ownbranches) see no difference.
Run:  python -I tests\\test_engine_events.py
"""
import os
import pathlib
import sys
import tempfile
import unittest

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-engine-events-test-")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import ownbranches, runs
from board.engines import events
from board.engines.events import Event


def claude_start(i, name="Bash", **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}


def claude_end(i):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": i, "content": "ok"}]}}


def codex_start(i, kind="command_execution", **more):
    return {"type": "item.started", "item": {"id": i, "type": kind, **more}}


def codex_end(i, kind="command_execution", **more):
    return {"type": "item.completed", "item": {"id": i, "type": kind, **more}}


def tools(ev):
    """The tool-call and turn events of a line (what these tests are about), without what the agent said."""
    return [e for e in events.read(ev) if e.kind in ("tool_start", "tool_end", "turn_end")]


class Read(unittest.TestCase):
    def test_a_shell_command_starts_the_same_in_both_shapes(self):
        want = [Event("tool_start", "c1", is_command=True, command="git status")]
        self.assertEqual(tools(claude_start("c1", command="git status")), [Event("tool_start", "c1", True, "git status")])
        self.assertEqual(tools(claude_start("c1", "PowerShell", command="git status")), want)
        self.assertEqual(tools(codex_start("c1", command="git status")), want)

    def test_other_tool_calls_are_tool_calls_without_a_command(self):
        self.assertEqual(tools(claude_start("w1", "WebFetch", url="x")), [Event("tool_start", "w1")])
        self.assertEqual(tools(claude_start("e1", "Edit", file_path="a")), [Event("tool_start", "e1")])
        for kind in ("mcp_tool_call", "web_search", "file_change"):
            self.assertEqual(tools(codex_start("x1", kind)), [Event("tool_start", "x1")], kind)

    def test_a_tool_call_ends_in_both_shapes(self):
        self.assertEqual(tools(claude_end("c1")), [Event("tool_end", "c1")])
        self.assertEqual(tools(codex_end("c1")), [Event("tool_end", "c1")])

    def test_a_turn_ends_with_the_claude_result_and_says_what_it_gave(self):
        [e] = tools({"type": "result", "result": "done", "total_cost_usd": 0.5, "session_id": "s1", "is_error": False,
                           "num_turns": 3, "usage": {"input_tokens": 1}, "modelUsage": {"m": {"inputTokens": 5}},
                           "model_usage_since_last_result": {"m": {"inputTokens": 2}}, "permission_denials": [], "subtype": "success"})
        self.assertEqual(e.kind, "turn_end")
        self.assertEqual((e.data["final"], e.data["cost"], e.data["session"], e.data["is_error"], e.data["turns"]),
                         ("done", 0.5, "s1", False, 3))
        self.assertEqual((e.data["usage"], e.data["model_usage"], e.data["since"]),
                         ({"input_tokens": 1}, {"m": {"inputTokens": 5}}, {"m": {"inputTokens": 2}}))
        bare = tools({"type": "result"})[0].data
        self.assertEqual((bare["final"], bare["cost"], bare["usage"], bare["model_usage"], bare["errors"]), ("", None, None, None, []))

    def test_a_codex_shaped_turn_reports_its_tokens_and_pis_cost(self):
        self.assertEqual(events.read({"type": "turn.completed", "usage": {"input_tokens": 3}, "total_cost_usd": 0.25}),
                         [Event("turn_usage", data={"usage": {"input_tokens": 3}, "cost": 0.25})])
        self.assertEqual(events.read({"type": "turn.completed"}), [])          # no usage: nothing to say

    def test_the_first_claude_line_names_its_model_folder_and_conversation(self):
        ev = {"type": "system", "subtype": "init", "model": "m1", "cwd": "/w", "session_id": "s9"}
        self.assertEqual(events.read(ev), [Event("init", data={"model": "m1", "cwd": "/w", "session": "s9"})])
        self.assertEqual(events.read({"type": "system", "subtype": "other"}), [])

    def test_the_shape_of_a_line(self):
        for ev, want in (({"type": "assistant"}, "claude"), ({"type": "result"}, "claude"),
                         ({"type": "system", "subtype": "init"}, "claude"), ({"type": "thread.started"}, "codex"),
                         ({"type": "turn.started"}, "codex"), ({"type": "item.completed"}, "codex"), ({"type": "board.note"}, ""),
                         ({"type": "turn.completed"}, ""), ("x", ""), (None, "")):
            self.assertEqual(events.shape(ev), want, ev)

    def test_a_codex_command_without_id_or_text_still_started_and_is_named_by_its_text_otherwise(self):
        self.assertEqual(tools(codex_start("", command="")), [Event("tool_start", "", is_command=True)])
        self.assertEqual(tools({"type": "item.started", "item": {"type": "command_execution", "command": "ls"}}),
                         [Event("tool_start", "ls", is_command=True, command="ls")])

    def test_lines_that_say_none_of_it(self):
        for ev in ({"type": "system", "subtype": "other"}, {"type": "turn.completed"}, {"type": "board.finished"}, "text", None, [],
                   {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}},
                   {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
                   {"type": "item.started", "item": {"type": "reasoning", "id": "r"}},
                   {"type": "assistant", "message": None}, {"type": "user", "message": {"content": "plain text"}}):
            self.assertEqual(tools(ev), [], ev)

    def test_an_old_log_line_without_a_tool_id_still_names_its_command(self):
        ev = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}
        self.assertEqual(tools(ev), [Event("tool_start", "", True, "ls")])
        self.assertEqual(ownbranches.commands_in_event(ev), ["ls"])
        self.assertEqual(self.activity_of([ev]), set())            # nothing to track without an id

    def activity_of(self, lines):
        act = runs.RunActivity()
        for ev in lines:
            act.see(ev)
        return act.tools

    def test_several_tool_calls_in_one_line_are_several_events(self):
        ev = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "x"},
            {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls"}},
            {"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "f"}}]}}
        self.assertEqual(tools(ev), [Event("tool_start", "a", True, "ls"), Event("tool_start", "b")])


class WhatTheAgentSaysAndDoes(unittest.TestCase):
    """say / work / think: the live line and the reply watch read these, the same for both shapes."""

    def kinds(self, ev):
        return [(e.kind, e.text, e.data) for e in events.read(ev) if e.kind in ("say", "work", "think")]

    def test_a_claude_text_is_said_by_the_agent_unless_a_sub_agent_wrote_it(self):
        ev = {"type": "assistant", "message": {"content": [{"type": "text", "text": "hello"}]}}
        self.assertEqual(self.kinds(ev), [("say", "hello", {"main": True, "final": False})])
        self.assertEqual(self.kinds(dict(ev, parent_tool_use_id="p1")), [("say", "hello", {"main": False, "final": False})])

    def test_a_claude_tool_call_is_work_with_its_live_line_and_thinking_is_thinking(self):
        ev = {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "x"},
                                                           {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls"}}]}}
        got = self.kinds(ev)
        self.assertEqual([k for k, _, _ in got], ["think", "work"])
        self.assertTrue(got[1][1].startswith("· "))
        self.assertIn("ls", got[1][1])

    def test_codex_says_its_last_message_as_the_answer_and_works_by_its_items(self):
        self.assertEqual(self.kinds({"type": "item.completed", "item": {"type": "agent_message", "text": " done \n"}}),
                         [("say", "done", {"main": True, "final": True})])
        self.assertEqual(self.kinds({"type": "item.started", "item": {"type": "command_execution", "id": "c", "command": "git  status"}}),
                         [("work", "· running: git status", {"main": True})])
        self.assertEqual(self.kinds({"type": "item.completed", "item": {"type": "file_change", "id": "f"}}),
                         [("work", "· changing files", {"main": True})])
        self.assertEqual(self.kinds({"type": "item.started", "item": {"type": "web_search", "id": "w"}}), [("work", "", {"main": True})])
        self.assertEqual(self.kinds({"type": "item.started", "item": {"type": "agent_message", "text": "x"}}), [])
        self.assertEqual(self.kinds({"type": "item.completed", "item": {"type": "command_execution", "id": "c"}}), [])


class TheReaders(unittest.TestCase):
    def activity(self, lines, gate=False):
        act = runs.RunActivity()
        if gate:
            act.gate_file = "alive"
        for ev in lines:
            act.see(ev)
        return act

    def test_open_tool_calls_are_the_same_in_both_shapes(self):
        claude = self.activity([claude_start("a", command="ls"), claude_start("b", "WebFetch", url="x"), claude_end("a")])
        codex = self.activity([codex_start("a", command="ls"), codex_start("b", "web_search"), codex_end("a")])
        self.assertEqual((claude.tools, codex.tools), ({"b"}, {"b"}))

    def test_a_turn_that_ended_has_none_open(self):
        act = self.activity([claude_start("a", command="ls"), {"type": "result", "result": "x"}])
        self.assertEqual(act.tools, set())

    def test_the_first_command_of_a_checked_run_is_noted_once(self):
        act = self.activity([{"type": "turn.started"}], gate=True)
        self.assertEqual(act.command_at, 0.0)
        act.see(codex_start("c1", command="ls"))
        first = act.command_at
        self.assertGreater(first, 0.0)
        act.see(codex_start("c2", command="pwd"))
        self.assertEqual(act.command_at, first)
        self.assertEqual(self.activity([codex_start("c1", command="ls")]).command_at, 0.0)      # no check, nothing to watch

    def test_the_relay_and_finish_lines_are_still_read(self):
        act = self.activity([{"type": "board.finished"}])
        self.assertGreater(act.finished_at, 0.0)
        act = self.activity([{"type": "board.unread", "said": "boom", "at": 1}])
        self.assertTrue(act.unreadable)

    def test_the_commands_ownbranches_reads_are_the_same_in_both_shapes(self):
        self.assertEqual(ownbranches.commands_in_event(claude_start("a", command="git switch -c x")), ["git switch -c x"])
        self.assertEqual(ownbranches.commands_in_event(codex_start("a", command="git switch -c x")), ["git switch -c x"])
        self.assertEqual(ownbranches.commands_in_event(claude_start("a", "Read", file_path="f")), [])
        self.assertEqual(ownbranches.commands_in_event(codex_end("a", command="git switch -c x")), [])
        self.assertEqual(ownbranches.commands_in_event("not a dict"), [])


class SessionFrames(unittest.TestCase):
    def test_native_sessions_keep_storage_and_ledger_rules(self):
        from board import engines
        codex, = engines.read({"type": "thread.started", "thread_id": "codex-session"})
        self.assertEqual((codex.kind, codex.text, codex.data["field"], codex.data["value"]),
                         ("session", "codex-session", "codex_sid", "codex-session"))
        self.assertFalse(codex.data["save"])
        self.assertFalse(codex.data["guard"])
        frame = {"type": "board.session", "engine": "antigravity", "id": "x" * 100}
        agy, = engines.read(frame)
        self.assertEqual(agy.text, "x" * 100)
        self.assertEqual(agy.data["value"], "x" * 80)
        self.assertEqual(agy.data["field"], "agy_sid")
        self.assertTrue(agy.data["save"])
        self.assertTrue(agy.data["guard"])
        self.assertIs(agy.data["facts"], frame)
        self.assertEqual(engines.read({**frame, "engine": "another"}), [])

    def test_claude_replay_acknowledges_only_its_text(self):
        from board import engines
        for content in ("steer this", [{"type": "text", "text": "steer"}, {"type": "image"}, {"type": "text", "text": "this"}]):
            replay, = engines.read({"type": "user", "isReplay": True, "message": {"content": content}})
            self.assertEqual((replay.kind, replay.text), ("replay", "steer this"))
        self.assertEqual(engines.read({"type": "user", "message": {"content": "ordinary"}}), [])

    def test_every_driver_keeps_the_common_event_contract(self):
        from board import engines
        frame = codex_start("one", command="git status")
        for name in engines.CAPS:
            with self.subTest(engine=name):
                self.assertEqual(engines.get(name).read(frame), events.read(frame))


if __name__ == "__main__":
    unittest.main()
