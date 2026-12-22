"""A model the account refused is remembered across a restart, for as long as the running board remembers it."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent.parent
OPUS, BEFORE = "claude-opus-5-6", "claude-opus-5-5"


def board_process(data: pathlib.Path, code: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env["BOARD_DATA"] = str(data)
    out = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(HERE)!r})\n" + code],
                         env=env, capture_output=True, text=True, timeout=120, check=True)
    return out.stdout.strip()


def test_a_restart_does_not_ask_for_a_refused_model_again():
    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        board_process(data, f"from board import config; config.refuse_claude_model({OPUS!r}); config.refuse_codex_model('gpt-x')")
        asked = board_process(data, f"from board import config; print(config.claude_in({OPUS!r}), config.codex_pick()[0] == 'gpt-x')")
        assert asked.split()[0] == BEFORE
        # the expiry is the running board's: a mark from the past or beyond REFUSED_SECS is not believed
        (data / "refused-models.json").write_text(json.dumps({OPUS: time.time() - 5}))
        assert board_process(data, f"from board import config; print(config.claude_in({OPUS!r}))") == OPUS
        (data / "refused-models.json").write_text(json.dumps({OPUS: time.time() + 30 * 86400}))
        assert board_process(data, f"from board import config; print(config.claude_in({OPUS!r}))") == OPUS
        (data / "refused-models.json").write_text("not json")
        assert board_process(data, f"from board import config; print(config.claude_in({OPUS!r}))") == OPUS


def test_the_remembered_mark_ends_at_the_same_time_as_in_the_running_board():
    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        got = board_process(data, f"from board import config; config.refuse_claude_model({OPUS!r}); "
                                  f"print(config._refused[{OPUS!r}] - __import__('time').time())")
        saved = json.loads((data / "refused-models.json").read_text())[OPUS] - time.time()
        assert abs(float(got) - 6 * 3600) < 60 and abs(saved - 6 * 3600) < 120
