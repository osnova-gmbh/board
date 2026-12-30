"""Browser failures retain observations from the real isolated server process."""
import os
from pathlib import Path
import sys
import tempfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="board-browser-diagnostics-"))
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "browser"))
for _name in [name for name in sys.modules if name == "board" or name.startswith("board.")]:
    del sys.modules[_name]
import test_ui_e2e as ui


def test_browser_failure_keeps_live_server_observations_and_each_launch_log(tmp_path):
    with pytest.raises(RuntimeError, match="deliberate browser failure") as failure:
        with ui.server(tmp_path) as (_, first_log):
            raise RuntimeError("deliberate browser failure")
    assert first_log.exists()
    note = "\n".join(failure.value.__notes__)
    assert "exit=None; health=200" in note
    assert f"stderr={first_log.read_text(errors='replace')!r}" in note
    first_content = first_log.read_bytes()
    with ui.server(tmp_path, reset=False) as (_, second_log):
        assert second_log != first_log
        assert first_log.read_bytes() == first_content
    assert first_log.exists() and second_log.exists()


def test_startup_failure_keeps_the_real_process_stderr(tmp_path):
    with pytest.raises(AssertionError) as failure:
        with ui.server(tmp_path, overrides={"BOARD_PORT": "invalid"}):
            pytest.fail("invalid port unexpectedly started the server")
    logs = list(tmp_path.glob("stderr-*.log"))
    assert len(logs) == 1
    assert "ValueError" in logs[0].read_text(errors="replace")
    note = "\n".join(failure.value.__notes__)
    assert "exit=1;" in note
    assert "ValueError" in note
