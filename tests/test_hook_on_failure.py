"""The command hook is registered with "onFailure": "block" where the installed Claude Code knows the field, and
unchanged where it does not (or where its version can't be read)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-test-"))
from board import agents
from board.engines import claude


def hook_of(version):
    with mock.patch.object(claude.ENGINE, "version", lambda: version):
        return json.loads(agents.claude_settings())["hooks"]["PreToolUse"]


class OnFailure(unittest.TestCase):
    def test_a_version_that_knows_the_field_blocks_on_failure(self):
        for v in (claude.HOOK_ON_FAILURE_FROM, (2, 1, 346), (3, 0, 0)):
            for entry in hook_of(v):
                self.assertEqual(entry["hooks"][0]["onFailure"], "block", v)

    def test_an_older_version_gets_the_settings_it_got_before(self):
        old = hook_of((2, 1, 294))
        self.assertTrue(all("onFailure" not in e["hooks"][0] for e in old))
        new = hook_of((2, 1, 295))
        for a, b in zip(old, new, strict=True):
            b["hooks"][0].pop("onFailure")
            self.assertEqual(a, b, "only onFailure differs")

    def test_an_unreadable_version_leaves_the_field_out(self):
        self.assertTrue(all("onFailure" not in e["hooks"][0] for e in hook_of(None)))

    def test_no_hook_no_field(self):
        with mock.patch.object(claude.ENGINE, "version", lambda: (2, 1, 346)):
            self.assertNotIn("hooks", json.loads(agents.claude_settings(hook=False)))

    def test_the_version_is_read_from_the_program(self):
        claude._version.clear()
        out = subprocess.CompletedProcess([], 0, stdout="2.1.346 (Claude Code)\n")
        with mock.patch.object(claude.subprocess, "run", return_value=out) as run:
            self.assertEqual(claude.ENGINE.version(), (2, 1, 346))
            claude.ENGINE.version()
        self.assertEqual(run.call_count, 1, "asked once")
        with mock.patch.object(claude.time, "time", return_value=claude._version[claude.config.CLAUDE][0] + claude.VERSION_TTL + 1), \
                mock.patch.object(claude.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, stdout="2.1.400 (Claude Code)")):
            self.assertEqual(claude.ENGINE.version(), (2, 1, 400), "an upgrade is seen after the TTL")
        claude._version.clear()
        with mock.patch.object(claude.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(claude.ENGINE.version())
        claude._version.clear()
        with mock.patch.object(claude.subprocess, "run", side_effect=AttributeError):
            self.assertIsNone(claude.ENGINE.version(), "a fake or broken run never stops a start")
        claude._version.clear()


if __name__ == "__main__":
    unittest.main()
