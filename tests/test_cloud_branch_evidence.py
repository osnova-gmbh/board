"""Ownership reads actual command events; native metadata and quoted/replayed text fail closed."""
import json
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-branch-evidence-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, ownbranches

assert config.DATA == TMP / "data"


class Evidence(unittest.TestCase):
    def log(self, tid, events):
        (config.LOGS / f"{tid}-run.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events), encoding="utf-8")

    def test_observed_native_command_is_supported_without_synthetic_events(self):
        self.log("native", [{"type": "item.started", "item": {
            "id": "cmd1", "type": "command_execution", "command": "git switch -c feat/native"}}])
        self.assertEqual(ownbranches.of("native"), {"feat/native"})
        self.assertEqual(ownbranches.of("other"), set())

    def test_metadata_declarations_answers_and_nested_replays_are_not_commands(self):
        command = {"type": "item.started", "item": {"type": "command_execution",
                   "command": "git push origin feat/forged"}}
        events = [
            {"type": "thread.started", "thread_id": "remote", "git_info": {"branch": "feat/forged"}},
            {"type": "board.cloud", "session": "remote", "branch": "feat/forged", "tool_events": False},
            {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(command)}},
            {"type": "result", "result": "git push origin feat/forged"},
            {"type": "execution_record", "thread_id": "other", "event": command},
            {"type": "initial_branch", "branch": "feat/forged", "command": "git switch -c feat/forged"},
        ]
        self.log("missing", events + events)
        self.assertEqual(ownbranches.of("missing"), set())

    def test_saved_launch_config_is_not_an_execution_record(self):
        folder = config.DATA / "runs" / "launch-run"
        folder.mkdir(parents=True)
        (folder / "run.json").write_text(json.dumps({
            "session": "remote", "text": "git switch -c feat/declared", "branch": "feat/declared"}), encoding="utf-8")
        self.assertEqual(ownbranches.of("launch"), set())

    def test_existing_claude_pi_and_antigravity_command_shapes_remain_supported(self):
        for provider in ("claude", "pi", "antigravity"):
            command = f"git push origin feat/{provider}"
            event = ({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": command}}]}}
                if provider == "claude" else {"type": "item.started", "item": {
                    "type": "command_execution", "command": command}})
            self.log(provider, [event, event])
            self.assertEqual(ownbranches.of(provider), {f"feat/{provider}"})


if __name__ == "__main__":
    unittest.main()
