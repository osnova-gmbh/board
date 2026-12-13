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


class Read(unittest.TestCase):
    def test_a_shell_command_starts_the_same_in_both_shapes(self):
        want = [Event("tool_start", "c1", is_command=True, command="git status")]
        self.assertEqual(events.read(claude_start("c1", command="git status")), [Event("tool_start", "c1", True, "git status")])
        self.assertEqual(events.read(claude_start("c1", "PowerShell", command="git status")), want)
        self.assertEqual(events.read(codex_start("c1", command="git status")), want)

    def test_other_tool_calls_are_tool_calls_without_a_command(self):
        self.assertEqual(events.read(claude_start("w1", "WebFetch", url="x")), [Event("tool_start", "w1")])
        self.assertEqual(events.read(claude_start("e1", "Edit", file_path="a")), [Event("tool_start", "e1")])
        for kind in ("mcp_tool_call", "web_search", "file_change"):
            self.assertEqual(events.read(codex_start("x1", kind)), [Event("tool_start", "x1")], kind)

    def test_a_tool_call_ends_in_both_shapes(self):
        self.assertEqual(events.read(claude_end("c1")), [Event("tool_end", "c1")])
        self.assertEqual(events.read(codex_end("c1")), [Event("tool_end", "c1")])

    def test_a_turn_ends_with_the_claude_result(self):
        self.assertEqual(events.read({"type": "result", "result": "done"}), [Event("turn_end")])

    def test_a_codex_command_without_id_or_text_still_started_and_is_named_by_its_text_otherwise(self):
        self.assertEqual(events.read(codex_start("", command="")), [Event("tool_start", "", is_command=True)])
        self.assertEqual(events.read({"type": "item.started", "item": {"type": "command_execution", "command": "ls"}}),
                         [Event("tool_start", "ls", is_command=True, command="ls")])

    def test_lines_that_say_none_of_it(self):
        for ev in ({"type": "system", "subtype": "init"}, {"type": "turn.completed"}, {"type": "board.finished"}, "text", None, [],
                   {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}},
                   {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
                   {"type": "item.started", "item": {"type": "reasoning", "id": "r"}},
                   {"type": "assistant", "message": None}, {"type": "user", "message": {"content": "plain text"}}):
            self.assertEqual(events.read(ev), [], ev)

    def test_an_old_log_line_without_a_tool_id_still_names_its_command(self):
        ev = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}
        self.assertEqual(events.read(ev), [Event("tool_start", "", True, "ls")])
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
        self.assertEqual(events.read(ev), [Event("tool_start", "a", True, "ls"), Event("tool_start", "b")])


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


if __name__ == "__main__":
    unittest.main()
