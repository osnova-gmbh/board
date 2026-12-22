"""Every brief says how to test: the thread rules and the orchestrator's prompt both carry the "Test:" line, the
thread putting commands and results in its pull request, and the light run for staging versus the full suite for main.
Run:  uv run pytest -q tests/test_brief_test_line.py
"""
import os
import pathlib
import sys
import tempfile

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-brief-test-line-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, prompts
assert config.DATA == TMP / "data", "tests must never touch the real data folder"


def test_thread_rules_carry_the_test_line():
    text = prompts.rules()
    assert 'has a "Test:" line' in text
    assert "put the commands and their results in the pull request" in text
    assert "light run" in text and "full suite is for main" in text


def test_orchestrator_prompt_carries_the_test_line():
    raw = (HERE / "prompts" / "orchestrator-prompt.md").read_text(encoding="utf-8")
    text = prompts.orch_prompt(raw)
    assert 'Every first_message ends with a "Test:" line' in text
    assert "puts those commands and their results in the pull request" in text
    assert "light run" in text and "full suite runs for main" in text
