"""Run-log parsing for a thread's own branches (board/ownbranches.py): the commands in Claude and Codex run logs,
broken or missing logs, the order logs are read in, the MAX trim and unsafe thread ids.
Run:  python -I -m pytest tests/test_ownbranches.py
"""

import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-ownbranches-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]  # a fresh board for each test file, on its own BOARD_DATA
from board import config, ownbranches


def claude(name: str, command: str) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": {"command": command}}]}}


def codex(command: str) -> dict:
    return {"type": "item.started", "item": {"type": "command_execution", "command": command}}


def write_log(tid: str, n: int, events: list, mtime: float | None = None) -> pathlib.Path:
    path = config.LOGS / f"{tid}-{n}.jsonl"
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class TestCommandsInEvent(unittest.TestCase):
    def test_claude_bash_and_powershell(self):
        self.assertEqual(ownbranches.commands_in_event(claude("Bash", "git status")), ["git status"])
        self.assertEqual(ownbranches.commands_in_event(claude("PowerShell", "git log")), ["git log"])

    def test_several_tool_uses_in_one_event(self):
        ev = {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "hi"},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "a"}},
                    {"type": "tool_use", "name": "PowerShell", "input": {"command": "b"}},
                ]
            },
        }
        self.assertEqual(ownbranches.commands_in_event(ev), ["a", "b"])

    def test_codex_command_execution(self):
        self.assertEqual(ownbranches.commands_in_event(codex("git push origin x")), ["git push origin x"])

    def test_other_tools_and_events_give_nothing(self):
        for ev in (
            claude("Read", "x"),
            claude("Grep", "x"),
            {"type": "item.completed", "item": {"type": "command_execution", "command": "x"}},
            {"type": "item.started", "item": {"type": "agent_message", "command": "x"}},
            {"type": "item.started", "item": "x"},
            {"type": "user", "message": {"content": []}},
            {"type": "assistant", "message": None},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": 5}}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": None}]}},
        ):
            with self.subTest(ev=ev):
                self.assertEqual(ownbranches.commands_in_event(ev), [])

    def test_non_dict_events_give_nothing(self):
        for ev in (None, "x", 3, [], [claude("Bash", "x")]):
            with self.subTest(ev=ev):
                self.assertEqual(ownbranches.commands_in_event(ev), [])


class TestCommandsInLog(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp(dir=TMP))

    def test_mixed_log(self):
        p = self.dir / "a.jsonl"
        p.write_text("\n".join(json.dumps(e) for e in (claude("Bash", "one"), claude("Read", "no"), codex("two"))), encoding="utf-8")
        self.assertEqual(list(ownbranches.commands_in_log(p)), ["one", "two"])

    def test_broken_json_lines_are_skipped(self):
        p = self.dir / "b.jsonl"
        p.write_text(
            "\n".join(
                [
                    '{"command": broken',
                    json.dumps(claude("Bash", "ok")),
                    "not json at all",
                    '{"command"',
                    json.dumps(codex("ok2")),
                    '[1, "command"]',
                ]
            ),
            encoding="utf-8",
        )
        self.assertEqual(list(ownbranches.commands_in_log(p)), ["ok", "ok2"])

    def test_non_utf8_bytes(self):
        p = self.dir / "c.jsonl"
        p.write_bytes(b'\xff\xfe\x80 "command" junk\n' + json.dumps(claude("Bash", "good")).encode() + b"\n\xc3\x28\n")
        self.assertEqual(list(ownbranches.commands_in_log(p)), ["good"])

    def test_non_utf8_inside_a_valid_line(self):
        p = self.dir / "d.jsonl"
        line = json.dumps(claude("Bash", "echo X")).encode().replace(b"X", b"\xff")
        p.write_bytes(line + b"\n" + json.dumps(codex("after")).encode())
        cmds = list(ownbranches.commands_in_log(p))
        self.assertEqual(len(cmds), 2)
        self.assertEqual(cmds[1], "after")

    def test_missing_file(self):
        self.assertEqual(list(ownbranches.commands_in_log(self.dir / "none.jsonl")), [])

    def test_directory_instead_of_file(self):
        self.assertEqual(list(ownbranches.commands_in_log(self.dir)), [])


class TestFromLogs(unittest.TestCase):
    def setUp(self):
        for f in config.LOGS.glob("*"):
            f.unlink()

    def test_no_logs(self):
        self.assertEqual(ownbranches._from_logs("t0"), [])

    def test_mtime_order_not_name_order(self):
        write_log("t1", 1, [claude("Bash", "git checkout -b feat/new")], mtime=2000)
        write_log("t1", 2, [claude("Bash", "git checkout -b feat/old")], mtime=1000)
        self.assertEqual(ownbranches._from_logs("t1"), ["feat/old", "feat/new"])

    def test_each_branch_once(self):
        write_log("t2", 1, [claude("Bash", "git checkout -b feat/a"), codex("git push origin feat/a")], mtime=1000)
        write_log("t2", 2, [claude("PowerShell", "git push origin feat/a"), codex("git switch -c feat/b")], mtime=2000)
        self.assertEqual(ownbranches._from_logs("t2"), ["feat/a", "feat/b"])

    def test_other_threads_logs_are_ignored(self):
        write_log("t3", 1, [claude("Bash", "git checkout -b feat/mine")])
        write_log("t30", 1, [claude("Bash", "git checkout -b feat/theirs")])
        write_log("x-t3", 1, [claude("Bash", "git checkout -b feat/other")])
        self.assertEqual(ownbranches._from_logs("t3"), ["feat/mine"])

    def test_broken_log_among_good_ones(self):
        write_log("t4", 1, [claude("Bash", "git checkout -b feat/a")], mtime=1000)
        (config.LOGS / "t4-2.jsonl").write_bytes(b'{"command": \xff\xff\n')
        os.utime(config.LOGS / "t4-2.jsonl", (1500, 1500))
        write_log("t4", 3, [claude("Bash", "git checkout -b feat/c")], mtime=2000)
        self.assertEqual(ownbranches._from_logs("t4"), ["feat/a", "feat/c"])


class TestTrimToMax(unittest.TestCase):
    def setUp(self):
        for f in config.LOGS.glob("*"):
            f.unlink()
        for f in (config.DATA / "own-branches").glob("*"):
            f.unlink()

    def test_more_than_max_keeps_the_newest(self):
        total = ownbranches.MAX + 25
        cmds = [claude("Bash", f"git checkout -b b/{i}") for i in range(total)]
        write_log("big", 1, cmds)
        self.assertEqual(len(ownbranches._from_logs("big")), total)  # nothing is lost before it is written
        got = ownbranches.of("big")
        self.assertEqual(len(got), ownbranches.MAX)
        self.assertEqual(got, {f"b/{i}" for i in range(total - ownbranches.MAX, total)})
        self.assertNotIn("b/0", got)
        self.assertIn(f"b/{total - 1}", got)

    def test_exactly_max_keeps_all(self):
        write_log("full", 1, [claude("Bash", f"git checkout -b b/{i}") for i in range(ownbranches.MAX)])
        self.assertEqual(len(ownbranches.of("full")), ownbranches.MAX)

    def test_record_keeps_the_newest_max(self):
        write_log("rec", 1, [claude("Bash", f"git checkout -b b/{i}") for i in range(ownbranches.MAX)])
        ownbranches.of("rec")
        ownbranches.record("rec", "git checkout -b b/last")
        got = ownbranches.of("rec")
        self.assertEqual(len(got), ownbranches.MAX)
        self.assertIn("b/last", got)
        self.assertNotIn("b/0", got)


class TestUnsafeIds(unittest.TestCase):
    UNSAFE = ("../x", "..", ".hidden", "", "a/b", "a\\b", "x" * 81, "a b")

    def test_no_file_for_unsafe_ids(self):
        for tid in self.UNSAFE:
            with self.subTest(tid=tid):
                self.assertIsNone(ownbranches._file(tid))

    def test_safe_ids_get_a_file(self):
        for tid in ("T176", "a.b-c_d", "x" * 80, "a.hidden"):
            with self.subTest(tid=tid):
                f = ownbranches._file(tid)
                self.assertIsNotNone(f)
                self.assertEqual(f.parent, config.DATA / "own-branches")

    def test_empty_set_and_nothing_written(self):
        write_log("x", 1, [claude("Bash", "git checkout -b feat/a")])
        for tid in self.UNSAFE:
            with self.subTest(tid=tid):
                self.assertEqual(ownbranches.of(tid), frozenset())
                ownbranches.record(tid, "git checkout -b feat/a")
                self.assertEqual(ownbranches.of(tid), frozenset())
        self.assertFalse((TMP / "x.json").exists())
        self.assertFalse((config.DATA.parent / "x.json").exists())


if __name__ == "__main__":
    unittest.main()
