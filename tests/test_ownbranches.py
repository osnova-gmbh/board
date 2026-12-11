"""Run-log parsing for a thread's own branches (board/ownbranches.py): the commands a run log records, the branches
read back from a thread's logs in mtime order, and the cap of MAX names.
Run:  python -I -m pytest tests/test_ownbranches.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from typing import ClassVar

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-ownbranches-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, ownbranches

assert config.DATA == TMP, "tests must never touch the real data folder"


def claude(name: str, command: str) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": {"command": command}}]}}


def codex(command: str) -> dict:
    return {"type": "item.started", "item": {"type": "command_execution", "command": command}}


def write_log(name: str, events: list, mtime: float | None = None) -> pathlib.Path:
    p = config.LOGS / name
    p.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def clear_logs() -> None:
    for p in config.LOGS.glob("*"):
        p.unlink()


class CommandsInEvent(unittest.TestCase):
    def test_claude_bash_and_powershell(self):
        self.assertEqual(ownbranches.commands_in_event(claude("Bash", "git checkout -b a")), ["git checkout -b a"])
        self.assertEqual(ownbranches.commands_in_event(claude("PowerShell", "git switch -c b")), ["git switch -c b"])

    def test_several_tool_uses_in_one_event(self):
        ev = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "hi"},
            {"type": "tool_use", "name": "Bash", "input": {"command": "one"}},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "x"}},
            {"type": "tool_use", "name": "PowerShell", "input": {"command": "two"}}]}}
        self.assertEqual(ownbranches.commands_in_event(ev), ["one", "two"])

    def test_codex_command_execution(self):
        self.assertEqual(ownbranches.commands_in_event(codex("git push origin x")), ["git push origin x"])

    def test_other_tools_and_events_give_nothing(self):
        for ev in [claude("Read", "x"), claude("Grep", "x"),
                   {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Grep", "input": {"pattern": "p"}}]}},
                   {"type": "item.completed", "item": {"type": "command_execution", "command": "x"}},
                   {"type": "item.started", "item": {"type": "agent_message", "command": "x"}},
                   {"type": "item.started", "item": {"type": "command_execution", "command": 5}},
                   {"type": "item.started", "item": "x"},
                   {"type": "user", "message": {"content": []}}, {"type": "assistant"}, {}]:
            self.assertEqual(ownbranches.commands_in_event(ev), [], ev)

    def test_non_dict_events_give_nothing(self):
        for ev in [None, "git checkout -b a", 5, 1.5, [codex("x")], True]:
            self.assertEqual(ownbranches.commands_in_event(ev), [], ev)

    def test_odd_shapes_never_raise(self):
        for ev in [{"type": "assistant", "message": "text"}, {"type": "assistant", "message": {"content": "text"}},
                   {"type": "assistant", "message": {"content": [None, 3, "x"]}},
                   {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": "ls"}]}},
                   {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": 7}}]}}]:
            self.assertEqual(ownbranches.commands_in_event(ev), [], ev)


class CommandsInLog(unittest.TestCase):
    def setUp(self):
        clear_logs()

    def test_valid_log(self):
        p = write_log("t-1.jsonl", [claude("Bash", "a"), claude("Read", "b"), codex("c"), ["not", "a dict"]])
        self.assertEqual(list(ownbranches.commands_in_log(p)), ["a", "c"])

    def test_broken_json_lines_are_skipped(self):
        p = config.LOGS / "t-2.jsonl"
        good = json.dumps(claude("Bash", "good"))
        p.write_text(f'{{"command": broken\n{good}\n"command" not json\n{{"command": \n{json.dumps(codex("also"))}\n', encoding="utf-8")
        self.assertEqual(list(ownbranches.commands_in_log(p)), ["good", "also"])

    def test_non_utf8_bytes(self):
        p = config.LOGS / "t-3.jsonl"
        p.write_bytes(b'\xff\xfe\x80 {"command": junk\n' + json.dumps(claude("Bash", "ok")).encode() + b"\n\xc3\x28\n")
        self.assertEqual(list(ownbranches.commands_in_log(p)), ["ok"])

    def test_non_utf8_inside_a_command_line(self):
        p = config.LOGS / "t-4.jsonl"
        line = json.dumps(claude("Bash", "echo X"), ensure_ascii=False).replace("X", "\x00")
        p.write_bytes(line.encode().replace(b"\x00", b"\xff") + b"\n")
        self.assertEqual(len(list(ownbranches.commands_in_log(p))), 1)

    def test_missing_file(self):
        self.assertEqual(list(ownbranches.commands_in_log(config.LOGS / "nope.jsonl")), [])

    def test_directory_instead_of_file(self):
        d = config.LOGS / "adir.jsonl"
        d.mkdir()
        try:
            self.assertEqual(list(ownbranches.commands_in_log(d)), [])
        finally:
            d.rmdir()

    def test_empty_file(self):
        p = config.LOGS / "t-5.jsonl"
        p.write_bytes(b"")
        self.assertEqual(list(ownbranches.commands_in_log(p)), [])


class FromLogs(unittest.TestCase):
    def setUp(self):
        clear_logs()

    def test_mtime_order_not_name_order(self):
        write_log("T1-b.jsonl", [claude("Bash", "git checkout -b first")], mtime=1000)
        write_log("T1-a.jsonl", [claude("Bash", "git checkout -b second")], mtime=2000)
        write_log("T1-c.jsonl", [codex("git switch -c third")], mtime=3000)
        self.assertEqual(ownbranches._from_logs("T1"), ["first", "second", "third"])

    def test_each_branch_once(self):
        write_log("T2-a.jsonl", [claude("Bash", "git checkout -b x"), claude("Bash", "git push origin x")], mtime=1000)
        write_log("T2-b.jsonl", [claude("Bash", "git push -u origin x"), codex("git checkout -b y")], mtime=2000)
        self.assertEqual(ownbranches._from_logs("T2"), ["x", "y"])

    def test_other_threads_logs_are_not_read(self):
        write_log("T3-a.jsonl", [claude("Bash", "git checkout -b mine")], mtime=1000)
        write_log("T30-a.jsonl", [claude("Bash", "git checkout -b other")], mtime=1000)
        write_log("T3.jsonl", [claude("Bash", "git checkout -b nodash")], mtime=1000)
        self.assertEqual(ownbranches._from_logs("T3"), ["mine"])

    def test_no_logs(self):
        self.assertEqual(ownbranches._from_logs("T4"), [])

    def test_broken_log_among_good_ones(self):
        write_log("T5-a.jsonl", [claude("Bash", "git checkout -b one")], mtime=1000)
        (config.LOGS / "T5-b.jsonl").write_bytes(b'\xff"command" {\n')
        os.utime(config.LOGS / "T5-b.jsonl", (2000, 2000))
        write_log("T5-c.jsonl", [claude("Bash", "git checkout -b two")], mtime=3000)
        self.assertEqual(ownbranches._from_logs("T5"), ["one", "two"])

    def test_more_than_max_keeps_the_newest(self):
        n = ownbranches.MAX + 25
        events = [claude("Bash", f"git checkout -b b{i}") for i in range(n)]
        write_log("T6-a.jsonl", events[:300], mtime=1000)
        write_log("T6-b.jsonl", events[300:], mtime=2000)
        got = ownbranches._from_logs("T6")
        self.assertEqual(got, [f"b{i}" for i in range(n - ownbranches.MAX, n)])

    def test_of_trims_to_max_and_keeps_the_newest(self):
        n = ownbranches.MAX + 10
        write_log("T7-a.jsonl", [claude("Bash", f"git checkout -b c{i}") for i in range(n)], mtime=1000)
        got = ownbranches.of("T7")
        self.assertEqual(len(got), ownbranches.MAX)
        self.assertEqual(got, frozenset(f"c{i}" for i in range(10, n)))

    def test_of_reads_logs_once_then_the_record(self):
        write_log("T8-a.jsonl", [claude("Bash", "git checkout -b kept")], mtime=1000)
        self.assertEqual(ownbranches.of("T8"), {"kept"})
        clear_logs()
        self.assertEqual(ownbranches.of("T8"), {"kept"})


class UnsafeIds(unittest.TestCase):
    BAD: ClassVar[list[str]] = ["../x", "..", ".hidden", "", "a/b", "a\\b", "x" * 81, "a b"]

    def test_no_file(self):
        for tid in self.BAD:
            self.assertIsNone(ownbranches._file(tid), repr(tid))
        self.assertIsNone(ownbranches._file(None))  # type: ignore[arg-type]

    def test_empty_set_and_nothing_written(self):
        before = set(TMP.rglob("*"))
        write_log("x-a.jsonl", [claude("Bash", "git checkout -b leak")], mtime=1000)
        for tid in self.BAD:
            self.assertEqual(ownbranches.of(tid), frozenset(), repr(tid))
            ownbranches.record(tid, "git checkout -b leak")
        self.assertEqual(ownbranches.of("../x"), frozenset())
        self.assertFalse((TMP.parent / "x.json").exists())
        self.assertEqual(set(TMP.rglob("*")) - before, {config.LOGS / "x-a.jsonl"})

    def test_safe_ids_get_a_file(self):
        for tid in ["abc", "a.b-c_d", "x" * 80, "a..b"]:
            f = ownbranches._file(tid)
            self.assertEqual(f, config.DATA / "own-branches" / f"{tid}.json")


if __name__ == "__main__":
    unittest.main()
