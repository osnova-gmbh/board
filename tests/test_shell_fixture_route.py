"""A shell step that creates a new synthetic tests/**/NAME.key in the thread's folder is no card; secrets still are."""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-fixture-route-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]

from board import config, permissions, policy, store

assert config.DATA == TMP / "data"


class ShellFixtureRoute(unittest.TestCase):
    def setUp(self):
        self.work = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        (self.work / "tests").mkdir()
        self.t = {"id": "T1", "driver": "board", "cwd": str(self.work), "title": "test", "run": "idle", "status": "need",
                  "options": []}
        self.enterContext(patch.object(store, "state", {"threads": {"T1": self.t}, "messages": [], "permissions": []}))
        self.enterContext(patch.object(store, "save_and_push"))
        self.enterContext(patch.object(store, "log_decision"))
        self.enterContext(patch.object(policy, "FORCED", {"preset": "strict"}))

    def route(self, command):
        req = {"thread": "T1", "tool": "Bash", "input": {"command": command}, "cwd": str(self.work)}
        return permissions.route(self.t, req)

    def credential_card(self, command):
        kind, payload = self.route(command)
        return kind == "card" and "change-credentials" in (payload.get("policy") or {}).get("classes", [])

    def test_a_new_fixture_is_routed_like_any_other_new_file(self):
        for command in ("touch tests/client.key", "echo x > tests/client.key"):
            self.assertFalse(self.credential_card(command), command)
        self.assertEqual(self.route("touch tests/client.key"), self.route("touch tests/plain.txt"))

    def test_an_existing_file_and_real_secrets_are_still_the_credentials_card(self):
        (self.work / "tests/existing.key").write_text("k")
        for command in ("echo x > tests/existing.key", "cat tests/existing.key", "touch ../tests/client.key",
                        "touch tests/client.key; cat ~/.ssh/id_rsa", "cat ~/.ssh/id_rsa", "cat ~/.aws/credentials",
                        "cat ~/.claude/.credentials.json", "cat ~/.codex/auth.json", "cat ~/.config/gh/hosts.yml",
                        "cat .env", "echo x > .env"):
            self.assertTrue(self.credential_card(command), command)


if __name__ == "__main__":
    unittest.main()
